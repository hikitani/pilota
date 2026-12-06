"""Convenient public API."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from threading import Event
from typing import Any, TypeVar

from pilota.execution import run_agent, run_agent_async
from pilota.instructions import InstructionInput
from pilota.models import Limits
from pilota.providers import AsyncModel, Model
from pilota.resources import AsyncResource, Resource
from pilota.tools import AsyncTool, Tool, WorkspaceHandle
from pilota.tracing import ProgressCallback

T = TypeVar("T")


def agent(
    task: str,
    *,
    model: Model | AsyncModel,
    returns: type[T],
    context: Mapping[str, Any] | None = None,
    resources: Mapping[str, Resource | AsyncResource] | None = None,
    instructions: Sequence[InstructionInput] | None = None,
    tools: Sequence[Tool | AsyncTool] | None = None,
    workspace: WorkspaceHandle | None = None,
    limits: Limits | None = None,
    cancel_event: Event | None = None,
    progress: ProgressCallback | None = None,
) -> T:
    return run_agent(
        task,
        model=model,
        returns=returns,
        context=context,
        resources=resources,
        instructions=instructions,
        tools=tools,
        workspace=workspace,
        limits=limits,
        cancel_event=cancel_event,
        progress=progress,
    ).value


async def agent_async(
    task: str,
    *,
    model: Model | AsyncModel,
    returns: type[T],
    context: Mapping[str, Any] | None = None,
    resources: Mapping[str, Resource | AsyncResource] | None = None,
    instructions: Sequence[InstructionInput] | None = None,
    tools: Sequence[Tool | AsyncTool] | None = None,
    workspace: WorkspaceHandle | None = None,
    limits: Limits | None = None,
    cancel_event: Event | None = None,
    progress: ProgressCallback | None = None,
) -> T:
    return (
        await run_agent_async(
            task,
            model=model,
            returns=returns,
            context=context,
            resources=resources,
            instructions=instructions,
            tools=tools,
            workspace=workspace,
            limits=limits,
            cancel_event=cancel_event,
            progress=progress,
        )
    ).value
