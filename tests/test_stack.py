from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from radar.bootstrap import load_modules
from radar.core.collect.sync import sync_sources
from radar.core.config import Settings
from radar.core.contracts import RawEntry
from radar.core.db import Database
from radar.core.doctor import run_doctor
from radar.core.errors import ConfigError
from radar.core.jobs.context import RuntimeJobContext
from radar.core.logging import get_logger
from radar.core.migrations import apply_pending
from radar.core.repositories.raw_items import RawItemsRepo
from radar.core.repositories.schedules import SchedulesRepo
from radar.core.runtime import build_registry, ensure_schema_ready
from radar.core.scheduler.seeding import seed_schedules
from radar.core.vault.formatter import VaultFormatter
from radar.modules.processing import build as build_processing
from radar.modules.stack import build as build_stack
from radar.modules.stack.catalog import Catalog, load_catalog
from radar.modules.stack.config import StackConfig
from radar.modules.stack.eol import fetch_eol_alerts
from radar.modules.stack.handler import STATUS_NOTE_PATH
from radar.modules.stack.models import StackItem
from radar.modules.stack.repository import StackRepo
from radar.modules.stack.stack_files import parse_stack_files, parse_stack_note
from radar.modules.stack.text import compare_versions
from tests.helpers import FakeClock, StubHttpClient

T0 = datetime(2026, 12, 21, 10, 0, 0, tzinfo=UTC)
MODULE_DIR = Path(__file__).resolve().parents[1] / "src" / "radar" / "modules" / "stack"


@pytest.fixture(scope="module")
def catalog() -> Catalog:
    return load_catalog(MODULE_DIR / "catalog.yaml")


@pytest.fixture
def stack_module():  # type: ignore[no-untyped-def]
    return build_stack(
        {
            "eol_enabled": False,
            "lookback_hours": 168,
            "interval_seconds": 1800,
            "max_alerts_per_item": 8,
        }
    )


@pytest.fixture
def stack_db(database: Database, stack_module: Any) -> Database:
    assert stack_module.migrations_dir is not None
    apply_pending(database, stack_module.migrations_dir, scope="module:stack")
    return database


def _seed_sources(settings: Settings, db: Database, tmp_path: Path) -> Settings:
    sources = [
        {
            "id": "src",
            "title": "Generic source",
            "adapter": "rss",
            "endpoint": "https://example.com/feed",
            "poll_interval": "30m",
            "tags": ["ai", "devops"],
            "enabled": True,
        },
        {
            "id": "proxmox-forum",
            "title": "Proxmox Forum",
            "adapter": "rss",
            "endpoint": "https://forum.proxmox.com/feed",
            "poll_interval": "2h",
            "tags": ["homelab", "proxmox"],
            "enabled": True,
        },
        {
            "id": "ubuntu-security",
            "title": "Ubuntu Security Notices",
            "adapter": "rss",
            "endpoint": "https://ubuntu.com/security/notices/rss.xml",
            "poll_interval": "6h",
            "tags": ["patches", "linux"],
            "enabled": True,
        },
        {
            "id": "github-ollama",
            "title": "Ollama Releases",
            "adapter": "github_releases",
            "endpoint": "https://api.github.com/repos/ollama/ollama",
            "poll_interval": "12h",
            "tags": ["ai", "local-llm"],
            "enabled": True,
            "options": {"include_prereleases": False, "max_pages": 2},
        },
    ]
    path = tmp_path / "sources.yaml"
    path.write_text(yaml.safe_dump({"version": 1, "sources": sources}), encoding="utf-8")
    cfg = settings.model_copy(update={"sources_file": path})
    sync_sources(cfg, db, now=T0)
    return cfg


def _write_stack_file(
    settings: Settings,
    filename: str,
    payload: dict[str, Any] | str,
    *,
    fenced: bool = True,
) -> Path:
    path = settings.vault_root / filename
    if isinstance(payload, str):
        text = payload
    else:
        body = yaml.safe_dump(payload, allow_unicode=True, sort_keys=False)
        text = f"# Stack inventory\n\n```yaml\n{body}```\n" if fenced else body
    path.write_text(text, encoding="utf-8")
    return path


