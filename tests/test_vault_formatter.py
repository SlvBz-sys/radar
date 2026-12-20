from __future__ import annotations

import hashlib
import math
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from radar.core.config import Settings
from radar.core.db import Database
from radar.core.errors import (
    ConflictError,
    DatabaseError,
    TemplateError,
    VaultPathError,
)
from radar.core.repositories.artifacts import ArtifactsRepo
from radar.core.vault.formatter import VaultFormatter

T0 = datetime(2026, 12, 20, 7, 0, 0, 123456, tzinfo=UTC)


@pytest.fixture
def vault(settings: Settings, database: Database) -> VaultFormatter:
    return VaultFormatter(settings, database)


def _note(
    vault: VaultFormatter,
    path: str = "note.md",
    *,
    title: str = "Radar test",
    owner: str = "core",
    template: str = "core:formatter_test.md.j2",
    frontmatter: dict[str, Any] | None = None,
    context_extra: dict[str, Any] | None = None,
) -> Any:
    context: dict[str, Any] = {"title": title, "now": T0}
    if context_extra:
        context.update(context_extra)
    fm = (
        frontmatter
        if frontmatter is not None
        else {"type": "formatter-test", "tags": ["a", "b"], "count": 2, "ok": True}
    )
    return vault.create_note(
        owner=owner,
        path=path,
        template=template,
        context=context,
        frontmatter=fm,
    )


def _temp_files(root: Path) -> list[Path]:
    return list(root.rglob(".radar-tmp-*"))


def test_create_note_writes_markdown_and_artifact(
    vault: VaultFormatter, settings: Settings, database: Database
) -> None:
    artifact = vault.create_note(
        owner="core",
        path="notes/2026/note.md",
        template="core:formatter_test.md.j2",
        context={"title": "Hello", "now": T0},
        frontmatter={
            "type": "formatter-test",
            "tags": ["a", "b"],
            "count": 2,
            "ok": True,
            "nothing": None,
        },
    )
    target = settings.vault_root / "notes/2026/note.md"
    data = target.read_bytes()
    text = data.decode("utf-8")

    assert artifact.path == "notes/2026/note.md"
    assert artifact.owner == "core"
    assert artifact.kind == "note"
    assert artifact.template == "core:formatter_test.md.j2"
    assert artifact.size_bytes == len(data)
    assert artifact.content_hash == hashlib.sha256(data).hexdigest()

    assert text.startswith("---\ntype: formatter-test\ntags:\n- a\n- b\ncount: 2\nok: true\n")
    assert "nothing: null\n---\n# Hello\n" in text
    assert "2026-12-20T07:00:00.123456Z" in text
    assert "\r" not in text
    assert text.endswith("\n")
    assert not data.startswith(b"\xef\xbb\xbf")  # no BOM

    row = ArtifactsRepo(database).get("notes/2026/note.md")
    assert row is not None
    assert row.owner == "core"
    assert row.kind == "note"
    assert row.template == "core:formatter_test.md.j2"
    assert row.content_hash == artifact.content_hash
    assert row.size_bytes == len(data)
    assert row.updated_at is None
    assert _temp_files(settings.vault_root) == []


def test_create_note_nfc_normalizes_path(vault: VaultFormatter, settings: Settings) -> None:
    artifact = _note(vault, "и\u0306.md")
    assert artifact.path == "й.md"
    assert (settings.vault_root / "й.md").is_file()


def test_create_note_empty_frontmatter_has_no_block(
    vault: VaultFormatter, settings: Settings
) -> None:
    artifact = _note(vault, "plain.md", frontmatter={})
    text = (settings.vault_root / artifact.path).read_text(encoding="utf-8")
    assert not text.startswith("---\n")
    assert text.startswith("# Radar test\n")


