"""Vault formatter: write-once notes, machine files, atomic writes, artifact registry."""

from __future__ import annotations

import contextlib
import hashlib
import math
import os
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from radar.core.config import Settings
from radar.core.contracts import Artifact
from radar.core.db import Database
from radar.core.errors import ConflictError, TemplateError, VaultError, VaultPathError
from radar.core.repositories.artifacts import ArtifactRow, ArtifactsRepo
from radar.core.timeutil import now_utc
from radar.core.vault.paths import validate_owner, validate_relative_path
from radar.core.vault.templates import TemplateStore


def _validate_frontmatter(frontmatter: Mapping[str, Any]) -> dict[str, Any]:
    def validate_scalar(value: Any, key: str) -> None:
        if value is None or isinstance(value, (str, bool, int)):
            return
        if isinstance(value, float):
            if not math.isfinite(value):
                raise TemplateError(f"Frontmatter {key!r} must be a finite number")
            return
        raise TemplateError(
            f"Frontmatter {key!r} must contain only simple values "
            "(str, int, float, bool, None, list of those)"
        )

    clean: dict[str, Any] = {}
    for key, value in frontmatter.items():
        if not isinstance(key, str) or not key:
            raise TemplateError("Frontmatter keys must be non-empty strings")
        if isinstance(value, list):
            for index, item in enumerate(value):
                if isinstance(item, (list, dict)):
                    raise TemplateError(
                        f"Frontmatter {key!r}[{index}] must be a simple value, not a container"
                    )
                validate_scalar(item, f"{key}[{index}]")
        else:
            validate_scalar(value, key)
        clean[key] = value
    return clean


def _ensure_final_newline(text: str) -> str:
    if text.endswith("\n"):
        return text
    return text + "\n"


