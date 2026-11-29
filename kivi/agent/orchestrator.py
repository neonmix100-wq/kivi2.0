"""Оркестратор агента: планирование, песочница, ревью, apply/rollback.

Все изменения проходят через confirm; код выполняется только в git worktree.
OpenCode, test-runner, worktree и audit инъектируются для smoke-тестов.
"""

from __future__ import annotations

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
        self._lock = threading.RLock()
        self._tasks: dict[str, dict[str, Any]] = {}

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
        return {key: value for key, value in task.items() if not key.startswith("_")}

    def _state(self, task: dict[str, Any], state: str) -> None:
        if state not in STATES:
            raise ValueError(f"agent: неизвестное состояние {state!r}")
        task["state"] = state
        task["updated_ts"] = time.time()
        self._emit(
            "agent_state",
            {
                "id": task["id"],
                "state": state,
                "cost_so_far": round(float(task.get("cost_so_far") or 0.0), 5),
            },
        )
        self._audit(task["id"], state, "state")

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

    def _build_prompt(self, task_id: str, kind: str, topic: str) -> str:
        target = {
            "fix": "Исправь дефект в изолированной ветке, добавь/обнови тесты.",
            "feature": "Добавь функцию в изолированной ветке, добавь тесты.",
            "generate": "Создай новый скилл в skills/installed через песочницу и тесты.",
            "install": "Установи скилл из каталога после проверки manifest/sha256.",
        }.get(kind, "Выполни задачу в изолированной ветке.")
        return (
            f"# {task_id}\n\n"
            "ЗАДАЧА:\n"
            f"{topic}\n"
            f"{target}\n\n"
            "ФАЙЛЫ:\n"
            "Разрешено менять только файлы в текущем worktree; "
            "skills/installed и tests — если это требует задача.\n\n"
            "ЗАПРЕЩЕНО:\n"
            "Читать/писать .env, *.db, секреты; менять budget, single-instance и "
            "аудио-тракт без отдельного разрешения; выходить за worktree.\n\n"
            "ПРИЁМКА:\n"
            "Новые тесты проходят; обязательные регрессии проходят; diff минимален.\n\n"
            "ФОРМА СДАЧИ:\n"
            "Список изменённых файлов, тесты PASS/FAIL, краткое объяснение и diff.\n"
        )

    def _save_prompt(self, task: dict[str, Any]) -> Path:
        directory = self.config.prompts_dir
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{task['id']}.md"
        path.write_text(
            self._build_prompt(task["id"], task["kind"], task["topic"]),
            encoding="utf-8",
        )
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
        task: dict[str, Any] = {
            "id": task_id,
            "kind": kind,
            "topic": str(topic or "").strip(),
            "mode": mode,
            "source": str(source or ""),
            "state": "planning",
            "tier": chosen_tier,
            "est_rub": float(est["est_rub"]),
            "confirm_required": requires_confirm(
                chosen_tier, float(est["est_rub"]), confirm_above_rub=self.config.confirm_above_rub
            ),
            "limits": {
                "max_iterations": self.config.max_iterations,
                "max_task_rub": self.config.max_task_rub,
                "confirm_above_rub": self.config.confirm_above_rub,
            },
            "questions": self._questions(kind, str(topic)),
            "plan": (
                f"Диагноз/фича: {topic}. "
                + ("Сохранить только промпт." if mode == "A" else
                   "Создать worktree, написать код и тесты, прогнать тесты, показать diff.")
            ),
            "cost_so_far": 0.0,
            "iterations": 0,
            "tests": {},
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
            self._state(task, "aborted")
            self._audit(task_id, "aborted", "budget", detail=task["error"])
            return {"ok": False, **self._public(task)}
        self._state(task, "awaiting_confirm")
        self._emit("agent_review", {"id": task_id, "review": "start", **self._public(task)})
        return {"ok": True, **self._public(task)}

    def status(self, task_id: str | None = None) -> dict[str, Any] | list[dict[str, Any]]:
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
                    self._state(task, "done")
                    self._emit("info", {"text": task["summary"]})
                    self._audit(task_id, "done", "prompt_saved", detail=str(path))
                    return {"ok": True, **self._public(task)}
                if task["kind"] == "install":
                    return self._review_install(task)
                return self._run_b(task)
            if task["state"] == "review":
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
        self._state(task, "rolled_back")
        self._emit("info", {"text": "Откат выполнен. Перезапустить ядро?"})
        self._audit(task_id, "rolled_back", "revert", detail=task["error"])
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
        self._audit(task_id, "running", "worktree", detail=str(getattr(worktree, "root", "")))
        base_prompt = self._build_prompt(task_id, task["kind"], task["topic"])
        runs = 0
        while runs <= self.config.max_iterations:
            runs += 1
            self._state(task, "running")
            prompt = base_prompt
            if runs > 1:
                prompt += (
                    "\n\nПРЕДЫДУЩИЙ ТЕСТ НЕ ПРОШЁЛ. Исправь причину, не ослабляй тесты.\n"
                    + str(task.get("tests", {}).get("output", ""))[-3000:]
                )
                task["iterations"] += 1
            result = self._run_code(prompt, worktree)
            cost = float(result.get("cost_rub", 0.0) or 0.0)
            task["cost_so_far"] = round(float(task["cost_so_far"]) + cost, 5)
            self._audit(task_id, "running", "opencode", cost, detail=str(result)[:500])
            if task["cost_so_far"] > self.config.max_task_rub:
                self._finish_abort(
                    task,
                    f"стоимость {task['cost_so_far']:.2f} ₽ превысила лимит "
                    f"{self.config.max_task_rub:.2f} ₽",
                )
                return {"ok": False, **self._public(task)}
            self._state(task, "testing")
            tests = self._call_tests(worktree, runs)
            task["tests"] = tests
            self._audit(
                task_id, "testing", "pass" if tests.get("ok") else "fail", detail=tests
            )
            if tests.get("ok"):
                break
            if runs >= self.config.max_iterations + 1:
                self._finish_abort(task, "fix-loop исчерпан: тесты не прошли")
                return {"ok": False, **self._public(task)}
        try:
            task["diff"] = worktree.diff()
        except Exception as exc:  # noqa: BLE001
            task["diff"] = f"(diff недоступен: {exc})"
        task["summary"] = "Тесты PASS; жду review."
        self._state(task, "review")
        self._emit(
            "agent_review",
            {
                "id": task_id,
                "diff": task["diff"],
                "tests": task["tests"],
                "cost": task["cost_so_far"],
                "est_rub": task["est_rub"],
                "plan": task["plan"],
            },
        )
        self._audit(
            task_id, "review", "tests_pass", task["cost_so_far"], detail=task["tests"]
        )
        return {"ok": True, **self._public(task)}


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
        task["summary"] = "Установка ждёт review manifest/code."
        self._state(task, "review")
        self._emit(
            "agent_review",
            {
                "id": task["id"],
                "diff": task["diff"],
                "tests": {},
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
        self._state(task, "done")
        self._emit("info", {"text": task["summary"]})
        return {"ok": True, **self._public(task)}

    def _apply(self, task: dict[str, Any]) -> dict[str, Any]:
        worktree = task.get("_worktree")
        if worktree is None:
            self._finish_abort(task, "worktree потерян")
            return {"ok": False, **self._public(task)}
        self._state(task, "applying")
        try:
            worktree.commit(f"agent {task['id']}: {task['topic']}")
            merge_commit = worktree.merge(f"agent: merge {task['id']}")
        except Exception as exc:  # noqa: BLE001
            self._finish_abort(task, f"merge: {exc}")
            return {"ok": False, **self._public(task)}
        task["pending_restart"] = True
        task["merge_commit"] = merge_commit
        task["summary"] = "Изменения применены. Нужен перезапуск ядра."
        self._audit(
            task["id"], "applying", "merge", task["cost_so_far"], detail=merge_commit
        )
        self._state(task, "done")
        self._emit(
            "info",
            {"text": "Обновление готово, перезапустить ядро?", "id": task["id"]},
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
        task["summary"] = f"Aborted: {reason}"
        self._state(task, "aborted")
        self._emit(
            "agent_review", {"id": task["id"], "review": "aborted", **self._public(task)}
        )
        self._audit(task["id"], "aborted", "error", detail=reason)

    # --- инъекции ---

    def _run_code(self, prompt: str, worktree: Any) -> dict[str, Any]:
        root = getattr(worktree, "root", worktree)
        if self._opencode is not None:
            result = self._opencode(prompt, str(root))
        else:
            from kivi.brain.providers import OpenCodeCLI

            result = OpenCodeCLI().complete_code(prompt, workdir=str(root))
        return dict(result or {}) if isinstance(result, dict) else {"text": str(result)}

    def _call_tests(self, worktree: Any, iteration: int) -> dict[str, Any]:
        root = getattr(worktree, "root", worktree)
        try:
            result = self._test_runner(root, iteration)
        except TypeError:
            result = self._test_runner(root)
        if isinstance(result, bool):
            return {"ok": result, "output": "", "tests": {}}
        data = dict(result or {})
        data["ok"] = bool(data.get("ok"))
        return data

    def _default_test_runner(self, root: str | Path, iteration: int) -> dict[str, Any]:
        """В worktree гоняем smoke-тесты; результат без выхода за песочницу."""
        root_path = Path(root)
        tests = sorted(root_path.glob("tests/smoke_*.py"))
        if not tests:
            return {"ok": True, "output": "нет smoke-тестов в worktree", "tests": {}}
        output: list[str] = []
        failed = False
        for path in tests:
            completed = subprocess.run(
                [sys.executable, str(path)],
                cwd=str(root_path),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=300,
            )
            output.append(f"=== {path.name} rc={completed.returncode} ===")
            output.append((completed.stdout or "")[-2500:])
            if completed.returncode != 0:
                failed = True
                output.append((completed.stderr or "")[-1000:])
        return {"ok": not failed, "output": "\n".join(output), "tests": {}}