def test_create_note_conflicts_and_write_once(
    vault: VaultFormatter, settings: Settings, database: Database
) -> None:
    first = _note(vault, "once.md")
    target = settings.vault_root / "once.md"
    original = target.read_text(encoding="utf-8")

    # File deleted but artifact still registered: write-once still refuses.
    target.unlink()
    with pytest.raises(ConflictError, match="already registered"):
        _note(vault, "once.md")
    assert not target.exists()
    assert first.path == "once.md"

    # Unowned existing file: never overwritten.
    manual = settings.vault_root / "manual.md"
    manual.write_text("user content", encoding="utf-8")
    with pytest.raises(ConflictError, match="already exists"):
        _note(vault, "manual.md")
    assert manual.read_text(encoding="utf-8") == "user content"
    assert ArtifactsRepo(database).get("manual.md") is None

    # Directory at the target path is a conflict too.
    (settings.vault_root / "dir.md").mkdir()
    with pytest.raises(ConflictError):
        _note(vault, "dir.md")
    assert ArtifactsRepo(database).get("dir.md") is None

    # Existing artifact remains untouched by all failed attempts.
    assert ArtifactsRepo(database).list() == [ArtifactsRepo(database).get("once.md")]
    assert original.endswith("\n")


@pytest.mark.parametrize(
    "frontmatter",
    [
        {"nested": {"a": 1}},
        {"items": [{"a": 1}]},
        {"items": [["nested"]]},
        {"when": T0},
        {"when": Path("/tmp/x")},
        {"bad": math.nan},
        {"bad": math.inf},
        {1: "non-string key"},
        {"": "empty key"},
    ],
)
def test_invalid_frontmatter_rejected_without_writing(
    vault: VaultFormatter,
    settings: Settings,
    database: Database,
    frontmatter: dict[str, Any],
) -> None:
    with pytest.raises(TemplateError):
        _note(vault, "bad.md", frontmatter=frontmatter)
    assert not (settings.vault_root / "bad.md").exists()
    assert ArtifactsRepo(database).list() == []
    assert _temp_files(settings.vault_root) == []


def test_template_errors_leave_no_files(
    vault: VaultFormatter, settings: Settings, database: Database
) -> None:
    with pytest.raises(TemplateError, match="failed"):
        vault.create_note(
            owner="core",
            path="missing-var.md",
            template="core:formatter_test.md.j2",
            context={"now": T0},  # title is missing -> StrictUndefined
            frontmatter={"type": "test"},
        )
    with pytest.raises(TemplateError, match="not found"):
        _note(vault, "no-template.md", template="core:missing.j2")
    with pytest.raises(TemplateError, match="Unknown template namespace"):
        _note(vault, "no-ns.md", template="nope:file.j2")

    assert not (settings.vault_root / "missing-var.md").exists()
    assert not (settings.vault_root / "no-template.md").exists()
    assert not (settings.vault_root / "no-ns.md").exists()
    assert ArtifactsRepo(database).list() == []
    assert _temp_files(settings.vault_root) == []


def test_symlink_escape_and_file_symlink_rejected(
    vault: VaultFormatter, settings: Settings, tmp_path: Path, database: Database
) -> None:
    vault_root = settings.vault_root
    outside = tmp_path / "outside"
    outside.mkdir()
    os.symlink(outside, vault_root / "escape", target_is_directory=True)

    with pytest.raises(VaultPathError, match="escapes vault_root"):
        _note(vault, "escape/note.md")
    assert not (outside / "note.md").exists()

    with pytest.raises(VaultPathError, match="escapes vault_root"):
        vault.write_machine_file(
            owner="core",
            path="escape/status.md",
            template="core:formatter_machine.md.j2",
            context={"now": T0},
        )
    assert not (outside / "status.md").exists()

    target = outside / "target.md"
    target.write_text("original", encoding="utf-8")
    os.symlink(target, vault_root / "link.md")
    with pytest.raises(VaultPathError):
        _note(vault, "link.md")
    assert target.read_text(encoding="utf-8") == "original"

    with pytest.raises(VaultPathError):
        vault.write_machine_file(
            owner="core",
            path="link.md",
            template="core:formatter_machine.md.j2",
            context={"now": T0},
        )
    assert target.read_text(encoding="utf-8") == "original"
    assert ArtifactsRepo(database).list() == []


