"""Смоук агента: песочница, confirm, fix-loop, rollback, cost, install, режим A."""

from __future__ import annotations

import json
import shutil
import sys
import uuid
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from kivi.agent import AgentConfig, AgentOrchestrator, AuditLog, Catalog, Worktree
from kivi.agent.catalog import sha256_file
from kivi.agent.worktree import PermissionDenied
from kivi.log import setup_logging

TMP = PROJECT_ROOT / "data" / "tmp"


def check(label: str, condition: bool, detail: str = "") -> bool:
    print(("OK  " if condition else "X   ") + label + (f" — {detail}" if detail else ""))
    return bool(condition)


class FakeWorktree:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.created = False
        self.removed = False
        self.commits: list[str] = []
        self.merges: list[str] = []
        self.applies: list[str] = []
        self.reverted = False
        self.merge_commit = ""

    def create(self) -> "FakeWorktree":
        self.root.mkdir(parents=True, exist_ok=True)
        self.created = True
        return self

    def diff(self) -> str:
        return "diff --git a/skills/dice.py b/skills/dice.py\n+def roll(): ...\n"

    def commit(self, message: str) -> str:
        self.commits.append(message)
        return "sha-worktree"

    def apply_paths(self, message: str) -> str:
        self.applies.append(message)
        self.merge_commit = "apply-sha"
        return self.merge_commit

    def merge(self, message: str) -> str:
        self.merges.append(message)
        self.merge_commit = "merge-sha"
        return self.merge_commit

    def revert_merge(self) -> None:
        self.reverted = True

    def remove(self) -> None:
        self.removed = True
        self.created = False


class FakeCode:
    def __init__(self, *, cost: float = 0.1) -> None:
        self.cost = cost
        self.calls: list[str] = []

    def __call__(self, prompt: str, cwd: str) -> dict[str, Any]:
        self.calls.append(str(cwd))
        Path(cwd).joinpath("agent_output.py").write_text(
            "# generated\n", encoding="utf-8"
        )
        return {"text": "generated", "cost_rub": self.cost}


class FakeTests:
    def __init__(self, results: list[bool]) -> None:
        self.results = list(results)
        self.calls = 0

    def __call__(self, root: Any, iteration: int = 0) -> dict[str, Any]:
        self.calls += 1
        ok = bool(self.results.pop(0)) if self.results else False
        return {"ok": ok, "output": f"test attempt {self.calls}: {'PASS' if ok else 'FAIL'}"}


def make_agent(
    *,
    tmp: Path,
    worktree: FakeWorktree | None = None,
    code: FakeCode | None = None,
    tests: FakeTests | None = None,
    max_task_rub: float = 5.0,
    max_iterations: int = 3,
) -> tuple[AgentOrchestrator, FakeWorktree, FakeCode, FakeTests, AuditLog]:
    wt = worktree or FakeWorktree(tmp / f"wt_{uuid.uuid4().hex[:5]}")
    fake_code = code or FakeCode()
    fake_tests = tests or FakeTests([True])
    audit = AuditLog(tmp / f"audit_{uuid.uuid4().hex[:5]}.jsonl")
    agent = AgentOrchestrator(
        AgentConfig(
            {
                "max_iterations": max_iterations,
                "max_task_rub": max_task_rub,
                "confirm_above_rub": 0.3,
                "worktree_dir": tmp / "agent_work",
                "prompts_dir": tmp / "prompts",
                "tasks_file": tmp / f"tasks_{uuid.uuid4().hex[:5]}.json",
            }
        ),
        audit=audit,
        worktree_factory=lambda _id: wt,
        opencode=fake_code,
        test_runner=fake_tests,
    )
    return agent, wt, fake_code, fake_tests, audit


def catalog_fixture(root: Path, name: str = "dice") -> Path:
    source = root / f"source_{name}"
    source.mkdir(parents=True, exist_ok=True)
    (source / "skill.yaml").write_text(
        "name: dice\nversion: 1.0.0\ndescription: dice\nentry: handler.py:handle\n"
        "permissions: {tools: [], risk: safe}\nenabled: true\n",
        encoding="utf-8",
    )
    (source / "handler.py").write_text(
        "def handle(ctx, **args):\n    return 'dice'\n", encoding="utf-8"
    )
    return source


