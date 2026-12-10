"""External resource contracts."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol, cast

from pilota.errors import ToolError
from pilota.models import ToolSpec
from pilota.tools import ToolContext


@dataclass(frozen=True)
class ResourceOperation:
    name: str
    description: str
    input_schema: Mapping[str, Any]


class Resource(Protocol):
    @property
    def operations(self) -> Mapping[str, ResourceOperation]: ...

    def invoke(self, operation: str, arguments: Mapping[str, Any]) -> Any: ...


class AsyncResource(Protocol):
    @property
    def operations(self) -> Mapping[str, ResourceOperation]: ...

    async def invoke_async(self, operation: str, arguments: Mapping[str, Any]) -> Any: ...


class _HybridResource(Resource, AsyncResource, Protocol):
    pass


class _ResourceToolBase:
    def __init__(self, name: str, resource: Resource | AsyncResource) -> None:
        self._name = name
        self._resource = resource

    @property
    def spec(self) -> ToolSpec:
        operations = self._resource.operations
        descriptions = "; ".join(
            f"{operation.name}: {operation.description}" for operation in operations.values()
        )
        return ToolSpec(
            name=f"resource_{self._name}",
            description=f"Access the {self._name!r} resource. Operations: {descriptions}",
            input_schema={
                "type": "object",
                "properties": {
                    "operation": {"enum": sorted(operations)},
                    "arguments": {"type": "object"},
                },
                "required": ["operation", "arguments"],
                "additionalProperties": False,
            },
        )

    @staticmethod
    def _request(arguments: Mapping[str, Any]) -> tuple[str, Mapping[str, Any]]:
        operation = arguments.get("operation")
        operation_arguments = arguments.get("arguments")
        if not isinstance(operation, str):
            raise ToolError("Resource operation must be a string")
        if not isinstance(operation_arguments, Mapping):
            raise ToolError("Resource arguments must be an object")
        return operation, operation_arguments


class ResourceTool(_ResourceToolBase):
    def __init__(self, name: str, resource: Resource) -> None:
        super().__init__(name, resource)
        self._sync_resource = resource

    def invoke(self, arguments: Mapping[str, Any], context: ToolContext) -> Any:
        del context
        operation, operation_arguments = self._request(arguments)
        return self._sync_resource.invoke(operation, operation_arguments)


class AsyncResourceTool(_ResourceToolBase):
    def __init__(self, name: str, resource: AsyncResource) -> None:
        super().__init__(name, resource)
        self._async_resource = resource

    async def invoke_async(self, arguments: Mapping[str, Any], context: ToolContext) -> Any:
        del context
        operation, operation_arguments = self._request(arguments)
        return await self._async_resource.invoke_async(operation, operation_arguments)


class _HybridResourceTool(ResourceTool):
    def __init__(self, name: str, resource: _HybridResource) -> None:
        super().__init__(name, resource)
        self._async_resource = resource

    async def invoke_async(self, arguments: Mapping[str, Any], context: ToolContext) -> Any:
        del context
        operation, operation_arguments = self._request(arguments)
        return await self._async_resource.invoke_async(operation, operation_arguments)


def resource_tools(
    resources: Mapping[str, Resource | AsyncResource],
) -> tuple[ResourceTool | AsyncResourceTool | _HybridResourceTool, ...]:
    tools: list[ResourceTool | AsyncResourceTool | _HybridResourceTool] = []
    for name, resource in resources.items():
        has_sync = callable(getattr(resource, "invoke", None))
        has_async = callable(getattr(resource, "invoke_async", None))
        if has_sync and has_async:
            tools.append(_HybridResourceTool(name, cast(_HybridResource, resource)))
        elif has_sync:
            tools.append(ResourceTool(name, resource))  # type: ignore[arg-type]
        else:
            tools.append(AsyncResourceTool(name, resource))  # type: ignore[arg-type]
    return tuple(tools)