def _add_raw(
    db: Database,
    *,
    source_id: str,
    external_id: str,
    title: str,
    summary: str,
    url: str,
    published_at: datetime,
) -> int:
    RawItemsRepo(db).upsert_entries(
        source_id,
        [
            RawEntry(
                external_id=external_id,
                url=url,
                title=title,
                summary=summary,
                author=None,
                published_at=published_at,
                payload={"id": external_id},
            )
        ],
        now=T0,
    )
    with db.read() as conn:
        row = conn.execute(
            "SELECT id FROM raw_items WHERE source_id = ? AND external_id = ?",
            (source_id, external_id),
        ).fetchone()
    assert row is not None
    return int(row["id"])


def _context(
    settings: Settings,
    db: Database,
    module: Any,
    *,
    clock: FakeClock | None = None,
    extra_templates: dict[str, Path] | None = None,
) -> RuntimeJobContext:
    assert module.templates_dir is not None
    dirs = {"stack": module.templates_dir}
    if extra_templates:
        dirs.update(extra_templates)
    vault = VaultFormatter(settings, db, extra_template_dirs=dirs)
    return RuntimeJobContext(
        job_id=1,
        config=settings,
        clock=clock if clock is not None else FakeClock(T0),
        db=db,
        http=StubHttpClient(),
        vault=vault,
        log=get_logger("test.stack"),
    )


async def _run(module: Any, ctx: RuntimeJobContext) -> None:
    handler = module.handlers[0]
    await handler.run(ctx, handler.payload_model.model_validate({}))


def test_stack_config_validation_and_module_contract() -> None:
    cfg = StackConfig()
    assert cfg.interval_seconds == 1800
    assert cfg.timezone == "Europe/Moscow"
    assert cfg.lookback_hours == 168
    assert cfg.eol_enabled is True
    assert cfg.eol_api_base == "https://endoflife.date/api"
    assert cfg.eol_warning_days == 90
    assert cfg.max_alerts_per_item == 8
    assert cfg.stack_files == [
        "_stack-homelab.md",
        "_stack-devops.md",
        "_stack-windows.md",
        "_stack-ai.md",
    ]

    for bad in (
        {"unknown": 1},
        {"interval_seconds": 30},
        {"timezone": "Mars/Phobos"},
        {"lookback_hours": 0},
        {"eol_api_base": "ftp://example.com/api"},
        {"stack_files": []},
        {"stack_files": ["../secret.md"]},
        {"stack_files": ["_stack-a.md", "_stack-a.md"]},
        {"stack_files": ["notes.txt"]},
    ):
        with pytest.raises(ConfigError, match="Invalid stack config"):
            build_stack(bad)
        with pytest.raises(ValidationError):
            StackConfig.model_validate(bad)

    module = build_stack({"interval_seconds": 300, "timezone": "UTC"})
    assert module.name == "stack"
    assert module.migrations_dir is not None
    assert (module.migrations_dir / "0001_stack_init.sql").is_file()
    assert module.templates_dir is not None
    assert (module.templates_dir / "status.md.j2").is_file()
    handler = module.handlers[0]
    assert handler.type == "stack.update"
    assert handler.concurrency_group == "default"
    assert handler.timeout_seconds == 120
    with pytest.raises(ValidationError):
        handler.payload_model.model_validate({"x": 1})
    schedule = module.schedules[0]
    assert schedule.id == "stack.update"
    assert schedule.job_type == "stack.update"
    assert schedule.kind == "interval"
    assert schedule.interval_seconds == 300
    assert schedule.timezone == "UTC"


def test_catalog_resolve_and_eol_mapping(catalog: Catalog) -> None:
    assert catalog.resolve("Proxmox VE", ()).key == "proxmox"  # type: ignore[union-attr]
    proxmox = catalog.resolve("Proxmox VE", ())
    assert proxmox is not None and proxmox.eol_product == "proxmox-ve"
    windows = catalog.resolve("Windows Server 2025", ())
    assert windows is not None and windows.key == "windows-server"
    assert catalog.resolve("My storage", ("truenas",)).key == "truenas"  # type: ignore[union-attr]
    cachy = catalog.resolve("CachyOS", ())
    assert cachy is not None and cachy.key == "cachyos"
    deepseek = catalog.resolve("DeepSeek API", ())
    assert deepseek is not None and deepseek.key == "deepseek"
    assert catalog.resolve("Unknown custom thing", ()) is None
    assert "ollama" in catalog.by_source_id["github-ollama"]


