"""Герметичный смоук авто-обучения безопасным локальным скиллам."""

from __future__ import annotations

import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import patch

import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
TESTS = PROJECT_ROOT / "tests"
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))

import kivi.agent.orchestrator as orchestrator_mod
from kivi.agent.audit import AuditLog
from kivi.agent.orchestrator import AgentConfig, AgentOrchestrator
from kivi.brain.session import Session
from kivi.config import get_settings
from kivi.log import setup_logging
from kivi.skills.llm_planner import parse_response
from kivi.skills.registry import SkillRegistry, get_registry, set_registry
from kivi.skills.validator import validate_generated_skill
from kivi.wake.loop import WakeLoop
from smoke_agent_auto import FakeCode, FakeTests, FakeWorktree, make_skill

TMP = PROJECT_ROOT / "data" / "tmp"
NAME = "dice_roller"


class FakeCapture:
    samplerate = 48000
    block_frames = 1536
    is_running = False

    def read_block(self, timeout: float | None = None) -> None:
        return None

    def stop(self) -> None:
        return None


class FakeVad:
    def reset(self) -> None:
        return None

    def release(self) -> None:
        return None


class FakeRecorder:
    def cancel(self) -> None:
        return None


class LearnPlanner:
    def plan(self, command: str, history: Any = None) -> dict[str, Any]:
        return {
            "skill": None,
            "args": {},
            "missing": [
                {
                    "name": NAME,
                    "capability": NAME,
                    "triggers": ["брось кубик", "кубик рандомайзер"],
                    "description": "Бросок кубика",
                }
            ],
            "source": "test",
            "route": "learn",
            "gap_id": None,
        }


class FakeApi:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def agent_start(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(dict(kwargs))
        return {
            "ok": True,
            "id": "learn1",
            "state": "running",
            "auto": True,
            "confirm_required": False,
        }


def check(label: str, condition: bool, detail: str = "") -> bool:
    print(("OK  " if condition else "X   ") + label + (f" — {detail}" if detail else ""))
    return bool(condition)


def wait_state(agent: AgentOrchestrator, task_id: str, state: str, timeout: float = 5.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        last = agent.status(task_id)
        if (
            isinstance(last, dict)
            and last.get("state") == state
            and (state != "done" or last.get("terminal") is True)
        ):
            return last
        time.sleep(0.05)
    return last


def make_auto_agent(
    tmp: Path,
    wt: FakeWorktree,
    code: FakeCode,
    *,
    tests: Any | None = None,
    budget: float = 5.0,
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
                "auto_learn_max_rub": budget,
                "tasks_file": tmp / "tasks.json",
            }
        ),
        audit=AuditLog(tmp / "audit.jsonl"),
        worktree_factory=lambda _id: wt,
        opencode=code,
        test_runner=tests or FakeTests(),
        registry=registry,
    )
    return agent, registry


class FailTests:
    def __call__(self, root: Any, iteration: int = 0) -> dict[str, Any]:
        return {"ok": False, "output": "FAIL"}


