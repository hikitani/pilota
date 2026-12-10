from __future__ import annotations

import asyncio
import sys
import threading
import time
from collections.abc import Mapping
from datetime import timedelta
from pathlib import Path
from typing import Any, ClassVar

import pytest

from pilota import (
    Answer,
    AskHuman,
    FinalResult,
    Journal,
    Limits,
    Question,
    ResourceOperation,
    ScriptedModel,
    Shell,
    ToolCall,
    agent,
    agent_async,
    run_agent_async,
)
from pilota._threads import run_in_thread
from pilota.errors import JournalError, ModelLimitError
from pilota.models import ModelAction, ModelRequest, ToolSpec
from pilota.tools import ToolContext
from pilota.workspaces import DirectoryWorkspace


class AsyncOnlyModel:
    def __init__(self, *actions: ModelAction) -> None:
        self._actions = list(actions)
        self.requests: list[ModelRequest] = []

    async def respond_async(self, request: ModelRequest) -> ModelAction:
        self.requests.append(request)
        return self._actions.pop(0)


class BlockingAsyncModel:
    def __init__(self, started: asyncio.Event) -> None:
        self.started = started

    async def respond_async(self, request: ModelRequest) -> ModelAction:
        del request
        self.started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


class TimeoutAsyncModel:
    async def respond_async(self, request: ModelRequest) -> ModelAction:
        del request
        raise TimeoutError("provider timeout")


class ReleasableAsyncModel:
    def __init__(
        self,
        started: asyncio.Event,
        release: asyncio.Event,
        value: str,
    ) -> None:
        self._started = started
        self._release = release
        self._value = value
        self._called = False

    async def respond_async(self, request: ModelRequest) -> ModelAction:
        del request
        self._called = True
        self._started.set()
        await self._release.wait()
        return FinalResult(self._value)

    @property
    def called(self) -> bool:
        return self._called


class SyncOnlyTool:
    @property
    def spec(self) -> ToolSpec:
        return ToolSpec("sync_value", "Return a sync value", {"type": "object"})

    def invoke(self, arguments: Mapping[str, Any], context: ToolContext) -> str:
        del arguments, context
        return "sync"


class AsyncOnlyTool:
    @property
    def spec(self) -> ToolSpec:
        return ToolSpec("async_value", "Return an async value", {"type": "object"})

    async def invoke_async(
        self,
        arguments: Mapping[str, Any],
        context: ToolContext,
    ) -> str:
        del arguments, context
        await asyncio.sleep(0)
        return "async"


class HybridResource:
    operations: ClassVar[dict[str, ResourceOperation]] = {
        "read": ResourceOperation(
            name="read",
            description="Read a value",
            input_schema={"type": "object"},
        )
    }

    def __init__(self) -> None:
        self.sync_calls = 0
        self.async_calls = 0

    def invoke(self, operation: str, arguments: Mapping[str, Any]) -> str:
        del operation, arguments
        self.sync_calls += 1
        return "sync"

    async def invoke_async(self, operation: str, arguments: Mapping[str, Any]) -> str:
        del operation, arguments
        self.async_calls += 1
        return "async"


class ReleasableAsyncHuman:
    def __init__(self, started: asyncio.Event, release: asyncio.Event) -> None:
        self._started = started
        self._release = release

    async def ask_async(self, question: Question) -> Answer:
        del question
        self._started.set()
        await self._release.wait()
        return Answer(text="answer")


def test_agent_async_uses_native_async_model() -> None:
    async def run() -> None:
        execution = await run_agent_async(
            "Return a value",
            model=AsyncOnlyModel(FinalResult("done")),
            returns=str,
        )

        assert execution.value == "done"
        assert execution.usage.model_calls == 1

    asyncio.run(run())


def test_agent_async_adapts_sync_components() -> None:
    async def run() -> None:
        model = ScriptedModel(
            [
                ToolCall("call", "sync_value", {}),
                FinalResult("done"),
            ]
        )

        value = await agent_async(
            "Use the tool",
            model=model,
            returns=str,
            tools=[SyncOnlyTool()],
        )

        assert value == "done"
        assert model.requests[1].observations[0].output == "sync"

    asyncio.run(run())


def test_agent_adapts_async_components() -> None:
    model = AsyncOnlyModel(
        ToolCall("call", "async_value", {}),
        FinalResult("done"),
    )

    value = agent(
        "Use the tool",
        model=model,
        returns=str,
        tools=[AsyncOnlyTool()],
    )

    assert value == "done"