def test_invalid_paths_and_owner_rejected(
    vault: VaultFormatter, settings: Settings, tmp_path: Path, database: Database
) -> None:
    with pytest.raises(VaultPathError):
        _note(vault, "../escape.md")
    assert not (tmp_path / "escape.md").exists()

    with pytest.raises(VaultPathError):
        _note(vault, "/absolute.md")
    with pytest.raises(VaultPathError):
        _note(vault, "bad.md", owner="Bad Owner")
    with pytest.raises(VaultPathError):
        vault.write_machine_file(
            owner="core",
            path="bad:name.md",
            template="core:formatter_machine.md.j2",
            context={"now": T0},
        )
    assert ArtifactsRepo(database).list() == []
    assert not (settings.vault_root / "bad.md").exists()


def test_missing_vault_root_fails(settings: Settings, database: Database, tmp_path: Path) -> None:
    broken = settings.model_copy(update={"vault_root": tmp_path / "missing-vault"})
    vault = VaultFormatter(broken, database)
    with pytest.raises(VaultPathError, match="not available"):
        _note(vault, "note.md")
    with pytest.raises(VaultPathError, match="not available"):
        vault.write_machine_file(
            owner="core",
            path="_machine/status.md",
            template="core:formatter_machine.md.j2",
            context={"now": T0},
        )
    assert ArtifactsRepo(database).list() == []


def test_write_machine_file_creates_overwrites_and_updates_artifact(
    vault: VaultFormatter, settings: Settings, database: Database
) -> None:
    first = vault.write_machine_file(
        owner="core",
        path="_machine/status.md",
        template="core:formatter_machine.md.j2",
        context={"now": T0},
        frontmatter={"type": "machine", "note": "first"},
    )
    target = settings.vault_root / "_machine/status.md"
    text1 = target.read_text(encoding="utf-8")
    assert first.kind == "machine"
    assert text1.startswith("---\ntype: machine\nnote: first\n---\n# Formatter machine file\n")
    row1 = ArtifactsRepo(database).get("_machine/status.md")
    assert row1 is not None
    assert row1.kind == "machine"
    assert row1.updated_at is None

    # A user may edit a machine file; the next machine write replaces it.
    target.write_text("manual edit", encoding="utf-8")
    later = T0 + timedelta(minutes=5)
    second = vault.write_machine_file(
        owner="core",
        path="_machine/status.md",
        template="core:formatter_machine.md.j2",
        context={"now": later},
        frontmatter={"type": "machine", "note": "second"},
    )
    text2 = target.read_text(encoding="utf-8")
    assert "note: second" in text2
    assert "2026-12-20T07:05:00.123456Z" in text2
    assert second.content_hash != first.content_hash
    assert second.size_bytes == len(text2.encode("utf-8"))

    row2 = ArtifactsRepo(database).get("_machine/status.md")
    assert row2 is not None
    assert row2.created_at == row1.created_at
    assert row2.updated_at is not None
    assert row2.updated_at >= row1.created_at
    assert row2.content_hash == second.content_hash
    assert _temp_files(settings.vault_root) == []


def test_machine_file_without_frontmatter(vault: VaultFormatter, settings: Settings) -> None:
    artifact = vault.write_machine_file(
        owner="core",
        path="_machine/plain.md",
        template="core:formatter_machine.md.j2",
        context={"now": T0},
    )
    text = (settings.vault_root / artifact.path).read_text(encoding="utf-8")
    assert text.startswith("# Formatter machine file\n")
    assert not text.startswith("---")


