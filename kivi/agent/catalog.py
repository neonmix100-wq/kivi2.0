"""Каталог скиллов: whitelist, sha256, sandbox-проверка и установка."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml
from loguru import logger

from kivi.config import DATA_DIR, PROJECT_ROOT

__all__ = ["CATALOG_PATH", "Catalog", "sha256_file"]

CATALOG_PATH = DATA_DIR / "skill_catalog.json"


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_remove(path: Path) -> None:
    """Удаление только через корзину; без os.remove/rmtree."""
    if not path.exists():
        return
    try:
        from send2trash import send2trash

        send2trash(str(path))
        return
    except Exception:  # noqa: BLE001 - корзина может быть недоступна
        trash = DATA_DIR / "agent_trash"
        trash.mkdir(parents=True, exist_ok=True)
        target = trash / f"{path.name}_{hashlib.sha1(str(path).encode()).hexdigest()[:8]}"
        try:
            path.replace(target)
        except OSError as exc:
            logger.warning("catalog: не удалось убрать {}: {}", path, exc)


class Catalog:
    """Whitelist и установка скиллов из локального/GitHub-репозитория."""

    def __init__(
        self,
        *,
        path: str | Path | None = None,
        installed_dir: str | Path | None = None,
        repo_root: str | Path | None = None,
        fetch: Callable[[dict[str, Any], Path], Path] | None = None,
        sandbox: Callable[[Path, dict[str, Any]], bool] | None = None,
        review: Callable[[dict[str, Any], str], bool] | None = None,
        regressions: Callable[[], bool] | None = None,
    ) -> None:
        self.path = Path(path) if path is not None else CATALOG_PATH
        self.installed_dir = (
            Path(installed_dir)
            if installed_dir is not None
            else (Path(repo_root) if repo_root is not None else PROJECT_ROOT) / "skills" / "installed"
        )
        self.repo_root = Path(repo_root) if repo_root is not None else PROJECT_ROOT
        self.fetch = fetch or self._git_fetch
        self.sandbox = sandbox
        self.review = review
        self.regressions = regressions

    def _read(self) -> list[dict[str, Any]]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        items = raw.get("skills") if isinstance(raw, dict) else raw
        return [dict(item) for item in items or [] if isinstance(item, dict)]

    def list(self) -> list[dict[str, Any]]:
        return self._read()

    def _save(self, items: list[dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"skills": items}, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        tmp.replace(self.path)

    def find(self, name: str) -> dict[str, Any] | None:
        wanted = str(name or "").strip().lower()
        return next(
            (item for item in self._read() if str(item.get("name", "")).lower() == wanted),
            None,
        )

    def add(
        self,
        repo: str,
        ref: str = "HEAD",
        *,
        name: str = "",
        confirm: bool = False,
        sha256_manifest: str = "",
    ) -> dict[str, Any]:
        """Добавить/обновить запись. Не-whitelist требует явного confirm + pin."""
        entry_name = str(name or Path(repo).stem).strip()
        existing = self.find(entry_name)
        if existing is None and not confirm:
            return {
                "ok": False,
                "error": "не-whitelist источник: нужен отдельный confirm и pin sha256",
            }
        if existing is None and not sha256_manifest:
            return {"ok": False, "error": "для нового источника нужен sha256_manifest"}
        item = {
            "name": entry_name,
            "repo": str(repo),
            "ref": str(ref or "HEAD"),
            "sha256_manifest": str(
                sha256_manifest or (existing or {}).get("sha256_manifest") or ""
            ),
        }
        items = [
            entry
            for entry in self._read()
            if str(entry.get("name", "")).lower() != entry_name.lower()
        ]
        items.append(item)
        self._save(items)
        return {"ok": True, "entry": item}

    def _git_fetch(self, entry: dict[str, Any], target: Path) -> Path:
        repo = str(entry.get("repo") or "")
        if not repo:
            raise RuntimeError("catalog: пустой repo")
        completed = subprocess.run(
            ["git", "clone", "--depth", "1", repo, str(target)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if completed.returncode != 0:
            raise RuntimeError(f"catalog clone: {completed.stderr.strip()[:300]}")
        ref = str(entry.get("ref") or "HEAD")
        if ref and ref != "HEAD":
            subprocess.run(
                ["git", "-C", str(target), "checkout", ref],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        return target

    def _manifest_path(self, source: Path) -> Path:
        for candidate in (source / "skill.yaml", source / "skill.yml"):
            if candidate.exists():
                return candidate
        raise RuntimeError("catalog: в источнике нет skill.yaml")


    def install(self, name: str, *, confirm: bool = False) -> dict[str, Any]:
        entry = self.find(name)
        if entry is None:
            return {"ok": False, "error": f"скилл {name!r} не в whitelist"}
        with tempfile.TemporaryDirectory(prefix="kivi_catalog_") as temp:
            source = Path(temp) / "source"
            source = Path(self.fetch(entry, source))
            manifest_path = self._manifest_path(source)
            actual_sha = sha256_file(manifest_path)
            expected = str(entry.get("sha256_manifest") or "")
            if not expected:
                return {"ok": False, "error": "catalog: отсутствует sha256_manifest"}
            if actual_sha != expected:
                return {
                    "ok": False,
                    "error": "sha256 manifest не совпал — установка отклонена",
                    "expected": expected,
                    "actual": actual_sha,
                }
            try:
                manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {}
            except (OSError, yaml.YAMLError) as exc:
                return {"ok": False, "error": f"catalog: битый skill.yaml: {exc}"}
            try:
                entry_file = str(manifest.get("entry") or "handler.py:handle").split(":")[0]
                code_text = (source / entry_file).read_text(encoding="utf-8", errors="replace")
            except OSError:
                code_text = ""
            if not confirm:
                return {
                    "ok": False,
                    "confirm_required": True,
                    "entry": entry,
                    "manifest": manifest,
                    "code": code_text[:4000],
                }
            if self.review is not None and not self.review(manifest, code_text):
                return {"ok": False, "error": "ревью установки отклонено"}
            if self.sandbox is not None and not self.sandbox(source, manifest):
                return {"ok": False, "error": "sandbox-проверка не пройдена"}
            target = self.installed_dir / str(manifest.get("name") or name)
            backup = None
            if target.exists():
                backup = target.with_name(target.name + ".old")
                _safe_remove(backup)
                target.replace(backup)
            try:
                shutil.copytree(
                    source,
                    target,
                    ignore=shutil.ignore_patterns(".git", ".env", "*.db", "__pycache__"),
                )
            except Exception as exc:  # noqa: BLE001
                if backup is not None and backup.exists():
                    backup.replace(target)
                return {"ok": False, "error": f"catalog: копирование не удалось: {exc}"}
            if self.regressions is not None and not self.regressions():
                _safe_remove(target)
                if backup is not None and backup.exists():
                    backup.replace(target)
                return {"ok": False, "error": "регрессии после установки не прошли"}
            return {
                "ok": True,
                "entry": entry,
                "installed": str(target),
                "sha256_manifest": actual_sha,
            }

    def rollback_install(self, name: str) -> dict[str, Any]:
        target = self.installed_dir / str(name)
        if not target.exists():
            return {"ok": False, "error": "скилл не установлен"}
        _safe_remove(target)
        return {"ok": True, "removed": str(target)}