def test_parse_stack_notes_and_errors(settings: Settings, tmp_path: Path) -> None:
    raw_file = _write_stack_file(
        settings,
        "_stack-devops.md",
        {
            "items": [
                {"name": "Ubuntu", "version": 24.04, "track": ["releases", "eol"]},
                {"name": "Disabled item", "enabled": False},
            ]
        },
        fenced=False,
    )
    items = parse_stack_note(raw_file, "_stack-devops.md")
    assert len(items) == 1
    assert items[0].item_key == "devops:ubuntu"
    assert items[0].contour == "devops"
    assert items[0].version == "24.04"
    assert items[0].track == ("releases", "eol")

    md_file = _write_stack_file(
        settings,
        "_stack-windows.md",
        {
            "contour": "windows",
            "items": [
                {
                    "name": "Windows Server 2025",
                    "version": 2025,
                    "track": ["releases", "eol", "regressions"],
                    "aliases": ["WinSrv 2025"],
                    "eol_product": "windows-server",
                }
            ],
        },
    )
    parsed = parse_stack_note(md_file, "_stack-windows.md")
    assert parsed[0].contour == "windows-corp"
    assert parsed[0].version == "2025"
    assert parsed[0].aliases == ("WinSrv 2025",)
    assert parsed[0].eol_product == "windows-server"

    # Missing files are simply absent; valid existing files are parsed.
    result = parse_stack_files(
        settings.vault_root,
        ["_stack-devops.md", "_stack-windows.md", "_stack-missing.md"],
    )
    assert result.files_found == 2
    assert result.errors == ()
    assert {item.name for item in result.items} == {"Ubuntu", "Windows Server 2025"}

    _write_stack_file(settings, "_stack-homelab.md", "```yaml\nitems: [\n```\n")
    bad_result = parse_stack_files(settings.vault_root, ["_stack-homelab.md"])
    assert bad_result.items == ()
    assert len(bad_result.errors) == 1
    assert "Invalid YAML" in bad_result.errors[0]

    _write_stack_file(
        settings,
        "_stack-homelab.md",
        {"items": [{"name": "Proxmox VE", "track": ["unknown"]}]},
    )
    with pytest.raises(ConfigError, match="unknown track"):
        parse_stack_note(settings.vault_root / "_stack-homelab.md", "_stack-homelab.md")

    _write_stack_file(
        settings,
        "_stack-homelab.md",
        {"items": [{"name": "Proxmox VE"}, {"name": "Proxmox VE"}]},
    )
    with pytest.raises(ConfigError, match="duplicate item"):
        parse_stack_note(settings.vault_root / "_stack-homelab.md", "_stack-homelab.md")

    _write_stack_file(settings, "_stack-homelab.md", {"contour": "homelab"})
    with pytest.raises(ConfigError, match="items"):
        parse_stack_note(settings.vault_root / "_stack-homelab.md", "_stack-homelab.md")

    empty = settings.vault_root / "_stack-empty.md"
    empty.write_text("just prose without yaml\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="no YAML mapping"):
        parse_stack_note(empty, "_stack-empty.md")


def test_compare_versions() -> None:
    assert compare_versions("9.0", "8.4") == 1
    assert compare_versions("8.4.1", "8.4") == 1
    assert compare_versions("2.40", "2.30") == 1
    assert compare_versions("8.4", "8.4.0") == 0
    assert compare_versions("8.3", "8.4") == -1
    assert compare_versions("not-a-version", "8.4") is None


async def test_stack_update_builds_inventory_alerts_and_status_note(
    settings: Settings,
    stack_db: Database,
    stack_module: Any,
    tmp_path: Path,
) -> None:
    cfg = _seed_sources(settings, stack_db, tmp_path)
    _write_stack_file(
        settings,
        "_stack-homelab.md",
        {
            "contour": "homelab",
            "items": [
                {
                    "name": "Proxmox VE",
                    "version": "8.4",
                    "track": ["releases", "eol", "regressions", "deprecations"],
                },
                {
                    "name": "Docker Compose",
                    "version": "2.30",
                    "track": ["releases", "deprecations"],
                },
            ],
        },
    )
    _write_stack_file(
        settings,
        "_stack-devops.md",
        {
            "items": [
                {
                    "name": "Ubuntu",
                    "version": "24.04",
                    "track": ["releases", "eol", "regressions"],
                }
            ]
        },
    )
    _write_stack_file(
        settings,
        "_stack-ai.md",
        {
            "items": [
                {
                    "name": "DeepSeek API",
                    "track": ["releases", "pricing", "deprecations"],
                }
            ]
        },
    )
    proxmox_release = _add_raw(
        stack_db,
        source_id="proxmox-forum",
        external_id="p-release",
        title="Proxmox VE 9.0 released with LXC improvements",
        summary="Proxmox VE 9.0 arrives with new LXC features and ZFS fixes.",
        url="https://forum.proxmox.com/threads/p-release",
        published_at=T0 - timedelta(hours=2),
    )
    proxmox_regression = _add_raw(
        stack_db,
        source_id="proxmox-forum",
        external_id="p-regression",
        title="Proxmox VE 8.4.1 kernel regression causes host panic",
        summary="After updating to 8.4.1 users report a regression and known issue.",
        url="https://forum.proxmox.com/threads/p-regression",
        published_at=T0 - timedelta(hours=1),
    )
    compose_release = _add_raw(
        stack_db,
        source_id="src",
        external_id="dc-release",
        title="Docker Compose 2.40 released with new features",
        summary="Docker Compose 2.40 is now available for developers.",
        url="https://example.com/compose-240",
        published_at=T0 - timedelta(hours=3),
    )
    compose_old = _add_raw(
        stack_db,
        source_id="src",
        external_id="dc-old",
        title="Docker Compose 2.20 released",
        summary="Docker Compose 2.20 is now available.",
        url="https://example.com/compose-220",
        published_at=T0 - timedelta(hours=4),
    )
    compose_deprecation = _add_raw(
        stack_db,
        source_id="src",
        external_id="dc-deprecation",
        title="Docker Compose legacy command deprecated and removed",
        summary="The legacy docker-compose command is deprecated and removed.",
        url="https://example.com/compose-deprecation",
        published_at=T0 - timedelta(hours=5),
    )
    ubuntu_patch = _add_raw(
        stack_db,
        source_id="ubuntu-security",
        external_id="u-patch",
        title="USN-7000-1: OpenSSL vulnerability",
        summary="Ubuntu 24.04 LTS security update fixes an OpenSSL vulnerability.",
        url="https://ubuntu.com/security/notices/USN-7000-1",
        published_at=T0 - timedelta(hours=6),
    )
    deepseek_pricing = _add_raw(
        stack_db,
        source_id="src",
        external_id="deepseek-pricing",
        title="DeepSeek API pricing update",
        summary="DeepSeek cuts prices per million tokens and updates rate limits.",
        url="https://example.com/deepseek-pricing",
        published_at=T0 - timedelta(hours=2),
    )
    old_release = _add_raw(
        stack_db,
        source_id="proxmox-forum",
        external_id="old-release",
        title="Proxmox VE 9.0 released long ago",
        summary="Proxmox VE 9.0 release.",
        url="https://forum.proxmox.com/threads/old-release",
        published_at=T0 - timedelta(days=10),
    )

    ctx = _context(cfg, stack_db, stack_module)
    await _run(stack_module, ctx)

    repo = StackRepo(stack_db)
    inventory = repo.load_inventory()
    assert {item.item_key for item in inventory} == {
        "homelab:proxmox-ve",
        "homelab:docker-compose",
        "devops:ubuntu",
        "ai:deepseek-api",
    }
    summary = repo.load_summary()
    alerts = summary.alerts
    assert len(alerts) >= 5

    proxmox_alerts = [a for a in alerts if a.item_key == "homelab:proxmox-ve"]
    assert any(
        a.kind == "release"
        and a.candidate_version == "9.0"
        and a.severity == "plan"
        and a.raw_item_id == proxmox_release
        for a in proxmox_alerts
    )
    assert any(
        a.kind == "regression" and a.severity == "act" and a.raw_item_id == proxmox_regression
        for a in proxmox_alerts
    )

    compose_alerts = [a for a in alerts if a.item_key == "homelab:docker-compose"]
    assert any(
        a.kind == "release"
        and a.candidate_version == "2.40"
        and a.severity == "plan"
        and a.raw_item_id == compose_release
        for a in compose_alerts
    )
    assert any(
        a.kind == "deprecation" and a.severity == "act" and a.raw_item_id == compose_deprecation
        for a in compose_alerts
    )
    assert not any(a.raw_item_id == compose_old for a in compose_alerts)

    ubuntu_alerts = [a for a in alerts if a.item_key == "devops:ubuntu"]
    assert any(
        a.kind == "patch" and a.severity == "act" and a.raw_item_id == ubuntu_patch
        for a in ubuntu_alerts
    )
    ai_alerts = [a for a in alerts if a.item_key == "ai:deepseek-api"]
    assert any(
        a.kind == "release"
        and a.severity == "plan"
        and a.reason == "изменение цен или лимитов API"
        and a.raw_item_id == deepseek_pricing
        for a in ai_alerts
    )
    assert not any(a.raw_item_id == old_release for a in alerts)
    assert summary.severity_counts.get("act", 0) >= 3
    assert summary.severity_counts.get("plan", 0) >= 2

    note = settings.vault_root / STATUS_NOTE_PATH
    assert note.is_file()
    text = note.read_text(encoding="utf-8")
    assert text.startswith("---\ntype: radar-stack\ngenerator: stack\nowner: module:stack\n")
    assert "- inventory items: 4" in text
    assert "## Inventory" in text
    assert "- **Proxmox VE** — версия 8.4" in text
    assert "## Alerts" in text
    assert "🔴" in text and "🟡" in text
    assert "\n- **" in text
    with stack_db.read() as conn:
        artifact = conn.execute(
            "SELECT owner, kind, template FROM artifacts WHERE path = ?", (STATUS_NOTE_PATH,)
        ).fetchone()
        assert artifact is not None
        assert artifact["owner"] == "module:stack"
        assert artifact["kind"] == "machine"
        assert artifact["template"] == "stack:status.md.j2"
        patch_views = conn.execute("SELECT * FROM stack_patches_v1").fetchall()
        alert_views = conn.execute("SELECT * FROM stack_alerts_v1").fetchall()
    assert len(patch_views) == 1
    assert patch_views[0]["raw_item_id"] == ubuntu_patch
    assert len(alert_views) == len(alerts)

    # Re-run with identical inputs is deterministic.
    before = [(a.item_key, a.kind, a.severity, a.title, a.reason, a.raw_item_id) for a in alerts]
    await _run(stack_module, ctx)
    after = [
        (a.item_key, a.kind, a.severity, a.title, a.reason, a.raw_item_id)
        for a in repo.load_summary().alerts
    ]
    assert before == after

    # A broken stack note keeps the previous inventory and reports the error.
    _write_stack_file(settings, "_stack-homelab.md", "```yaml\nitems: [\n```\n")
    clock = FakeClock(T0 + timedelta(minutes=30))
    ctx2 = _context(cfg, stack_db, stack_module, clock=clock)
    await _run(stack_module, ctx2)
    assert {item.item_key for item in repo.load_inventory()} == {
        "homelab:proxmox-ve",
        "homelab:docker-compose",
        "devops:ubuntu",
        "ai:deepseek-api",
    }
    status2 = note.read_text(encoding="utf-8")
    assert "## Note errors" in status2
    assert "Invalid YAML" in status2


async def test_stack_ignores_body_only_and_digest_false_positives(
    settings: Settings,
    stack_db: Database,
    stack_module: Any,
    tmp_path: Path,
) -> None:
    cfg = _seed_sources(settings, stack_db, tmp_path)
    _write_stack_file(
        settings,
        "_stack-homelab.md",
        {
            "items": [
                {
                    "name": "Proxmox VE",
                    "version": "9.3.1",
                    "track": ["releases", "eol", "regressions", "deprecations"],
                }
            ]
        },
    )
    _write_stack_file(
        settings,
        "_stack-devops.md",
        {
            "items": [
                {"name": "Debian", "version": "13", "track": ["releases", "eol", "regressions"]}
            ]
        },
    )
    # Release note mentions "security" only in the body and describes an older version.
    _add_raw(
        stack_db,
        source_id="proxmox-forum",
        external_id="false-patch",
        title="Proxmox VE 9.3 released!",
        summary=(
            "Proxmox VE 9.3 expands security capabilities and includes patches. "
            "Proxmox VE 9.3 is based on Debian 13.8."
        ),
        url="https://forum.proxmox.com/threads/false-patch",
        published_at=T0 - timedelta(hours=2),
    )
    # Risk words appear only in the body of a title without a risk signal.
    _add_raw(
        stack_db,
        source_id="src",
        external_id="false-regression",
        title="Mirror the zfs boot drive on CachyOS",
        summary="I run Proxmox VE and hit a kernel panic regression; the system fails to boot.",
        url="https://example.com/false-regression",
        published_at=T0 - timedelta(hours=3),
    )
    # A generic digest headline without the product in the title must not patch Debian.
    _add_raw(
        stack_db,
        source_id="src",
        external_id="false-digest",
        title="Security updates for Friday",
        summary="Security updates have been issued by Debian for dropbear and openssl.",
        url="https://example.com/security-digest",
        published_at=T0 - timedelta(hours=4),
    )

    ctx = _context(cfg, stack_db, stack_module)
    await _run(stack_module, ctx)
    summary = StackRepo(stack_db).load_summary()
    assert summary.inventory_count == 2
    assert summary.alerts == ()


async def test_stack_missing_notes_and_no_network_without_items(
    settings: Settings,
    stack_db: Database,
    tmp_path: Path,
) -> None:
    module = build_stack({"eol_enabled": True})
    ctx = _context(settings, stack_db, module)
    await _run(module, ctx)
    summary = StackRepo(stack_db).load_summary()
    assert summary.inventory_count == 0
    assert summary.alerts == ()
    text = (settings.vault_root / STATUS_NOTE_PATH).read_text(encoding="utf-8")
    assert "- inventory items: 0" in text
    assert "- none configured" in text
    assert "- none" in text


@dataclass
class _FakeResponse:
    status: int
    content: bytes
    headers: dict[str, str] = field(default_factory=dict)
    final_url: str = ""


class _FakeHttp:
    def __init__(self, responses: dict[str, _FakeResponse | Exception]) -> None:
        self.responses = responses
        self.calls: list[str] = []

    async def get(
        self,
        url: str,
        *,
        etag: str | None = None,
        last_modified: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> _FakeResponse:
        del etag, last_modified, headers
        self.calls.append(url)
        value = self.responses[url]
        if isinstance(value, Exception):
            raise value
        return value

    async def aclose(self) -> None:
        return None


async def test_fetch_eol_alerts_handles_cycles_and_errors(catalog: Catalog) -> None:
    now = T0
    items = [
        StackItem(
            item_key="homelab:proxmox-ve",
            contour="homelab",
            name="Proxmox VE",
            version="8.4",
            track=("releases", "eol"),
            aliases=(),
            eol_product=None,
            source_file="_stack-homelab.md",
        ),
        StackItem(
            item_key="devops:ubuntu",
            contour="devops",
            name="Ubuntu",
            version="24.04",
            track=("releases", "eol"),
            aliases=(),
            eol_product="ubuntu",
            source_file="_stack-devops.md",
        ),
        StackItem(
            item_key="homelab:docker",
            contour="homelab",
            name="Docker Engine",
            version="27.0",
            track=("releases", "eol"),
            aliases=(),
            eol_product="docker-engine",
            source_file="_stack-homelab.md",
        ),
        StackItem(
            item_key="homelab:no-version",
            contour="homelab",
            name="TrueNAS",
            version=None,
            track=("eol",),
            aliases=(),
            eol_product="truenas",
            source_file="_stack-homelab.md",
        ),
    ]
    proxmox_cycles = [
        {"cycle": "9", "releaseDate": "2026-01-01", "eol": "2029-01-01", "latest": "9.1"},
        {"cycle": "8", "releaseDate": "2024-01-01", "eol": "2027-01-01", "latest": "8.4"},
    ]
    ubuntu_cycles = [
        {"cycle": "24.04", "releaseDate": "2024-04-25", "eol": "2027-01-15", "latest": "24.04"},
        {"cycle": "22.04", "releaseDate": "2022-04-21", "eol": "2027-04-21", "latest": "22.04"},
    ]
    base_config = StackConfig(
        eol_enabled=True,
        eol_api_base="https://eol.test/api",
        eol_page_base="https://eol.test",
        eol_warning_days=90,
    )
    http = _FakeHttp(
        {
            "https://eol.test/api/proxmox-ve.json": _FakeResponse(
                200, json.dumps(proxmox_cycles).encode()
            ),
            "https://eol.test/api/ubuntu.json": _FakeResponse(
                200, json.dumps(ubuntu_cycles).encode()
            ),
            "https://eol.test/api/docker-engine.json": _FakeResponse(404, b"not found"),
        }
    )
    result = await fetch_eol_alerts(http, items, catalog, base_config, now=now)
    assert len(result.errors) == 1
    assert "docker-engine" in result.errors[0]
    assert "truenas.json" not in " ".join(http.calls)  # no version, no request

    alerts = {(alert.item_key, alert.kind, alert.severity): alert for alert in result.alerts}
    proxmox_eol = alerts[("homelab:proxmox-ve", "eol", "plan")]
    assert "2027-01-01" in proxmox_eol.reason
    assert proxmox_eol.url == "https://eol.test/proxmox-ve"
    proxmox_release = alerts[("homelab:proxmox-ve", "release", "plan")]
    assert proxmox_release.candidate_version == "9.1"
    assert "актуальный цикл 9" in proxmox_release.reason
    ubuntu_eol = alerts[("devops:ubuntu", "eol", "plan")]
    assert "через" in ubuntu_eol.reason

    # Expired EOL is act; invalid JSON becomes an error, not an exception.
    expired_cycles = [
        {"cycle": "24.04", "releaseDate": "2024-04-25", "eol": "2025-01-01", "latest": "24.04"}
    ]
    http2 = _FakeHttp(
        {
            "https://eol.test/api/ubuntu.json": _FakeResponse(
                200, json.dumps(expired_cycles).encode()
            )
        }
    )
    result2 = await fetch_eol_alerts(http2, [items[1]], catalog, base_config, now=now)
    assert any(a.kind == "eol" and a.severity == "act" for a in result2.alerts)

    disabled = base_config.model_copy(update={"eol_enabled": False})
    disabled_result = await fetch_eol_alerts(http2, items, catalog, disabled, now=now)
    assert disabled_result.alerts == ()
    assert disabled_result.errors == ()


async def test_stack_module_integrates_with_bootstrap(
    settings: Settings,
    stack_db: Database,
    tmp_path: Path,
) -> None:
    proc = build_processing({})
    assert proc.migrations_dir is not None
    apply_pending(stack_db, proc.migrations_dir, scope="module:processing")
    modules_file = tmp_path / "modules.yaml"
    modules_file.write_text(
        "version: 1\nenabled: [processing, stack]\nconfig:\n  stack:\n    interval_seconds: 600\n",
        encoding="utf-8",
    )
    cfg = settings.model_copy(update={"modules_file": modules_file})
    loaded = load_modules(cfg)
    assert loaded.names() == ("processing", "stack")
    ensure_schema_ready(cfg, stack_db, loaded)
    checks = run_doctor(cfg, stack_db, modules=loaded)
    by_name = {check.name: check for check in checks}
    assert by_name["schema:module:stack"].status == "ok"
    registry = build_registry(loaded)
    assert registry.get("stack.update") is not None
    seed_schedules(stack_db, loaded.schedules(), now=T0)
    schedule = SchedulesRepo(stack_db).get("stack.update")
    assert schedule is not None
    assert schedule.owner == "module:stack"
    assert schedule.interval_seconds == 600
