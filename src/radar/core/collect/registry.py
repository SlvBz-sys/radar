"""Adapter registry and default core adapters."""

from __future__ import annotations

from radar.core.collect.github_releases import GitHubReleasesAdapter
from radar.core.collect.rss import RssAdapter
from radar.core.contracts import SourceAdapter


class AdapterRegistry:
    def __init__(self) -> None:
        self._adapters: dict[str, SourceAdapter] = {}

    def register(self, adapter: SourceAdapter) -> None:
        if adapter.name in self._adapters:
            raise ValueError(f"Adapter {adapter.name!r} is already registered")
        self._adapters[adapter.name] = adapter

    def get(self, name: str) -> SourceAdapter | None:
        return self._adapters.get(name)

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._adapters))


def build_default_adapters() -> AdapterRegistry:
    registry = AdapterRegistry()
    registry.register(RssAdapter())
    registry.register(GitHubReleasesAdapter())
    return registry
