"""Брокер скиллов: единственный способ дотянуться до внешнего мира.

Скилл НЕ получает os, subprocess, environ, socket и прямой open().
В handler передаётся только SkillContext, и каждый его метод сверяется
с permissions манифеста:

    permissions.network     → какие домены можно (http_get/http_post)
    permissions.filesystem  → какие пути-префиксы можно (fs_read/fs_write/fs_list)
    permissions.tools       → какие методы брокера вообще разрешены

Дополнительно и безусловно запрещены .env* и базы данных проекта
(data/*.db: kivi.db, skills.db) — даже если папка разрешена целиком.

Использование в handler.py:
    def handle(ctx, **args) -> str:
        return ctx.now().strftime("%H:%M")
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from fnmatch import fnmatch
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests
from loguru import logger

from kivi.config import PROJECT_ROOT
from kivi.skills.registry import SkillManifest

__all__ = [
    "MAX_HTTP_BYTES",
    "MAX_LIST_ENTRIES",
    "MAX_READ_BYTES",
    "MAX_WALK_DEPTH",
    "PermissionDenied",
    "SkillContext",
    "TZ_NAME",
    "configured_file_excludes",
    "configured_file_roots",
    "project_timezone",
    "set_listen_callback",
    "set_overlay_service",
    "set_vision_router",
]

TZ_NAME = "Asia/Novosibirsk"
HTTP_TIMEOUT_DEFAULT = 15.0
MAX_HTTP_BYTES = 1_000_000  # 1 МБ на ответ сети
MAX_READ_BYTES = 1_000_000  # 1 МБ на чтение файла
MAX_LIST_ENTRIES = 5000  # предохранитель от обхода огромных папок
MAX_WALK_DEPTH = 4  # глубина поиска файлов от корня
MAX_SCAN_ENTRIES = 20000  # предохранитель от гигантских деревьев (D:\)
DEFAULT_FILE_ROOTS = (
    r"C:\Users\minea\Downloads",
    r"C:\Users\minea\Documents",
    r"C:\Users\minea\Desktop",
    "D:\\",
)
DEFAULT_FILE_EXCLUDES = (".env", "*.db", "node_modules", ".git", "Windows", "Program Files")
_DB_SUFFIXES = {".db", ".sqlite", ".sqlite3"}
_listen_callback: Callable[[bool], object] | None = None
_overlay_service: Any | None = None
_vision_router: Any | None = None


def set_listen_callback(callback: Callable[[bool], object] | None) -> None:
    """Подключить loop.set_listen к брокеру (для skills/listen_control)."""
    global _listen_callback
    _listen_callback = callback


def set_overlay_service(service: Any | None) -> None:
    """Подключить OverlayService для confirm-карточек."""
    global _overlay_service
    _overlay_service = service


def set_vision_router(router: Any | None) -> None:
    """Подключить Router ядра для skills/screen_look."""
    global _vision_router
    _vision_router = router


def _skills_config() -> dict[str, Any]:
    """Секция skills из config.yaml (пусто при ошибке)."""
    try:
        from kivi.config import get_settings

        return dict(get_settings().section("skills") or {})
    except Exception as exc:  # noqa: BLE001 - конфиг не должен ломать брокера
        logger.debug("брокер: skills.* не прочитан: {}", exc)
        return {}


def configured_file_roots() -> list[str]:
    """Разрешённые корни для файлового скилла (config skills.files_roots)."""
    raw = _skills_config().get("files_roots")
    items = raw if isinstance(raw, list) and raw else list(DEFAULT_FILE_ROOTS)
    return [" ".join(str(item).split()) for item in items if str(item).strip()]


def configured_file_excludes() -> list[str]:
    """Шаблоны исключений (config skills.files_exclude)."""
    raw = _skills_config().get("files_exclude")
    items = raw if isinstance(raw, list) and raw else list(DEFAULT_FILE_EXCLUDES)
    return [str(item).strip().lower() for item in items if str(item).strip()]


def project_timezone() -> timezone | ZoneInfo:
    """Часовой пояс проекта: Asia/Novosibirsk, при отсутствии tzdata — UTC+7."""
    try:
        return ZoneInfo(TZ_NAME)
    except ZoneInfoNotFoundError:  # noqa: PERF203 - без tzdata на Windows
        return timezone(timedelta(hours=7))


class PermissionDenied(PermissionError):
    """Скилл попытался сделать то, чего нет в его permissions."""


class SkillContext:
    """Узкий API брокера для скилла. Создаётся загрузчиком, не скиллом."""

    def __init__(self, manifest: SkillManifest, *, timeout: float = HTTP_TIMEOUT_DEFAULT) -> None:
        self.manifest = manifest
        self.project_root = PROJECT_ROOT
        self.notifications: list[str] = []
        self._http_timeout = float(timeout)

    # --- служебное ---

    @property
    def name(self) -> str:
        return self.manifest.name

    @property
    def risk(self) -> str:
        return self.manifest.permissions.risk

    def _require_tool(self, tool: str) -> None:
        allowed = list(self.manifest.permissions.tools)
        if tool not in allowed:
            raise PermissionDenied(
                f"скиллу «{self.name}» запрещён метод {tool}: "
                f"в permissions.tools {allowed or 'пусто'}"
            )

    @staticmethod
    def _resolve_path(path: str | Path) -> Path:
        candidate = Path(path)
        if not candidate.is_absolute():
            candidate = PROJECT_ROOT / candidate
        return candidate.resolve()

    @staticmethod
    def _secret_reason(resolved: Path) -> str | None:
        """Почему путь нельзя трогать даже при разрешённом префиксе."""
        for part in resolved.parts:
            lowered = part.lower()
            if lowered == ".env" or lowered.startswith(".env."):
                return "секреты (.env) недоступны скиллам"
        try:
            relative = resolved.relative_to(PROJECT_ROOT)
        except ValueError:
            relative = None
        if relative is not None and relative.parts and relative.parts[0].lower() == "data":
            if resolved.suffix.lower() in _DB_SUFFIXES:
                return "базы данных проекта закрыты для скиллов"
        return None

    @staticmethod
    def _within(resolved: Path, prefix: Path) -> bool:
        """Путь внутри префикса (Windows: без учёта регистра)."""
        target = os.path.normcase(str(resolved))
        base = os.path.normcase(str(prefix)).rstrip("\\/")
        return target == base or target.startswith(base + os.sep)

    @staticmethod
    def _excluded_name(name: str, excludes: list[str]) -> bool:
        """Имя папки/файла под исключение (case-insensitive) или скрытое."""
        lowered = str(name or "").lower()
        if lowered.startswith("."):
            return True
        return any(fnmatch(lowered, pattern) for pattern in excludes)

    def _check_fs(self, path: str | Path, tool: str | None) -> Path:
        """Проверить инструмент (если задан), запретные пути и префикс."""
        if tool is not None:
            self._require_tool(tool)
        resolved = self._resolve_path(path)
        reason = self._secret_reason(resolved)
        if reason is not None:
            raise PermissionDenied(f"запрещено обращаться к {resolved}: {reason}")
        allowed_paths = list(self.manifest.permissions.filesystem)
        for prefix in allowed_paths:
            if self._within(resolved, self._resolve_path(prefix)):
                return resolved
        raise PermissionDenied(
            f"скиллу «{self.name}» запрещён путь {resolved}: "
            f"разрешены только {allowed_paths or 'пусто'}"
        )

    def _check_network(self, url: str) -> str:
        """Домен из permissions.network (поддомены разрешённого домена тоже)."""
        parsed = urlparse(str(url))
        scheme = parsed.scheme.lower()
        if scheme not in ("http", "https"):
            raise PermissionDenied(
                f"скиллу «{self.name}» разрешены только http/https, а не {scheme or 'пусто'}"
            )
        host = (parsed.hostname or "").lower()
        if not host:
            raise PermissionDenied(f"в адресе {url!r} нет домена")
        allowed = [item.lower().lstrip(".") for item in self.manifest.permissions.network]
        if not any(host == domain or host.endswith("." + domain) for domain in allowed):
            raise PermissionDenied(
                f"скиллу «{self.name}» запрещён домен {host}: "
                f"разрешены {allowed or 'пусто'}"
            )
        return host

    # --- сеть ---

    def _request_text(
        self,
        method: str,
        url: str,
        timeout: float | None,
        payload: dict | None,
    ) -> str:
        host = self._check_network(url)
        limit = float(timeout if timeout is not None else self._http_timeout)
        try:
            with requests.request(
                method,
                url,
                json=payload,
                timeout=limit,
                allow_redirects=False,
                stream=True,
            ) as response:
                if 300 <= response.status_code < 400:
                    raise PermissionDenied(
                        f"{host} ответил редиректом {response.status_code} — переходы запрещены"
                    )
                if response.status_code >= 400:
                    raise RuntimeError(f"HTTP {response.status_code} от {host}")
                total = 0
                chunks: list[bytes] = []
                for chunk in response.iter_content(chunk_size=65536):
                    total += len(chunk)
                    if total > MAX_HTTP_BYTES:
                        raise RuntimeError(
                            f"ответ {host} больше {MAX_HTTP_BYTES} байт — обрезаю запрос"
                        )
                    chunks.append(chunk)
        except requests.RequestException as exc:
            raise RuntimeError(f"сеть недоступна ({host}): {type(exc).__name__}: {exc}") from exc
        return b"".join(chunks).decode("utf-8", errors="replace")

    def http_get(self, url: str, timeout: float | None = None) -> str:
        """GET только на домен из permissions.network. Возвращает текст ответа."""
        self._require_tool("http_get")
        return self._request_text("GET", url, timeout, None)

    def http_post(self, url: str, json: dict | None = None, timeout: float | None = None) -> str:
        """POST на домен из permissions.network. Возвращает текст ответа."""
        self._require_tool("http_post")
        return self._request_text("POST", url, timeout, json)

    # --- файловая система ---

    def fs_read(self, path: str | Path) -> str:
        """Прочитать текстовый файл внутри разрешённого префикса."""
        resolved = self._check_fs(path, "fs_read")
        if not resolved.is_file():
            raise FileNotFoundError(f"файл не найден: {resolved}")
        size = resolved.stat().st_size
        if size > MAX_READ_BYTES:
            raise RuntimeError(f"файл {resolved.name} слишком большой ({size} байт)")
        return resolved.read_text(encoding="utf-8", errors="replace")

    def fs_write(self, path: str | Path, text: str) -> str:
        """Записать текст в файл внутри разрешённого префикса (папки создаст)."""
        resolved = self._check_fs(path, "fs_write")
        resolved.parent.mkdir(parents=True, exist_ok=True)
        resolved.write_text(str(text), encoding="utf-8")
        logger.info("скилл {}: записал {} ({} симв.)", self.name, resolved, len(str(text)))
        return str(resolved)

    def fs_list(self, dir: str | Path, *, recursive: bool = False) -> list[str]:  # noqa: A002
        """Список файлов в разрешённой папке (абсолютные пути), секреты скрыты."""
        resolved = self._check_fs(dir, "fs_list")
        if not resolved.is_dir():
            raise NotADirectoryError(f"не папка: {resolved}")

        files: list[str] = []
        if recursive:
            for root, _dirs, names in os.walk(resolved):
                for name in sorted(names):
                    candidate = Path(root) / name
                    if self._secret_reason(candidate) is not None:
                        continue
                    files.append(str(candidate))
                    if len(files) >= MAX_LIST_ENTRIES:
                        return sorted(files)
        else:
            for candidate in sorted(resolved.iterdir()):
                if not candidate.is_file():
                    continue
                if self._secret_reason(candidate) is not None:
                    continue
                files.append(str(candidate))
        return sorted(files)

    def file_roots(self) -> list[str]:
        """Разрешённые корни файлового скилла, отфильтрованные по permissions."""
        allowed: list[str] = []
        for root in configured_file_roots():
            resolved = self._resolve_path(root)
            if any(
                self._within(resolved, self._resolve_path(prefix))
                for prefix in self.manifest.permissions.filesystem
            ):
                allowed.append(str(resolved))
        if allowed:
            return allowed
        # Свой манифест/тесты: берём объявленные в permissions префиксы.
        return [str(self._resolve_path(item)) for item in self.manifest.permissions.filesystem]

    @staticmethod
    def _entry(path: Path) -> dict[str, Any]:
        try:
            stat = path.stat()
        except OSError:
            stat = None
        return {
            "path": str(path),
            "name": path.name,
            "mtime": float(stat.st_mtime) if stat is not None else 0.0,
            "size": int(stat.st_size) if stat is not None else 0,
        }

    @staticmethod
    def _name_matches(name: str, query: str) -> bool:
        lowered = name.lower()
        if any(char in query for char in "*?["):
            return fnmatch(lowered, query)
        return query in lowered

    def fs_find(
        self,
        query: str,
        roots: list[str] | None = None,
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        """Найти файлы по имени: os.walk, глубина ≤4, exclude/hidden пропускаются."""
        text = " ".join(str(query or "").lower().split())
        if not text:
            raise ValueError("fs_find: пустой запрос")
        limit_value = max(1, min(50, int(limit)))
        excludes = configured_file_excludes()
        selected_roots = roots if roots is not None else self.file_roots()
        allowed_roots = [self._check_fs(root, None) for root in selected_roots]
        found: list[dict[str, Any]] = []
        scanned = 0
        for root in allowed_roots:
            if not root.is_dir():
                continue
            root_depth = len(root.parts)
            stop = False
            for dirpath, dirnames, filenames in os.walk(root):
                current = Path(dirpath)
                depth = len(current.parts) - root_depth
                if depth > MAX_WALK_DEPTH:
                    dirnames[:] = []
                    continue
                dirnames[:] = [
                    name
                    for name in sorted(dirnames)
                    if depth < MAX_WALK_DEPTH
                    and not self._excluded_name(name, excludes)
                ]
                for name in sorted(filenames):
                    scanned += 1
                    if scanned > MAX_SCAN_ENTRIES:
                        stop = True
                        break
                    candidate = current / name
                    if self._excluded_name(name, excludes):
                        continue
                    if self._secret_reason(candidate) is not None:
                        continue
                    if not self._name_matches(name, text):
                        continue
                    found.append(self._entry(candidate))
                if stop:
                    break
            if stop:
                break
        found.sort(key=lambda item: (-item["mtime"], item["name"].lower()))
        return found[:limit_value]

    def fs_recent(self, root: str, n: int = 5) -> list[dict[str, Any]]:
        """Последние файлы в папке (только верхний уровень), по mtime."""
        resolved = self._check_fs(root, None)
        if not resolved.is_dir():
            raise NotADirectoryError(f"не папка: {resolved}")
        excludes = configured_file_excludes()
        items: list[dict[str, Any]] = []
        for candidate in resolved.iterdir():
            if not candidate.is_file():
                continue
            if self._excluded_name(candidate.name, excludes):
                continue
            if self._secret_reason(candidate) is not None:
                continue
            items.append(self._entry(candidate))
        items.sort(key=lambda item: item["mtime"], reverse=True)
        return items[: max(1, int(n))]

    def open_path(self, path: str | Path) -> str:
        """Открыть файл системным приложением; только внутри roots и не exclude."""
        resolved = self._check_fs(path, "open_path")
        excludes = configured_file_excludes()
        if self._excluded_name(resolved.name, excludes):
            raise PermissionDenied(f"путь {resolved} в списке skills.files_exclude")
        if not resolved.is_file():
            raise FileNotFoundError(f"файл не найден: {resolved}")
        if os.name != "nt":
            raise RuntimeError("open_path поддерживается только на Windows")
        os.startfile(str(resolved))  # type: ignore[attr-defined]
        logger.info("скилл {}: открыл {}", self.name, resolved)
        return str(resolved)

    @staticmethod
    def _free_target(target: Path) -> Path:
        """Не перезаписывать: при занятом имени добавить _1, _2, …"""
        if not target.exists():
            return target
        for index in range(1, 1000):
            candidate = target.with_name(f"{target.stem}_{index}{target.suffix}")
            if not candidate.exists():
                return candidate
        raise RuntimeError(f"не нашла свободное имя для {target.name}")

    def fs_move(self, src: str | Path, dst: str | Path) -> str:
        """Переместить файл/папку внутри roots; существующее не перезаписывается."""
        source = self._check_fs(src, "fs_move")
        destination = self._check_fs(dst, "fs_move")
        excludes = configured_file_excludes()
        if self._excluded_name(source.name, excludes):
            raise PermissionDenied(f"путь {source} в списке skills.files_exclude")
        if not source.exists():
            raise FileNotFoundError(f"нет источника: {source}")
        if source.is_dir() and self._within(destination, source):
            raise PermissionDenied("нельзя переместить папку внутрь самой себя")
        target = destination
        if destination.is_dir() or str(dst).endswith(("\\", "/")):
            target = destination / source.name
        target.parent.mkdir(parents=True, exist_ok=True)
        target = self._free_target(target)
        shutil.move(str(source), str(target))
        logger.info("скилл {}: переместил {} -> {}", self.name, source, target)
        return str(target)

    # --- своя громкость ---

    def get_self_volume(self) -> float:
        """Текущая громкость голоса Киви (0..1). Нужен tool self_volume."""
        self._require_tool("self_volume")
        from kivi.prefs import get_tts_volume

        return get_tts_volume()

    def set_self_volume(self, value: float) -> float:
        """Изменить громкость голоса Киви (0..1). Нужен tool self_volume."""
        self._require_tool("self_volume")
        from kivi.prefs import set_tts_volume

        return set_tts_volume(value)

    # --- память через vault (skills/remember) ---

    def _memory_root(self) -> Path:
        """Проверить, что скиллу разрешён vault, и вернуть его корень."""
        self._require_tool("self_memory")
        from kivi.memory.vault import vault_root

        root = vault_root().resolve()
        allowed = [self._resolve_path(item) for item in self.manifest.permissions.filesystem]
        if not any(self._within(root, prefix) for prefix in allowed):
            raise PermissionDenied(
                f"скиллу «{self.name}» запрещён vault {root}: "
                f"разрешены только {allowed or 'пусто'}"
            )
        return root

    def vault_add_schedule(self, when: str, what: str) -> bool:
        """Добавить событие в memory/schedule.md. Нужен tool self_memory."""
        root = self._memory_root()
        from kivi.memory.vault import add_schedule

        return bool(add_schedule(when, what, path=root))

    def vault_add_schedule_line(self, line: str) -> bool:
        """Добавить готовую каноническую строку расписания. Нужен tool self_memory."""
        root = self._memory_root()
        from kivi.memory.vault import add_schedule_line

        return bool(add_schedule_line(line, path=root))

    def vault_add_task(self, what: str) -> bool:
        """Добавить задачу в memory/tasks.md. Нужен tool self_memory."""
        root = self._memory_root()
        from kivi.memory.vault import add_task

        return bool(add_task(what, "open", path=root))

    def vault_add_preference(self, what: str) -> bool:
        """Добавить предпочтение в memory/profile.md. Нужен tool self_memory."""
        root = self._memory_root()
        from kivi.memory.vault import add_preference

        return bool(add_preference(what, path=root))

    def vault_add_fact(self, what: str) -> bool:
        """Добавить факт в memory/profile.md. Нужен tool self_memory."""
        root = self._memory_root()
        from kivi.memory.vault import add_fact

        return bool(add_fact(what, kind="profile", path=root))

    # --- напоминания ---

    def scheduler(self, time: str, what: str) -> str:
        """Записать напоминание. Нужен tool scheduler."""
        self._require_tool("scheduler")
        from kivi.skills.reminders import add_reminder

        return add_reminder(str(time), str(what))

    def reminders_list(self) -> list[dict]:
        """Ближайшие pending-напоминания. Нужен tool reminders_read."""
        self._require_tool("reminders_read")
        from kivi.skills.reminders import list_reminders

        return list_reminders()

    def extract_keywords(self, command: str) -> dict[str, list[str]]:
        """LLM cheap/intent: keywords и date_refs для recall. Нужен llm_intent."""
        self._require_tool("llm_intent")
        from kivi.skills.recall import extract_entities

        entities = extract_entities(str(command))
        return {"keywords": entities.keywords, "date_refs": entities.date_refs}

    def extract_schedule(self, command: str) -> dict[str, str]:
        """LLM cheap/intent: days/start/end/what события. Нужен llm_intent."""
        self._require_tool("llm_intent")
        from kivi.skills.schedule_extract import extract_schedule

        return dict(extract_schedule(str(command)) or {})

    def reminders_clear(self) -> int:
        """Удалить pending-напоминания. Нужен tool reminders_write."""
        self._require_tool("reminders_write")
        from kivi.skills.reminders import clear_reminders

        return int(clear_reminders())

    # --- управление прослушкой / подтверждения / каталог ---

    def set_listen(self, enabled: bool) -> bool:
        """Включить/выключить обработку VAD-фраз. Нужен tool listen."""
        self._require_tool("listen")
        callback = _listen_callback
        if callback is None:
            raise RuntimeError("loop.set_listen недоступен")
        return bool(callback(bool(enabled)))

    def confirm(self, title: str, body: str = "", details: str = "") -> bool:
        """Показать confirm-карточку. Нет UI -> False. Нужен tool confirm."""
        self._require_tool("confirm")
        service = _overlay_service
        if service is None:
            return False
        try:
            return bool(service.confirm(str(title), str(body), str(details)))
        except Exception as exc:  # noqa: BLE001 - отсутствие UI не должно падать
            logger.warning("скилл {}: confirm недоступен: {}", self.name, exc)
            return False

    def screenshot(self):
        """Снять основной монитор. Нужен tool screenshot."""
        self._require_tool("screenshot")
        from kivi.vision.screen import capture_screen

        return capture_screen()

    def vision(self, image_png: bytes, prompt: str) -> dict[str, Any]:
        """Отправить PNG в vision-тир Router. Нужен tool vision."""
        self._require_tool("vision")
        router = _vision_router
        if router is None:
            raise RuntimeError("vision Router недоступен")
        import base64

        data_url = "data:image/png;base64," + base64.b64encode(bytes(image_png)).decode(
            "ascii"
        )
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": str(prompt)},
                    {"type": "image_url", "image_url": {"url": data_url}},
                ],
            }
        ]
        result = router.complete(messages, task_type="vision")
        return dict(result or {})

    def skills_list(self) -> list[dict[str, str]]:
        """Включённые скиллы для capabilities. Нужен tool skills_read."""
        self._require_tool("skills_read")
        from kivi.skills.registry import get_registry

        return [
            {
                "name": manifest.name,
                "description": manifest.description,
                "category": manifest.category,
            }
            for manifest in get_registry().list_enabled()
        ]

    # --- безобидные методы: доступны всегда ---

    def notify(self, text: str) -> None:
        """Показать пользователю сообщение (лог; позже — оверлей)."""
        message = " ".join(str(text).split())
        if not message:
            return
        self.notifications.append(message)
        logger.info("скилл {}: {}", self.name, message)

    def ask(self, question: str) -> None:
        """Вопрос пользователю. Оверлея ещё нет, ответа тоже — возвращает None."""
        logger.debug("скилл {}: вопрос остался без ответа: {}", self.name, question)
        return None

    def now(self) -> datetime:
        """Текущее время в часовом поясе проекта."""
        return datetime.now(project_timezone())

    def log(self, msg: str) -> None:
        """Отладочная запись в лог от имени скилла."""
        logger.debug("[{}] {}", self.name, msg)