def test_agent_async_prefers_native_async_resource_operation() -> None:
    resource = HybridResource()
    model = ScriptedModel(
        [
            ToolCall(
                id="read",
                name="resource_catalog",
                arguments={"operation": "read", "arguments": {}},
            ),
            FinalResult("done"),
        ]
    )

    result = asyncio.run(
        agent_async(
            "Read",
            model=model,
            resources={"catalog": resource},
            returns=str,
        )
    )

    assert result == "done"
    assert model.requests[1].observations[0].output == "async"
    assert resource.async_calls == 1
    assert resource.sync_calls == 0


def test_agent_async_runs_shell_without_blocking_adapter(tmp_path: Path) -> None:
    model = ScriptedModel(
        [
            ToolCall("run", "shell", {"command": "print"}),
            FinalResult("done"),
        ]
    )

    result = asyncio.run(
        agent_async(
            "Run",
            model=model,
            tools=[Shell({"print": [sys.executable, "-c", "print('async shell')"]})],
            workspace=DirectoryWorkspace(tmp_path, allow={"execute"}),
            returns=str,
        )
    )

    assert result == "done"
    output = model.requests[1].observations[0].output
    assert isinstance(output, Mapping)
    assert output["stdout"] == "async shell\n"


def test_task_group_runs_independent_agents() -> None:
    async def run() -> list[str]:
        async with asyncio.TaskGroup() as group:
            first = group.create_task(
                agent_async(
                    "First",
                    model=AsyncOnlyModel(FinalResult("first")),
                    returns=str,
                )
            )
            second = group.create_task(
                agent_async(
                    "Second",
                    model=AsyncOnlyModel(FinalResult("second")),
                    returns=str,
                )
            )
        return [first.result(), second.result()]

    assert asyncio.run(run()) == ["first", "second"]


def test_task_cancellation_records_trace_event() -> None:
    async def run() -> None:
        started = asyncio.Event()
        events = []
        task = asyncio.create_task(
            agent_async(
                "Wait",
                model=BlockingAsyncModel(started),
                returns=str,
                progress=events.append,
            )
        )
        await started.wait()

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert events[-1].kind == "execution.cancelled"

    asyncio.run(run())


def test_cancelled_async_human_answer_is_not_journaled(tmp_path: Path) -> None:
    journal_path = tmp_path / "journal.jsonl"

    async def cancelled_run() -> None:
        started = asyncio.Event()
        human = ReleasableAsyncHuman(started, asyncio.Event())
        model = ScriptedModel(
            [
                ToolCall("ask", "ask_human", {"text": "Question?"}),
                FinalResult("done"),
            ]
        )
        async with Journal(journal_path):
            task = asyncio.create_task(
                agent_async(
                    "Ask",
                    model=model,
                    tools=[AskHuman(human)],
                    returns=str,
                )
            )
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    async def successful_run() -> None:
        release = asyncio.Event()
        release.set()
        human = ReleasableAsyncHuman(asyncio.Event(), release)
        model = ScriptedModel(
            [
                ToolCall("ask", "ask_human", {"text": "Question?"}),
                FinalResult("done"),
            ]
        )
        async with Journal(journal_path):
            result = await agent_async(
                "Ask",
                model=model,
                tools=[AskHuman(human)],
                returns=str,
            )
        assert result == "done"
        assert len(model.requests) == 2

    asyncio.run(cancelled_run())
    asyncio.run(successful_run())


def test_wall_time_cancels_current_async_model_request() -> None:
    async def run() -> None:
        started = asyncio.Event()
        with pytest.raises(ModelLimitError) as raised:
            await run_agent_async(
                "Wait",
                model=BlockingAsyncModel(started),
                returns=str,
                limits=Limits(wall_time=timedelta(milliseconds=10)),
            )

        assert raised.value.trace is not None
        assert raised.value.trace.events[-1].kind == "execution.limit_exhausted"

    asyncio.run(run())


def test_component_timeout_is_not_reported_as_wall_time_limit() -> None:
    with pytest.raises(TimeoutError, match="provider timeout"):
        asyncio.run(
            agent_async(
                "Wait",
                model=TimeoutAsyncModel(),
                returns=str,
            )
        )


