"""Герметичный смоук auto-режима сгенерированного скилла."""

from __future__ import annotations

import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from kivi.agent.audit import AuditLog
from kivi.agent.orchestrator import AgentConfig, AgentOrchestrator
from kivi.skills.registry import SkillRegistry, get_registry, set_registry
from kivi.skills.planner import Planner

TMP = PROJECT_ROOT / "data" / "tmp"
NAME = "dice_roller"


def check(label: str, condition: bool, detail: str = "") -> bool:
    print(("OK  " if condition else "X   ") + label + (f" — {detail}" if detail else ""))
    return bool(condition)


class FakeWorktree:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.created = False
        self.removed = False
        self.apply_calls: list[str] = []
        self.commit_calls: list[str] = []
        self.reverted = False
        self.merge_commit = ""
        self._paths = [
            "?? skills/installed/dice_roller/",
            "?? tests/test_dice_roller.py",
        ]

    def create(self) -> "FakeWorktree":
        self.created = True
        self.root.mkdir(parents=True, exist_ok=True)
        return self

    def has_changes(self) -> bool:
        return True

    def status_paths(self) -> list[str]:
        return list(self._paths)

    def diff(self) -> str:
        return "diff"

    def commit(self, message: str) -> str:
        self.commit_calls.append(message)
        return "commit-sha"

    def apply_paths(self, message: str) -> str:
        self.apply_calls.append(message)
        self.merge_commit = "apply-sha"
        return self.merge_commit

    def revert_merge(self) -> None:
        self.reverted = True

    def remove(self) -> None:
        self.removed = True


class FakeCode:
    def __init__(self, wt: FakeWorktree, *, blocking: bool = False, bad: bool = False) -> None:
        self.wt = wt
        self.blocking = blocking
        self.bad = bad
        self.release = threading.Event()
        self.calls: list[str] = []

    def __call__(self, prompt: str, cwd: str) -> dict[str, Any]:
        self.calls.append(cwd)
        if self.blocking:
            self.release.wait(5.0)
        make_skill(self.wt.root, bad_handler=self.bad)
        return {"text": "готово", "cost_rub": 0.0}


class FakeTests:
    def __call__(self, root: Any, iteration: int = 0) -> dict[str, Any]:
        return {"ok": True, "output": "PASS"}