def test_machine_file_ownership_conflicts(
    vault: VaultFormatter, settings: Settings, database: Database
) -> None:
    _note(vault, "note.md")
    note_target = settings.vault_root / "note.md"
    note_content = note_target.read_text(encoding="utf-8")
    with pytest.raises(ConflictError, match="owned by"):
        vault.write_machine_file(
            owner="core",
            path="note.md",
            template="core:formatter_machine.md.j2",
            context={"now": T0},
        )
    assert note_target.read_text(encoding="utf-8") == note_content

    machine = vault.write_machine_file(
        owner="core",
        path="_machine/status.md",
        template="core:formatter_machine.md.j2",
        context={"now": T0},
    )
    machine_target = settings.vault_root / machine.path
    machine_content = machine_target.read_text(encoding="utf-8")
    with pytest.raises(ConflictError, match="owned by"):
        vault.write_machine_file(
            owner="module:other",
            path="_machine/status.md",
            template="core:formatter_machine.md.j2",
            context={"now": T0},
        )
    assert machine_target.read_text(encoding="utf-8") == machine_content

    manual = settings.vault_root / "manual.md"
    manual.write_text("manual", encoding="utf-8")
    with pytest.raises(ConflictError, match="not a radar machine artifact"):
        vault.write_machine_file(
            owner="core",
            path="manual.md",
            template="core:formatter_machine.md.j2",
            context={"now": T0},
        )
    assert manual.read_text(encoding="utf-8") == "manual"
    assert ArtifactsRepo(database).get("manual.md") is None


def test_db_insert_failure_removes_new_note(
    vault: VaultFormatter,
    settings: Settings,
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(*args: object, **kwargs: object) -> object:
        del args, kwargs
        raise DatabaseError("db down")

    monkeypatch.setattr(ArtifactsRepo, "insert", boom)
    with pytest.raises(DatabaseError, match="db down"):
        _note(vault, "will-fail.md")
    assert not (settings.vault_root / "will-fail.md").exists()
    assert _temp_files(settings.vault_root) == []

    with pytest.raises(DatabaseError, match="db down"):
        vault.write_machine_file(
            owner="core",
            path="_machine/new.md",
            template="core:formatter_machine.md.j2",
            context={"now": T0},
        )
    assert not (settings.vault_root / "_machine/new.md").exists()
    assert ArtifactsRepo(database).list() == []


def test_db_update_failure_restores_machine_file(
    vault: VaultFormatter,
    settings: Settings,
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = vault.write_machine_file(
        owner="core",
        path="_machine/status.md",
        template="core:formatter_machine.md.j2",
        context={"now": T0},
        frontmatter={"type": "machine", "note": "old"},
    )
    target = settings.vault_root / artifact.path
    old_content = target.read_text(encoding="utf-8")
    old_row = ArtifactsRepo(database).get("_machine/status.md")
    assert old_row is not None

    def boom(*args: object, **kwargs: object) -> object:
        del args, kwargs
        raise DatabaseError("update failed")

    monkeypatch.setattr(ArtifactsRepo, "update_machine", boom)
    with pytest.raises(DatabaseError, match="update failed"):
        vault.write_machine_file(
            owner="core",
            path="_machine/status.md",
            template="core:formatter_machine.md.j2",
            context={"now": T0 + timedelta(minutes=1)},
            frontmatter={"type": "machine", "note": "new"},
        )
    assert target.read_text(encoding="utf-8") == old_content
    row_after = ArtifactsRepo(database).get("_machine/status.md")
    assert row_after == old_row
    assert _temp_files(settings.vault_root) == []


def test_extra_template_namespace_works_with_vault(
    settings: Settings, database: Database, tmp_path: Path
) -> None:
    templates = tmp_path / "module-templates"
    templates.mkdir()
    (templates / "custom.j2").write_text(
        "# {{ title | slug }}\n\n{{ n }} {{ n | plural_ru('day', 'days', 'days') }}\n",
        encoding="utf-8",
    )
    vault = VaultFormatter(settings, database, extra_template_dirs={"test": templates})
    artifact = _note(
        vault,
        "custom.md",
        template="test:custom.j2",
        context_extra={"n": 2},
        frontmatter={"type": "custom"},
    )
    text = (settings.vault_root / artifact.path).read_text(encoding="utf-8")
    assert text.startswith("---\ntype: custom\n---\n# radar-test\n")
    assert "2 days\n" in text
    assert artifact.template == "test:custom.j2"
    row = ArtifactsRepo(database).get("custom.md")
    assert row is not None and row.template == "test:custom.j2"
