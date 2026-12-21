"""Module data model and validation (pure core: never imports radar.modules)."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from radar.core.config import Settings
from radar.core.contracts import CORE_API_VERSION, HandlerSpec, Module, ScheduleSpec
from radar.core.errors import ConfigError


@dataclass(frozen=True, slots=True)
class LoadedModules:
    """Validated, flattened view of all enabled modules."""

    modules: tuple[Module, ...] = ()

    @classmethod
    def from_modules(cls, modules: Sequence[Module]) -> LoadedModules:
        seen_names: set[str] = set()
        handler_types: set[str] = set()
        schedule_ids: set[str] = set()

        for module in modules:
            if not isinstance(module, Module):
                raise ConfigError(f"Expected Module object, got {type(module).__name__}")
            if module.name in seen_names:
                raise ConfigError(f"Duplicate module name: {module.name!r}")
            seen_names.add(module.name)
            if module.api_version != CORE_API_VERSION:
                raise ConfigError(
                    f"Module {module.name!r} requires API version {module.api_version}, "
                    f"core provides {CORE_API_VERSION}"
                )

            if module.migrations_dir is not None and not module.migrations_dir.is_dir():
                raise ConfigError(
                    f"Module {module.name!r}: migrations_dir does not exist: "
                    f"{module.migrations_dir}"
                )
            if module.templates_dir is not None and not module.templates_dir.is_dir():
                raise ConfigError(
                    f"Module {module.name!r}: templates_dir does not exist: {module.templates_dir}"
                )

            if not isinstance(module.handlers, tuple):
                raise ConfigError(f"Module {module.name!r}: handlers must be a tuple")
            for handler in module.handlers:
                if not isinstance(handler, HandlerSpec):
                    raise ConfigError(
                        f"Module {module.name!r}: handlers must contain HandlerSpec objects"
                    )
                if handler.type in handler_types:
                    raise ConfigError(f"Duplicate job type across modules: {handler.type!r}")
                handler_types.add(handler.type)

            if not isinstance(module.schedules, tuple):
                raise ConfigError(f"Module {module.name!r}: schedules must be a tuple")
            for schedule in module.schedules:
                if not isinstance(schedule, ScheduleSpec):
                    raise ConfigError(
                        f"Module {module.name!r}: schedules must contain ScheduleSpec objects"
                    )
                if not schedule.id.startswith(f"{module.name}."):
                    raise ConfigError(
                        f"Module {module.name!r}: schedule id {schedule.id!r} must start "
                        f"with '{module.name}.'"
                    )
                if schedule.id in schedule_ids:
                    raise ConfigError(f"Duplicate schedule id across modules: {schedule.id!r}")
                schedule_ids.add(schedule.id)

        return cls(modules=tuple(modules))

    def handlers(self) -> tuple[HandlerSpec, ...]:
        return tuple(handler for module in self.modules for handler in module.handlers)

    def schedules(self) -> tuple[tuple[str, ScheduleSpec], ...]:
        """Return (owner, ScheduleSpec) pairs ready for seed_schedules()."""
        return tuple(
            (f"module:{module.name}", schedule)
            for module in self.modules
            for schedule in module.schedules
        )

    def template_dirs(self) -> dict[str, Path]:
        return {
            module.name: module.templates_dir
            for module in self.modules
            if module.templates_dir is not None
        }

    def migrations(self) -> tuple[tuple[str, Path], ...]:
        """Return (module_name, migrations_dir) pairs for scoped migrations."""
        return tuple(
            (module.name, module.migrations_dir)
            for module in self.modules
            if module.migrations_dir is not None
        )

    def names(self) -> tuple[str, ...]:
        return tuple(module.name for module in self.modules)


ModuleLoader = Callable[[Settings], LoadedModules]