def test_async_journal_replays_successful_agent(tmp_path: Path) -> None:
    journal_path = tmp_path / "run.jsonl"

    async def first_run() -> None:
        async with Journal(journal_path):
            assert (
                await agent_async(
                    "Build",
                    model=AsyncOnlyModel(FinalResult("done")),
                    returns=str,
                )
                == "done"
            )

    async def replay() -> None:
        model = AsyncOnlyModel()
        async with Journal(journal_path):
            assert await agent_async("Build", model=model, returns=str) == "done"
        assert model.requests == []

    asyncio.run(first_run())
    asyncio.run(replay())


def test_async_journal_handles_out_of_order_completion(tmp_path: Path) -> None:
    journal_path = tmp_path / "run.jsonl"

    async def first_run() -> None:
        first_started = asyncio.Event()
        second_started = asyncio.Event()
        release_first = asyncio.Event()
        release_second = asyncio.Event()
        first_model = ReleasableAsyncModel(first_started, release_first, "first")
        second_model = ReleasableAsyncModel(second_started, release_second, "second")

        async with Journal(journal_path):
            first = asyncio.create_task(agent_async("First", model=first_model, returns=str))
            await first_started.wait()
            second = asyncio.create_task(agent_async("Second", model=second_model, returns=str))
            await second_started.wait()
            release_second.set()
            assert await second == "second"
            release_first.set()
            assert await first == "first"

    async def replay() -> None:
        first_release = asyncio.Event()
        second_release = asyncio.Event()
        first_release.set()
        second_release.set()
        first_model = ReleasableAsyncModel(asyncio.Event(), first_release, "first")
        second_model = ReleasableAsyncModel(asyncio.Event(), second_release, "second")
        async with Journal(journal_path), asyncio.TaskGroup() as group:
            first = group.create_task(agent_async("First", model=first_model, returns=str))
            second = group.create_task(agent_async("Second", model=second_model, returns=str))
        assert first.result() == "first"
        assert second.result() == "second"
        assert not first_model.called
        assert not second_model.called

    asyncio.run(first_run())
    asyncio.run(replay())


def test_same_journal_path_cannot_be_opened_concurrently(tmp_path: Path) -> None:
    journal_path = tmp_path / "journal.jsonl"

    async def run() -> None:
        entered = asyncio.Event()
        release = asyncio.Event()

        async def hold_journal() -> None:
            async with Journal(journal_path):
                entered.set()
                await release.wait()

        first = asyncio.create_task(hold_journal())
        await entered.wait()
        try:
            with pytest.raises(JournalError, match="already active"):
                async with Journal(journal_path):
                    pass
        finally:
            release.set()
            await first

    asyncio.run(run())


def test_repeated_cancellation_waits_for_worker_thread() -> None:
    release = threading.Event()
    finished = threading.Event()

    def work() -> None:
        release.wait(timeout=5)
        finished.set()

    async def run() -> None:
        task = asyncio.create_task(run_in_thread(work))
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.sleep(0.05)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert finished.is_set()

    asyncio.run(run())


def test_task_outliving_journal_runs_without_it(tmp_path: Path) -> None:
    async def run() -> str:
        release = asyncio.Event()

        async def later() -> str:
            await release.wait()
            return await agent_async(
                "Build",
                model=AsyncOnlyModel(FinalResult("done")),
                returns=str,
            )

        async with Journal(tmp_path / "run.jsonl"):
            task = asyncio.create_task(later())
        release.set()
        return await task

    assert asyncio.run(run()) == "done"
    assert not (tmp_path / "run.jsonl").exists()


def test_async_journal_reserves_operations_in_call_order(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> tuple[int, int]:
        async with Journal(tmp_path / "run.jsonl") as journal:
            begin = journal.begin

            def delayed_begin(kind: str, fingerprint: str) -> Any:
                if kind == "first":
                    time.sleep(0.1)
                return begin(kind, fingerprint)

            monkeypatch.setattr(journal, "begin", delayed_begin)
            first, second = await asyncio.gather(
                journal.begin_async("first", "sha256:first"),
                journal.begin_async("second", "sha256:second"),
            )
        return first.sequence, second.sequence

    assert asyncio.run(run()) == (0, 1)


def test_new_journal_ignores_parents_of_closed_journal(tmp_path: Path) -> None:
    async def run() -> int | None:
        release = asyncio.Event()

        async def later() -> int | None:
            await release.wait()
            async with Journal(tmp_path / "second.jsonl") as second:
                return second.begin("agent", "sha256:child").parent

        async with Journal(tmp_path / "first.jsonl") as first:
            call = first.begin("agent", "sha256:parent")
            with first.operation(call):
                task = asyncio.create_task(later())
        release.set()
        return await task

    assert asyncio.run(run()) is None
