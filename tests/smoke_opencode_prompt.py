"""Смоук передачи многострочного промпта в OpenCode на Windows."""

from __future__ import annotations

import subprocess
import sys
import uuid
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from kivi.brain import providers as providers_mod
from kivi.brain.providers import OpenCodeCLI, _cmd_target

TMP = PROJECT_ROOT / "data" / "tmp"
MULTILINE = "Это проверка транспорта.\n\nЗАДАЧА:\nОтветь ровно одним словом: ТРАНСПОРТ"


def check(label: str, condition: bool, detail: str = "") -> bool:
    print(("OK  " if condition else "X   ") + label + (f" — {detail}" if detail else ""))
    return bool(condition)


def call_with_binary(binary: str) -> tuple[list[str], dict]:
    client = OpenCodeCLI(jobs_root=TMP / f"opencode_prompt_{uuid.uuid4().hex[:8]}")
    completed = subprocess.CompletedProcess(args=[], returncode=0, stdout="ok\n", stderr="")
    with patch.object(providers_mod, "_resolve_executable", return_value=binary), patch.object(
        providers_mod.subprocess, "run", return_value=completed
    ) as run:
        client.complete_code(MULTILINE, workdir=TMP / f"job_{uuid.uuid4().hex[:8]}")
    args, kwargs = run.call_args
    return list(args[0]), dict(kwargs)


def main() -> int:
    TMP.mkdir(parents=True, exist_ok=True)
    ok = True
    live = "--live" in sys.argv[1:]

    print("\n--- 1) реальный .exe: многострочный промпт целиком ---")
    command, kwargs = call_with_binary(r"C:\fake\opencode.exe")
    ok &= check("command[2] = исходный промпт", command[2] == MULTILINE, command[2])
    ok &= check("ЗАДАЧА сохранена", "ЗАДАЧА" in command[2])
    ok &= check("executable = .exe", str(kwargs.get("executable", "")).lower().endswith(".exe"), str(kwargs.get("executable")))

    print("\n--- 2) аварийный .cmd: newlines свёрнуты, текст сохранён ---")
    command2, kwargs2 = call_with_binary(r"C:\fake\opencode.cmd")
    ok &= check("command[2] = join(prompt)", command2[2] == " ".join(MULTILINE.split()), command2[2])
    ok &= check("ЗАДАЧА сохранена", "ЗАДАЧА" in command2[2])
    ok &= check("executable = .cmd", str(kwargs2.get("executable", "")).lower().endswith(".cmd"), str(kwargs2.get("executable")))

    print("\n--- 3) _cmd_target разбирает npm-shim ---")
    if sys.platform == "win32":
        shim = TMP / f"shim_{uuid.uuid4().hex[:8]}"
        exe = shim / "node_modules" / "opencode-ai" / "bin" / "opencode.exe"
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_bytes(b"")
        cmd = shim / "opencode.cmd"
        cmd.write_text(
            '@ECHO off\n"%dp0%\\node_modules\\opencode-ai\\bin\\opencode.exe" %*\n',
            encoding="utf-8",
        )
        target = _cmd_target(str(cmd))
        ok &= check("_cmd_target нашёл exe", target is not None and Path(target).resolve() == exe.resolve(), str(target))
        ok &= check("_cmd_target missing -> None", _cmd_target(str(shim / "missing.cmd")) is None)
    else:
        print("SKIP _cmd_target: не Windows")

    print("\n--- 4) live OpenCode (опционально) ---")
    if live:
        try:
            result = OpenCodeCLI(jobs_root=TMP / f"opencode_live_{uuid.uuid4().hex[:8]}").complete_code(MULTILINE)
            answer = str(result.get("text") or "")
            ok &= check("live ответ содержит ТРАНСПОРТ", "транспорт" in answer.lower(), answer[:200])
        except Exception as exc:  # noqa: BLE001 - live-режим диагностический
            ok &= check("live OpenCode доступен", False, f"{type(exc).__name__}: {exc}")
    else:
        print("SKIP live: запусти с --live при доступном OpenCode")

    print(f"\nSMOKE_OPENCODE_PROMPT {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
