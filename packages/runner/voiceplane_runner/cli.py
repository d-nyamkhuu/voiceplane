"""CLI entrypoint for launching a Pipecat bot inside a Kubernetes agent pod."""

from __future__ import annotations

import argparse
import logging
import os

import uvicorn
from voiceplane_common.constants import DEFAULT_RUNNER_PORT, ReusePolicy

from voiceplane_runner.server import AgentRunner, create_runner_app, load_bot_entrypoint


def main() -> None:
    parser = argparse.ArgumentParser(description="Run a Pipecat bot under voiceplane-runner")
    parser.add_argument(
        "--bot",
        default=os.getenv("VOICEPLANE_BOT_TARGET", "bot:bot"),
        help="Python import path to async bot function, e.g. 'bot:bot'",
    )
    parser.add_argument("--host", default=os.getenv("RUNNER_HOST", "0.0.0.0"))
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
    args = parser.parse_args()

    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )

    bot_fn, prewarm_fn, register_routes_fn = load_bot_entrypoint(args.bot)
    runner = AgentRunner(
        bot_fn=bot_fn,
        prewarm_fn=prewarm_fn,
        reuse_policy=args.reuse_policy,
        auto_exit_on_complete=os.getenv("VOICEPLANE_AUTO_EXIT", "true").lower() == "true",
    )
    app = create_runner_app(runner, register_routes_fn=register_routes_fn)

    drain_grace = int(os.getenv("VOICEPLANE_DRAIN_GRACE_SECONDS", "3600"))
    uvicorn.run(
        app,
        host=args.host,
        port=args.port,
        log_level=os.getenv("LOG_LEVEL", "info").lower(),
        timeout_graceful_shutdown=drain_grace,
    )


if __name__ == "__main__":
    main()