def main() -> int:
    setup_logging()
    TMP.mkdir(parents=True, exist_ok=True)
    ok = True

    print("\n--- 1) worktree: запрет .env и выхода из песочницы ---")
    guard = Worktree("guard", root=TMP / "agent_guard", repo=PROJECT_ROOT)
    for label, path in (
        ("main/.env", PROJECT_ROOT / ".env"),
        ("worktree/.env", guard.root / ".env"),
        ("worktree/data.db", guard.root / "data.db"),
    ):
        try:
            guard.safe_path(path)
        except PermissionDenied:
            ok &= check(f"{label} запрещён", True)
        else:
            ok &= check(f"{label} запрещён", False, str(path))

    print("\n--- 2) режим A: только промпт, OpenCode не вызван ---")
    agent, wt, code, tests, audit = make_agent(tmp=TMP)
    task = agent.start("feature", "улучшить паузы озвучки", mode="A")
    ok &= check("A ждёт confirm", task.get("state") == "awaiting_confirm", str(task.get("state")))
    ok &= check("A не создаёт worktree", not wt.created)
    confirmed = agent.confirm(task["id"], True)
    prompt_path = Path(str(confirmed.get("prompt_path") or ""))
    prompt_text = prompt_path.read_text(encoding="utf-8") if prompt_path.exists() else ""
    ok &= check("A сохранил промпт", confirmed.get("state") == "done" and prompt_path.exists())
    ok &= check("A не вызвал OpenCode", not code.calls)
    ok &= check(
        "промпт в формате ЗАДАЧА/ФАЙЛЫ/ЗАПРЕЩЕНО/ПРИЁМКА/ФОРМА СДАЧИ",
        all(header in prompt_text for header in ("ЗАДАЧА:", "ФАЙЛЫ:", "ЗАПРЕЩЕНО:", "ПРИЁМКА:", "ФОРМА СДАЧИ:")),
    )
    print("    prompt:", prompt_path)

    print("\n--- 3) confirm=False: main не тронут ---")
    agent2, wt2, code2, tests2, _audit2 = make_agent(tmp=TMP)
    t2 = agent2.start("feature", "эксперимент", mode="B")
    rejected = agent2.confirm(t2["id"], False)
    ok &= check("отказ -> aborted", rejected.get("state") == "aborted", str(rejected.get("state")))
    ok &= check("worktree не создавался", not wt2.created)
    ok &= check("merge не вызывался", not wt2.merges)

    print("\n--- 4) B: тесты ДО review; diff; confirm -> merge; rollback ---")
    agent3, wt3, code3, tests3, audit3 = make_agent(tmp=TMP)
    t3 = agent3.start("feature", "сделай скилл кубик", mode="B")
    running = agent3.confirm(t3["id"], True)
    ok &= check("после тестов state=review", running.get("state") == "review", str(running.get("state")))
    ok &= check("тесты вызваны до review", tests3.calls == 1, str(tests3.calls))
    ok &= check("OpenCode cwd=worktree", bool(code3.calls) and code3.calls[-1] == str(wt3.root), str(code3.calls))
    ok &= check("diff показан", "diff --git" in str(running.get("diff")), str(running.get("diff"))[:80])
    applied = agent3.confirm(t3["id"], True)
    ok &= check("confirm -> done + apply", applied.get("state") == "done" and bool(wt3.applies))
    ok &= check("pending_restart=true", bool(applied.get("pending_restart")))
    rolled = agent3.rollback(t3["id"])
    ok &= check(
        "rollback revert + restart",
        rolled.get("state") == "rolled_back" and wt3.reverted and wt3.removed
        and bool(rolled.get("pending_restart")),
        str(rolled.get("state")),
    )


    print("\n--- 5) FAIL -> fix-loop; 4-я попытка -> aborted ---")
    agent4, wt4, code4, tests4, _audit4 = make_agent(
        tmp=TMP, tests=FakeTests([False, False, False, False])
    )
    t4 = agent4.start("fix", "починить тест", mode="B")
    failed = agent4.confirm(t4["id"], True)
    ok &= check("4 попытки OpenCode", len(code4.calls) == 4, str(len(code4.calls)))
    ok &= check("fix-loop -> aborted", failed.get("state") == "aborted", str(failed.get("state")))
    ok &= check("worktree удалён после abort", wt4.removed)

    print("\n--- 6) cost: strong требует confirm; лимит -> abort ---")
    agent5, _wt5, code5, tests5, _audit5 = make_agent(tmp=TMP)
    t5 = agent5.start("feature", "сложная архитектура", mode="B", tier="strong")
    ok &= check("strong ждёт confirm", t5.get("state") == "awaiting_confirm" and t5.get("confirm_required"))
    ok &= check("без confirm OpenCode не запущен", not code5.calls)
    agent5.confirm(t5["id"], False)
    ok &= check("после отказа OpenCode не запущен", not code5.calls)
    agent6, _wt6, code6, tests6, _audit6 = make_agent(tmp=TMP)
    t6 = agent6.start("feature", "сложная архитектура", mode="B", tier="strong")
    reviewed = agent6.confirm(t6["id"], True)
    ok &= check("с confirm strong запущен", reviewed.get("state") == "review" and len(code6.calls) == 1)
    ok &= check("оценка показана в review", float(reviewed.get("est_rub") or 0) >= 0.0)

    agent7, _wt7, code7, _tests7, _audit7 = make_agent(
        tmp=TMP, code=FakeCode(cost=1.0), tests=FakeTests([True]), max_task_rub=0.05
    )
    t7 = agent7.start("feature", "дорогая задача", mode="B", tier="cheap")
    over = agent7.confirm(t7["id"], True)
    ok &= check("превышение max_task_rub -> aborted", over.get("state") == "aborted", str(over.get("state")))
    ok &= check("отчёт о лимите", "лимит" in str(over.get("error")), str(over.get("error")))

    print("\n--- 7) каталог: whitelist/sha256/review/install ---")
    fixture = catalog_fixture(TMP)
    manifest_sha = sha256_file(fixture / "skill.yaml")
    installed = TMP / f"catalog_installed_{uuid.uuid4().hex[:5]}"
    catalog = Catalog(
        path=TMP / f"catalog_{uuid.uuid4().hex[:5]}.json",
        installed_dir=installed,
        repo_root=PROJECT_ROOT,
        fetch=lambda _entry, target: Path(shutil.copytree(fixture, target)),
        sandbox=lambda _source, _manifest: True,
        review=lambda _manifest, _code: True,
        regressions=lambda: True,
    )
    non_whitelist = catalog.add(str(fixture), name="dice", confirm=False, sha256_manifest=manifest_sha)
    ok &= check("не-whitelist без confirm отклонён", not non_whitelist.get("ok"))
    added = catalog.add(str(fixture), name="dice", confirm=True, sha256_manifest=manifest_sha)
    ok &= check("catalog_add confirm + pin", added.get("ok"))
    pending = catalog.install("dice", confirm=False)
    ok &= check("install без review confirm ждёт", pending.get("confirm_required"), str(pending))
    installed_result = catalog.install("dice", confirm=True)
    ok &= check(
        "install после confirm",
        installed_result.get("ok") and (installed / "dice" / "handler.py").exists(),
        str(installed_result),
    )
    bad_catalog = Catalog(
        path=TMP / f"catalog_bad_{uuid.uuid4().hex[:5]}.json",
        installed_dir=TMP / "catalog_bad_installed",
        repo_root=PROJECT_ROOT,
        fetch=lambda _entry, target: Path(shutil.copytree(fixture, target)),
    )
    bad_catalog.add(str(fixture), name="dice", confirm=True, sha256_manifest="0" * 64)
    mismatch = bad_catalog.install("dice", confirm=True)
    ok &= check("sha256 mismatch -> отказ", not mismatch.get("ok"), str(mismatch.get("error")))

    print("\n--- 8) audit ---")
    tail = audit3.tail(100)
    steps = {str(item.get("step")) for item in tail}
    ok &= check("audit содержит все шаги", {"planning", "awaiting_confirm", "running", "testing", "review", "applying", "done", "rolled_back"} <= steps, str(sorted(steps)))

    print(f"\nSMOKE_AGENT {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

