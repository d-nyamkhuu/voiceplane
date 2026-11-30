"""The shipped example bot and the `voiceplane init` template build a pipeline that can hold a
conversation on the installed pipecat (context aggregators around the LLM, VAD on the user
aggregator, PipelineWorker/WorkerRunner rather than the deprecated aliases)."""

from __future__ import annotations

import ast
import asyncio
import importlib
import importlib.util
from pathlib import Path
from typing import Any

from pipecat.processors.frame_processor import FrameDirection

ROOT = Path(__file__).resolve().parents[2]


def _load_example_bot() -> Any:
    spec = importlib.util.spec_from_file_location(
        "example_livekit_bot", ROOT / "examples" / "livekit-agent" / "bot.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeTransport:
    def __init__(self) -> None:
        from pipecat.processors.frame_processor import FrameProcessor

        self._in = FrameProcessor(name="fake-in")
        self._out = FrameProcessor(name="fake-out")

    def input(self) -> Any:
        return self._in

    def output(self) -> Any:
        return self._out


def test_example_bot_pipeline_wraps_llm_in_context_aggregators(monkeypatch) -> None:
    from pipecat.audio.vad.silero import SileroVADAnalyzer
    from pipecat.pipeline.worker import PipelineWorker
    from pipecat.processors.aggregators.llm_response_universal import (
        LLMAssistantAggregator,
        LLMUserAggregator,
    )
    from pipecat.services.openai.llm import OpenAILLMService

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("DEEPGRAM_API_KEY", "dg-test")
    bot = _load_example_bot()
    vad = SileroVADAnalyzer()
    transport = _FakeTransport()
    pipeline = bot.build_ai_voice_pipeline(transport, vad_analyzer=vad)

    kinds = [type(p) for p in pipeline.processors]
    user_i = next(i for i, k in enumerate(kinds) if issubclass(k, LLMUserAggregator))
    llm_i = next(i for i, k in enumerate(kinds) if issubclass(k, OpenAILLMService))
    asst_i = next(i for i, k in enumerate(kinds) if issubclass(k, LLMAssistantAggregator))
    out_i = pipeline.processors.index(transport.output())
    assert user_i < llm_i < out_i < asst_i
    assert pipeline.processors[user_i]._params.vad_analyzer is vad

    class _Args:
        def create_timeline_observer(self) -> Any:
            from pipecat.observers.base_observer import BaseObserver

            return BaseObserver()

    worker = bot._new_pipeline_worker(pipeline, _Args())
    assert type(worker) is PipelineWorker


def test_example_bot_and_cli_template_avoid_removed_pipecat_apis() -> None:
    from voiceplane_cli.main import _STARTER_BOT_PY

    sources = {
        "example": (ROOT / "examples" / "livekit-agent" / "bot.py").read_text(encoding="utf-8"),
        "template": _STARTER_BOT_PY,
    }
    for label, src in sources.items():
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.ImportFrom)
                and node.module
                and node.module.startswith("pipecat.")
            ):
                assert node.module not in ("pipecat.pipeline.task", "pipecat.pipeline.runner"), (
                    f"{label} imports deprecated {node.module} (removed in pipecat 2.0)"
                )
                mod = importlib.import_module(node.module)
                for alias in node.names:
                    assert hasattr(mod, alias.name), f"{label}: {node.module}.{alias.name}"
        assert "LLMContextAggregatorPair" in src, label


def test_livekit_params_no_longer_take_vad() -> None:
    """Guards the reason VAD moved to the user aggregator: LiveKitParams silently drops it."""
    from pipecat.transports.livekit.transport import LiveKitParams

    assert "vad_analyzer" not in LiveKitParams.model_fields


async def test_example_bot_worker_runner_runs_a_pipeline_to_completion() -> None:
    """PipelineWorker + WorkerRunner.add_workers()/run() (the non-deprecated path) really runs."""
    from pipecat.frames.frames import EndFrame, Frame
    from pipecat.observers.base_observer import BaseObserver
    from pipecat.pipeline.pipeline import Pipeline
    from pipecat.processors.frame_processor import FrameProcessor

    class _PassThrough(FrameProcessor):
        def __init__(self) -> None:
            super().__init__(name="pass-through")
            self.seen_end = False

        async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
            await super().process_frame(frame, direction)
            self.seen_end = self.seen_end or isinstance(frame, EndFrame)
            await self.push_frame(frame, direction)

    class _Args:
        def create_timeline_observer(self) -> Any:
            return BaseObserver()

    bot = _load_example_bot()
    proc = _PassThrough()
    worker = bot._new_pipeline_worker(Pipeline([proc]), _Args())
    await worker.queue_frame(EndFrame())
    # A healthy pipeline ends in well under a second; pipecat's own start timeout is ~15-20s,
    # so a short bound proves the run ended normally rather than by timing out.
    await asyncio.wait_for(bot._run_pipeline_worker(worker), timeout=5)
    assert worker.has_finished() and proc.seen_end


# ----------------------------------------------------- example bot hold seconds


async def test_example_bot_safe_hold_seconds_everywhere() -> None:
    bot_path = ROOT / "examples" / "livekit-agent" / "bot.py"
    spec = importlib.util.spec_from_file_location("example_livekit_bot_l14", bot_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # Verify _safe_hold_seconds handles invalid, None, non-finite, and out-of-range inputs.
    assert mod._safe_hold_seconds({"holdSeconds": None}, 60) == 60.0
    assert mod._safe_hold_seconds({"holdSeconds": "not-a-number"}, 60) == 60.0
    assert mod._safe_hold_seconds({"holdSeconds": "nan"}, 60) == 60.0
    assert mod._safe_hold_seconds({"holdSeconds": "inf"}, 60) == 60.0
    assert mod._safe_hold_seconds({"holdSeconds": -10}, 60) == 1.0
    assert mod._safe_hold_seconds({"holdSeconds": 999999}, 60) == 14400.0
    assert mod._safe_hold_seconds({"holdSeconds": "42.5"}, 60) == 42.5

    # Verify AST has no raw float(...get("holdSeconds"...)) calls outside _safe_hold_seconds.
    tree = ast.parse(bot_path.read_text(encoding="utf-8"))
    raw_casts: list[str] = []

    class _FloatHoldVisitor(ast.NodeVisitor):
        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            if node.name == "_safe_hold_seconds":
                return
            self.generic_visit(node)

        def visit_Call(self, node: ast.Call) -> None:
            if isinstance(node.func, ast.Name) and node.func.id == "float":
                src = ast.unparse(node)
                if "holdSeconds" in src:
                    raw_casts.append(src)
            self.generic_visit(node)

    _FloatHoldVisitor().visit(tree)
    assert raw_casts == [], f"Raw float() casts on holdSeconds found: {raw_casts}"

    # Verify _run_livekit_rtc_agent handles invalid holdSeconds when rtc is absent.
    from voiceplane_runner.types import LiveKitRunnerArguments

    mod._PREWARMED_MODELS.pop("livekit_rtc", None)
    cancel = asyncio.Event()
    cancel.set()
    args = LiveKitRunnerArguments(
        session_id="s-l14",
        body={"holdSeconds": "bad"},
        idle_timeout_seconds=10,
        cancel_event=cancel,
        url="ws://localhost:7880",
        token="tok",
        room_name="rm",
    )
    await asyncio.wait_for(mod._run_livekit_rtc_agent(args), timeout=2.0)
