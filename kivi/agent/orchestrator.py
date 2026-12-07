"""Оркестратор агента: планирование, песочница, ревью, apply/rollback.

Все изменения проходят через confirm; код выполняется только в git worktree.
OpenCode, test-runner, worktree и audit инъектируются для smoke-тестов.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from loguru import logger

from kivi.agent.audit import AuditLog
from kivi.agent.catalog import Catalog
from kivi.agent.cost import estimate, requires_confirm
from kivi.agent.skill_contract import GENERATED_SKILL_CONTRACT
from kivi.agent.worktree import Worktree
from kivi.config import DATA_DIR, PROJECT_ROOT

__all__ = ["AgentConfig", "AgentOrchestrator", "STATES"]

STATES = (
    "planning",
    "awaiting_confirm",
    "running",
    "testing",
    "review",
    "applying",
    "done",
    "rolled_back",
    "aborted",
)


class AgentConfig:
    """Настройки из config.yaml -> agent."""

    def __init__(self, raw: dict[str, Any] | None = None) -> None:
        raw = dict(raw or {})
        self.max_iterations = max(1, int(raw.get("max_iterations") or 3))
        self.max_task_rub = max(0.0, float(raw.get("max_task_rub") or 5.0))
        self.confirm_above_rub = max(0.0, float(raw.get("confirm_above_rub") or 0.3))
        self.worktree_dir = Path(raw.get("worktree_dir") or DATA_DIR / "agent_work")
        self.prompts_dir = Path(raw.get("prompts_dir") or DATA_DIR / "prompts")
        self.tasks_file = Path(raw.get("tasks_file") or DATA_DIR / "agent_tasks.json")
        self.usage_db = Path(raw.get("usage_db") or DATA_DIR / "kivi.db")
        self.opencode_timeout_s = max(1.0, float(raw.get("opencode_timeout_s") or 180.0))
        self.task_timeout_s = max(1.0, float(raw.get("task_timeout_s") or 240.0))
        value = raw.get("auto_learn_max_rub")
        self.auto_learn_max_rub = 1.0 if value is None else max(0.0, float(value))


class AgentOrchestrator:
    """Синхронный state-machine; API вызывает методы из to_thread."""

    def __init__(
        self,
        config: AgentConfig | dict[str, Any] | None = None,
        *,
        audit: AuditLog | None = None,
        worktree_factory: Any | None = None,
        opencode: Any | None = None,
        test_runner: Any | None = None,
        catalog: Catalog | None = None,
        notify: Any | None = None,
        registry: Any | None = None,
    ) -> None:
        if isinstance(config, AgentConfig):
            self.config = config
        else:
            self.config = AgentConfig(config)
        self.audit = audit or AuditLog()
        self._worktree_factory = worktree_factory or self._default_worktree
        self._opencode = opencode
        self._test_runner = test_runner or self._default_test_runner
        self.catalog = catalog or Catalog(
            installed_dir=PROJECT_ROOT / "skills" / "installed",
            repo_root=PROJECT_ROOT,
        )
        self._notify = notify
        self._registry = registry
        self._lock = threading.RLock()
        self._tasks: dict[str, dict[str, Any]] = {}
        self._load_tasks()

    # --- персист задач ---

    def _load_tasks(self) -> None:
        """Поднять задачи с диска; running/testing после падения -> aborted."""
        try:
            raw = json.loads(self.config.tasks_file.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return
        items = raw.get("tasks") if isinstance(raw, dict) else raw
        if not isinstance(items, list):
            return
        migrated = False
        for item in items:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            task = dict(item)
            task["_worktree"] = None
            state = str(task.get("state") or "")
            if "terminal" not in task:
                task["terminal"] = state in ("done", "aborted", "rolled_back")
                migrated = True
            if state in ("running", "testing", "applying"):
                task["terminal"] = True
                task["error"] = "interrupted: приложение остановлено"
                task["abort_reason"] = task["error"]
                task["tests_ok"] = False
                task["state"] = "aborted"
                task["updated_ts"] = time.time()
                migrated = True
                self._tasks[str(task["id"])] = task
                self._audit(
                    str(task["id"]), "aborted", "interrupted", detail=task["error"]
                )
            else:
                if state in ("done", "aborted", "rolled_back") and task.get("terminal") is not True:
                    task["terminal"] = True
                    migrated = True
                self._tasks[str(task["id"])] = task
        if migrated:
            self._persist_tasks()

    def _persist_tasks(self) -> None:
        """Атомарно сохранить все задачи (без внутренних объектов)."""
        try:
            self.config.tasks_file.parent.mkdir(parents=True, exist_ok=True)
            with self._lock:
                items = list(self._tasks.values())
            payload = {"tasks": [self._public(task) for task in items]}
            tmp = self.config.tasks_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.config.tasks_file)
        except (OSError, TypeError, ValueError) as exc:
            logger.warning("agent: tasks persist: {}", exc)

    def _check_watchdog(self, task: dict[str, Any]) -> bool:
        """running/testing дольше лимита -> aborted(timeout)."""
        if task.get("state") not in ("running", "testing"):
            return False
        started_values = [
            float(task.get(key) or 0.0)
            for key in ("state_started_ts", "updated_ts")
            if task.get(key)
        ]
        started = min(started_values) if started_values else 0.0
        if started and time.time() - started > self.config.task_timeout_s:
            self._finish_abort(task, "timeout: задача превысила 240 с")
            return True
        return False

    def check_watchdogs(self) -> int:
        """Публичная проверка для API status/list."""
        aborted = 0
        with self._lock:
            for task in list(self._tasks.values()):
                if task.get("auto") and task.get("state") in ("running", "testing"):
                    # auto-worker сам проверяет свой timeout и владеет worktree.
                    continue
                if self._check_watchdog(task):
                    aborted += 1
        return aborted

    def _usage_cost_since(self, started_ts: float) -> float:
        """Стоимость из usage за период запуска OpenCode; 0, если БД нет."""
        try:
            with sqlite3.connect(str(self.config.usage_db)) as connection:
                row = connection.execute(
                    "SELECT COALESCE(SUM(cost_rub), 0) FROM usage WHERE ts >= ?",
                    (float(started_ts),),
                ).fetchone()
            return float((row or [0])[0] or 0.0)
        except (sqlite3.Error, OSError, TypeError, ValueError):
            return 0.0

    # --- helpers ---

    def _default_worktree(self, task_id: str) -> Worktree:
        return Worktree(
            task_id,
            root=self.config.worktree_dir / task_id,
            repo=PROJECT_ROOT,
        )

    def _emit(self, event: str, payload: dict[str, Any]) -> None:
        callback = self._notify
        if not callable(callback):
            return
        try:
            try:
                callback(event, payload)
            except TypeError:
                callback({"event": event, **payload})
        except Exception as exc:  # noqa: BLE001 - UI не должен ломать агента
            logger.debug("agent: notify {}: {}", event, exc)

    def _audit(
        self,
        task_id: str,
        step: str,
        decision: str,
        cost: float = 0.0,
        detail: Any = "",
    ) -> None:
        try:
            self.audit.append(task_id, step, decision, cost_rub=cost, detail=detail)
        except Exception as exc:  # noqa: BLE001 - аудит не должен ронять работу
            logger.warning("agent: audit: {}", exc)

    def _public(self, task: dict[str, Any]) -> dict[str, Any]:
        snapshot = dict(task)
        return {key: value for key, value in snapshot.items() if not key.startswith("_")}

    def _state(self, task: dict[str, Any], state: str) -> None:
        if state not in STATES:
            raise ValueError(f"agent: неизвестное состояние {state!r}")
        task["state"] = state
        task["updated_ts"] = time.time()
        task["state_started_ts"] = task["updated_ts"]
        if state == "aborted":
            task["tests_ok"] = False
        self._emit(
            "agent_state",
            {
                "id": task["id"],
                "state": state,
                "cost_so_far": round(float(task.get("cost_so_far") or 0.0), 5),
                "terminal": bool(task.get("terminal", False)),
            },
        )
        self._audit(task["id"], state, "state")
        self._persist_tasks()

    def _questions(self, kind: str, topic: str) -> list[str]:
        if kind == "fix":
            return [
                "Какой результат считаем исправленным?",
                "Какие тесты и регрессии нельзя ломать?",
                "Можно ли менять только код в песочнице, без данных и настроек?",
            ]
        if kind == "install":
            return [
                "Это доверенный источник из каталога?",
                "Какой навык должен появиться и как его проверить?",
                "Разрешаешь установку после ревью кода и манифеста?",
            ]
        if kind == "generate":
            return [
                "Что должен делать новый навык на примерах?",
                "Какие входы/выходы и ограничения у него?",
                "Какие тесты должны пройти перед применением?",
            ]
        return [
            "Что именно должно измениться в поведении?",
            "Какие регрессии проверить?",
            "Нужен режим A (только промпт) или B (код в песочнице)?",
        ]

    def _build_prompt(
        self,
        task_id: str,
        kind: str,
        topic: str,
        missing: list[dict[str, Any]] | None = None,
    ) -> str:
        target = {
            "fix": "Исправь дефект в изолированной ветке, добавь/обнови тесты.",
            "feature": "Добавь функцию в изолированной ветке, добавь тесты.",
            "generate": "Создай новый скилл в skills/installed через песочницу и тесты.",
            "install": "Установи скилл из каталога после проверки manifest/sha256.",
        }.get(kind, "Выполни задачу в изолированной ветке.")
        topic_line = " ".join(str(topic).split())
        contract = GENERATED_SKILL_CONTRACT if kind == "generate" else ""
        first = missing[0] if missing and isinstance(missing[0], dict) else {}
        skill_name = str(first.get("name") or first.get("capability") or "").strip()
        triggers = first.get("triggers") or []
        if not isinstance(triggers, list):
            triggers = []
        trigger_text = ", ".join(str(item).strip() for item in triggers if str(item).strip())
        description = str(first.get("description") or "").strip()
        task_details = f"Тема: {topic_line}\n"
        if skill_name:
            task_details += f"Имя навыка: {skill_name}\n"
        if triggers:
            task_details += f"Триггеры: {trigger_text}\n"
        if description:
            task_details += f"Описание: {description}\n"
        file_section = (
            f"skills/installed/{skill_name or '<name>'}/skill.yaml\n"
            f"skills/installed/{skill_name or '<name>'}/handler.py\n"
            f"tests/test_{skill_name or '<name>'}.py\n"
            "Все изменения — ВНУТРИ текущего worktree.\n"
        )
        return (
            f"# {task_id}: {topic_line}\n\n"
            "ЗАДАЧА:\n"
            f"{topic}\n"
            f"{task_details}"
            f"{target}\n\n"
            "КАК ВЫПОЛНЯТЬ:\n"
            "создай файлы инструментами в worktree; не выводи diff текстом; "
            "не задавай уточняющих вопросов; запусти тесты скилла.\n\n"
            "ФАЙЛЫ:\n"
            f"{file_section}"
            "skills/installed и tests в текущем worktree — если это требует задача.\n\n"
            "ЗАПРЕЩЕНО:\n"
            "Выходить за пределы worktree; читать/писать .env, *.db, секреты; "
            "использовать сеть, subprocess или установки в handler.py; менять "
            "budget, single-instance и аудио-тракт без отдельного разрешения.\n\n"
            "ПРИЁМКА:\n"
            "Тесты скилла проходят, обязательный гейт проходит; diff минимален.\n\n"
            "ФОРМА СДАЧИ:\n"
            "Список изменённых файлов, тесты PASS/FAIL, краткое объяснение и diff.\n"
            f"{contract}"
        )

    def _save_prompt(self, task: dict[str, Any], prompt: str | None = None) -> Path:
        directory = self.config.prompts_dir
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{task['id']}.md"
        text = str(prompt) if prompt is not None else self._build_prompt(
            task["id"], task["kind"], task["topic"], task.get("missing") or []
        )
        path.write_text(text, encoding="utf-8")
        return path


    # --- публичный API ---

    def start(
        self,
        kind: str,
        topic: str,
        *,
        mode: str = "B",
        source: str = "",
        tier: str | None = None,
        auto: bool = False,
        scope: str = "skill",
        missing: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Диагноз -> вопросы -> план -> оценка; ожидание confirm."""
        kind = str(kind or "fix").lower()
        if kind not in ("fix", "feature", "install", "generate"):
            return {"ok": False, "error": f"agent: неизвестный kind={kind!r}"}
        mode = str(mode or "B").upper()
        if mode not in ("A", "B"):
            return {"ok": False, "error": "agent: mode должен быть A или B"}
        task_id = uuid.uuid4().hex[:10]
        chosen_tier = str(
            tier or ("cheap" if mode == "A" or kind == "install" else "coder")
        ).lower()
        prompt_seed = f"{kind}: {topic}"
        est = estimate(
            chosen_tier,
            prompt_chars=len(prompt_seed) * 4 + 2000,
            output_tokens=900 if mode == "B" else 600,
        )
        wants_auto = bool(auto)
        auto_enabled = (
            wants_auto
            and kind == "generate"
            and mode == "B"
            and str(scope or "skill").lower() == "skill"
        )
        auto_blocked = ""
        if wants_auto and not auto_enabled:
            auto_enabled = False
            auto_blocked = "авто-обучение только для безопасного generate/B/skill"
        auto_budget = self.config.auto_learn_max_rub
        if auto_enabled and float(est["est_rub"]) > auto_budget:
            auto_enabled = False
            auto_blocked = (
                f"оценка {float(est['est_rub']):.2f} ₽ > лимита авто-обучения "
                f"{auto_budget:.2f} ₽"
            )
        if auto_enabled:
            confirm_required = False
        else:
            confirm_required = requires_confirm(
                chosen_tier,
                float(est["est_rub"]),
                confirm_above_rub=self.config.confirm_above_rub,
            )
        task: dict[str, Any] = {
            "id": task_id,
            "kind": kind,
            "topic": str(topic or "").strip(),
            "mode": mode,
            "source": str(source or ""),
            "scope": str(scope or "skill"),
            "state": "planning",
            "tier": chosen_tier,
            "est_rub": float(est["est_rub"]),
            "confirm_required": confirm_required,
            "auto": bool(auto_enabled),
            "auto_budget_rub": auto_budget,
            "auto_blocked": auto_blocked,
            "hot_reload": False,
            "skill_name": "",
            "validation": {},
            "missing": list(missing or []),
            "engine": "",
            "model": "",
            "cost_known": False,
            "terminal": False,
            "limits": {
                "max_iterations": self.config.max_iterations,
                "max_task_rub": self.config.max_task_rub,
                "confirm_above_rub": self.config.confirm_above_rub,
                "auto_learn_max_rub": auto_budget,
            },
            "questions": self._questions(kind, str(topic)),
            "plan": (
                f"Авто-навык: {topic}. Worktree, код, тесты, валидатор, apply, hot reload."
                if auto_enabled
                else (
                    f"Диагноз/фича: {topic}. "
                    + (
                        "Сохранить только промпт."
                        if mode == "A"
                        else "Создать worktree, написать код и тесты, прогнать тесты, показать diff."
                    )
                )
            ),
            "cost_so_far": 0.0,
            "iterations": 0,
            "tests": {},
            "tests_ok": False,
            "abort_reason": "",
            "diff": "",
            "prompt_path": "",
            "summary": "",
            "error": "",
            "pending_restart": False,
            "created_ts": time.time(),
        }
        with self._lock:
            self._tasks[task_id] = task
        self._audit(task_id, "planning", "start", detail={"kind": kind, "mode": mode})
        if task["est_rub"] > self.config.max_task_rub:
            task["error"] = (
                f"оценка {task['est_rub']:.2f} ₽ > лимита {self.config.max_task_rub:.2f} ₽"
            )
            task["terminal"] = True
            self._state(task, "aborted")
            self._audit(task_id, "aborted", "budget", detail=task["error"])
            return {"ok": False, **self._public(task)}
        if auto_enabled:
            self._state(task, "running")
            self._emit(
                "agent_progress",
                {
                    "id": task_id,
                    "state": "running",
                    "auto": True,
                    "summary": "авто-обучение запущено",
                },
            )
            thread = threading.Thread(
                target=self._auto_worker,
                args=(task,),
                name=f"agent-{task_id}",
                daemon=True,
            )
            thread.start()
            return {"ok": True, **self._public(task)}
        self._state(task, "awaiting_confirm")
        return {"ok": True, **self._public(task)}

    def status(self, task_id: str | None = None) -> dict[str, Any] | list[dict[str, Any]]:
        self.check_watchdogs()
        with self._lock:
            if task_id:
                task = self._tasks.get(str(task_id))
                return self._public(task) if task else {"ok": False, "error": "agent: задача не найдена"}
            return [self._public(item) for item in self._tasks.values()]

    def list(self) -> list[dict[str, Any]]:
        return self.status()  # type: ignore[return-value]

    def diff(self, task_id: str) -> dict[str, Any]:
        task = self.status(task_id)
        if isinstance(task, dict) and "id" not in task:
            return task
        worktree = self._tasks[str(task_id)].get("_worktree")
        if worktree is None:
            return {"ok": False, "error": "worktree ещё не создан", "diff": ""}
        try:
            return {"ok": True, "id": task_id, "diff": worktree.diff()}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc), "diff": ""}

    def cost_estimate(self, task_id: str) -> dict[str, Any]:
        task = self.status(task_id)
        if isinstance(task, dict) and "id" not in task:
            return task
        return {
            "ok": True,
            "id": task_id,
            "tier": task["tier"],
            "est_rub": task["est_rub"],
            "confirm_required": task["confirm_required"],
            "limits": task["limits"],
        }


    def confirm(self, task_id: str, ok: bool = True) -> dict[str, Any]:
        """Подтвердить старт/review; отказ удаляет worktree и ничего не мержит."""
        task = self._tasks.get(str(task_id))
        if task is None:
            return {"ok": False, "error": "agent: задача не найдена"}
        with self._lock:
            if task["state"] == "awaiting_confirm":
                self._audit(task_id, "awaiting_confirm", "confirm", detail={"ok": bool(ok)})
                if not ok:
                    self._finish_abort(task, "confirm отклонён")
                    return {"ok": False, **self._public(task)}
                if task["mode"] == "A":
                    path = self._save_prompt(task)
                    task["prompt_path"] = str(path)
                    task["summary"] = f"Промпт сохранён: {path}"
                    task["terminal"] = True
                    self._state(task, "done")
                    self._emit("info", {"text": task["summary"]})
                    self._audit(task_id, "done", "prompt_saved", detail=str(path))
                    return {"ok": True, **self._public(task)}
                if task["kind"] == "install":
                    return self._review_install(task)
                return self._run_b(task)
            if task["state"] == "review":
                if task.get("kind") != "install" and not task.get("tests_ok"):
                    self._audit(task_id, "review", "blocked_tests")
                    self._finish_abort(task, "review запрещён: тесты не PASS")
                    return {"ok": False, **self._public(task)}
                if not ok:
                    self._audit(task_id, "review", "reject")
                    self._finish_abort(task, "review отклонён")
                    return {"ok": False, **self._public(task)}
                if task["kind"] == "install":
                    return self._apply_install(task)
                return self._apply(task)
        return {"ok": False, "error": f"agent: confirm не нужен в state={task['state']}"}

    def rollback(self, task_id: str) -> dict[str, Any]:
        task = self._tasks.get(str(task_id))
        if task is None:
            return {"ok": False, "error": "agent: задача не найдена"}
        if task.get("auto") and task.get("skill_name"):
            return self._rollback_skill(task)
        worktree = task.get("_worktree")
        try:
            if worktree is not None and getattr(worktree, "merge_commit", ""):
                worktree.revert_merge()
            if worktree is not None and getattr(worktree, "created", False):
                worktree.remove()
        except Exception as exc:  # noqa: BLE001
            task["error"] = f"rollback: {exc}"
            self._audit(task_id, "rolled_back", "error", detail=str(exc))
        task["pending_restart"] = True
        task["terminal"] = True
        self._state(task, "rolled_back")
        self._emit("info", {"text": "Откат выполнен. Перезапустить ядро?"})
        self._audit(task_id, "rolled_back", "revert", detail=task["error"])
        return {"ok": True, **self._public(task)}

    def _rollback_skill(self, task: dict[str, Any]) -> dict[str, Any]:
        """Undo skill-only: папка скилла в корзину + hot reload без рестарта."""
        import shutil

        name = str(task.get("skill_name") or "")
        target = PROJECT_ROOT / "skills" / "installed" / name
        try:
            if target.exists():
                try:
                    from send2trash import send2trash

                    send2trash(str(target))
                except ImportError:
                    # send2trash не установлен: не удаляем безвозвратно,
                    # переносим в карантин data/agent_trash.
                    trash = DATA_DIR / "agent_trash"
                    trash.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(target), str(trash / f"{name}_{uuid.uuid4().hex[:8]}"))
        except Exception as exc:  # noqa: BLE001 - откат не должен ронять ядро
            task["error"] = f"undo: {type(exc).__name__}: {exc}"
        hot = False
        try:
            registry = self._registry
            if registry is None:
                from kivi.skills.registry import get_registry

                registry = get_registry()
            registry.hot_reload()
            hot = True
        except Exception as exc:  # noqa: BLE001
            task["error"] = f"undo hot reload: {type(exc).__name__}: {exc}"
        worktree = task.get("_worktree")
        try:
            if worktree is not None and getattr(worktree, "created", False):
                worktree.remove()
        except Exception as exc:  # noqa: BLE001
            task["error"] = f"undo worktree: {exc}"
        task["pending_restart"] = False
        task["hot_reload"] = hot
        task["summary"] = f"Скилл «{name}» удалён, реестр обновлён."
        task["terminal"] = True
        self._state(task, "rolled_back")
        self._emit(
            "info",
            {"text": task["summary"], "id": task["id"], "skill": name, "undo": True},
        )
        self._emit("skills_changed", {"skill": name, "removed": True})
        self._audit(task["id"], "rolled_back", "skill_undo", detail=name)
        return {"ok": True, **self._public(task)}


    # --- режим B ---

    def _run_b(self, task: dict[str, Any]) -> dict[str, Any]:
        task_id = task["id"]
        try:
            worktree = self._worktree_factory(task_id)
            worktree.create()
        except Exception as exc:  # noqa: BLE001
            self._finish_abort(task, f"worktree: {exc}")
            return {"ok": False, **self._public(task)}
        task["_worktree"] = worktree
        task["base_sha"] = str(getattr(worktree, "base_sha", "") or "")
        self._audit(
            task_id,
            "running",
            "worktree",
            detail={"root": str(getattr(worktree, "root", "")), "base_sha": task["base_sha"]},
        )
        base_prompt = self._build_prompt(
            task_id, task["kind"], task["topic"], task.get("missing") or []
        )
        base_prompt += f"\nКОРЕНЬ WORKTREE: {getattr(worktree, 'root', '')}\n"
        try:
            prompt_path = self._save_prompt(task, base_prompt)
            task["prompt_path"] = str(prompt_path)
            self._audit(task_id, "running", "prompt_saved", detail=str(prompt_path))
        except OSError as exc:
            self._audit(task_id, "running", "prompt_error", detail=str(exc)[:1000])
        runs = 0
        tests_ok = False
        while runs < self.config.max_iterations:
            if self._check_watchdog(task):
                return {"ok": False, **self._public(task)}
            runs += 1
            self._state(task, "running")
            prompt = base_prompt
            if runs > 1:
                prompt += (
                    "\n\nПРЕДЫДУЩИЙ ТЕСТ НЕ ПРОШЁЛ. Исправь причину, не ослабляй тесты.\n"
                    + str(task.get("tests", {}).get("output", ""))[-3000:]
                )
                task["iterations"] += 1
            run_started = time.time()
            try:
                result = self._run_code(prompt, worktree)
            except Exception as exc:  # noqa: BLE001 - OpenCode не должен ронять ядро
                result = {
                    "text": "",
                    "stderr": f"{type(exc).__name__}: {exc}",
                    "cost_rub": 0.0,
                    "cost_known": False,
                }
                task["opencode_output"] = {
                    "stdout": "",
                    "stderr": str(result["stderr"])[-4000:],
                }
                self._audit(task_id, "running", "opencode_error", detail=str(exc)[:1000])
            cost = float(result.get("cost_rub", 0.0) or 0.0)
            if cost <= 0:
                cost = self._usage_cost_since(run_started)
            task["cost_so_far"] = round(float(task["cost_so_far"]) + cost, 5)
            task["engine"] = str(result.get("engine") or result.get("provider") or "")
            task["model"] = str(result.get("model") or "")
            task["cost_known"] = bool(result.get("cost_known", False))
            stdout = str(result.get("stdout") or result.get("text") or "")
            raw = result.get("raw") if isinstance(result.get("raw"), dict) else {}
            stderr = str(result.get("stderr") or raw.get("stderr") or "")
            returncode = result.get("returncode", raw.get("returncode"))
            task["opencode_output"] = {
                "stdout": stdout[-4000:],
                "stderr": stderr[-4000:],
            }
            self._audit(
                task_id,
                "running",
                "opencode",
                cost,
                detail={
                    "stdout": stdout[-3000:],
                    "stderr": stderr[-3000:],
                    "returncode": returncode,
                    "engine": task.get("engine", ""),
                    "model": task.get("model", ""),
                    "cost_known": task.get("cost_known", False),
                },
            )
            if self._check_watchdog(task):
                return {"ok": False, **self._public(task)}
            if task["cost_so_far"] > self.config.max_task_rub:
                self._finish_abort(
                    task,
                    f"стоимость {task['cost_so_far']:.2f} ₽ превысила лимит "
                    f"{self.config.max_task_rub:.2f} ₽",
                )
                return {"ok": False, **self._public(task)}
            if task.get("auto"):
                auto_limit = float(task.get("auto_budget_rub") or 0.0)
                if auto_limit and task["cost_so_far"] > auto_limit:
                    self._finish_abort(
                        task,
                        f"авто-обучение: стоимость {task['cost_so_far']:.2f} ₽ "
                        f"> лимита {auto_limit:.2f} ₽",
                    )
                    return {"ok": False, **self._public(task)}
            changed = self._worktree_has_changes(worktree)
            if not changed:
                tests = {
                    "ok": False,
                    "output": "OpenCode не дал изменений",
                    "reason": "no_changes",
                }
                task["tests"] = tests
                task["tests_ok"] = False
                self._audit(task_id, "testing", "no_changes", detail=tests["output"])
                if runs >= self.config.max_iterations:
                    self._finish_abort(task, "OpenCode не дал изменений; fix-loop исчерпан")
                    return {"ok": False, **self._public(task)}
                continue
            self._state(task, "testing")
            tests = self._call_tests(worktree, runs)
            task["tests"] = tests
            tests_ok = bool(tests.get("ok"))
            task["tests_ok"] = tests_ok
            self._audit(
                task_id, "testing", "pass" if tests_ok else "fail", detail=tests
            )
            if self._check_watchdog(task):
                return {"ok": False, **self._public(task)}
            if tests_ok:
                break
            if runs >= self.config.max_iterations:
                self._finish_abort(task, "fix-loop исчерпан: тесты не прошли")
                return {"ok": False, **self._public(task)}
        if not tests_ok:
            # Защита от случайного выхода из цикла без PASS.
            self._finish_abort(task, "тесты не PASS: review запрещён")
            return {"ok": False, **self._public(task)}
        try:
            task["diff"] = worktree.diff()
        except Exception as exc:  # noqa: BLE001
            task["diff"] = f"(diff недоступен: {exc})"
        task["tests_ok"] = True
        task["summary"] = "Тесты PASS; жду review."
        self._state(task, "review")
        self._emit(
            "agent_review",
            {
                "id": task_id,
                "review": "review",
                "diff": task["diff"],
                "tests": task["tests"],
                "tests_ok": True,
                "cost": task["cost_so_far"],
                "est_rub": task["est_rub"],
                "plan": task["plan"],
                "opencode_output": task.get("opencode_output", {}),
                "engine": task.get("engine", ""),
                "model": task.get("model", ""),
                "cost_known": task.get("cost_known", False),
                "abort_reason": "",
            },
        )
        self._audit(
            task_id, "review", "tests_pass", task["cost_so_far"], detail=task["tests"]
        )
        return {"ok": True, **self._public(task)}


    def _auto_worker(self, task: dict[str, Any]) -> None:
        """Фоновый worker auto-режима: OpenCode -> тесты -> validator -> apply."""
        try:
            self._run_b(task)
        except Exception as exc:  # noqa: BLE001 - worker не должен ронять процесс
            if task.get("state") not in ("aborted", "done"):
                self._finish_abort(task, f"auto: {type(exc).__name__}: {exc}")
            return
        if task.get("state") != "review":
            return
        try:
            self._auto_finish(task)
        except Exception as exc:  # noqa: BLE001 - auto finish не должен ронять процесс
            if task.get("state") not in ("aborted", "done"):
                self._finish_abort(task, f"auto finish: {type(exc).__name__}: {exc}")

    def _auto_finish(self, task: dict[str, Any]) -> None:
        """Проверить diff, валидатор, применить только разрешённые пути и hot reload."""
        if not task.get("tests_ok"):
            self._finish_abort(task, "авто: тесты не PASS")
            return
        worktree = task.get("_worktree")
        if worktree is None:
            self._finish_abort(task, "авто: worktree потерян")
            return

        paths = worktree.status_paths()
        skills: set[str] = set()
        tests: set[str] = set()
        unexpected: list[str] = []
        for line in paths:
            rel = line[3:].strip().strip('"').replace("\\", "/") if len(line) > 3 else ""
            if rel.startswith("skills/installed/"):
                parts = rel.split("/")
                if len(parts) >= 3 and parts[2] not in ("", ".gitkeep"):
                    skills.add(parts[2])
                else:
                    unexpected.append(rel)
            elif rel.startswith("tests/") and rel.count("/") == 1 and rel.endswith(".py"):
                tests.add(rel)
            else:
                unexpected.append(rel)

        if unexpected:
            task["auto_blocked"] = True
            task["summary"] = (
                "Нужно подтверждение: изменения вне скилла: "
                + ", ".join(unexpected[:5])
            )
            self._state(task, "review")
            self._emit(
                "agent_review",
                {
                    "id": task["id"],
                    "review": "auto_blocked",
                    "paths": unexpected,
                    "diff": task.get("diff", ""),
                },
            )
            self._audit(task["id"], "review", "auto_blocked", detail=unexpected)
            return

        if len(skills) != 1:
            self._finish_abort(
                task, f"авто: ожидался один скилл, найдено {sorted(skills)}"
            )
            return
        name = next(iter(skills))
        expected_test = {f"tests/test_{name}.py"}
        if tests and tests != expected_test:
            self._finish_abort(task, f"авто: неожиданные тесты {sorted(tests)}")
            return

        skill_dir = Path(worktree.root) / "skills" / "installed" / name
        if not skill_dir.is_dir():
            self._finish_abort(task, f"авто: нет папки {skill_dir}")
            return

        from kivi.skills.validator import validate_generated_skill

        result = validate_generated_skill(skill_dir, task["topic"])
        task["validation"] = result
        task["skill_name"] = name
        if not result.get("ok"):
            reason = "; ".join(result.get("errors") or ["неизвестная ошибка"])[:500]
            self._finish_abort(task, f"валидатор: {reason}")
            return

        applied = self._apply(
            task,
            restart=False,
            summary=f"Навык «{name}» применён, проверяю загрузку.",
            emit=False,
            terminal=False,
        )
        if not applied.get("ok"):
            return

        hot_reload = False
        try:
            registry = self._registry
            if registry is None:
                from kivi.skills.registry import get_registry

                registry = get_registry()
            registry.hot_reload()
            manifest = registry.get(name)
            from kivi.skills.planner import Planner

            found = Planner(registry, gaps=object()).match(task["topic"]) if manifest else None
            hot_reload = bool(
                manifest is not None and found is not None and found[0].name == name
            )
            if not hot_reload:
                task["error"] = "hot reload: навык не найден планировщиком"
        except Exception as exc:  # noqa: BLE001 - hot reload не должен ронять процесс
            task["error"] = f"hot reload: {type(exc).__name__}: {exc}"


        if hot_reload:
            task["pending_restart"] = False
            task["hot_reload"] = True
            task["skill_name"] = name
            task["summary"] = f"Навык «{name}» создан, проверен и подключён."
            task["terminal"] = True
            self._state(task, "done")
            self._emit(
                "info",
                {
                    "text": task["summary"],
                    "id": task["id"],
                    "skill": name,
                    "hot_reload": True,
                },
            )
            self._emit("skills_changed", {"skill": name, "added": True})
            self._audit(task["id"], "done", "hot_reload", detail=name)
            return

        task["pending_restart"] = True
        task["hot_reload"] = False
        task["summary"] = (
            f"Навык «{name}» применён, но не подтвердился после hot reload. "
            "Нужен перезапуск."
        )
        task["terminal"] = True
        self._state(task, "done")
        self._emit(
            "info",
            {
                "text": task["summary"],
                "id": task["id"],
                "skill": name,
                "hot_reload": False,
            },
        )
        self._audit(task["id"], "done", "hot_reload_failed", detail=name)

    def _review_install(self, task: dict[str, Any]) -> dict[str, Any]:
        """Показать manifest/code установки до confirm, ничего не копируя."""
        name = task["topic"] or task["source"]
        try:
            preview = self.catalog.install(name, confirm=False)
        except Exception as exc:  # noqa: BLE001
            self._finish_abort(task, f"install: {exc}")
            return {"ok": False, **self._public(task)}
        if not preview.get("ok") and not preview.get("confirm_required"):
            self._finish_abort(task, str(preview.get("error") or "install отклонён"))
            return {"ok": False, **self._public(task)}
        task["install_preview"] = preview
        task["diff"] = str(preview.get("code") or "")
        task["tests_ok"] = True  # установка проверяется sandbox/review, не test-runner
        task["summary"] = "Установка ждёт review manifest/code."
        self._state(task, "review")
        self._emit(
            "agent_review",
            {
                "id": task["id"],
                "review": "review",
                "diff": task["diff"],
                "tests": {},
                "tests_ok": True,
                "cost": 0.0,
                "plan": task["plan"],
                "install": True,
            },
        )
        self._audit(task["id"], "review", "install_preview", detail=preview.get("entry"))
        return {"ok": True, **self._public(task)}

    def _apply_install(self, task: dict[str, Any]) -> dict[str, Any]:
        name = task["topic"] or task["source"]
        try:
            result = self.catalog.install(name, confirm=True)
        except Exception as exc:  # noqa: BLE001
            self._finish_abort(task, f"install: {exc}")
            return {"ok": False, **self._public(task)}
        self._audit(
            task["id"], "install", "ok" if result.get("ok") else "fail", detail=result
        )
        if not result.get("ok"):
            self._finish_abort(task, str(result.get("error") or "install отклонён"))
            return {"ok": False, **self._public(task)}
        task["summary"] = f"Скилл установлен: {result.get('installed', name)}"
        task["terminal"] = True
        self._state(task, "done")
        self._emit("info", {"text": task["summary"]})
        return {"ok": True, **self._public(task)}

    def _run_install(self, task: dict[str, Any]) -> dict[str, Any]:
        name = task["topic"] or task["source"]
        try:
            result = self.catalog.install(name, confirm=True)
        except Exception as exc:  # noqa: BLE001
            self._finish_abort(task, f"install: {exc}")
            return {"ok": False, **self._public(task)}
        task["cost_so_far"] = 0.0
        self._audit(
            task["id"], "install", "ok" if result.get("ok") else "fail", detail=result
        )
        if not result.get("ok"):
            self._finish_abort(task, str(result.get("error") or "install отклонён"))
            return {"ok": False, **self._public(task)}
        task["summary"] = f"Скилл установлен: {result.get('installed', name)}"
        task["terminal"] = True
        self._state(task, "done")
        self._emit("info", {"text": task["summary"]})
        return {"ok": True, **self._public(task)}

    def _apply(
        self,
        task: dict[str, Any],
        *,
        restart: bool = True,
        summary: str = "",
        emit: bool = True,
        terminal: bool = True,
    ) -> dict[str, Any]:
        worktree = task.get("_worktree")
        if worktree is None:
            self._finish_abort(task, "worktree потерян")
            return {"ok": False, **self._public(task)}
        self._state(task, "applying")
        try:
            worktree.commit(f"agent {task['id']}: {task['topic']}")
            if not hasattr(worktree, "apply_paths"):
                raise RuntimeError("worktree не умеет apply_paths")
            apply_commit = worktree.apply_paths(
                f"agent: apply {task['id']} (only kivi/skills/app/tests/config)"
            )
        except Exception as exc:  # noqa: BLE001 - ошибка apply не должна ронять ядро
            self._finish_abort(task, f"apply: {exc}")
            return {"ok": False, **self._public(task)}
        task["pending_restart"] = bool(restart)
        task["merge_commit"] = apply_commit
        task["summary"] = summary or (
            "Изменения применены. Нужен перезапуск ядра."
            if restart
            else "Изменения применены."
        )
        self._audit(
            task["id"], "applying", "apply_paths", task["cost_so_far"], detail=apply_commit
        )
        if terminal:
            task["terminal"] = True
            self._state(task, "done")
        if emit:
            self._emit(
                "info",
                {
                    "text": task["summary"],
                    "id": task["id"],
                    "restart": bool(restart),
                },
            )
        return {"ok": True, **self._public(task)}

    def _finish_abort(self, task: dict[str, Any], reason: str) -> None:
        worktree = task.get("_worktree")
        if worktree is not None:
            try:
                if getattr(worktree, "created", False):
                    worktree.remove()
            except Exception as exc:  # noqa: BLE001
                logger.warning("agent: cleanup {}: {}", task["id"], exc)
        task["error"] = str(reason)
        task["abort_reason"] = str(reason)
        task["summary"] = f"Aborted: {reason}"
        task["tests_ok"] = False
        task["terminal"] = True
        self._state(task, "aborted")
        self._emit(
            "info",
            {
                "text": task["summary"],
                "id": task["id"],
                "abort_reason": task["abort_reason"],
            },
        )
        self._audit(task["id"], "aborted", "error", detail=reason)

    # --- инъекции ---

    def _worktree_has_changes(self, worktree: Any) -> bool:
        checker = getattr(worktree, "has_changes", None)
        if callable(checker):
            try:
                return bool(checker())
            except Exception as exc:  # noqa: BLE001
                logger.warning("agent: has_changes: {}", exc)
                return False
        # Старые тестовые объекты без git-статуса: не блокируем выполнение.
        return True

    def _run_code(self, prompt: str, worktree: Any) -> dict[str, Any]:
        root = getattr(worktree, "root", worktree)
        if self._opencode is not None:
            result = self._opencode(prompt, str(root))
        else:
            from kivi.brain.providers import OpenCodeCLI

            result = OpenCodeCLI(timeout=self.config.opencode_timeout_s).complete_code(
                prompt, workdir=str(root)
            )
        if isinstance(result, dict):
            return dict(result)
        return {"text": str(result)}

    def _call_tests(self, worktree: Any, iteration: int) -> dict[str, Any]:
        root = getattr(worktree, "root", worktree)
        try:
            result = self._test_runner(root, iteration)
        except TypeError:
            result = self._test_runner(root)
        except Exception as exc:  # noqa: BLE001 - тест-раннер не должен ронять ядро
            return {"ok": False, "output": f"test-runner: {type(exc).__name__}: {exc}"}
        if isinstance(result, bool):
            return {"ok": result, "output": "", "tests": {}}
        data = dict(result or {})
        data["ok"] = bool(data.get("ok"))
        return data

    def _default_test_runner(
        self,
        root: str | Path,
        iteration: int,
        *,
        test_timeout_s: float = 90.0,
        total_timeout_s: float = 180.0,
    ) -> dict[str, Any]:
        """Быстрый герметичный гейт из tests/agent_gate.txt (fail-fast, без self)."""
        root_path = Path(root)
        manifest = root_path / "tests" / "agent_gate.txt"
        try:
            lines = manifest.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return {
                "ok": False,
                "output": f"нет манифеста гейта: {manifest}",
                "tests": {},
                "reason": "agent_gate_missing",
            }
        names = [
            line.strip()
            for line in lines
            if line.strip() and not line.lstrip().startswith("#")
        ]
        if not names:
            return {
                "ok": False,
                "output": f"пустой манифест гейта: {manifest}",
                "tests": {},
                "reason": "agent_gate_missing",
            }

        deadline = time.monotonic() + max(0.0, float(total_timeout_s))
        per_limit = max(0.0, float(test_timeout_s))
        output: list[str] = []
        results: dict[str, int] = {}
        env = os.environ.copy()
        env["PYTHONPATH"] = str(root_path) + (
            os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
        )
        env["PYTHONIOENCODING"] = "utf-8"
        env["KIVI_AGENT_GATE"] = "1"

        for name in names:
            if not re.fullmatch(r"[a-z0-9_]+", name):
                return {
                    "ok": False,
                    "output": "\n".join(output),
                    "tests": results,
                    "reason": f"agent_gate_invalid_test:{name}",
                }
            path = root_path / "tests" / f"{name}.py"
            if not path.is_file():
                return {
                    "ok": False,
                    "output": "\n".join(output),
                    "tests": results,
                    "reason": f"agent_gate_missing_test:{name}",
                }
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {
                    "ok": False,
                    "output": "\n".join(output),
                    "tests": results,
                    "reason": "agent_gate_total_timeout",
                }
            per_test = min(per_limit, remaining)
            started = time.perf_counter()
            try:
                completed = subprocess.run(
                    [sys.executable, str(path)],
                    cwd=str(root_path),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=per_test,
                    env=env,
                )
            except subprocess.TimeoutExpired:
                elapsed = time.perf_counter() - started
                output.append(f"=== {name} rc=timeout {elapsed:.1f}s ===")
                reason = (
                    "agent_gate_total_timeout"
                    if remaining <= per_limit
                    else f"agent_gate_timeout:{name}"
                )
                return {
                    "ok": False,
                    "output": "\n".join(output),
                    "tests": results,
                    "reason": reason,
                }
            elapsed = time.perf_counter() - started
            rc = int(completed.returncode)
            results[name] = rc
            output.append(f"=== {name} rc={rc} {elapsed:.1f}s ===")
            output.append((completed.stdout or "")[-1500:])
            if rc != 0:
                output.append((completed.stderr or "")[-1000:])
                return {
                    "ok": False,
                    "output": "\n".join(output),
                    "tests": results,
                    "reason": f"test_failed:{name}",
                }
        return {"ok": True, "output": "\n".join(output), "tests": results, "reason": ""}

