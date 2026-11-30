"""Смоук входа в агента из чата/голоса и запрета фантомных действий."""

from __future__ import annotations

import sys
import uuid
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from kivi.brain.persona import PERSONA_PROMPT
from kivi.brain.session import Session
from kivi.config import get_settings
from kivi.log import setup_logging
from kivi.wake.loop import WakeLoop

TMP = PROJECT_ROOT / "data" / "tmp"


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


class FakePlanner:
    def plan(self, command: str, history: Any = None) -> dict[str, Any]:
        return {
            "skill": None,
            "args": {},
            "missing": [],
            "source": "test",
            "route": "chat",
            "gap_id": None,
        }


class FakeApi:
    def __init__(self, result: dict[str, Any]) -> None:
        self.result = result
        self.calls: list[dict[str, Any]] = []
        self.turns: list[dict[str, Any]] = []

    def agent_start(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(dict(kwargs))
        return dict(self.result)

    def broadcast(self, payload: dict[str, Any]) -> None:
        if payload.get("event") == "turn":
            self.turns.append(payload)


def check(label: str, condition: bool, detail: str = "") -> bool:
    print(("OK  " if condition else "X   ") + label + (f" — {detail}" if detail else ""))
    return bool(condition)


def make_loop(
    *,
    result: dict[str, Any] | None = None,
    think_responses: list[str] | None = None,
    api_missing: bool = False,
) -> tuple[WakeLoop, FakeApi | None, list[str], list[str]]:
    token = uuid.uuid4().hex
    session = Session(db_path=TMP / f"chat_agent_{token}.db", idle_reset_s=10_000)
    spoken: list[str] = []
    think_calls: list[str] = []
    responses = list(think_responses or [])

    def think(command: str) -> str:
        think_calls.append(command)
        return responses.pop(0) if responses else f"Ответ на {command}"

    loop = WakeLoop(
        settings=get_settings(),
        router=None,
        capture=FakeCapture(),  # type: ignore[arg-type]
        vad=FakeVad(),  # type: ignore[arg-type]
        recorder=FakeRecorder(),  # type: ignore[arg-type]
        speak_fn=lambda text: spoken.append(text),
        session=session,
        think_fn=think,
    )
    loop.planner = FakePlanner()  # type: ignore[assignment]
    api = None if api_missing else FakeApi(result or {})
    if api is not None:
        loop.api = api
    else:
        loop.api = object()
    return loop, api, spoken, think_calls


def main() -> int:
    setup_logging()
    TMP.mkdir(parents=True, exist_ok=True)
    ok = True

    print("\n--- 1) научись -> задача агенту, awaiting_confirm ---")
    loop, api, _spoken, _think = make_loop(
        result={
            "ok": True,
            "id": "a1",
            "state": "awaiting_confirm",
            "cost_known": False,
            "est_rub": 0.85,
        }
    )
    response, route = loop.handle_command(
        "научись бросать кубик", source="text", speak=False
    )
    ok &= check("route=agent", route == "agent", route)
    ok &= check(
        "agent_start вызван с generate/text/B",
        bool(api and api.calls)
        and api.calls[-1].get("kind") == "generate"
        and api.calls[-1].get("topic") == "научись бросать кубик"
        and api.calls[-1].get("mode") == "B"
        and api.calls[-1].get("source") == "text",
        str(api.calls[-1] if api and api.calls else None),
    )
    for needle in ("Создала задачу агенту", "Ждёт подтверждения"):
        ok &= check(f"ответ содержит {needle!r}", needle in response, response)
    ok &= check(
        "ответ содержит 'Ничего не выполнено'",
        "ничего не выполнено" in response.lower(),
        response,
    )
    for bad in ("научилась", "создала скилл", "готово"):
        ok &= check(f"ответ НЕ содержит {bad!r}", bad not in response.lower(), response)

    print("\n--- 2) cost_known=False не показывает оценку ---")
    loop2, _api2, _spoken2, _think2 = make_loop(
        result={
            "ok": True,
            "id": "a2",
            "state": "awaiting_confirm",
            "cost_known": False,
            "est_rub": 0.85,
        }
    )
    response2, _route2 = loop2.handle_command(
        "создай навык бросать кубик", source="text", speak=False
    )
    ok &= check("стоимость неизвестна", "неизвестна" in response2 or "не сообщает" in response2, response2)
    ok &= check("0.85 не показана", "0.85" not in response2, response2)

    print("\n--- 3) cost_known=True показывает оценку ---")
    loop3, _api3, _spoken3, _think3 = make_loop(
        result={
            "ok": True,
            "id": "a3",
            "state": "awaiting_confirm",
            "cost_known": True,
            "est_rub": 0.85,
        }
    )
    response3, _route3 = loop3.handle_command(
        "создай умение бросать кубик", source="text", speak=False
    )
    ok &= check("0.85 показана", "0.85" in response3, response3)

    print("\n--- 4) agent_start ошибка -> честный ответ ---")
    loop4, _api4, _spoken4, _think4 = make_loop(
        result={"ok": False, "error": "бюджет"}
    )
    response4, route4 = loop4.handle_command(
        "научись бросать кубик", source="text", speak=False
    )
    ok &= check("route=agent", route4 == "agent", route4)
    ok &= check("ответ ошибки", "Не смогла создать задачу" in response4, response4)
    ok &= check("причина бюджет", "бюджет" in response4, response4)
    ok &= check("Ничего не выполнено", "Ничего не выполнено" in response4, response4)
    ok &= check("нет ложного Создала", "Создала задачу" not in response4, response4)

    print("\n--- 5) нет agent_start -> честный ответ без падения ---")
    loop5, _api5, _spoken5, _think5 = make_loop(api_missing=True)
    response5, route5 = loop5.handle_command(
        "научись бросать кубик", source="text", speak=False
    )
    ok &= check("route=agent", route5 == "agent", route5)
    ok &= check("API недоступно", "API недоступно" in response5, response5)
    ok &= check("Ничего не выполнено", "Ничего не выполнено" in response5, response5)

    print("\n--- 6) голос «брось кубик» -> отказ без LLM/TTS-фантома ---")
    loop6, _api6, spoken6, think6 = make_loop(api_missing=True)
    response6, route6 = loop6.handle_command("брось кубик", source="voice", speak=True)
    ok &= check("route=chat", route6 == "chat", route6)
    ok &= check("think_fn не вызван", think6 == [], str(think6))
    ok &= check("ответ Не умею", "Не умею" in response6, response6)
    ok &= check("озвучка не содержит выпало", not any("выпало" in item.lower() for item in spoken6), str(spoken6))

    print("\n--- 7) phantom future в chat заменяется ---")
    loop7, _api7, _spoken7, think7 = make_loop(
        think_responses=["Сейчас брошу кубик сама, выпало 4."]
    )
    response7, route7 = loop7.handle_command(
        "расскажи про кубик", source="text", speak=False
    )
    ok &= check("route=chat", route7 == "chat", route7)
    ok &= check("think_fn вызван", think7 == ["расскажи про кубик"], str(think7))
    ok &= check("есть не выполняла", "не выполняла" in response7.lower(), response7)
    ok &= check("нет выпало", "выпало" not in response7.lower(), response7)

    print("\n--- 8) persona запрещает обещания ---")
    ok &= check(
        "в PERSONA_PROMPT есть запрет",
        "Не обещай и не приписывай себе действия" in PERSONA_PROMPT,
    )

    print(f"\nSMOKE_CHAT_AGENT {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

