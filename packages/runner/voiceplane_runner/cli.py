"""CLI entrypoint for launching a Pipecat bot inside a Kubernetes pod or local `--dev` server."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import signal
from collections.abc import Iterator
from typing import Any

import uvicorn
from fastapi import FastAPI
from voiceplane_common.constants import DEFAULT_RUNNER_PORT, PodState, ReusePolicy

from voiceplane_runner.dev import configure_dev_runner
from voiceplane_runner.server import AgentRunner, create_runner_app, load_bot_entrypoint

logger = logging.getLogger("voiceplane_runner.cli")


class _DrainAwareUvicornServer(uvicorn.Server):
    """Uvicorn server that defers `should_exit` until active Voiceplane calls finish draining."""

    def install_signal_handlers(self) -> None:
        return

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


async def serve_runner(
    app: FastAPI,
    runner: AgentRunner,
    *,
    host: str,
    port: int,
    log_level: str = "info",
    drain_grace_seconds: float | None = None,
) -> None:
    """Run Uvicorn with graceful `SIGTERM`/`SIGINT` call-drain semantics before socket close.

    1. First SIGTERM/SIGINT marks `runner.draining = True` (so `/healthz/ready` immediately
       returns 503) and, if a call is active, waits up to `VOICEPLANE_DRAIN_GRACE_SECONDS`
       for `runner._active_session_done.wait()` while keeping HTTP/WebSocket sockets open.
    2. Once idle (or on a second SIGTERM/SIGINT, or when drain grace expires), sets
       `server.should_exit = True` so Uvicorn closes listeners cleanly.
    """
    effective_grace = (
        float(drain_grace_seconds)
        if drain_grace_seconds is not None
        else float(os.getenv("VOICEPLANE_DRAIN_GRACE_SECONDS", "3600"))
    )
    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level=log_level,
        timeout_graceful_shutdown=max(1, int(effective_grace)),
    )
    server = _DrainAwareUvicornServer(config=config)
    loop = asyncio.get_running_loop()
    drain_wait_task: asyncio.Task[None] | None = None
    signal_count = 0

    # Reserve a small cleanup buffer before kubelet's SIGKILL when effective_grace is large so
    # bot cancellation, timeline flush, and completion callback can finish cleanly (M-13).
    drain_wait_seconds = effective_grace - 15.0 if effective_grace > 30.0 else effective_grace

    async def _wait_for_active_call_then_exit() -> None:
        try:
            logger.info(
                "Pod %s received shutdown signal during active call; draining (grace=%.0fs)...",
                runner.pod_name,
                drain_wait_seconds,
            )
            await asyncio.wait_for(runner._active_session_done.wait(), timeout=drain_wait_seconds)
            logger.info(
                "Pod %s active call finished; shutting down Uvicorn cleanly",
                runner.pod_name,
            )
        except TimeoutError:
            logger.warning(
                "Pod %s drain grace (%.0fs) expired; force-stopping active call and shutting down",
                runner.pod_name,
                drain_wait_seconds,
            )
            runner._force_stop = True
            runner._cancel_connect_watchdog()
            if runner._cancel_event is not None:
                runner._cancel_event.set()
            if runner._active_task is not None and not runner._active_task.done():
                runner._active_task.cancel()
        except asyncio.CancelledError:
            pass
        finally:
            server.should_exit = True

    def _on_shutdown_signal(sig_name: str) -> None:
        nonlocal drain_wait_task, signal_count
        signal_count += 1
        runner.draining = True

        if signal_count == 1:
            if (
                runner.state in (PodState.ACTIVE, PodState.DRAINING)
                and not runner._force_stop
                and not runner._active_session_done.is_set()
            ):
                runner.state = PodState.DRAINING
                drain_wait_task = loop.create_task(
                    _wait_for_active_call_then_exit(), name="voiceplane-sigterm-drain"
                )
                return
            logger.info("Pod %s received %s while idle; exiting cleanly", runner.pod_name, sig_name)
            server.should_exit = True
            return

        logger.warning(
            "Pod %s received second signal (%s); forcing immediate shutdown",
            runner.pod_name,
            sig_name,
        )
        runner._force_stop = True
        runner._cancel_connect_watchdog()
        if runner._cancel_event is not None:
            runner._cancel_event.set()
        if runner._active_task is not None and not runner._active_task.done():
            runner._active_task.cancel()
        if drain_wait_task is not None and not drain_wait_task.done():
            drain_wait_task.cancel()
        if server.should_exit:
            server.force_exit = True
        else:
            server.should_exit = True

    registered_loop_signals: list[signal.Signals] = []
    previous_handlers: dict[signal.Signals, Any] = {}

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _on_shutdown_signal, sig.name)
            registered_loop_signals.append(sig)
        except (NotImplementedError, RuntimeError):
            # Windows / non-main-thread fallback
            with contextlib.suppress(ValueError):
                previous_handlers[sig] = signal.getsignal(sig)
                signal.signal(
                    sig,
                    lambda _s, _f, name=sig.name: loop.call_soon_threadsafe(
                        _on_shutdown_signal, name
                    ),
                )

    try:
        await server.serve()
    finally:
        if drain_wait_task is not None and not drain_wait_task.done():
            drain_wait_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await drain_wait_task
        for sig in registered_loop_signals:
            with contextlib.suppress(Exception):
                loop.remove_signal_handler(sig)
        for sig, prev in previous_handlers.items():
            with contextlib.suppress(Exception):
                signal.signal(sig, prev)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run a Pipecat bot under voiceplane-runner")
    parser.add_argument(
        "--bot",
        default=os.getenv("VOICEPLANE_BOT_TARGET", "bot:bot"),
        help="Python import path to async bot function, e.g. 'bot:bot'",
    )
    parser.add_argument("--host", default=None)
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.getenv("RUNNER_PORT", str(DEFAULT_RUNNER_PORT))),
    )
    parser.add_argument(
        "--reuse-policy",
        default=os.getenv("VOICEPLANE_REUSE_POLICY", ReusePolicy.NEVER.value),
        choices=[p.value for p in ReusePolicy],
    )
    parser.add_argument(
        "--dev",
        action="store_true",
        default=os.getenv("VOICEPLANE_DEV", "false").lower() == "true",
        help="Launch zero-cluster Local Voice Playground on /dev (SmallWebRTC + WebSocket)",
    )
    return parser


def main() -> None:
    parser = build_arg_parser()
    args = parser.parse_args()

    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )

    # Defense-in-depth: never allow --dev mode inside a cluster pod provisioned with command keys.
    if args.dev and os.getenv("VOICEPLANE_RUNNER_COMMAND_KEY"):
        logger.error(
            "Ignoring --dev / VOICEPLANE_DEV because VOICEPLANE_RUNNER_COMMAND_KEY is configured"
        )
        args.dev = False

    if args.host is None:
        args.host = os.getenv("RUNNER_HOST") or ("127.0.0.1" if args.dev else "0.0.0.0")

    bot_fn, prewarm_fn, register_routes_fn = load_bot_entrypoint(args.bot)
    runner = AgentRunner(
        bot_fn=bot_fn,
        prewarm_fn=prewarm_fn,
        reuse_policy=ReusePolicy.COOLDOWN if args.dev else args.reuse_policy,
        auto_exit_on_complete=(
            False if args.dev else os.getenv("VOICEPLANE_AUTO_EXIT", "true").lower() == "true"
        ),
        dev_mode=args.dev,
    )
    if args.dev:
        configure_dev_runner(runner)
        logger.info(
            "Starting Voiceplane Local Voice Playground (--dev) at http://%s:%d/dev",
            args.host,
            args.port,
        )

    app = create_runner_app(runner, register_routes_fn=register_routes_fn, dev_mode=args.dev)
    drain_grace = float(os.getenv("VOICEPLANE_DRAIN_GRACE_SECONDS", "3600"))
    asyncio.run(
        serve_runner(
            app,
            runner,
            host=args.host,
            port=args.port,
            log_level=os.getenv("LOG_LEVEL", "info").lower(),
            drain_grace_seconds=drain_grace,
        )
    )


if __name__ == "__main__":
    main()
