"""Composition layer: loads enabled modules from config/modules.yaml.

This is the only place (besides tests) that imports concrete ``radar.modules.*``
packages. ``radar.core`` never imports modules.
"""

from __future__ import annotations

import importlib
from collections.abc import Callable
from types import ModuleType
from typing import Any

from radar.core.config import Settings, load_modules_file
from radar.core.contracts import CORE_API_VERSION, Module
from radar.core.errors import ConfigError
from radar.core.modules import LoadedModules

ModuleImporter = Callable[[str], ModuleType]


def _default_importer(name: str) -> ModuleType:
    return importlib.import_module(f"radar.modules.{name}")


def load_modules(
    settings: Settings,
    *,
    importer: ModuleImporter | None = None,
) -> LoadedModules:
    """Load and validate modules enabled in ``settings.modules_file``.

    A missing modules file means "no modules" (useful for core-only setups and tests).
    Any configuration or import error raises ConfigError.
    """
    path = settings.modules_file
    if not path.is_file():
        return LoadedModules()

    file_config = load_modules_file(path)
    import_module = importer if importer is not None else _default_importer

    loaded: list[Module] = []
    for name in file_config.enabled:
        try:
            package = import_module(name)
        except Exception as exc:
            raise ConfigError(f"Cannot import module {name!r}: {exc}") from exc

        build: Any = getattr(package, "build", None)
        if not callable(build):
            raise ConfigError(f"Module {name!r} must expose a callable build(config) -> Module")

        raw_config: dict[str, Any] = dict(file_config.config.get(name, {}))
        try:
            module = build(raw_config)
        except Exception as exc:
            raise ConfigError(f"Module {name!r} failed to build: {exc}") from exc

        if not isinstance(module, Module):
            raise ConfigError(
                f"Module {name!r} build() must return a Module instance, "
                f"got {type(module).__name__}"
            )
        if module.name != name:
            raise ConfigError(f"Module {name!r} returned Module named {module.name!r}")
        if module.api_version != CORE_API_VERSION:
            raise ConfigError(
                f"Module {name!r} targets API version {module.api_version}, "
                f"core provides {CORE_API_VERSION}"
            )
        loaded.append(module)

    return LoadedModules.from_modules(loaded)
