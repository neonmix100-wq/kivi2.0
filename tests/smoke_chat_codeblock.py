"""Смоук код-окон в чате: fenced-блоки, copy, prompt-эвристика, CSS."""

from __future__ import annotations

import re
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

APP = PROJECT_ROOT / "app" / "renderer" / "app.js"
CSS = PROJECT_ROOT / "app" / "renderer" / "theme.css"
HTML = PROJECT_ROOT / "app" / "renderer" / "index.html"


def check(label: str, condition: bool, detail: str = "") -> bool:
    print(("OK  " if condition else "X   ") + label + (f" — {detail}" if detail else ""))
    return bool(condition)


def main() -> int:
    app = APP.read_text(encoding="utf-8")
    css = CSS.read_text(encoding="utf-8")
    html = HTML.read_text(encoding="utf-8")
    ok = True

    ok &= check("renderMessage существует", "function renderMessage(text)" in app)
    ok &= check("fenced-блок парсится", "```(" in app or "fence" in app)
    ok &= check(
        "code-card с lang и кнопкой Копировать",
        "code-card" in app and "code-lang" in app and "Копировать" in app,
    )
    ok &= check(
        "raw через textContent, не innerHTML",
        "code.textContent = String(raw" in app and "code.innerHTML" not in app,
    )
    ok &= check("копирование clipboard.writeText(raw)", "navigator.clipboard.writeText(raw)" in app and "fallbackCopy" in app)
    ok &= check("fallback execCommand", "execCommand('copy')" in app)
    ok &= check(
        "prompt-эвристика",
        "ЗАДАЧА:" in app and "ПРИЁМКА:" in app and "makeCodeCard('prompt'" in app,
    )
    ok &= check("copy feedback", "Скопировано ✓" in app)
    ok &= check("чат использует renderMessage", "text.append(renderMessage(turn.text))" in app)
    ok &= check("escapeHTML определён", "function escapeHTML" in app)
    ok &= check(
        "code-card CSS",
        ".code-card" in css and ".code-copy" in css and "max-height:320px" in css,
    )
    ok &= check("collapsed CSS", ".code-card.collapsed .code-body" in css and "max-height:120px" in css)
    ok &= check(
        "agent review использует code-card",
        "makeCodeCard('diff'" in app and "makeCodeCard('prompt'" in app,
    )
    ok &= check("selflearn UI присутствует", "page-selflearn" in html and "agent-tasks" in html)
    ok &= check("prompt view button есть", "btn-agent-start" in html)

    # fenced-блоки не должны идти через innerHTML ни в одном месте чата
    start = app.find("function renderMessage")
    end = app.find("function addChatTurn", start)
    chunk = app[start:end] if start >= 0 and end > start else ""
    ok &= check("в renderMessage нет innerHTML", "innerHTML" not in chunk and bool(chunk))
    ok &= check("fence regex поддерживает язык", "const fence" in app and "```" in app)

    failed = 0 if ok else 1
    print(f"\nSMOKE_CHAT_CODEBLOCK {'PASS' if not failed else 'FAIL'}")
    return failed


if __name__ == "__main__":
    raise SystemExit(main())
