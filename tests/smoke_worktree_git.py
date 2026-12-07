"""Смоук настоящего git-worktree: status/diff/commit внутри worktree, apply в main."""

from __future__ import annotations

import subprocess
import sys
import uuid
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from kivi.agent.worktree import ALLOWED_PATHS, Worktree
from kivi.log import setup_logging

TMP = PROJECT_ROOT / "data" / "tmp"


def check(label: str, condition: bool, detail: str = "") -> bool:
    print(("OK  " if condition else "X   ") + label + (f" — {detail}" if detail else ""))
    return bool(condition)


def git(repo: Path, *args: str) -> str:
    """Выполнить git в указанной папке и вернуть stdout."""
    result = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} в {repo}: "
            f"{result.stderr.strip() or result.returncode}"
        )
    return str(result.stdout or "")


def main() -> int:
    setup_logging()
    TMP.mkdir(parents=True, exist_ok=True)
    ok = True

    # Артефакты оставляем в data/tmp (gitignored), чтобы можно было посмотреть.
    token = uuid.uuid4().hex[:8]
    repo = TMP / f"wtgit_repo_{token}"
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, "init")
    git(repo, "config", "user.email", "smoke@example.invalid")
    git(repo, "config", "user.name", "Smoke Worktree")
    git(repo, "config", "core.autocrlf", "false")
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    # Базовый репозиторий должен содержать все разрешённые пути: иначе
    # git add/checkout с pathspec по отсутствующим путям завершится ошибкой.
    for allowed in ALLOWED_PATHS:
        target = repo / allowed
        if target.suffix:
            target.write_text("base: true\n", encoding="utf-8")
        else:
            target.mkdir(parents=True, exist_ok=True)
            (target / ".keep").write_text("base\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "base")
    base_sha = git(repo, "rev-parse", "HEAD").strip()

    task_id = f"smoke_{token}"
    wt = Worktree(task_id, repo=repo)
    wt.create()
    worktree_root = wt.root

    handler_text = "def handle(ctx=None, **args):\n    return 'x'\n"
    test_text = "print('x')\n"
    wt.write_text("skills/installed/x/handler.py", handler_text)
    wt.write_text("tests/test_x.py", test_text)
    # Запрещённые пути пишем в обход safe_path: они не должны попасть в status/diff/apply.
    (worktree_root / "data").mkdir(parents=True, exist_ok=True)
    (worktree_root / "data" / "secret.txt").write_text("secret\n", encoding="utf-8")
    (worktree_root / "memory").mkdir(parents=True, exist_ok=True)
    (worktree_root / "memory" / "secret.md").write_text("secret\n", encoding="utf-8")

    status = wt.status_paths()
    diff = wt.diff()
    ok &= check("has_changes=True", wt.has_changes() is True, str(status))
    ok &= check(
        "status содержит handler",
        any("skills/installed/x/handler.py" in line for line in status),
        str(status),
    )
    ok &= check(
        "status содержит tests",
        any("tests/test_x.py" in line for line in status),
        str(status),
    )
    ok &= check(
        "status НЕ содержит data/memory",
        all("data/secret" not in line and "memory/secret" not in line for line in status),
        str(status),
    )
    ok &= check(
        "diff содержит handler из worktree",
        handler_text.strip() in diff and "untracked: skills/installed/x/handler.py" in diff,
        diff[:300],
    )
    ok &= check(
        "diff содержит tests из worktree",
        test_text.strip() in diff and "untracked: tests/test_x.py" in diff,
        diff[:300],
    )
    ok &= check(
        "diff НЕ содержит запрещённые пути",
        "data/secret" not in diff and "memory/secret" not in diff,
        diff[:300],
    )

    worktree_sha = wt.commit("worktree commit")
    main_sha = git(repo, "rev-parse", "HEAD").strip()
    ok &= check("commit вернул SHA", len(worktree_sha) >= 7, worktree_sha)
    ok &= check("commit не сдвинул main", main_sha == base_sha, f"{base_sha} != {main_sha}")
    ok &= check(
        "main до apply без skills",
        not (repo / "skills" / "installed" / "x" / "handler.py").exists(),
    )
    ok &= check(
        "main до apply без tests",
        not (repo / "tests" / "test_x.py").exists(),
    )
    ok &= check(
        "main до apply без data/memory",
        not (repo / "data" / "secret.txt").exists()
        and not (repo / "memory" / "secret.md").exists(),
    )

    apply_sha = wt.apply_paths("apply allowed")
    ok &= check("apply вернул SHA", len(apply_sha) >= 7, apply_sha)
    ok &= check(
        "apply перенёс handler в main",
        (repo / "skills" / "installed" / "x" / "handler.py").read_text(encoding="utf-8")
        == handler_text,
    )
    ok &= check(
        "apply перенёс tests в main",
        (repo / "tests" / "test_x.py").read_text(encoding="utf-8") == test_text,
    )
    ok &= check(
        "apply НЕ перенёс запрещённые пути",
        not (repo / "data" / "secret.txt").exists()
        and not (repo / "memory" / "secret.md").exists(),
    )
    ok &= check("apply сдвинул только main-ветку", git(repo, "rev-parse", "HEAD").strip() == apply_sha)
    print(f"    repo: {repo}")
    print(f"    worktree: {worktree_root}")
    print(f"    worktree commit: {worktree_sha}")
    print(f"    apply commit: {apply_sha}")

    print(f"\nSMOKE_WORKTREE_GIT {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
