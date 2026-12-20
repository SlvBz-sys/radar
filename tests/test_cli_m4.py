from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from radar.app import create_app
from radar.core.db import Database
from radar.core.repositories.artifacts import ArtifactsRepo

MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "migrations"


@pytest.fixture
def cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    vault = tmp_path / "vault"
    vault.mkdir()
    data = tmp_path / "data"
    monkeypatch.setenv("RADAR_DATA_DIR", str(data))
    monkeypatch.setenv("RADAR_VAULT_ROOT", str(vault))
    monkeypatch.setenv("RADAR_MIGRATIONS_DIR", str(MIGRATIONS_DIR))
    monkeypatch.setenv("RADAR_SOURCES_FILE", str(tmp_path / "sources.yaml"))
    monkeypatch.setenv("RADAR_WORKER_ID", "test-worker")
    return {"data": data, "vault": vault, "tmp": tmp_path}


def _invoke(args: list[str]):  # type: ignore[no-untyped-def]
    return CliRunner().invoke(create_app(), args)


def test_formatter_test_writes_note_and_machine_file(cli_env: dict[str, Path]) -> None:
    assert _invoke(["db", "upgrade"]).exit_code == 0
    vault_root = cli_env["vault"]

    first = _invoke(["formatter", "test"])
    assert first.exit_code == 0, first.output
    assert "Created note: formatter-test.md" in first.output
    assert "Updated machine file: _machine/formatter-test.md" in first.output

    note = vault_root / "formatter-test.md"
    machine = vault_root / "_machine" / "formatter-test.md"
    assert note.is_file()
    assert machine.is_file()
    note_text = note.read_text(encoding="utf-8")
    machine_text = machine.read_text(encoding="utf-8")
    assert note_text.startswith("---\ntype: formatter-test\ngenerator: radar\nowner: core\n")
    assert "# Radar formatter test\n" in note_text
    assert "This note was created by `radar formatter test`" in note_text
    assert machine_text.startswith("---\ntype: formatter-test\n")
    assert "# Formatter machine file\n" in machine_text
    assert list(vault_root.rglob(".radar-tmp-*")) == []

    db = Database(cli_env["data"] / "radar.db")
    rows = {row.path: row for row in ArtifactsRepo(db).list()}
    assert set(rows) == {"formatter-test.md", "_machine/formatter-test.md"}
    assert rows["formatter-test.md"].kind == "note"
    assert rows["formatter-test.md"].owner == "core"
    assert rows["formatter-test.md"].updated_at is None
    assert rows["_machine/formatter-test.md"].kind == "machine"
    assert rows["_machine/formatter-test.md"].updated_at is None

    # Second run: write-once note is preserved, machine file is updated.
    second = _invoke(["formatter", "test"])
    assert second.exit_code == 0, second.output
    assert "Test note already exists (write-once): formatter-test.md" in second.output
    assert "Updated machine file: _machine/formatter-test.md" in second.output
    assert note.read_text(encoding="utf-8") == note_text
    assert machine.read_text(encoding="utf-8").startswith("---\ntype: formatter-test\n")

    rows_after = {row.path: row for row in ArtifactsRepo(db).list()}
    assert rows_after["formatter-test.md"] == rows["formatter-test.md"]
    assert rows_after["_machine/formatter-test.md"].updated_at is not None
    assert (
        rows_after["_machine/formatter-test.md"].created_at
        == rows["_machine/formatter-test.md"].created_at
    )


def test_formatter_test_fails_on_missing_vault(
    cli_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _invoke(["db", "upgrade"]).exit_code == 0
    monkeypatch.setenv("RADAR_VAULT_ROOT", str(cli_env["tmp"] / "missing-vault"))

    result = _invoke(["formatter", "test"])
    assert result.exit_code == 1
    assert "Formatter test failed" in result.output
    assert "not available" in result.output
    assert not (cli_env["tmp"] / "missing-vault").exists()
