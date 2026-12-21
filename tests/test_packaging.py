from __future__ import annotations

from pathlib import Path

import yaml

from radar.core.config import Settings

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_dockerfile_is_non_root_and_runs_migrations_then_serve() -> None:
    text = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "FROM python:3.14-slim" in text
    assert "--uid 1000" in text
    assert "USER radar" in text
    assert 'VOLUME ["/data", "/vault"]' in text
    assert 'CMD ["sh", "-c", "radar db upgrade && exec radar serve"]' in text
    assert "PYTHONDONTWRITEBYTECODE=1" in text
    assert "--constraint constraints.txt" in text
    assert (REPO_ROOT / "constraints.txt").is_file()


def test_compose_service_is_hardened_and_has_healthcheck() -> None:
    compose = yaml.safe_load((REPO_ROOT / "compose.yaml").read_text(encoding="utf-8"))
    assert isinstance(compose, dict)
    service = compose["services"]["radar"]
    assert service["read_only"] is True
    assert service["user"] == "1000:1000"
    assert service["restart"] == "unless-stopped"
    assert service["stop_grace_period"] == "30s"
    assert "/tmp" in service["tmpfs"]
    assert "env_file" in service
    env = service["environment"]
    assert env["RADAR_DATA_DIR"] == "/data"
    assert env["RADAR_VAULT_ROOT"] == "/vault"
    assert env["RADAR_MIGRATIONS_DIR"] == "/app/migrations"
    assert env["RADAR_SOURCES_FILE"] == "/app/config/sources.yaml"
    volumes = service["volumes"]
    assert "radar-data:/data" in volumes
    assert any("/vault" in volume for volume in volumes)
    assert "./config:/app/config:ro" in volumes
    assert "ports" not in service
    health = service["healthcheck"]
    assert health["test"] == ["CMD", "radar", "health"]
    assert health["start_period"] == "30s"
    logging = service["logging"]
    assert logging["driver"] == "json-file"
    assert logging["options"] == {"max-size": "10m", "max-file": "3"}
    assert "radar-data" in compose["volumes"]


def test_dockerignore_excludes_runtime_and_secrets() -> None:
    lines = {
        line.strip()
        for line in (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    }
    for required in (".git", ".env", ".venv", ".data", "tests", "*.db"):
        assert required in lines


def test_env_example_is_valid_for_settings() -> None:
    env_example = REPO_ROOT / ".env.example"
    settings = Settings(_env_file=env_example)
    assert settings.data_dir == Path("/data")
    assert settings.vault_root == Path("/vault")
    assert settings.migrations_dir == Path("migrations")
    assert settings.sources_file == Path("config/sources.yaml")
    assert settings.sources_note == Path("_sources.md")
    assert settings.sources_sync_seconds == 60
    assert settings.timezone == "Europe/Moscow"
    text = env_example.read_text(encoding="utf-8")
    assert "VAULT_HOST_PATH=./vault" in text
    assert "GITHUB_TOKEN=" in text


def test_core_templates_are_present_in_repo() -> None:
    templates = REPO_ROOT / "src" / "radar" / "core" / "vault" / "templates"
    assert (templates / "formatter_test.md.j2").is_file()
    assert (templates / "formatter_machine.md.j2").is_file()
    assert (templates / "status_note.md.j2").is_file()
    assert (templates / "sources_note.md.j2").is_file()


def test_processing_module_assets_are_present_in_repo() -> None:
    module = REPO_ROOT / "src" / "radar" / "modules" / "processing"
    assert (module / "__init__.py").is_file()
    assert (module / "migrations" / "0001_processing_init.sql").is_file()
    assert (module / "templates" / "status.md.j2").is_file()
    assert (module / "taxonomy.yaml").is_file()
    assert (module / "stopwords.yaml").is_file()

    brief = REPO_ROOT / "src" / "radar" / "modules" / "brief"
    assert (brief / "__init__.py").is_file()
    assert (brief / "migrations" / "0001_brief_items.sql").is_file()
    assert (brief / "templates" / "daily.md.j2").is_file()
    assert (brief / "templates" / "weekly.md.j2").is_file()

    feedback = REPO_ROOT / "src" / "radar" / "modules" / "feedback"
    assert (feedback / "__init__.py").is_file()
    assert (feedback / "migrations" / "0001_feedback_init.sql").is_file()
    assert (feedback / "templates" / "status.md.j2").is_file()

    ai = REPO_ROOT / "src" / "radar" / "modules" / "ai"
    assert (ai / "__init__.py").is_file()
    assert (ai / "migrations" / "0001_ai_init.sql").is_file()
    assert (REPO_ROOT / "src" / "radar" / "ai" / "config.py").is_file()
    assert (REPO_ROOT / "src" / "radar" / "ai" / "client.py").is_file()
    assert (REPO_ROOT / "config" / "ai.yaml").is_file()

    stack = REPO_ROOT / "src" / "radar" / "modules" / "stack"
    assert (stack / "__init__.py").is_file()
    assert (stack / "migrations" / "0001_stack_init.sql").is_file()
    assert (stack / "catalog.yaml").is_file()
    assert (stack / "templates" / "status.md.j2").is_file()
