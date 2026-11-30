"""Смоук исправлений мета-агента: base_sha, allowed diff, gate, apply, watchdog."""

from __future__ import annotations

import json
import subprocess
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from kivi.agent import AgentConfig, AgentOrchestrator, AuditLog, Worktree
from kivi.agent.worktree import ALLOWED_PATHS
from kivi.log import setup_logging

TMP = PROJECT_ROOT / "data" / "tmp"
APP = PROJECT_ROOT / "app" / "renderer" / "app.js"


def check(label: str, condition: bool, detail: str = "") -> bool:
    print(("OK  " if condition else "X   ") + label + (f" — {detail}" if detail else ""))
    return bool(condition)


class FakeGit:
    def __init__(self) -> None:
        self.calls: list[tuple[tuple[str, ...], str]] = []
        self.rev_parses = 0

    def __call__(self, args: list[str], cwd: str) -> Any:
        self.calls.append((tuple(args), cwd))
        if args[:2] == ["rev-parse", "HEAD"]:
            self.rev_parses += 1
            stdout = "base-sha-123\n" if self.rev_parses == 1 else "sha-result\n"
            return SimpleNamespace(returncode=0, stdout=stdout, stderr="")
        if args and args[0] == "diff":
            return SimpleNamespace(
                returncode=0,
                stdout="diff --git a/kivi/new.py b/kivi/new.py\n+code\n",
                stderr="",
            )
        if args and args[0] == "status":
            return SimpleNamespace(
                returncode=0,
                stdout="?? kivi/new.py\n?? memory/hack.md\n?? data/hack.json\n",
                stderr="",
            )
        return SimpleNamespace(returncode=0, stdout="sha-result\n", stderr="")


class FakeWorktree:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.base_sha = "base-sha-123"
        self.created = False
        self.removed = False
        self.changes = True
        self.apply_error = False
        self.diff_text = "diff --git a/kivi/new.py b/kivi/new.py\n+code\n"
        self.apply_calls: list[str] = []
        self.merge_calls: list[str] = []
        self.commit_calls: list[str] = []
        self.reverted = False
        self.merge_commit = ""

    def create(self) -> "FakeWorktree":
        self.created = True
        self.root.mkdir(parents=True, exist_ok=True)
        return self

    def has_changes(self) -> bool:
        return self.changes

    def diff(self) -> str:
        return self.diff_text

    def commit(self, message: str) -> str:
        self.commit_calls.append(message)
        return "worktree-commit"

    def apply_paths(self, message: str) -> str:
        if self.apply_error:
            raise RuntimeError("checkout failed")
        self.apply_calls.append(message)
        self.merge_commit = "apply-sha"
        return self.merge_commit

    def merge(self, message: str) -> str:
        self.merge_calls.append(message)
        return "merge-sha"

    def revert_merge(self) -> None:
        self.reverted = True

    def remove(self) -> None:
        self.removed = True
        self.created = False


class FakeCode:
    def __init__(self, wt: FakeWorktree, *, cost: float = 0.1) -> None:
        self.wt = wt
        self.cost = cost
        self.calls: list[str] = []

    def __call__(self, prompt: str, cwd: str) -> dict[str, Any]:
        self.calls.append(str(cwd))
        return {
            "text": "opencode stdout",
            "stdout": "opencode stdout",
            "stderr": "opencode stderr",
            "cost_rub": self.cost,
        }


class FakeTests:
    def __init__(self, results: list[bool]) -> None:
        self.results = list(results)
        self.calls = 0

    def __call__(self, root: Any, iteration: int = 0) -> dict[str, Any]:
        self.calls += 1
        ok = bool(self.results.pop(0)) if self.results else False
        return {"ok": ok, "output": f"attempt {self.calls}: {'PASS' if ok else 'FAIL'}"}


def make_agent(
    *,
    tmp: Path,
    wt: FakeWorktree | None = None,
    code: FakeCode | None = None,
    tests: FakeTests | None = None,
    task_timeout_s: float = 240.0,
) -> tuple[AgentOrchestrator, FakeWorktree, FakeCode, FakeTests, list[dict[str, Any]]]:
    wt = wt or FakeWorktree(tmp / f"wt_{uuid.uuid4().hex[:6]}")
    fake_code = code or FakeCode(wt)
    fake_tests = tests or FakeTests([True])
    events: list[dict[str, Any]] = []

    def notify(event: str, payload: dict[str, Any]) -> None:
        events.append({"event": event, **(payload or {})})

    agent = AgentOrchestrator(
        AgentConfig(
            {
                "max_iterations": 3,
                "max_task_rub": 5.0,
                "confirm_above_rub": 0.3,
                "tasks_file": tmp / f"tasks_{uuid.uuid4().hex[:6]}.json",
                "task_timeout_s": task_timeout_s,
            }
        ),
        audit=AuditLog(tmp / f"audit2_{uuid.uuid4().hex[:6]}.jsonl"),
        worktree_factory=lambda _id: wt,
        opencode=fake_code,
        test_runner=fake_tests,
        notify=notify,
    )
    return agent, wt, fake_code, fake_tests, events


