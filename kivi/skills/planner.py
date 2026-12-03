"""Планировщик умений: команда -> скилл, аргументы и пробелы.

Стратегии (config.yaml -> planner.strategy):
  * llm_with_fallback — сначала LLM-планировщик, при сбое -> difflib-подсказка/chat;
  * llm_only          — только LLM + difflib-подсказка при сбое, без action_gap;
  * fuzzy_only        — только difflib (офлайн, тесты).

Если умения нет, план получает route:
  * chat       — разговор/генерация, пробел НЕ пишется;
  * search     — живые данные, пробел пишет loop только если поиск пуст;
  * action_gap — действие без инструмента, пробел пишется здесь.

Использование:
    from kivi.skills.planner import Planner, get_top_gaps
    planner = Planner()                       # общий реестр проекта
    found = planner.match("который час")      # (manifest, {}) | None
    plan = planner.plan("который час")
    # {"skill": manifest|None, "args": {...}, "missing": [...],
    #  "route": "skill|chat|search|action_gap", "source": "llm"}
    get_top_gaps(10)                          # топ пробелов по частоте
"""

from __future__ import annotations

from typing import Any

from loguru import logger

from kivi.brain.selfmodel import (
    is_capabilities_list_question,
    is_contextual_self_question,
    is_meta_question,
)
from kivi.skills.gaps import GapLog, get_gap_log
from kivi.skills.llm_planner import (
    DEFAULT_CATALOG_TOKENS,
    last_call,
    plan_with_llm,
)
from kivi.skills.registry import SkillManifest, SkillRegistry, get_registry

__all__ = [
    "DEFAULT_MIN_SCORE",
    "DEFAULT_STRATEGY",
    "STRATEGIES",
    "Planner",
    "get_top_gaps",
]

# Порог для planner: нечёткие совпадения слабее 0.75 не берём,
# чтобы «покажи фильм» не улетало в file_search.
DEFAULT_MIN_SCORE = 0.75

# action_gap допустим только для короткого императивного действия над миром.
_ACTION_VERBS = (
    "включи", "выключи", "открой", "закрой", "отправь", "позвони", "купи",
    "закажи", "поставь", "удали", "создай", "переключи", "запусти", "останови",
    "напиши", "переведи", "установи", "настрой", "добавь", "измени", "сделай",
    "покажи", "запиши", "сохрани", "переименуй", "перемести", "скопируй",
)
_ACTION_BLOCKERS = (
    "почему", "зачем", "что ты", "что тебе", "как ты", "расскажи", "объясни",
    "нравится", "думаешь", "помнишь", "заладила", "скрипт", "повтор", "озвучк",
    "личност", "мешает", "исправ", "ошибк",
)


def _is_imperative_action(command: str) -> bool:
    """Императивное действие над миром; длинные/мета/описательные — нет."""
    text = " ".join(str(command or "").replace("ё", "е").lower().split())
    if not text or len(text) > 200 or len(text.split()) > 30:
        return False
    if is_meta_question(text) or is_capabilities_list_question(text):
        return False
    if any(marker in text for marker in _ACTION_BLOCKERS):
        return False
    words = text.split()
    return any(word.strip(".,!?:;") in _ACTION_VERBS for word in words[:4])


STRATEGIES = ("llm_with_fallback", "llm_only", "fuzzy_only")
DEFAULT_STRATEGY = "llm_with_fallback"
PLAN_CACHE_MAX = 50  # повторный одинаковый запрос не должен стоить planner-вызова
# Поправки зависят от предыдущей пары реплик — их кэшируем с историей в ключе.
CORRECTION_HINTS = ("я просил", "я просила", "а не", "не то", "опять", "снова", "поправ")
# Файловые команды маршрутизируем без LLM: триггеры однозначные.
FILE_ROUTES: tuple[tuple[str, str], ...] = (
    ("разложи файлы по папкам", "organize"),
    ("покажи последние документы", "recent"),
    ("разложи загрузки", "organize"),
    ("открой документ", "open"),
    ("найди файл", "find"),
    ("найти файл", "find"),
    ("открой файл", "open"),
    ("где файл", "find"),
    ("последние документы", "recent"),
)
_FILE_STOP_WORDS = (
    "найди", "найти", "файл", "файлы", "где", "открой", "открыть", "документ",
    "документы", "покажи", "последние", "недавние", "разложи", "загрузки",
    "папкам", "пожалуйста", "мне", "мой", "мои", "лежит", "лежат",
)


def _file_query(command: str, phrase: str) -> str:
    """Имя файла из фразы: убрать триггер и служебные слова."""
    text = command.lower().replace("ё", "е").replace(phrase, " ")
    words = [word for word in text.split() if word not in _FILE_STOP_WORDS]
    return " ".join(words).strip(" .,!?:;«»\"'")


