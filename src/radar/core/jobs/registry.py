"""Handler registry: maps job types to HandlerSpec."""

from __future__ import annotations

from radar.core.contracts import HandlerSpec


class HandlerRegistry:
    def __init__(self) -> None:
        self._handlers: dict[str, HandlerSpec] = {}

    def register(self, spec: HandlerSpec) -> None:
        if spec.type in self._handlers:
            raise ValueError(f"Handler for job type {spec.type!r} is already registered")
        self._handlers[spec.type] = spec

    def get(self, type_name: str) -> HandlerSpec | None:
        return self._handlers.get(type_name)

    def require(self, type_name: str) -> HandlerSpec:
        spec = self._handlers.get(type_name)
        if spec is None:
            raise KeyError(f"Unknown job type: {type_name!r}")
        return spec

    def all(self) -> tuple[HandlerSpec, ...]:
        return tuple(self._handlers.values())

    def types_by_group(self) -> dict[str, tuple[str, ...]]:
        groups: dict[str, list[str]] = {}
        for spec in self._handlers.values():
            groups.setdefault(spec.concurrency_group, []).append(spec.type)
        return {group: tuple(types) for group, types in groups.items()}