def main() -> int:
    setup_logging()
    TMP.mkdir(parents=True, exist_ok=True)
    ok = True

    print("\n--- 1) route learn -> auto start без шаблонного отказа ---")
    with tempfile.TemporaryDirectory(dir=TMP, prefix="autolearn_loop_") as tmp_text:
        tmp = Path(tmp_text)
        session = Session(db_path=tmp / "session.db", idle_reset_s=10_000)
        think_calls: list[str] = []
        loop = WakeLoop(
            settings=get_settings(),
            router=None,
            capture=FakeCapture(),  # type: ignore[arg-type]
            vad=FakeVad(),  # type: ignore[arg-type]
            recorder=FakeRecorder(),  # type: ignore[arg-type]
            speak_fn=lambda _text: None,
            session=session,
            think_fn=lambda command: think_calls.append(command) or "chat",
        )
        loop.planner = LearnPlanner()  # type: ignore[assignment]
        api = FakeApi()
        loop.api = api
        response, route = loop.handle_command(
            "сделай кубик рандомайзер", source="text", speak=False
        )
        ok &= check("route=learn", route == "learn", route)
        ok &= check("ответ Учусь", "Учусь: dice_roller" in response, response)
        ok &= check("нет шаблонного не умею", "не умею" not in response.lower(), response)
        ok &= check(
            "agent_start auto+scope",
            bool(api.calls)
            and api.calls[-1].get("auto") is True
            and api.calls[-1].get("scope") == "skill"
            and api.calls[-1].get("kind") == "generate",
            str(api.calls[-1] if api.calls else None),
        )
        forwarded = api.calls[-1].get("missing") if api.calls else None
        ok &= check(
            "missing передан в prompt",
            isinstance(forwarded, list)
            and bool(forwarded)
            and forwarded[0].get("name") == NAME
            and bool(forwarded[0].get("triggers")),
            str(forwarded),
        )
        ok &= check("chat-LLM не вызывался", think_calls == [], str(think_calls))

    print("\n--- 2) auto apply + hot_reload + undo ---")
    with tempfile.TemporaryDirectory(dir=TMP, prefix="autolearn_auto_") as tmp_text:
        tmp = Path(tmp_text)
        wt = FakeWorktree(tmp / "worktree")
        code = FakeCode(wt)
        agent, registry = make_auto_agent(tmp, wt, code)
        res = agent.start(
            "generate", "сделай кубик рандомайзер", auto=True, scope="skill"
        )
        done = wait_state(agent, res["id"], "done")
        skill_dir = wt.root / "skills" / "installed" / NAME
        ok &= check("auto=True", res.get("auto") is True)
        ok &= check("apply один раз", len(wt.apply_calls) == 1, str(wt.apply_calls))
        ok &= check("hot_reload=True", done.get("hot_reload") is True, str(done.get("hot_reload")))
        ok &= check("pending_restart=False", done.get("pending_restart") is False)
        ok &= check("registry видит скилл", registry.get(NAME) is not None)
        set_registry(registry)
        ok &= check("set_registry/get_registry", get_registry() is registry)
        with patch.object(orchestrator_mod, "PROJECT_ROOT", wt.root):
            rolled = agent.rollback(res["id"])
        set_registry(None)
        ok &= check("undo state", rolled.get("state") == "rolled_back", str(rolled.get("state")))
        ok &= check("undo удалил папку", not skill_dir.exists(), str(skill_dir))
        ok &= check("undo убрал из реестра", registry.get(NAME) is None)
        planner_mod = __import__("kivi.skills.planner", fromlist=["Planner"])
        found = planner_mod.Planner(registry, gaps=object()).match(
            "сделай кубик рандомайзер"
        )
        ok &= check("планировщик больше не видит скилл", found is None, str(found))
        ok &= check("undo без рестарта", rolled.get("pending_restart") is False)

    print("\n--- 3) validator: subprocess и пересечение триггеров ---")
    with tempfile.TemporaryDirectory(dir=TMP, prefix="autolearn_validator_") as tmp_text:
        tmp = Path(tmp_text)
        skill_dir = make_skill(tmp)
        (skill_dir / "handler.py").write_text(
            "import subprocess\n\ndef handle(ctx, **args):\n    return 'x'\n",
            encoding="utf-8",
        )
        rejected = validate_generated_skill(skill_dir, "брось кубик")
        ok &= check("subprocess отклонён", rejected["ok"] is False)
        ok &= check(
            "причина subprocess",
            any("subprocess" in e for e in rejected["errors"]),
            str(rejected["errors"]),
        )
        (skill_dir / "handler.py").write_text(
            "import random\n\ndef handle(ctx, **args):\n    return f'Выпало {random.randint(1, 6)}'\n",
            encoding="utf-8",
        )

        other = tmp / "skills" / "installed" / "other_skill"
        other.mkdir(parents=True, exist_ok=True)
        manifest = yaml.safe_load((skill_dir / "skill.yaml").read_text(encoding="utf-8"))
        manifest["name"] = "other_skill"
        manifest["triggers"] = ["брось кубик", "кидать кубик", "кубик рандомайзер"]
        (other / "skill.yaml").write_text(
            yaml.safe_dump(manifest, allow_unicode=True, sort_keys=False), encoding="utf-8"
        )
        (other / "handler.py").write_text(
            "def handle(ctx, **args):\n    return 'other'\n", encoding="utf-8"
        )
        registry = SkillRegistry(
            skills_dir=tmp / "skills",
            installed_dir=tmp / "skills" / "installed",
            db_path=tmp / "skills.db",
        )
        registry.scan()
        set_registry(registry)
        overlap = validate_generated_skill(skill_dir, "брось кубик")
        set_registry(None)
        ok &= check("пересечение триггеров отклонено", overlap["ok"] is False)
        ok &= check(
            "причина пересечения",
            any("пересекаются" in e for e in overlap["errors"]),
            str(overlap["errors"]),
        )


    print("\n--- 4) tests FAIL -> aborted без apply ---")
    with tempfile.TemporaryDirectory(dir=TMP, prefix="autolearn_fail_") as tmp_text:
        tmp = Path(tmp_text)
        wt = FakeWorktree(tmp / "worktree")
        code = FakeCode(wt)
        agent, _registry = make_auto_agent(tmp, wt, code, tests=FailTests())
        res = agent.start("generate", "сделай кубик рандомайзер", auto=True)
        failed = wait_state(agent, res["id"], "aborted")
        ok &= check("state=aborted", failed.get("state") == "aborted", str(failed.get("state")))
        ok &= check("apply не вызван", not wt.apply_calls, str(wt.apply_calls))
        ok &= check(
            "честная причина",
            "тесты" in str(failed.get("abort_reason")),
            str(failed.get("abort_reason")),
        )

    print("\n--- 5) est > auto limit -> awaiting_confirm ---")
    with tempfile.TemporaryDirectory(dir=TMP, prefix="autolearn_budget_") as tmp_text:
        tmp = Path(tmp_text)
        wt = FakeWorktree(tmp / "worktree")
        code = FakeCode(wt)
        agent, _registry = make_auto_agent(tmp, wt, code, budget=0.0)
        res = agent.start("generate", "сделай кубик рандомайзер", auto=True)
        ok &= check("state=awaiting_confirm", res.get("state") == "awaiting_confirm", str(res.get("state")))
        ok &= check("confirm_required", res.get("confirm_required") is True)
        ok &= check("auto=False", res.get("auto") is False)
        ok &= check("worktree не создан", not wt.created)
        ok &= check("OpenCode не вызван", not code.calls, str(code.calls))

    print("\n--- 6) llm_planner learn parsing ---")
    payload = {
        "skill_name": None,
        "args": {},
        "route": "learn",
        "confidence": 0.8,
        "missing": [
            {"name": NAME, "triggers": ["брось кубик", "кубик"], "description": "dice"}
        ],
    }
    empty_registry = SkillRegistry(
        skills_dir=TMP / "empty_skills",
        installed_dir=TMP / "empty_installed",
        db_path=TMP / "empty.db",
    )
    parsed = parse_response(__import__("json").dumps(payload), registry=empty_registry)
    ok &= check("parse route learn", parsed is not None and parsed.get("route") == "learn", str(parsed))
    if parsed:
        ok &= check("missing name", parsed["missing"][0].get("name") == NAME, str(parsed["missing"]))

    print(f"\nSMOKE_AUTOLEARN {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

