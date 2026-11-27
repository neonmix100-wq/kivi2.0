"""Скилл files: найти, открыть, последние документы, разложить загрузки.

Все операции — только через брокер: он проверяет permissions.filesystem,
список skills.files_roots и skills.files_exclude. Никаких удалений:
organize только перемещает файлы в подпапки.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

CATEGORIES: dict[str, tuple[str, ...]] = {
    "docs": (
        ".pdf", ".doc", ".docx", ".txt", ".rtf", ".odt", ".xls", ".xlsx",
        ".ppt", ".pptx", ".csv", ".md", ".epub",
    ),
    "images": (
        ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".tif", ".tiff",
        ".svg", ".heic",
    ),
    "archives": (".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz"),
    "installers": (".exe", ".msi", ".apk", ".dmg", ".pkg", ".deb", ".rpm"),
    "video": (".mp4", ".mkv", ".avi", ".mov", ".wmv", ".webm", ".flv"),
    "audio": (".mp3", ".wav", ".flac", ".ogg", ".m4a", ".aac", ".wma"),
}
_SUFFIX_CATEGORY = {
    suffix: category for category, suffixes in CATEGORIES.items() for suffix in suffixes
}
_STOP_WORDS = (
    "найди", "найти", "файл", "файлы", "где", "открой", "открыть", "документ",
    "документы", "покажи", "последние", "недавние", "разложи", "загрузки",
    "папкам", "пожалуйста", "мне", "мой", "мои", "лежит", "лежат",
)
_TRIGGER_PHRASES = (
    "разложи файлы по папкам",
    "покажи последние документы",
    "разложи загрузки",
    "найди файл",
    "найти файл",
    "где файл",
    "открой файл",
    "открой документ",
)


def _clean(value: object) -> str:
    return " ".join(str(value or "").split())


def _parse_query(command: str) -> str:
    """Убрать слова-триггеры и вернуть имя/маску файла."""
    text = _clean(command).lower().replace("ё", "е")
    for phrase in _TRIGGER_PHRASES:
        text = text.replace(phrase, " ")
    words = [word for word in text.split() if word not in _STOP_WORDS]
    return " ".join(words).strip(" .,!?:;«»\"'")


def _names(items: list[dict[str, Any]], limit: int = 3) -> str:
    return ", ".join(str(item["name"]) for item in items[:limit])


def _find(ctx, query: str) -> str:
    if not query:
        return "Какой файл искать? Назови имя или часть имени."
    found = ctx.fs_find(query, limit=5)
    if not found:
        return f"Не нашла файлы по «{query}»."
    names = _names(found, 3)
    extra = len(found) - 3
    tail = f" и ещё {extra}" if extra > 0 else ""
    return f"Нашла: {names}{tail}. Открыть первый?"


def _open(ctx, query: str) -> str:
    if not query:
        return "Что открыть? Назови имя файла."
    found = ctx.fs_find(query, limit=5)
    if not found:
        return f"Не нашла файл по «{query}»."
    if len(found) > 1:
        return f"Нашла несколько: {_names(found, 3)}. Уточни, какой открыть."
    ctx.open_path(found[0]["path"])
    return f"Открываю: {found[0]['name']}."


def _recent(ctx) -> str:
    items: list[dict[str, Any]] = []
    for root in ctx.file_roots():
        try:
            items.extend(ctx.fs_recent(root, n=10))
        except Exception as exc:  # noqa: BLE001 - одна папка не должна ломать ответ
            ctx.log(f"files: recent пропустил {root}: {type(exc).__name__}")
    if not items:
        return "Не вижу недавних файлов в разрешённых папках."
    items.sort(key=lambda item: item["mtime"], reverse=True)
    return "Последние: " + _names(items, 5) + "."


def _downloads_root(ctx) -> str:
    roots = ctx.file_roots()
    for root in roots:
        if Path(root).name.lower() == "downloads":
            return root
    return roots[0] if roots else ""


def _organize(ctx) -> str:
    root = _downloads_root(ctx)
    if not root:
        return "Нет разрешённых папок для раскладки."
    try:
        items = ctx.fs_recent(root, n=10000)
    except Exception as exc:  # noqa: BLE001 - папка может отсутствовать
        return f"Не смогла прочитать загрузки: {type(exc).__name__}."
    planned = [
        (item, _SUFFIX_CATEGORY[Path(str(item["name"])).suffix.lower()])
        for item in items
        if Path(str(item["name"])).suffix.lower() in _SUFFIX_CATEGORY
    ]
    if not planned:
        return "В загрузках нечего раскладывать."
    confirmed = ctx.confirm(
        "Разложить загрузки?",
        f"Файлов: {len(planned)}",
        "Папки: docs, images, archives, installers, video, audio",
    )
    if not confirmed:
        return "Хорошо, не трогаю."
    counts: dict[str, int] = {}
    failures: list[str] = []
    for item, category in planned:
        source = str(item["path"])
        target = str(Path(root) / category / str(item["name"]))
        try:
            ctx.fs_move(source, target)
        except Exception as exc:  # noqa: BLE001 - отчёт, а не падение
            failures.append(f"{item['name']} ({type(exc).__name__})")
            continue
        counts[category] = counts.get(category, 0) + 1
    moved = sum(counts.values())
    if not moved:
        return "Не удалось переместить файлы: " + "; ".join(failures[:3])
    report = ", ".join(f"{name} — {counts[name]}" for name in sorted(counts))
    answer = f"Разложила {moved} файлов: {report}."
    if failures:
        answer += f" Не смогла: {len(failures)} (например, {failures[0]})."
    return answer


def handle(ctx, **args: Any) -> str:
    """Действие files: find|open|recent|organize."""
    action = _clean(args.get("action")).lower() or "find"
    command = _clean(args.get("command"))
    query = _clean(args.get("query")) or _parse_query(command)
    ctx.log(f"files: action={action}, query={query!r}")
    if action == "open":
        return _open(ctx, query)
    if action == "recent":
        return _recent(ctx)
    if action == "organize":
        return _organize(ctx)
    return _find(ctx, query)