def make_skill(root: Path, *, bad_handler: bool = False) -> Path:
    skill_dir = root / "skills" / "installed" / NAME
    skill_dir.mkdir(parents=True, exist_ok=True)
    (root / "tests").mkdir(parents=True, exist_ok=True)
    manifest = {
        "name": NAME,
        "version": "1.0.0",
        "description": "Бросок кубика",
        "category": "system",
        "triggers": ["брось кубик", "кубик рандомайзер", "случайное число от 1 до 6"],
        "intents": ["сгенерировать случайное число", "получить случайное число"],
        "requires": {"python": ">=3.10", "binaries": [], "env": [], "hardware": []},
        "permissions": {"network": [], "filesystem": [], "tools": [], "risk": "safe"},
        "entry": "handler.py:handle",
        "enabled": True,
        "source": {"kind": "generated", "repo": "", "commit": ""},
    }
    (skill_dir / "skill.yaml").write_text(
        yaml.safe_dump(manifest, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    handler = (
        "def handle(ctx, **args):\n    raise RuntimeError('boom')\n"
        if bad_handler
        else (
            "import random\n\n"
            "def handle(ctx, **args):\n"
            "    sides = max(2, int(args.get('sides', 6)))\n"
            "    return f'Выпало {random.randint(1, sides)}'\n"
        )
    )
    (skill_dir / "handler.py").write_text(handler, encoding="utf-8")
    (root / "tests" / f"test_{NAME}.py").write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skills' / 'installed' / 'dice_roller'))\n"
        "from handler import handle\n"
        "assert handle(None).strip()\n"
        "print('PASS')\n",
        encoding="utf-8",
    )
    return skill_dir


def make_agent(
    tmp: Path,
    wt: FakeWorktree,
    code: FakeCode,
    *,
    auto_budget: float = 5.0,
) -> tuple[AgentOrchestrator, SkillRegistry]:
    registry = SkillRegistry(
        skills_dir=tmp / "skills",
        installed_dir=wt.root / "skills" / "installed",
        db_path=tmp / "skills.db",
    )
    agent = AgentOrchestrator(
        AgentConfig(
            {
                "max_iterations": 1,
                "auto_learn_max_rub": auto_budget,
                "tasks_file": tmp / "tasks.json",
            }
        ),
        audit=AuditLog(tmp / "audit.jsonl"),
        worktree_factory=lambda _id: wt,
        opencode=code,
        test_runner=FakeTests(),
        registry=registry,
    )
    return agent, registry


def wait_state(agent: AgentOrchestrator, task_id: str, state: str, timeout: float = 5.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    current: dict[str, Any] = {}
    while time.monotonic() < deadline:
        current = agent.status(task_id)
        if isinstance(current, dict) and current.get("state") == state:
            return current
        time.sleep(0.05)
    return current


def main() -> int:
    TMP.mkdir(parents=True, exist_ok=True)
    ok = True

    print("\n--- 1) auto старт не блокирует, скилл применяется и hot reload ---")
    with tempfile.TemporaryDirectory(dir=TMP, prefix="agent_auto_ok_") as tmp_text:
        tmp = Path(tmp_text)
        wt = FakeWorktree(tmp / "worktree")
        code = FakeCode(wt, blocking=True)
        agent, registry = make_agent(tmp, wt, code)
        res = agent.start("generate", "сделай кубик рандомайзер", auto=True)
        ok &= check("res ok", res.get("ok") is True)
        ok &= check("auto=True", res.get("auto") is True)
        ok &= check("confirm_required=False", res.get("confirm_required") is False)
        ok &= check("state=running до release", res.get("state") == "running", str(res.get("state")))
        code.release.set()
        done = wait_state(agent, res["id"], "done")
        ok &= check("state=done", done.get("state") == "done", str(done.get("state")))
        ok &= check("apply один раз", len(wt.apply_calls) == 1, str(wt.apply_calls))
        ok &= check("pending_restart=False", done.get("pending_restart") is False)
        ok &= check("hot_reload=True", done.get("hot_reload") is True)
        ok &= check("skill_name=dice_roller", done.get("skill_name") == NAME, str(done.get("skill_name")))
        ok &= check("registry видит скилл", registry.get(NAME) is not None)
        found = Planner(registry, gaps=object()).match("сделай кубик рандомайзер")
        ok &= check(
            "Planner.match находит dice_roller",
            found is not None and found[0].name == NAME,
            str(found[0].name if found else None),
        )
        set_registry(registry)
        ok &= check("set_registry/get_registry", get_registry() is registry)
        set_registry(None)

    print("\n--- 2) diff вне скилла -> review без apply ---")
    with tempfile.TemporaryDirectory(dir=TMP, prefix="agent_auto_outside_") as tmp_text:
        tmp = Path(tmp_text)
        wt = FakeWorktree(tmp / "worktree")
        wt._paths = [" M kivi/foo.py"]
        code = FakeCode(wt)
        agent, _registry = make_agent(tmp, wt, code)
        res = agent.start("generate", "сделай кубик рандомайзер", auto=True)
        reviewed = wait_state(agent, res["id"], "review")
        ok &= check("state=review", reviewed.get("state") == "review", str(reviewed.get("state")))
        ok &= check("apply не вызван", not wt.apply_calls, str(wt.apply_calls))
        ok &= check("auto_blocked=True", reviewed.get("auto_blocked") is True, str(reviewed.get("auto_blocked")))
        ok &= check(
            "summary объясняет diff",
            "изменения вне скилла" in str(reviewed.get("summary")),
            str(reviewed.get("summary")),
        )

    print("\n--- 3) validator FAIL -> aborted без apply ---")
    with tempfile.TemporaryDirectory(dir=TMP, prefix="agent_auto_bad_") as tmp_text:
        tmp = Path(tmp_text)
        wt = FakeWorktree(tmp / "worktree")
        code = FakeCode(wt, bad=True)
        agent, _registry = make_agent(tmp, wt, code)
        res = agent.start("generate", "сделай кубик рандомайзер", auto=True)
        aborted = wait_state(agent, res["id"], "aborted")
        ok &= check("state=aborted", aborted.get("state") == "aborted", str(aborted.get("state")))
        ok &= check("apply не вызван", not wt.apply_calls, str(wt.apply_calls))
        ok &= check(
            "abort_reason про валидатор",
            "валидатор" in str(aborted.get("abort_reason")),
            str(aborted.get("abort_reason")),
        )

    print("\n--- 4) лимит auto-обучения -> awaiting_confirm, worker не стартует ---")
    with tempfile.TemporaryDirectory(dir=TMP, prefix="agent_auto_budget_") as tmp_text:
        tmp = Path(tmp_text)
        wt = FakeWorktree(tmp / "worktree")
        code = FakeCode(wt)
        agent, _registry = make_agent(tmp, wt, code, auto_budget=0.0)
        res = agent.start("generate", "сделай кубик рандомайзер", auto=True)
        ok &= check("state=awaiting_confirm", res.get("state") == "awaiting_confirm", str(res.get("state")))
        ok &= check("confirm_required=True", res.get("confirm_required") is True)
        ok &= check("auto=False", res.get("auto") is False)
        ok &= check("worktree не создан", not wt.created)
        ok &= check("OpenCode не вызван", not code.calls, str(code.calls))

    print(f"\nSMOKE_AGENT_AUTO {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

