"""Смоук полного задания OpenCode и метаданных review."""

from __future__ import annotations

import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from kivi.agent.audit import AuditLog
from kivi.agent.orchestrator import AgentConfig, AgentOrchestrator

TMP = PROJECT_ROOT / "data" / "tmp"


class FakeWorktree:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.created = False
        self.removed = False
        self.merge_commit = ""
        self.changes = True

    def create(self) -> "FakeWorktree":
        self.created = True
        self.root.mkdir(parents=True, exist_ok=True)
        return self

    def has_changes(self) -> bool:
        return self.changes

    def diff(self) -> str:
        return "diff"

    def commit(self, message: str) -> str:
        return "commit"

    def apply_paths(self, message: str) -> str:
        self.merge_commit = "apply"
        return "apply"

    def remove(self) -> None:
        self.removed = True


class CaptureCode:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.prompt = ""

    def __call__(self, prompt: str, cwd: str) -> dict[str, Any]:
        self.prompt = prompt
        if self.fail:
            raise RuntimeError("opencode boom")
        return {
            "text": "ok",
            "cost_rub": 0.0,
            "engine": "opencode",
            "model": "build-model",
            "cost_known": False,
        }


class PassingTests:
    def __call__(self, root: Any, iteration: int = 0) -> dict[str, Any]:
        return {"ok": True, "output": "PASS"}


def check(label: str, condition: bool, detail: str = "") -> bool:
    print(("OK  " if condition else "X   ") + label + (f" — {detail}" if detail else ""))
    return bool(condition)


def main() -> int:
    TMP.mkdir(parents=True, exist_ok=True)
    ok = True

    print("\n--- 1) полное задание и review-метаданные ---")
    with tempfile.TemporaryDirectory(dir=TMP, prefix="prompt_agent_") as tmp_text:
        tmp = Path(tmp_text)
        wt = FakeWorktree(tmp / "worktree")
        code = CaptureCode()
        events: list[dict[str, Any]] = []
        agent = AgentOrchestrator(
            AgentConfig({"max_iterations": 1, "tasks_file": tmp / "tasks.json"}),
            audit=AuditLog(tmp / "audit.jsonl"),
            worktree_factory=lambda _id: wt,
            opencode=code,
            test_runner=PassingTests(),
            notify=lambda event, payload: events.append({"event": event, **payload}),
        )
        task = agent.start(
            "generate",
            "сделай кубик рандомайзер",
            mode="B",
            missing=[
                {
                    "name": "dice_roller",
                    "triggers": ["брось кубик", "кубик рандомайзер"],
                    "description": "Бросок кубика",
                }
            ],
        )
        reviewed = agent.confirm(task["id"], True)
        ok &= check("review state", reviewed.get("state") == "review", str(reviewed.get("state")))
        for needle in ("сделай кубик рандомайзер", "dice_roller", "брось кубик", "ЗАДАЧА", "ПРИЁМКА", str(wt.root)):
            ok &= check(f"prompt содержит {needle!r}", needle in code.prompt, code.prompt[:200])
        ok &= check("prompt multiline", "\n" in code.prompt)
        ok &= check("prompt не только id", code.prompt.strip() != task["id"], code.prompt[:80])
        review_events = [e for e in events if e.get("event") == "agent_review"]
        ok &= check("agent_review есть", bool(review_events), str([e.get("review") for e in review_events]))
        ok &= check(
            "agent_review только review",
            all(e.get("review") == "review" for e in review_events),
            str([e.get("review") for e in review_events]),
        )
        ok &= check("engine в review", any(e.get("engine") == "opencode" for e in review_events), str(review_events[-1:]))
        ok &= check("model в review", any(e.get("model") == "build-model" for e in review_events), str(review_events[-1:]))
        ok &= check("cost_known в review", any(e.get("cost_known") is False for e in review_events), str(review_events[-1:]))

    print("\n--- 2) исключение OpenCode -> aborted, без выхода исключения ---")
    with tempfile.TemporaryDirectory(dir=TMP, prefix="prompt_fail_") as tmp_text:
        tmp = Path(tmp_text)
        wt = FakeWorktree(tmp / "worktree")
        wt.changes = False
        code = CaptureCode(fail=True)
        agent = AgentOrchestrator(
            AgentConfig({"max_iterations": 1, "tasks_file": tmp / "tasks.json"}),
            audit=AuditLog(tmp / "audit.jsonl"),
            worktree_factory=lambda _id: wt,
            opencode=code,
            test_runner=PassingTests(),
        )
        task = agent.start("generate", "сделай кубик", missing=[{"name": "dice_roller"}])
        try:
            result = agent.confirm(task["id"], True)
            raised = False
        except Exception as exc:  # noqa: BLE001 - тест проверяет именно отсутствие выхода
            result = {"state": "exception", "error": repr(exc)}
            raised = True
        ok &= check("исключение не вышло", raised is False, str(result))
        ok &= check("aborted", result.get("state") == "aborted", str(result.get("state")))

    print(f"\nSMOKE_AGENT_PROMPT {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