def _planner_config() -> dict[str, Any]:
    """Секция planner из config.yaml (пусто, если конфиг недоступен)."""
    try:
        from kivi.config import load_config

        return dict(load_config().model_dump().get("planner") or {})
    except Exception as exc:  # noqa: BLE001 - конфиг не должен ронять планировщик
        logger.debug("планировщик: planner.* не прочитан: {}", exc)
        return {}


def get_top_gaps(limit: int = 10) -> list[dict[str, Any]]:
    """Топ пробелов в умениях по частоте — для отчётов и будущего UI."""
    return get_gap_log().stats_by_intent(top=max(1, int(limit)))



class Planner:
    """Выбирает умение под команду: LLM-планировщик + difflib-фолбэк."""

    def __init__(
        self,
        registry: SkillRegistry | None = None,
        *,
        min_score: float = DEFAULT_MIN_SCORE,
        strategy: str | None = None,
        router: Any | None = None,
        gaps: GapLog | None = None,
        catalog_max_tokens: int | None = None,
        fallback_on_parse_error: bool | None = None,
    ) -> None:
        config = _planner_config()
        self.registry = registry if registry is not None else get_registry()
        self.min_score = float(min_score)

        chosen = str(strategy or config.get("strategy") or DEFAULT_STRATEGY).strip()
        if chosen not in STRATEGIES:
            raise ValueError(
                f"planner.strategy={chosen!r}: ожидалось одно из {STRATEGIES}"
            )
        self.strategy = chosen

        try:
            tokens = int(config.get("catalog_max_tokens") or DEFAULT_CATALOG_TOKENS)
        except (TypeError, ValueError):
            tokens = DEFAULT_CATALOG_TOKENS
        self.catalog_max_tokens = int(catalog_max_tokens or tokens)

        if fallback_on_parse_error is None:
            fallback_on_parse_error = bool(config.get("fallback_on_parse_error", True))
        self.fallback_on_parse_error = bool(fallback_on_parse_error)

        self.router = router
        self.gaps = gaps if gaps is not None else get_gap_log()
        # Кэш планов: ключ — команда + последняя пара реплик истории.
        self._plan_cache: dict[str, dict[str, Any]] = {}

    def _fast_plan(self, command: str) -> dict[str, Any] | None:
        """Правила без LLM: мета-вопросы и однозначные файловые команды.

        Курс/погода fast-правил НЕ имеют: сущности извлекает LLM-планировщик,
        иначе жадные триггеры отвечают не про ту валюту/монету.
        """
        if is_capabilities_list_question(command):
            manifest = self.registry.get("capabilities")
            if manifest is not None and manifest.enabled:
                logger.info("планировщик: список умений -> capabilities (без LLM)")
                return {
                    "skill": manifest,
                    "args": {"command": command},
                    "missing": [],
                    "source": "fast",
                    "route": "skill",
                    "gap_id": None,
                }
        lowered = command.lower().replace("ё", "е")
        for phrase, action in FILE_ROUTES:
            if phrase not in lowered:
                continue
            manifest = self.registry.get("files")
            if manifest is None or not manifest.enabled:
                return None
            logger.info("планировщик: файлы -> {} (без LLM)", action)
            return {
                "skill": manifest,
                "args": {
                    "action": action,
                    "query": _file_query(command, phrase),
                    "command": command,
                },
                "missing": [],
                "source": "fast",
                "route": "skill",
                "gap_id": None,
            }
        return None

    def match(self, command: str) -> tuple[SkillManifest, dict[str, Any]] | None:
        """Топ-1 скилл, если оценка не ниже порога и он не отключён. Иначе None."""
        for manifest, score in self.registry.search(command):
            if score < self.min_score:
                break  # список отсортирован по убыванию оценки
            if self.registry.should_disable(manifest.name):
                logger.warning(
                    "скилл {} пропущен: отключён после ошибок подряд", manifest.name
                )
                continue
            return manifest, {}
        return None

    @staticmethod
    def _cache_key(text: str, history: list[dict] | None) -> str:
        """Ключ кэша: команда; для поправок ещё и последняя пара реплик."""
        lowered = text.lower().replace("ё", "е")
        if not any(hint in lowered for hint in CORRECTION_HINTS):
            return lowered
        tail = [
            str(item.get("text") or item.get("content") or "")
            for item in list(history or [])[-2:]
        ]
        return "|".join([lowered, *tail])

    def plan(
        self, command: str, history: list[dict] | None = None
    ) -> dict[str, Any]:
        """План обработки команды; одинаковый повтор берётся из кэша."""
        text = " ".join(str(command or "").split())
        if not text:
            return {
                "skill": None,
                "args": {},
                "missing": [],
                "source": "none",
                "route": "chat",
                "gap_id": None,
            }
        key = self._cache_key(text, history)
        cached = self._plan_cache.get(key)
        if cached is not None:
            logger.info("планировщик: план из кэша '{}'", text[:40])
            reused = dict(cached)
            reused["cached"] = True
            return reused
        plan = self._plan_uncached(text, history)
        if len(self._plan_cache) >= PLAN_CACHE_MAX:
            self._plan_cache.clear()
        self._plan_cache[key] = dict(plan)
        return plan

    def _plan_uncached(
        self, command: str, history: list[dict] | None = None
    ) -> dict[str, Any]:
        """План обработки команды: скилл+аргументы или missing с причиной."""
        text = str(command or "").strip()
        if not text:
            return {
                "skill": None,
                "args": {},
                "missing": [],
                "source": "none",
                "route": "chat",
                "gap_id": None,
            }

        fast = self._fast_plan(text)
        if fast is not None:
            return fast

        missing: list[dict[str, str]] = []
        attempted: str | None = None

        if self.strategy != "fuzzy_only":
            skill_name, args, llm_missing = plan_with_llm(
                text,
                history=history,
                registry=self.registry,
                router=self.router,
                max_tokens=self.catalog_max_tokens,
            )
            meta = last_call()
            if is_contextual_self_question(text):
                # Контекстные вопросы о себе/доступе — всегда chat по истории.
                return self._missing_plan(
                    text,
                    [],
                    None,
                    source="llm" if meta.get("ok") else "none",
                    route="chat",
                )
            if skill_name is not None:
                manifest = self.registry.get(skill_name)
                if manifest is not None and manifest.enabled:
                    if manifest.name == "capabilities" and not is_capabilities_list_question(text):
                        # Контекстная жалоба/вопрос о себе — chat, не список.
                        return self._missing_plan(
                            text, [], skill_name, source="llm", route="chat"
                        )
                    plan_args = dict(args or {})
                    if manifest.name in ("recall", "capabilities"):
                        plan_args.setdefault("command", text)
                    return {
                        "skill": manifest,
                        "args": plan_args,
                        "missing": [],
                        "source": "llm",
                        "route": "skill",
                        "gap_id": None,
                    }
                logger.warning(
                    "планировщик: скилл {!r} пропал из реестра — ответ невалиден",
                    skill_name,
                )

            attempted = meta.get("skill_attempted")
            if meta.get("ok"):
                route = str(meta.get("route") or "").strip().lower()
                if route not in ("search", "action_gap", "chat", "learn"):
                    route = "chat"
                if route == "action_gap":
                    if not llm_missing or not _is_imperative_action(text):
                        route = "chat"
                        missing = []
                    else:
                        missing = list(llm_missing)
                elif route == "learn":
                    missing = list(llm_missing)
                else:
                    # chat и search закрываются без записи пробела.
                    missing = []
                return self._missing_plan(
                    text, missing, attempted, source="llm", route=route
                )
            # parse_error/пустой ответ/невалидный JSON: НИКОГДА не action_gap.
            logger.info(
                "планировщик: LLM не дала валидный план ({}) — difflib только "
                "как подсказка скилла, иначе chat",
                meta.get("reason"),
            )

        found = self.match(text)
        if found is not None:
            manifest, args = found
            # Контекстные вопросы о себе не должны уходить в capabilities.
            if manifest.name == "capabilities" and not is_capabilities_list_question(text):
                found = None
            elif is_contextual_self_question(text):
                found = None
        if found is not None:
            manifest, args = found
            plan_args = dict(args or {})
            if manifest.name in ("recall", "capabilities"):
                plan_args.setdefault("command", text)
            return {
                "skill": manifest,
                "args": plan_args,
                "missing": [],
                "source": "fuzzy",
                "route": "skill",
                "gap_id": None,
            }

        # Нет уверенного скилла — это разговор, а не пробел в умениях.
        return self._missing_plan(
            text, [], attempted, source="none", route="chat"
        )

    def _missing_plan(
        self,
        command: str,
        missing: list[dict[str, str]],
        attempted: str | None,
        *,
        source: str,
        route: str,
    ) -> dict[str, Any]:
        """Разговор/поиск — без пробела; action_gap — записываем и возвращаем id."""
        gap_id: int | None = None
        if route == "action_gap":
            if not missing:
                missing = [{"capability": command, "why": "нет умения для действия"}]
            gap_id = self._record_gap(command, missing, attempted)
        elif route == "learn":
            missing = list(missing)
        else:
            missing = []
        return {
            "skill": None,
            "args": {},
            "missing": missing,
            "source": source,
            "route": route,
            "gap_id": gap_id,
        }

    def _record_gap(
        self,
        command: str,
        missing: list[dict[str, str]],
        attempted: str | None = None,
    ) -> int | None:
        """Записать пробел в capability_gaps. Возвращает id строки (None при сбое)."""
        entry = missing[0] if missing else {}
        capability = str(entry.get("capability") or command).strip() or command
        why = str(entry.get("why") or "нет подходящего скилла").strip()
        try:
            return self.gaps.record_gap(
                command=command,
                user_intent=capability,
                skill_attempted=attempted,
                why=why,
            )
        except Exception as exc:  # noqa: BLE001 - журнал не критичен для ответа
            logger.warning("планировщик: не удалось записать пробел: {}", exc)
            return None
