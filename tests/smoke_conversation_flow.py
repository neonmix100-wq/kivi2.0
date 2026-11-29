"""Смоук контекстной маршрутизации: chat вместо скриптов.

Запуск:
    python tests/smoke_conversation_flow.py
"""

from __future__ import annotations

import json
import sys
import uuid
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from kivi.brain.session import Session
from kivi.config import get_settings
from kivi.log import setup_logging
from kivi.skills.gaps import GapLog
from kivi.skills.llm_planner import PLANNER_MAX_TOKENS
from kivi.skills.planner import Planner
from kivi.skills.registry import SkillRegistry
from kivi.wake.loop import WakeLoop

TMP = PROJECT_ROOT / "data" / "tmp"


def check(label: str, condition: bool, detail: str = "") -> bool:
    print(("OK  " if condition else "X   ") + label + (f" — {detail}" if detail else ""))
    return bool(condition)


class FlowRouter:
    """Мок Router: планировщик и chat; записывает max_tokens и промпты."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.planner_mode = "normal"

    def complete(self, messages: Any, task_type: str = "chat", **kwargs: Any) -> dict:
        system = str(messages[0].get("content") or "")
        user = str(messages[-1].get("content") or "")
        self.calls.append(
            {
                "task_type": task_type,
                "system": system,
                "user": user,
                "max_tokens": kwargs.get("max_tokens"),
            }
        )
        if "Ты — планировщик умений Киви" in system:
            return {"text": self._plan(user), "cost_rub": 0.0}
        if "не повторяй предыдущий ответ" in system.lower():
            return {"text": "Признаю повтор и отвечаю иначе: по существу.", "cost_rub": 0.0}
        return {"text": f"Живой ответ на: {user[:60]}", "cost_rub": 0.0}

    def _plan(self, user: str) -> str:
        if self.planner_mode == "empty":
            return ""
        lower = user.lower()
        if len(user) > 200 or "озвуч" in lower or "личност" in lower:
            return json.dumps(
                {
                    "skill_name": None,
                    "args": {},
                    "route": "action_gap",
                    "confidence": 0.9,
                    "missing": [{"capability": "поменять озвучку", "why": "нет инструмента"}],
                },
                ensure_ascii=False,
            )
        if "битый json" in lower or "абракадабра" in lower:
            return "это не JSON"
        if (
            "почему не можешь" in lower
            or "заладила" in lower
            or "мешает" in lower
            or "помнишь" in lower
        ):
            return json.dumps(
                {
                    "skill_name": "capabilities",
                    "args": {},
                    "route": "skill",
                    "confidence": 0.9,
                    "missing": [],
                },
                ensure_ascii=False,
            )
        return json.dumps(
            {
                "skill_name": None,
                "args": {},
                "route": "chat",
                "confidence": 0.8,
                "missing": [],
            },
            ensure_ascii=False,
        )


class FakeCapture:
    samplerate = 48000
    block_frames = 1536
    is_running = False

    def read_block(self, timeout: float | None = None) -> None:
        return None

    def stop(self) -> None:
        return None


class FakeVad:
    clock_offset = 0.0

    def reset(self) -> None:
        return None

    def set_input_samplerate(self, samplerate: int) -> None:
        return None

    def feed_block(self, block: Any) -> list[Any]:
        return []

    def release(self) -> None:
        return None


class FakeRecorder:
    is_recording = False

    def cancel(self) -> None:
        return None

    def set_input_samplerate(self, samplerate: int) -> None:
        return None


def main() -> int:
    setup_logging()
    TMP.mkdir(parents=True, exist_ok=True)
    token = uuid.uuid4().hex[:8]
    registry = SkillRegistry(
        skills_dir=PROJECT_ROOT / "skills",
        installed_dir=TMP / f"conversation_installed_{token}",
        db_path=TMP / f"conversation_skills_{token}.db",
    )
    registry.scan()
    gaps = GapLog(TMP / f"conversation_gaps_{token}.db")
    session = Session(db_path=TMP / f"conversation_{token}.db", idle_reset_s=3600)
    router = FlowRouter()
    settings = get_settings()
    loop = WakeLoop(
        settings=settings,
        router=router,  # type: ignore[arg-type]
        capture=FakeCapture(),  # type: ignore[arg-type]
        vad=FakeVad(),  # type: ignore[arg-type]
        recorder=FakeRecorder(),  # type: ignore[arg-type]
        speak_fn=lambda text: None,
        session=session,
    )
    loop.skills = registry
    loop.gaps = gaps
    loop.planner = Planner(registry=registry, router=router, gaps=gaps)  # type: ignore[arg-type]
    loop.memory_enabled = False

    results: list[bool] = []
    long_text = " ".join(["Я хочу поговорить о моей озвучке и личности"] * 40)
    response, route = loop.handle_command(long_text, source="text", speak=False)
    results.append(check("длинная мета -> chat", route == "chat", route))
    results.append(check("длинная мета не action_gap", route != "action_gap", route))
    results.append(check("длинная мета -> живой ответ", bool(response), response))
    text_chat = next(
        (
            call
            for call in reversed(router.calls)
            if call["task_type"] == "chat" and call["user"] == long_text
        ),
        None,
    )
    results.append(
        check(
            "source=text -> chat max_tokens=900",
            text_chat is not None and text_chat["max_tokens"] == 900,
            str(text_chat["max_tokens"] if text_chat else None),
        )
    )

    voice_response, voice_route = loop.handle_command(
        "коротко о себе", source="voice", speak=False
    )
    voice_chat = next(
        (
            call
            for call in reversed(router.calls)
            if call["task_type"] == "chat" and call["user"] == "коротко о себе"
        ),
        None,
    )
    results.append(check("голосовой chat отвечен", bool(voice_response), voice_response))
    results.append(
        check(
            "source=voice -> chat max_tokens=400",
            voice_chat is not None and voice_chat["max_tokens"] == 400,
            str(voice_chat["max_tokens"] if voice_chat else None),
        )
    )

    response, route = loop.handle_command(
        "абракадабра без смысла", source="text", speak=False
    )
    results.append(check("parse_error -> chat", route == "chat", route))
    results.append(check("parse_error не action_gap", route != "action_gap", route))

    router.planner_mode = "empty"
    response, route = loop.handle_command(
        "пустой ответ планировщика", source="text", speak=False
    )
    router.planner_mode = "normal"
    results.append(check("пустой JSON -> chat", route == "chat", route))
    results.append(check("пустой JSON не action_gap", route != "action_gap", route))

    response, route = loop.handle_command(
        "почему не можешь?", source="text", speak=False
    )
    results.append(check("почему не можешь -> chat", route == "chat", route))
    results.append(
        check(
            "ответ не манифест capabilities",
            "Сейчас умею" not in response and "Интернет и поиск у меня есть" not in response,
            response,
        )
    )

    response, route = loop.handle_command(
        "что тебе мешает исправить?", source="text", speak=False
    )
    results.append(check("что мешает исправить -> chat", route == "chat", route))
    results.append(
        check(
            "что мешает: не манифест",
            "Сейчас умею" not in response,
            response,
        )
    )

    response, route = loop.handle_command(
        "ты помнишь о чем мы говорили?", source="text", speak=False
    )
    results.append(check("ты помнишь -> chat", route == "chat", route))
    results.append(
        check("ты помнишь: не манифест", "Сейчас умею" not in response, response)
    )

    response, route = loop.handle_command(
        "да что ты заладила скриптами", source="text", speak=False
    )
    results.append(check("жалоба на скрипты -> chat", route == "chat", route))
    results.append(
        check(
            "жалоба на скрипты не capabilities",
            "Сейчас умею" not in response,
            response,
        )
    )

    response, route = loop.handle_command("что ты умеешь?", source="text", speak=False)
    results.append(check("точный список -> capabilities", route == "skill", route))
    results.append(check("список умений отвечен", "умею" in response.lower(), response))

    repeat_command = "ну и что дальше"
    first, first_route = loop.handle_command(repeat_command, source="text", speak=False)
    second, second_route = loop.handle_command(repeat_command, source="text", speak=False)
    third, third_route = loop.handle_command(repeat_command, source="text", speak=False)
    results.append(
        check("первые два ответа одинаковы", first == second, f"{first!r} / {second!r}")
    )
    results.append(
        check(
            "третий повтор -> chat-переответ",
            third_route == "chat" and third != first,
            f"route={third_route}, {third!r}",
        )
    )
    guard_call = next(
        (
            call
            for call in reversed(router.calls)
            if "не повторяй предыдущий ответ" in call["system"].lower()
        ),
        None,
    )
    results.append(check("guard-инструкция ушла в chat", guard_call is not None))

    print("\n--- planner: max_tokens=512 и вход 600 ---")
    probe_router = FlowRouter()
    probe_planner = Planner(
        registry=registry,
        router=probe_router,  # type: ignore[arg-type]
        gaps=GapLog(TMP / f"conversation_probe_{token}.db"),
    )
    probe_command = "Поговорим о личности и озвучке. " + "слово " * 300
    probe_plan = probe_planner.plan(probe_command)
    planner_calls = [
        call for call in probe_router.calls if call["task_type"] == "intent"
    ]
    results.append(check("planner вызван", bool(planner_calls)))
    results.append(
        check(
            "planner max_tokens=512",
            bool(planner_calls) and planner_calls[-1]["max_tokens"] == PLANNER_MAX_TOKENS,
            str(planner_calls[-1]["max_tokens"] if planner_calls else None),
        )
    )
    results.append(
        check(
            "вход planner обрезан до 600",
            bool(planner_calls) and len(planner_calls[-1]["user"]) <= 600,
            str(len(planner_calls[-1]["user"]) if planner_calls else None),
        )
    )
    results.append(
        check(
            "длинный probe не action_gap",
            probe_plan.get("route") == "chat",
            str(probe_plan),
        )
    )

    failed = results.count(False)
    print(
        f"\nSMOKE_CONVERSATION_FLOW {'PASS' if failed == 0 else 'FAIL'} "
        f"({len(results) - failed}/{len(results)})"
    )
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())

