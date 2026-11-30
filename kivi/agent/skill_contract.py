"""Контракт сгенерированного скилла для промпта OpenCode."""

from __future__ import annotations

GENERATED_SKILL_CONTRACT = """
КОНТРАКТ СГЕНЕРИРОВАННОГО СКИЛЛА (обязателен):
- Ровно один новый скилл: skills/installed/<slug>/, slug = [a-z][a-z0-9_]{2,40}, папка = name.
- skill.yaml: name, version "1.0.0", description, category
  (media|files|browser|code|comms|home|vision|system|data),
  triggers: 3-8 фраз, включая исходную фразу пользователя;
  intents: 2-5 фраз;
  requires: {python: ">=3.10", binaries: [], env: [], hardware: []};
  permissions: {network: [], filesystem: [], tools: [], risk: safe};
  entry: "handler.py:handle"; enabled: true;
  source: {kind: generated, repo: "", commit: ""}.
- handler.py: def handle(ctx, **args) -> str; только stdlib; без subprocess, socket,
  requests, urllib, open(), eval/exec, os.system; без сети, файлов, установок и
  запуска процессов; при вызове без args работает с разумными значениями по
  умолчанию и возвращает непустую строку.
- tests/test_<slug>.py: обычный python-скрипт без pytest; вызывает handle() и
  печатает PASS.
- Не меняй kivi/, app/, config.yaml, tests/agent_gate.txt и существующие скиллы.
- Не добавляй зависимости.
"""

__all__ = ["GENERATED_SKILL_CONTRACT"]
