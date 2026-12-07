"""Git worktree-песочница агента. Только data/agent_work, никаких .env/БД."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from kivi.config import PROJECT_ROOT
from kivi.log import logger

__all__ = ["PermissionDenied", "Worktree"]

FORBIDDEN_NAMES = (".env", ".env.local", ".env.production")
FORBIDDEN_SUFFIXES = (".db", ".sqlite", ".sqlite3")
FORBIDDEN_PREFIXES = (
    "kivi/brain/budget",
    "kivi/runtime",
    "kivi/audio/",
    "data/",
    "memory/",
)
# Единственные пути, которые агент может показать в diff и применить.
ALLOWED_PATHS = ("kivi", "skills", "app", "tests", "config.yaml")


class PermissionDenied(RuntimeError):
    """Запись за пределы worktree или в защищённый путь."""


class Worktree:
    """Один git worktree на задачу; все записи проходят через safe_path()."""

    def __init__(
        self,
        task_id: str,
        *,
        repo: str | Path | None = None,
        root: str | Path | None = None,
        run_git: Callable[[list[str], str], Any] | None = None,
    ) -> None:
        self.task_id = str(task_id)
        self.repo = Path(repo) if repo is not None else PROJECT_ROOT
        self.root = (
            Path(root)
            if root is not None
            else self.repo / "data" / "agent_work" / self.task_id
        )
        self.branch = f"agent/{self.task_id}"
        self._run_git = run_git or self._default_git
        self.created = False
        self.merge_commit = ""
        self.base_sha = ""
        self.apply_commit = ""

    def _default_git(self, args: list[str], cwd: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )

    def _git(self, args: list[str], *, cwd: str | None = None) -> Any:
        result = self._run_git(list(args), str(cwd or self.repo))
        code = int(getattr(result, "returncode", 0) or 0)
        if code != 0:
            stderr = str(getattr(result, "stderr", "") or "").strip()
            raise RuntimeError(f"git {' '.join(args)}: {stderr or code}")
        return result

    def _check_root(self) -> None:
        root = self.root.resolve()
        allowed = (self.repo / "data" / "agent_work").resolve()
        if root != allowed and allowed not in root.parents:
            raise PermissionDenied(f"worktree вне data/agent_work: {root}")

    def create(self) -> "Worktree":
        self._check_root()
        self.root.parent.mkdir(parents=True, exist_ok=True)
        # База diff фиксируется ДО создания worktree и не меняется.
        base = self._git(["rev-parse", "HEAD"])
        self.base_sha = str(getattr(base, "stdout", "") or "").strip() or "HEAD"
        self._git(["worktree", "add", str(self.root), "-b", self.branch, "HEAD"])
        self.created = True
        logger.info("agent: worktree {} ({}, base={})", self.root, self.branch, self.base_sha[:12])
        return self

    def safe_path(self, path: str | Path) -> Path:
        """Разрешить запись только внутри worktree и не в запретный путь."""
        self._check_root()
        candidate = Path(path)
        if not candidate.is_absolute():
            candidate = self.root / candidate
        resolved = candidate.resolve()
        root = self.root.resolve()
        if resolved != root and root not in resolved.parents:
            raise PermissionDenied(f"запись вне worktree: {resolved}")
        relative = resolved.relative_to(root).as_posix()
        parts = relative.split("/")
        if any(part in FORBIDDEN_NAMES for part in parts):
            raise PermissionDenied(f"запрещённый файл: {relative}")
        if resolved.suffix.lower() in FORBIDDEN_SUFFIXES:
            raise PermissionDenied(f"запрещённая база данных: {relative}")
        lowered = relative.lower()
        if any(lowered == prefix or lowered.startswith(prefix) for prefix in FORBIDDEN_PREFIXES):
            raise PermissionDenied(f"защищённый тракт: {relative}")
        return resolved

    def write_text(self, path: str | Path, text: str) -> Path:
        target = self.safe_path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(str(text), encoding="utf-8")
        return target

    def read_text(self, path: str | Path) -> str:
        return self.safe_path(path).read_text(encoding="utf-8")

    def status_paths(self) -> list[str]:
        """Изменения только разрешённых путей, без memory/data/.env."""
        result = self._git(
            ["status", "--porcelain", "--untracked-files=all", "--", *ALLOWED_PATHS],
            cwd=str(self.root),
        )
        result_lines: list[str] = []
        for line in str(getattr(result, "stdout", "") or "").splitlines():
            if not line.strip():
                continue
            relative = line[3:].strip().strip('"') if len(line) > 3 else ""
            if not relative or not any(
                relative == path or relative.startswith(path + "/") for path in ALLOWED_PATHS
            ):
                continue
            result_lines.append(line)
        return result_lines

    def has_changes(self) -> bool:
        return bool(self.status_paths())

    def diff(self) -> str:
        """Diff от base_sha, не от HEAD/рабочего дерева main."""
        base = self.base_sha or "HEAD"
        result = self._git(["diff", base, "--", *ALLOWED_PATHS], cwd=str(self.root))
        chunks = [str(getattr(result, "stdout", "") or "")]
        # untracked не входят в git diff: добавляем их содержимое вручную.
        for line in self.status_paths():
            if not line.startswith("?? "):
                continue
            relative = line[3:].strip().strip('"')
            if not relative or not any(
                relative == path or relative.startswith(path + "/") for path in ALLOWED_PATHS
            ):
                continue
            target = self.root / relative
            if not target.is_file():
                continue
            try:
                body = target.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            chunks.append(f"\n=== untracked: {relative} ===\n{body}")
        return "".join(chunks)

    def commit(self, message: str) -> str:
        """Коммит только разрешённых путей; память/данные не попадают."""
        self._git(["add", "--", *ALLOWED_PATHS], cwd=str(self.root))
        self._git(
            ["commit", "-m", str(message), "--", *ALLOWED_PATHS], cwd=str(self.root)
        )
        result = self._git(["rev-parse", "HEAD"], cwd=str(self.root))
        return str(getattr(result, "stdout", "") or "").strip()

    def apply_paths(self, message: str) -> str:
        """Перенести только разрешённые пути из ветки в main и закоммитить их."""
        self._git(["checkout", self.branch, "--", *ALLOWED_PATHS])
        self._git(["add", "--", *ALLOWED_PATHS])
        self._git(["commit", "-m", str(message), "--", *ALLOWED_PATHS])
        result = self._git(["rev-parse", "HEAD"])
        self.apply_commit = str(getattr(result, "stdout", "") or "").strip()
        self.merge_commit = self.apply_commit  # совместимость со старым API
        return self.apply_commit

    def revert_merge(self) -> None:
        commit = self.apply_commit or self.merge_commit
        if not commit:
            raise RuntimeError("agent: нет apply-коммита для отката")
        self._git(["revert", commit, "--no-edit"])

    def remove(self) -> None:
        if self.created:
            self._git(["worktree", "remove", "--force", str(self.root)])
            self.created = False
        try:
            self._git(["branch", "-D", self.branch], cwd=str(self.repo))
        except Exception as exc:  # noqa: BLE001 - ветка могла уже отсутствовать
            logger.debug("agent: branch cleanup {}: {}", self.branch, exc)
