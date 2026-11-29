"""JSONL-аудит действий агента: data/logs/agent_audit.jsonl."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

from kivi.config import DATA_DIR

__all__ = ["AUDIT_PATH", "AuditLog"]

AUDIT_PATH = DATA_DIR / "logs" / "agent_audit.jsonl"


class AuditLog:
    """Потокобезопасная дозапись каждого шага агента."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path is not None else AUDIT_PATH
        self._lock = threading.Lock()

    def append(
        self,
        task_id: str,
        step: str,
        decision: str,
        *,
        cost_rub: float = 0.0,
        detail: str | dict[str, Any] = "",
    ) -> None:
        record = {
            "ts": round(time.time(), 3),
            "task_id": str(task_id),
            "step": str(step),
            "decision": str(decision),
            "cost_rub": round(float(cost_rub or 0.0), 6),
            "detail": detail,
        }
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(record, ensure_ascii=False) + "\n")

    def tail(self, limit: int = 50) -> list[dict[str, Any]]:
        if limit <= 0 or not self.path.exists():
            return []
        try:
            lines = self.path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
        result: list[dict[str, Any]] = []
        for line in lines[-limit:]:
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict):
                result.append(item)
        return result