class VaultFormatter:
    """Vault implementation rendered with Jinja2 and recorded in the artifacts table."""

    def __init__(
        self,
        config: Settings,
        db: Database,
        *,
        extra_template_dirs: Mapping[str, Path] | None = None,
    ) -> None:
        self._root = config.vault_root
        self._db = db
        self._artifacts = ArtifactsRepo(db)
        self._templates = TemplateStore(extra_dirs=extra_template_dirs)

    # ---------- public Vault API ----------

    def create_note(
        self,
        *,
        owner: str,
        path: str,
        template: str,
        context: Mapping[str, Any],
        frontmatter: Mapping[str, Any],
    ) -> Artifact:
        validate_owner(owner)
        segments = validate_relative_path(path)
        normalized_path = "/".join(segments)
        target = self._resolve_target(segments)

        if self._artifacts.get(normalized_path) is not None:
            raise ConflictError(f"Note already registered (write-once): {normalized_path}")
        if target.exists() or target.is_symlink():
            raise ConflictError(f"File already exists (write-once): {normalized_path}")

        content = self._render_content(template, context, frontmatter)
        data = content.encode("utf-8")
        digest = hashlib.sha256(data).hexdigest()
        now = now_utc()

        self._write_bytes(target, data)
        try:
            row = self._artifacts.insert(
                path=normalized_path,
                owner=owner,
                kind="note",
                template=template,
                content_hash=digest,
                size_bytes=len(data),
                now=now,
            )
        except BaseException:
            with contextlib.suppress(OSError):
                target.unlink()
            raise
        return self._to_artifact(row)

    def write_machine_file(
        self,
        *,
        owner: str,
        path: str,
        template: str,
        context: Mapping[str, Any],
        frontmatter: Mapping[str, Any] | None = None,
    ) -> Artifact:
        validate_owner(owner)
        segments = validate_relative_path(path)
        normalized_path = "/".join(segments)
        target = self._resolve_target(segments)
        existing = self._artifacts.get(normalized_path)

        old_bytes: bytes | None = None
        if existing is not None:
            if existing.kind != "machine" or existing.owner != owner:
                raise ConflictError(
                    f"Path {normalized_path!r} is owned by {existing.owner!r} "
                    f"as {existing.kind!r}, not by {owner!r}"
                )
            if target.is_symlink():
                raise VaultPathError(f"Refusing to write through symlink: {normalized_path}")
            if target.exists():
                if not target.is_file():
                    raise VaultPathError(f"Target is not a regular file: {normalized_path}")
                try:
                    old_bytes = target.read_bytes()
                except OSError as exc:
                    raise VaultError(f"Cannot read existing machine file {target}: {exc}") from exc
        else:
            if target.is_symlink():
                raise VaultPathError(f"Refusing to write through symlink: {normalized_path}")
            if target.exists():
                raise ConflictError(
                    f"File exists and is not a radar machine artifact: {normalized_path}"
                )

        content = self._render_content(template, context, frontmatter)
        data = content.encode("utf-8")
        digest = hashlib.sha256(data).hexdigest()
        now = now_utc()

        self._write_bytes(target, data)
        try:
            if existing is None:
                row = self._artifacts.insert(
                    path=normalized_path,
                    owner=owner,
                    kind="machine",
                    template=template,
                    content_hash=digest,
                    size_bytes=len(data),
                    now=now,
                )
            else:
                row = self._artifacts.update_machine(
                    path=normalized_path,
                    owner=owner,
                    template=template,
                    content_hash=digest,
                    size_bytes=len(data),
                    now=now,
                )
        except BaseException:
            with contextlib.suppress(OSError):
                if old_bytes is None:
                    target.unlink()
                else:
                    self._write_bytes(target, old_bytes)
            raise
        return self._to_artifact(row)

    # ---------- internals ----------

    @staticmethod
    def _to_artifact(row: ArtifactRow) -> Artifact:
        return Artifact(
            path=row.path,
            owner=row.owner,
            kind=row.kind,
            template=row.template,
            content_hash=row.content_hash,
            size_bytes=row.size_bytes,
        )

    def _root_resolved(self) -> Path:
        try:
            root = self._root.resolve(strict=True)
        except OSError as exc:
            raise VaultPathError(f"vault_root is not available: {self._root} ({exc})") from exc
        if not root.is_dir():
            raise VaultPathError(f"vault_root is not a directory: {self._root}")
        return root

    def _resolve_target(self, segments: tuple[str, ...]) -> Path:
        root = self._root_resolved()
        candidate = root.joinpath(*segments)
        resolved = candidate.resolve(strict=False)
        if not resolved.is_relative_to(root):
            raise VaultPathError(
                f"Vault path escapes vault_root (symlink?): {'/'.join(segments)!r}"
            )
        if candidate.is_symlink():
            raise VaultPathError(f"Refusing to write through symlink: {'/'.join(segments)!r}")
        return candidate

    def _render_content(
        self,
        template: str,
        context: Mapping[str, Any],
        frontmatter: Mapping[str, Any] | None,
    ) -> str:
        body = self._templates.render(template, context)
        body = _ensure_final_newline(body)
        if frontmatter is None:
            return body

        clean = _validate_frontmatter(frontmatter)
        if not clean:
            return body
        try:
            yaml_text = yaml.safe_dump(
                clean,
                allow_unicode=True,
                sort_keys=False,
                default_flow_style=False,
            )
        except yaml.YAMLError as exc:
            raise TemplateError(f"Cannot serialize frontmatter: {exc}") from exc
        yaml_text = yaml_text.replace("\r\n", "\n").replace("\r", "\n")
        if not yaml_text.endswith("\n"):
            yaml_text += "\n"
        return f"---\n{yaml_text}---\n{body}"

    def _write_bytes(self, target: Path, data: bytes) -> None:
        root = self._root_resolved()
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise VaultError(f"Cannot create directory {target.parent}: {exc}") from exc

        parent_resolved = target.parent.resolve(strict=True)
        if not parent_resolved.is_relative_to(root):
            raise VaultPathError(f"Target directory escapes vault_root: {target.parent}")
        if target.is_symlink():
            raise VaultPathError(f"Refusing to write through symlink: {target}")

        tmp_path: Path | None = None
        try:
            fd, tmp_name = tempfile.mkstemp(
                prefix=".radar-tmp-",
                suffix=".tmp",
                dir=str(target.parent),
            )
            tmp_path = Path(tmp_name)
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_path, 0o644)
            os.replace(tmp_path, target)
            tmp_path = None
            with contextlib.suppress(OSError):
                dir_fd = os.open(target.parent, os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
        except OSError as exc:
            raise VaultError(f"Cannot write {target}: {exc}") from exc
        finally:
            if tmp_path is not None:
                with contextlib.suppress(OSError):
                    tmp_path.unlink()
