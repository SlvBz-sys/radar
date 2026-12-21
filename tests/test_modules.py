from __future__ import annotations

import ast
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import BaseModel, ConfigDict, ValidationError

from radar.bootstrap import load_modules
from radar.core.config import Settings
from radar.core.contracts import (
    CORE_API_VERSION,
    HandlerSpec,
    JobContext,
    Module,
    ScheduleSpec,
)
from radar.core.errors import ConfigError
from radar.core.modules import LoadedModules

REPO_ROOT = Path(__file__).resolve().parents[1]


class EmptyPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")


async def _noop(ctx: JobContext, payload: Any) -> None:
    del ctx, payload


def _handler(type_name: str) -> HandlerSpec:
    return HandlerSpec(type=type_name, payload_model=EmptyPayload, run=_noop)


def _schedule(schedule_id: str, *, job_type: str = "testmod.job") -> ScheduleSpec:
    return ScheduleSpec(
        id=schedule_id,
        job_type=job_type,
        kind="interval",
        interval_seconds=60,
        timezone="UTC",
        payload={},
    )


def _write_modules(
    settings: Settings,
    tmp_path: Path,
    *,
    enabled: list[str],
    config: dict[str, dict[str, Any]] | None = None,
) -> Settings:
    path = tmp_path / "modules.yaml"
    path.write_text(
        yaml.safe_dump(
            {"version": 1, "enabled": enabled, "config": config or {}},
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    return settings.model_copy(update={"modules_file": path})


def _pkg(build: Callable[[dict[str, Any]], Any]) -> types.SimpleNamespace:
    return types.SimpleNamespace(build=build)


def test_loaded_modules_flatten_and_validate(tmp_path: Path) -> None:
    mig_a = tmp_path / "mig_a"
    mig_a.mkdir()
    tpl_b = tmp_path / "tpl_b"
    tpl_b.mkdir()

    alpha = Module(
        name="alpha",
        migrations_dir=mig_a,
        handlers=(_handler("alpha.job"),),
        schedules=(_schedule("alpha.every_minute"),),
    )
    beta = Module(
        name="beta",
        handlers=(_handler("beta.job"),),
        schedules=(_schedule("beta.every_minute", job_type="beta.job"),),
        templates_dir=tpl_b,
    )
    loaded = LoadedModules.from_modules([alpha, beta])

    assert loaded.names() == ("alpha", "beta")
    assert [h.type for h in loaded.handlers()] == ["alpha.job", "beta.job"]
    schedules = loaded.schedules()
    assert [(owner, spec.id) for owner, spec in schedules] == [
        ("module:alpha", "alpha.every_minute"),
        ("module:beta", "beta.every_minute"),
    ]
    assert loaded.template_dirs() == {"beta": tpl_b}
    assert loaded.migrations() == (("alpha", mig_a),)


def test_module_contract_validation() -> None:
    with pytest.raises(ValueError, match="reserved"):
        Module(name="core")
    with pytest.raises(ValueError, match="Invalid module name"):
        Module(name="Bad Name")
    with pytest.raises(ValueError, match="api_version"):
        Module(name="testmod", api_version=0)


def test_loaded_modules_rejects_conflicts(tmp_path: Path) -> None:
    missing = tmp_path / "missing"
    with pytest.raises(ConfigError, match="migrations_dir does not exist"):
        LoadedModules.from_modules([Module(name="testmod", migrations_dir=missing)])
    with pytest.raises(ConfigError, match="templates_dir does not exist"):
        LoadedModules.from_modules([Module(name="testmod", templates_dir=missing)])

    with pytest.raises(ConfigError, match="Duplicate module name"):
        LoadedModules.from_modules([Module(name="testmod"), Module(name="testmod")])

    with pytest.raises(ConfigError, match="requires API version"):
        LoadedModules.from_modules([Module(name="testmod", api_version=CORE_API_VERSION + 1)])

    with pytest.raises(ConfigError, match="Duplicate job type"):
        LoadedModules.from_modules(
            [
                Module(name="alpha", handlers=(_handler("same.job"),)),
                Module(name="beta", handlers=(_handler("same.job"),)),
            ]
        )

    with pytest.raises(ConfigError, match="must start with 'alpha.'"):
        LoadedModules.from_modules(
            [Module(name="alpha", schedules=(_schedule("beta.every_minute"),))]
        )

    with pytest.raises(ConfigError, match="Duplicate schedule id"):
        LoadedModules.from_modules(
            [
                Module(
                    name="alpha",
                    schedules=(
                        _schedule("alpha.same", job_type="alpha.job"),
                        _schedule("alpha.same", job_type="alpha.other"),
                    ),
                ),
            ]
        )

    bad_handler = HandlerSpec(type="alpha.job", payload_model=EmptyPayload, run=_noop)
    with pytest.raises(ConfigError, match="handlers must be a tuple"):
        LoadedModules.from_modules([Module(name="alpha", handlers=[bad_handler])])  # type: ignore[arg-type]


def test_load_modules_missing_file_means_no_modules(settings: Settings, tmp_path: Path) -> None:
    cfg = settings.model_copy(update={"modules_file": tmp_path / "nope.yaml"})
    loaded = load_modules(cfg)
    assert loaded.modules == ()
    assert loaded.handlers() == ()


def test_load_modules_passes_config_and_loads(settings: Settings, tmp_path: Path) -> None:
    tpl = tmp_path / "templates"
    tpl.mkdir()
    captured: list[dict[str, Any]] = []

    def build(config: dict[str, Any]) -> Module:
        captured.append(config)
        return Module(
            name="testmod",
            handlers=(_handler("testmod.job"),),
            schedules=(_schedule("testmod.every_minute"),),
            templates_dir=tpl,
        )

    cfg = _write_modules(
        settings,
        tmp_path,
        enabled=["testmod"],
        config={"testmod": {"threshold": 7}},
    )
    loaded = load_modules(cfg, importer=lambda name: _pkg(build))
    assert captured == [{"threshold": 7}]
    assert loaded.names() == ("testmod",)
    assert loaded.handlers()[0].type == "testmod.job"
    assert loaded.template_dirs() == {"testmod": tpl}


def test_load_modules_errors(settings: Settings, tmp_path: Path) -> None:
    cfg = _write_modules(settings, tmp_path, enabled=["testmod"])

    def import_fail(name: str) -> types.SimpleNamespace:
        raise ImportError(f"no module {name}")

    with pytest.raises(ConfigError, match="Cannot import module 'testmod'"):
        load_modules(cfg, importer=import_fail)

    with pytest.raises(ConfigError, match="callable build"):
        load_modules(cfg, importer=lambda name: types.SimpleNamespace())

    def build_raises(config: dict[str, Any]) -> Module:
        del config
        raise ValueError("bad configuration")

    with pytest.raises(ConfigError, match="failed to build: bad configuration"):
        load_modules(cfg, importer=lambda name: _pkg(build_raises))

    def build_validation(config: dict[str, Any]) -> Module:
        del config

        class Config(BaseModel):
            limit: int

        Config(limit="nope")
        return Module(name="testmod")

    with pytest.raises(ConfigError, match="failed to build"):
        load_modules(cfg, importer=lambda name: _pkg(build_validation))

    with pytest.raises(ConfigError, match="must return a Module"):
        load_modules(cfg, importer=lambda name: _pkg(lambda config: {"not": "module"}))

    with pytest.raises(ConfigError, match="returned Module named 'other'"):
        load_modules(cfg, importer=lambda name: _pkg(lambda config: Module(name="other")))

    with pytest.raises(ConfigError, match="targets API version"):
        load_modules(
            cfg,
            importer=lambda name: _pkg(
                lambda config: Module(name="testmod", api_version=CORE_API_VERSION + 5)
            ),
        )

    bad_path = tmp_path / "modules.yaml"
    bad_path.write_text("version: 1\nenabled: [testmod]\nunknown: true\n", encoding="utf-8")
    cfg_bad = settings.model_copy(update={"modules_file": bad_path})
    with pytest.raises(ConfigError, match="Invalid modules config"):
        load_modules(cfg_bad, importer=lambda name: _pkg(lambda config: Module(name=name)))

    core_path = tmp_path / "modules-core.yaml"
    core_path.write_text("version: 1\nenabled: [core]\n", encoding="utf-8")
    cfg_core = settings.model_copy(update={"modules_file": core_path})
    with pytest.raises(ConfigError, match="Invalid modules config"):
        load_modules(cfg_core, importer=lambda name: _pkg(lambda config: Module(name=name)))


def test_validation_error_in_build_is_wrapped(settings: Settings, tmp_path: Path) -> None:
    cfg = _write_modules(settings, tmp_path, enabled=["testmod"], config={"testmod": {"x": 1}})

    class ModuleConfig(BaseModel):
        model_config = ConfigDict(extra="forbid")
        limit: int

    def build(config: dict[str, Any]) -> Module:
        try:
            ModuleConfig.model_validate(config)
        except ValidationError as exc:
            raise exc
        return Module(name="testmod")

    with pytest.raises(ConfigError, match="failed to build"):
        load_modules(cfg, importer=lambda name: _pkg(build))


def test_core_never_imports_concrete_modules() -> None:
    core_dir = REPO_ROOT / "src" / "radar" / "core"
    offenders: list[str] = []
    for path in sorted(core_dir.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            for name in names:
                if name == "radar.modules" or name.startswith("radar.modules."):
                    offenders.append(f"{path.relative_to(REPO_ROOT)}: {name}")
    assert offenders == []
