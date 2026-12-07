"""Живой контракт auto-learn: spec в prompt, engine/model, progress, terminal."""

from __future__ import annotations

import json
import sys
import time
import uuid
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from kivi.agent.audit import AuditLog
from kivi.agent.orchestrator import AgentConfig, AgentOrchestrator

TMP = PROJECT_ROOT / "data" / "tmp"
APP_JS = PROJECT_ROOT / "app" / "renderer" / "app.js"


class FakeWorktree:
    def __init__(self, root: Path, *, changes: bool = True) -> None:
        self.root = root
        self.base_sha = "base-live"
        self.created = False
        self.changes = changes
        self.merge_commit = ""
        self.status: list[str] = []
        self.apply_calls: list[str] = []

    def create(self) -> "FakeWorktree":
        self.created = True
        self.root.mkdir(parents=True, exist_ok=True)
        return self

    def has_changes(self) -> bool:
        return self.changes

    def status_paths(self) -> list[str]:
        return list(self.status)

    def diff(self) -> str:
        return "+ generated skill"

    def commit(self, message: str) -> str:
        return "worktree-sha"

    def apply_paths(self, message: str) -> str:
        self.apply_calls.append(message)
        self.merge_commit = "apply-sha"
        return self.merge_commit

    def remove(self) -> None:
        self.created = False


class FakeCode:
    def __init__(self, *, fail: bool = False, **result: Any) -> None:
        self.fail = fail
        self.result = result
        self.prompts: list[str] = []

    def __call__(self, prompt: str, cwd: str) -> dict[str, Any]:
        self.prompts.append(prompt)
        if self.fail:
            raise RuntimeError("opencode live contract boom")
        return dict(self.result)


class FakeTests:
    def __call__(self, root: Any, iteration: int = 0) -> dict[str, Any]:
        return {"ok": True, "output": "PASS"}


def check(label: str, condition: bool, detail: str = "") -> bool:
    print(("OK  " if condition else "X   ") + label + (f" — {detail}" if detail else ""))
    return bool(condition)


