"""Смоук чата с кодом: fence сохраняется, code-guard и запрет фантомных окон."""

from __future__ import annotations

import sys
import uuid
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from kivi.brain.persona import PERSONA_PROMPT
from kivi.brain.selfmodel import build_manifest
from kivi.brain.session import Session
from kivi.config import get_settings
from kivi.log import setup_logging
from kivi.wake.loop import (
    CODE_GUARD_FAILURE,
    WakeLoop,
    _has_code_fence,
    _is_code_request,
)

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
    def __init__(self) -> None:
        self.turns: list[dict[str, Any]] = []

    def broadcast(self, payload: dict[str, Any]) -> None:
        if payload.get("event") == "turn":
            self.turns.append(payload)


def check(label: str, condition: bool, detail: str = "") -> bool:
    print(("OK  " if condition else "X   ") + label + (f" — {detail}" if detail else ""))
    return bool(condition)


def make_loop(responses: list[str]) -> tuple[WakeLoop, list[str]]:
    settings = get_settings()
    session = Session(db_path=TMP / f"chat_code_{uuid.uuid4().hex}.db", idle_reset_s=10_000)
    calls: list[str] = []

    def think(command: str) -> str:
        calls.append(command)
        return responses.pop(0) if responses else ""

    loop = WakeLoop(
        settings=settings,
        router=None,
        capture=FakeCapture(),  # type: ignore[arg-type]
        vad=FakeVad(),  # type: ignore[arg-type]
        recorder=FakeRecorder(),  # type: ignore[arg-type]
        speak_fn=lambda _text: None,
        session=session,
        think_fn=think,
    )
    loop.planner = FakePlanner()  # type: ignore[assignment]
    loop.api = FakeApi()
    return loop, calls


def main() -> int:
    setup_logging()
    TMP.mkdir(parents=True, exist_ok=True)
    ok = True

    print("\n--- 1) запрос кода -> fence сохраняется ---")
    code = "Вот код:\n```python\nprint('Привет')\n```"
    loop, calls = make_loop([code])
    response, route = loop.handle_command(
        "дай код на python чтобы вывести фразу", source="text", speak=False
    )
    ok &= check("route=chat", route == "chat")
    ok &= check("ответ содержит ```", "```" in response, response[:100])
    ok &= check("переводы строк внутри fence сохранены", "print('Привет')" in response)
    ok &= check("code-guard не делал лишний вызов", len(calls) == 1, str(calls))
    turns = getattr(loop.api, "turns", [])
    kivi_turn = next((t for t in turns if t.get("role") == "kivi"), {})
    ok &= check("в turn/ленту ушёл сырой fence", "```" in str(kivi_turn.get("text")), str(kivi_turn)[:160])
    ok &= check("_is_code_request распознаёт запрос", _is_code_request("дай код на python"))
    ok &= check("_has_code_fence", _has_code_fence(code))

    print("\n--- 2) без fence -> один пере-спрос -> fenced ответ ---")
    loop2, calls2 = make_loop(["Готово без кода", code])
    response2, _ = loop2.handle_command(
        "напиши код на python", source="text", speak=False
    )
    ok &= check("пере-спрос выполнен", len(calls2) == 2, str(calls2))
    ok &= check("после retry fence есть", "```" in response2)

    print("\n--- 3) два ответа без fence -> честный отказ ---")
    loop3, calls3 = make_loop(["Нет кода", "Всё равно нет"])
    response3, _ = loop3.handle_command(
        "покажи код на python", source="text", speak=False
    )
    ok &= check("второй вызов выполнен", len(calls3) == 2, str(calls3))
    ok &= check("честный отказ", response3 == CODE_GUARD_FAILURE, response3)

    print("\n--- 4) system-промпт запрещает фантомные действия ---")
    ok &= check(
        "правило fenced-кода в PERSONA_PROMPT",
        "fenced-блок" in PERSONA_PROMPT and "```" in PERSONA_PROMPT,
    )
    ok &= check(
        "запрет окон/фантомных действий",
        "Не говори, что открыла/показала окно" in PERSONA_PROMPT,
    )
    ok &= check(
        "selfmodel: код текстом, окна не открываю",
        "Код и промпты я выдаю текстом в сообщении; отдельные окна не открываю."
        in build_manifest(),
    )
    app_js = (PROJECT_ROOT / "app" / "renderer" / "app.js").read_text(encoding="utf-8")
    ok &= check(
        "лента использует renderMessage",
        "text.append(renderMessage(turn.text))" in app_js
        and "makeCodeCard('prompt'" in app_js,
    )

    print(f"\nSMOKE_CHAT_CODE {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