def main() -> int:
    setup_logging()
    TMP.mkdir(parents=True, exist_ok=True)
    ok = True

    print("\n--- 1) worktree: base_sha, allowed diff, apply only allowed paths ---")
    root = PROJECT_ROOT / "data" / "agent_work" / f"agent2_{uuid.uuid4().hex[:8]}"
    fake_git = FakeGit()
    wt = Worktree(
        f"agent2_{uuid.uuid4().hex[:8]}",
        repo=PROJECT_ROOT,
        root=root,
        run_git=fake_git,
    )
    wt.create()
    (root / "kivi").mkdir(parents=True, exist_ok=True)
    (root / "kivi" / "new.py").write_text("print('new')\n", encoding="utf-8")
    (root / "memory").mkdir(parents=True, exist_ok=True)
    (root / "memory" / "hack.md").write_text("secret\n", encoding="utf-8")
    diff = wt.diff()
    diff_calls = [args for args, _cwd in fake_git.calls if args and args[0] == "diff"]
    ok &= check("base_sha зафиксирован", wt.base_sha == "base-sha-123", wt.base_sha)
    ok &= check(
        "diff вызван от base_sha и allowed paths",
        bool(diff_calls) and diff_calls[-1][1] == wt.base_sha
        and all(path in diff_calls[-1] for path in ALLOWED_PATHS),
        str(diff_calls),
    )
    ok &= check("diff содержит kivi", "diff --git a/kivi/new.py" in diff)
    ok &= check("diff НЕ содержит memory/data", "memory/hack" not in diff and "data/hack" not in diff)
    apply_sha = wt.apply_paths("apply")
    checkout = [args for args, _cwd in fake_git.calls if args and args[0] == "checkout"]
    ok &= check(
        "apply checkout только allowed paths",
        bool(checkout) and all(path in checkout[-1] for path in ALLOWED_PATHS)
        and "memory" not in checkout[-1] and "data" not in checkout[-1],
        str(checkout[-1] if checkout else []),
    )
    ok &= check("apply коммит только allowed paths", apply_sha == "sha-result\n".strip())

    print("\n--- 2) OpenCode без изменений -> fix-loop -> aborted, review не открыт ---")
    nochange_wt = FakeWorktree(TMP / "nochange_wt")
    nochange_wt.changes = False
    agent2, _wt2, code2, tests2, events2 = make_agent(
        tmp=TMP, wt=nochange_wt, code=FakeCode(nochange_wt), tests=FakeTests([True])
    )
    t2 = agent2.start("feature", "ничего не делать", mode="B")
    result2 = agent2.confirm(t2["id"], True)
    ok &= check("4 попытки OpenCode", len(code2.calls) == 4, str(len(code2.calls)))
    ok &= check("тесты не запускались", tests2.calls == 0, str(tests2.calls))
    ok &= check("state aborted", result2.get("state") == "aborted", str(result2.get("state")))
    ok &= check("review не открыт", not any(
        e.get("event") == "agent_review" and e.get("review") == "review" for e in events2
    ))
    ok &= check(
        "reason OpenCode без изменений",
        "OpenCode не дал изменений" in str(result2.get("abort_reason")),
        str(result2.get("abort_reason")),
    )

    print("\n--- 3) тесты FAIL -> aborted без review; tests_ok=false ---")
    fail_wt = FakeWorktree(TMP / "fail_wt")
    agent3, _wt3, code3, tests3, events3 = make_agent(
        tmp=TMP, wt=fail_wt, tests=FakeTests([False, False, False, False])
    )
    t3 = agent3.start("fix", "сломанный тест", mode="B")
    result3 = agent3.confirm(t3["id"], True)
    ok &= check("4 тестовых попытки", tests3.calls == 4, str(tests3.calls))
    ok &= check("state aborted", result3.get("state") == "aborted")
    ok &= check("tests_ok=false в payload", result3.get("tests_ok") is False, str(result3.get("tests_ok")))
    ok &= check("apply не вызывался", not fail_wt.apply_calls)
    ok &= check("review не открыт", not any(
        e.get("event") == "agent_review" and e.get("review") == "review" for e in events3
    ))
    app_js = APP.read_text(encoding="utf-8")
    ok &= check("UI apply disabled при tests_ok=false", "confirm.disabled = applyBlocked" in app_js)


    print("\n--- 4) apply error -> aborted, ядро живо ---")
    apply_wt = FakeWorktree(TMP / "apply_wt")
    apply_wt.apply_error = True
    agent4, _wt4, code4, tests4, _events4 = make_agent(
        tmp=TMP, wt=apply_wt, tests=FakeTests([True])
    )
    t4 = agent4.start("feature", "apply сломан", mode="B")
    reviewed4 = agent4.confirm(t4["id"], True)
    ok &= check("до apply review", reviewed4.get("state") == "review")
    applied4 = agent4.confirm(t4["id"], True)
    ok &= check("apply error -> aborted", applied4.get("state") == "aborted")
    ok &= check("pending_restart не выставлен", not applied4.get("pending_restart"))
    ok &= check("ошибка apply в отчёте", "checkout failed" in str(applied4.get("error")))
    ok &= check("merge всей ветки не вызван", not apply_wt.merge_calls)

    print("\n--- 5) watchdog и interrupted при рестарте ---")
    timeout_wt = FakeWorktree(TMP / "timeout_wt")
    agent5, _wt5, _code5, _tests5, _events5 = make_agent(
        tmp=TMP, wt=timeout_wt, task_timeout_s=0.01
    )
    t5 = agent5.start("feature", "зависшая задача", mode="B")
    task5 = agent5._tasks[t5["id"]]
    task5["state"] = "running"
    task5["state_started_ts"] = time.time() - 10.0
    aborted = agent5.check_watchdogs()
    ok &= check("watchdog сработал", aborted == 1, str(aborted))
    status5 = agent5.status(t5["id"])
    ok &= check(
        "timeout -> aborted",
        status5.get("state") == "aborted" and "timeout" in str(status5.get("abort_reason")),
        str(status5.get("abort_reason")),
    )
    tasks_file = agent5.config.tasks_file
    payload = json.loads(tasks_file.read_text(encoding="utf-8"))
    ok &= check("задача персистится", any(x.get("id") == t5["id"] for x in payload["tasks"]))

    restart_file = TMP / f"agent_tasks_restart_{uuid.uuid4().hex[:6]}.json"
    restart_file.write_text(json.dumps({"tasks": [
        {"id": "stuck1", "state": "running", "topic": "stuck", "mode": "B",
         "kind": "feature", "tests_ok": False}
    ]}), encoding="utf-8")
    agent6 = AgentOrchestrator(
        AgentConfig({"tasks_file": restart_file}),
        audit=AuditLog(TMP / f"restart_audit_{uuid.uuid4().hex[:6]}.jsonl"),
    )
    restored = agent6.status("stuck1")
    ok &= check(
        "interrupted running -> aborted",
        restored.get("state") == "aborted" and "interrupted" in str(restored.get("abort_reason")),
        str(restored),
    )

    print("\n--- 6) успешный B: review -> confirm -> apply -> restart ---")
    success_wt = FakeWorktree(TMP / "success_wt")
    agent7, wt7, code7, tests7, events7 = make_agent(
        tmp=TMP, wt=success_wt, code=FakeCode(success_wt), tests=FakeTests([True])
    )
    t7 = agent7.start("feature", "сделай скилл кубик", mode="B")
    reviewed7 = agent7.confirm(t7["id"], True)
    ok &= check(
        "успешный review + tests_ok",
        reviewed7.get("state") == "review" and reviewed7.get("tests_ok") is True,
        str(reviewed7.get("state")),
    )
    ok &= check("diff — код", "diff --git" in str(reviewed7.get("diff")))
    ok &= check("OpenCode stdout в payload", "opencode stdout" in json.dumps(reviewed7))
    applied7 = agent7.confirm(t7["id"], True)
    ok &= check("apply -> done", applied7.get("state") == "done")
    ok &= check("pending_restart только после apply", applied7.get("pending_restart") is True)
    ok &= check("apply_paths вызван один раз", len(success_wt.apply_calls) == 1)
    ok &= check("merge всей ветки не вызван", not success_wt.merge_calls)
    ok &= check("в review есть tests_ok", any(
        e.get("event") == "agent_review" and e.get("tests_ok") is True for e in events7
    ))
    final_payload = json.loads(agent7.config.tasks_file.read_text(encoding="utf-8"))
    ok &= check(
        "done персистится",
        any(x.get("id") == t7["id"] and x.get("state") == "done" for x in final_payload["tasks"]),
    )

    print(f"\nSMOKE_AGENT2 {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