def wait_task(
    agent: AgentOrchestrator, task_id: str, *, timeout: float = 3.0
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        value = agent.status(task_id)
        if isinstance(value, dict):
            last = value
            if value.get("terminal") is True:
                return value
        time.sleep(0.02)
    return last


def make_agent(
    tmp: Path,
    *,
    worktree: FakeWorktree,
    code: FakeCode,
    events: list[dict[str, Any]],
    tasks_file: Path | None = None,
) -> AgentOrchestrator:
    return AgentOrchestrator(
        AgentConfig(
            {
                "max_iterations": 1,
                "max_task_rub": 5.0,
                "auto_learn_max_rub": 5.0,
                "worktree_dir": tmp / "agent_work",
                "prompts_dir": tmp / "prompts",
                "tasks_file": tasks_file or (tmp / "tasks.json"),
                "usage_db": tmp / "usage.db",
            }
        ),
        audit=AuditLog(tmp / "audit.jsonl"),
        worktree_factory=lambda _id: worktree,
        opencode=code,
        test_runner=FakeTests(),
        notify=lambda event, payload: events.append({"event": event, **payload}),
    )


def main() -> int:
    TMP.mkdir(parents=True, exist_ok=True)
    ok = True
    token = uuid.uuid4().hex[:8]
    base = TMP / f"live_contract_{token}"
    spec = {
        "name": "dice_roller",
        "triggers": ["брось кубик", "кубик рандомайзер"],
        "description": "Бросок кубика",
    }

    print("\n--- 1) auto prompt: spec, инструменты, сохранение, progress без review ---")
    auto_tmp = base / "auto"
    auto_tmp.mkdir(parents=True, exist_ok=True)
    wt = FakeWorktree(auto_tmp / "wt", changes=False)
    code = FakeCode(fail=True)
    events: list[dict[str, Any]] = []
    agent = make_agent(auto_tmp, worktree=wt, code=code, events=events)
    task = agent.start(
        "generate",
        "сделай кубик рандомайзер",
        auto=True,
        scope="skill",
        missing=[spec],
    )
    final = wait_task(agent, str(task.get("id")))
    prompt_path = Path(str(final.get("prompt_path") or ""))
    prompt = prompt_path.read_text(encoding="utf-8") if prompt_path.exists() else ""
    ok &= check("auto создал prompt", prompt_path.exists(), str(prompt_path))
    ok &= check(
        "prompt содержит spec",
        all(value in prompt for value in ("dice_roller", "брось кубик", "Бросок кубика")),
        prompt[:300],
    )
    ok &= check(
        "prompt требует инструменты, не diff, без вопросов, тесты",
        all(
            value.lower() in prompt.lower()
            for value in (
                "создай файлы",
                "не выводи diff",
                "не задавай уточняющих вопросов",
                "запусти тесты скилла",
            )
        ),
        prompt[:500],
    )
    ok &= check(
        "auto_start не эмитит agent_review",
        not any(event.get("event") == "agent_review" for event in events),
        str([event.get("event") for event in events]),
    )
    ok &= check(
        "auto_start эмитит agent_progress",
        any(event.get("event") == "agent_progress" for event in events),
        str([event.get("event") for event in events]),
    )
    ok &= check("auto aborted terminal=True", final.get("terminal") is True, str(final))

    print("\n--- 2) engine/model/cost_known из OpenCode-контракта ---")
    review_tmp = base / "review"
    review_tmp.mkdir(parents=True, exist_ok=True)
    review_wt = FakeWorktree(review_tmp / "wt", changes=True)
    review_code = FakeCode(
        text="ok",
        stdout="> build · live-model\nok",
        stderr="",
        cost_rub=0.0,
        engine="opencode",
        model="live-model",
        cost_known=False,
    )
    review_events: list[dict[str, Any]] = []
    review_agent = make_agent(
        review_tmp, worktree=review_wt, code=review_code, events=review_events
    )
    review_task = review_agent.start(
        "generate", "сделай кубик рандомайзер", mode="B", missing=[spec]
    )
    reviewed = review_agent.confirm(str(review_task["id"]), True)
    ok &= check("review state", reviewed.get("state") == "review", str(reviewed.get("state")))
    ok &= check("engine=opencode", reviewed.get("engine") == "opencode", str(reviewed.get("engine")))
    ok &= check("model непустой", bool(str(reviewed.get("model") or "").strip()), str(reviewed.get("model")))
    ok &= check("cost_known=False", reviewed.get("cost_known") is False, str(reviewed.get("cost_known")))
    review_payloads = [event for event in review_events if event.get("event") == "agent_review"]
    ok &= check(
        "review payload с engine/model/cost",
        bool(review_payloads)
        and review_payloads[-1].get("engine") == "opencode"
        and bool(str(review_payloads[-1].get("model") or "").strip())
        and review_payloads[-1].get("cost_known") is False,
        str(review_payloads[-1:]),
    )


    print("\n--- 3) terminal и нормализация старых задач ---")
    old_tmp = base / "old"
    old_tmp.mkdir(parents=True, exist_ok=True)
    old_tasks = old_tmp / "tasks.json"
    old_tasks.write_text(
        json.dumps(
            {
                "tasks": [
                    {"id": "old-running", "state": "running", "topic": "old"},
                    {"id": "old-done", "state": "done", "topic": "done"},
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    old_wt = FakeWorktree(old_tmp / "wt")
    old_agent = make_agent(
        old_tmp, worktree=old_wt, code=FakeCode(), events=[], tasks_file=old_tasks
    )
    interrupted = old_agent.status("old-running")
    old_done = old_agent.status("old-done")
    ok &= check("interrupted state=aborted", interrupted.get("state") == "aborted", str(interrupted))
    ok &= check("interrupted terminal=True", interrupted.get("terminal") is True, str(interrupted))
    ok &= check(
        "interrupted понятный abort_reason",
        interrupted.get("abort_reason") == "interrupted: приложение остановлено",
        str(interrupted.get("abort_reason")),
    )
    ok &= check("старая done нормализована terminal=True", old_done.get("terminal") is True, str(old_done))

    print("\n--- 4) app.js фильтрует review-состояния ---")
    app_js = APP_JS.read_text(encoding="utf-8") if APP_JS.exists() else ""
    ok &= check("есть REVIEW_STATES", "REVIEW_STATES" in app_js)
    ok &= check("в фильтре auto_blocked", "auto_blocked" in app_js)
    ok &= check("есть agent_progress", "agent_progress" in app_js)
    ok &= check("review-блок проверяет REVIEW_STATES", "!REVIEW_STATES.has" in app_js)

    print(f"\nSMOKE_AGENT_LIVE_CONTRACT {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

