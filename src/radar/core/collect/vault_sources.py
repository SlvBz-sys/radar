"""Read and write the user-facing sources note (``Radar/_sources.md``)."""

from __future__ import annotations

import contextlib
import os
import tempfile
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from radar.core.collect.config import (
    GitHubReleasesSource,
    RssSource,
    SourceConfig,
    SourcesFile,
    source_options,
)
from radar.core.errors import ConfigError

SOURCES_NOTE_START = "<!-- radar:sources:start -->"
SOURCES_NOTE_END = "<!-- radar:sources:end -->"
_YAML_FENCES = ("```yaml", "```yml")


def _extract_yaml_block(text: str, path: Path) -> str:
    lines = text.splitlines()
    starts = [i for i, line in enumerate(lines) if line.strip() == SOURCES_NOTE_START]
    ends = [i for i, line in enumerate(lines) if line.strip() == SOURCES_NOTE_END]
    if len(starts) != 1 or len(ends) != 1:
        raise ConfigError(
            f"Sources note {path} must contain exactly one pair of markers "
            f"{SOURCES_NOTE_START!r} ... {SOURCES_NOTE_END!r}"
        )
    start, end = starts[0], ends[0]
    if start >= end:
        raise ConfigError(
            f"Sources note {path}: {SOURCES_NOTE_START!r} must come before end marker"
        )

    block = lines[start + 1 : end]
    opening = next(
        (i for i, line in enumerate(block) if line.strip() in _YAML_FENCES),
        None,
    )
    if opening is None:
        raise ConfigError(f"Sources note {path}: no ```yaml block between markers")
    closing = next(
        (i for i in range(opening + 1, len(block)) if block[i].strip() == "```"),
        None,
    )
    if closing is None:
        raise ConfigError(f"Sources note {path}: YAML block is not closed with ```")
    yaml_text = "\n".join(block[opening + 1 : closing]).strip()
    if not yaml_text:
        raise ConfigError(f"Sources note {path}: YAML block is empty")
    return yaml_text


def load_sources_note(path: Path) -> SourcesFile:
    """Parse a Markdown sources note and validate its YAML block as a SourcesFile."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ConfigError(f"Sources note not found: {path}") from exc
    except OSError as exc:
        raise ConfigError(f"Cannot read sources note {path}: {exc}") from exc

    yaml_text = _extract_yaml_block(text, path)
    try:
        parsed: object = yaml.safe_load(yaml_text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in sources note {path}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ConfigError(f"Sources note {path}: YAML block must be a mapping")
    if "sources" not in parsed:
        raise ConfigError(f"Sources note {path}: YAML block must contain a 'sources' list")
    try:
        return SourcesFile.model_validate(parsed)
    except ValidationError as exc:
        raise ConfigError(f"Invalid sources note {path}: {exc}") from exc


def _source_to_mapping(source: SourceConfig) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": source.id,
        "title": source.title,
        "adapter": source.adapter,
        "endpoint": str(source.endpoint),
        "poll_interval": source.poll_interval,
    }
    if source.tags:
        data["tags"] = list(source.tags)
    data["enabled"] = source.enabled
    if isinstance(source, (RssSource, GitHubReleasesSource)):
        options = source_options(source)
        if options:
            data["options"] = options
    return data


def render_sources_note(parsed: SourcesFile) -> str:
    """Render the initial/user-facing Markdown note containing the sources YAML block."""
    payload = {
        "version": parsed.version,
        "sources": [_source_to_mapping(source) for source in parsed.sources],
    }
    yaml_text = yaml.safe_dump(
        payload,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    ).rstrip("\n")
    lines = [
        "# Источники Radar",
        "",
        "Редактируйте YAML-блок ниже: Radar проверяет его автоматически и подтягивает",
        "новые, изменённые и отключённые источники без перезапуска.",
        "Текст вне маркеров Radar не читает.",
        "",
        SOURCES_NOTE_START,
        "```yaml",
        yaml_text,
        "```",
        SOURCES_NOTE_END,
        "",
    ]
    return "\n".join(lines)


def write_sources_note(path: Path, parsed: SourcesFile, *, overwrite: bool = False) -> None:
    """Atomically create (or explicitly overwrite) the sources note."""
    if path.is_symlink():
        raise ConfigError(f"Refusing to write sources note through symlink: {path}")
    if path.exists() and not overwrite:
        raise ConfigError(f"Sources note already exists: {path} (use --force to overwrite)")

    text = render_sources_note(parsed)
    data = text.encode("utf-8")
    tmp_path: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".radar-sources-", suffix=".tmp", dir=path.parent)
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, path)
        tmp_path = None
        with contextlib.suppress(OSError):
            dir_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
    except OSError as exc:
        raise ConfigError(f"Cannot write sources note {path}: {exc}") from exc
    finally:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink()
