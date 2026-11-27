"""Смоук файлового скилла: поиск, недавние, открытие, раскладка загрузок.

Запуск:
    python tests/smoke_files.py

Проверяется (только tmp-каталоги, без сети и без реального открытия):
  1) fs_find: подстрока, exclude (.env/*.db/node_modules), roots, глубина ≤4;
  2) fs_recent: порядок по mtime;
  3) open_path: startfile только внутри roots, вне -> PermissionDenied;
  4) organize: confirm=True раскладывает по папкам без перезаписи,
     confirm=False ничего не двигает;
  5) planner: файловые триггеры -> files (без LLM);
  6) handler: find -> имена, open -> один матч / уточнение.
"""

from __future__ import annotations

import os
import sys
import uuid
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from kivi.config import load_config
from kivi.log import setup_logging
from kivi.skills.broker import PermissionDenied, SkillContext
from kivi.skills.loader import load
from kivi.skills.planner import Planner
from kivi.skills.registry import SkillManifest, SkillPermissions, SkillRegistry

TMP = PROJECT_ROOT / "data" / "tmp"


def check(label: str, condition: bool, detail: str = "") -> bool:
    print(("OK  " if condition else "X   ") + label + (f" — {detail}" if detail else ""))
    return bool(condition)


def write(path: Path, text: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def manifest_for(base: SkillManifest, roots: list[Path]) -> SkillManifest:
    permissions = SkillPermissions(
        network=[],
        filesystem=[str(root) for root in roots],
        tools=list(base.permissions.tools),
        risk="confirm",
    )
    return base.model_copy(update={"permissions": permissions})


def ctx_for(base: SkillManifest, roots: list[Path], confirmed: bool = True) -> SkillContext:
    ctx = SkillContext(manifest_for(base, roots))
    ctx.confirm = lambda *a, **k: confirmed  # type: ignore[method-assign]
    return ctx


def main() -> int:
    setup_logging()
    print("=== SMOKE: файлы (find/open/recent/organize) ===")
    TMP.mkdir(parents=True, exist_ok=True)
    token = uuid.uuid4().hex
    base_dir = TMP / f"files_{token}"
    root = base_dir / "root"
    outside = base_dir / "outside"
    downloads = base_dir / "Downloads"
    ok = True

    cfg = load_config().model_dump().get("skills") or {}
    roots_cfg = cfg.get("files_roots") or []
    excludes_cfg = cfg.get("files_exclude") or []
    print(f"    files_roots={roots_cfg}")
    print(f"    files_exclude={excludes_cfg}")
    ok &= check("config: files_roots заданы", bool(roots_cfg), str(roots_cfg))
    ok &= check(
        "config: files_exclude содержит .env и *.db",
        ".env" in excludes_cfg and "*.db" in excludes_cfg,
        str(excludes_cfg),
    )

    registry = SkillRegistry(
        skills_dir=PROJECT_ROOT / "skills",
        installed_dir=TMP / f"files_installed_{token}",
        db_path=TMP / f"files_skills_{token}.db",
    )
    registry.scan()
    files_manifest = registry.get("files")
    ok &= check("скилл files найден", files_manifest is not None)
    if files_manifest is None:
        print("FAIL — нет манифеста files")
        return 1
    handler = load(files_manifest)
    ok &= check(
        "tools: open_path/fs_move/confirm",
        {"open_path", "fs_move", "confirm"}
        <= set(files_manifest.permissions.tools),
        str(files_manifest.permissions.tools),
    )

    planner = Planner(registry, strategy="fuzzy_only")
    fast = planner.plan("найди файл отчёт")
    organize_plan = planner.plan("разложи загрузки")
    ok &= check(
        "planner: «найди файл отчёт» -> files/find",
        fast.get("skill") is not None
        and fast["skill"].name == "files"
        and fast.get("args", {}).get("action") == "find"
        and fast.get("source") == "fast",
        str(fast.get("args")),
    )
    ok &= check(
        "planner: «разложи загрузки» -> files/organize",
        organize_plan.get("skill") is not None
        and organize_plan["skill"].name == "files"
        and organize_plan.get("args", {}).get("action") == "organize",
        str(organize_plan.get("args")),
    )

    print("\n--- 1) fs_find: подстрока, exclude, roots, глубина ---")
    write(root / "отчёт_2026.pdf")
    write(root / "secret.db")
    write(root / ".env", "KEY=1")
    write(root / "node_modules" / "secret.txt")
    write(root / "secret_notes.txt")
    deep_found = write(root / "deep" / "a" / "b" / "c" / "глубокий_отчёт.txt")
    deep_hidden = write(root / "deep" / "a" / "b" / "c" / "d" / "глубокий_отчёт.txt")
    write(outside / "отчёт_снаружи.pdf")

    ctx = ctx_for(files_manifest, [root])
    found = ctx.fs_find("отчёт")
    names = [item["name"] for item in found]
    print(f"    найдено: {names}")
    ok &= check("подстрока в имени", "отчёт_2026.pdf" in names, str(names))
    ok &= check(
        "глубина 4 найдена, глубина 5 — нет",
        any(str(deep_found) == item["path"] for item in found)
        and not any(str(deep_hidden) == item["path"] for item in found),
        str([item["path"] for item in found]),
    )
    secret = ctx.fs_find("secret")
    secret_paths = [item["path"] for item in secret]
    print(f"    secret: {[Path(p).name for p in secret_paths]}")
    ok &= check(
        "*.db и node_modules исключены",
        all(not path.lower().endswith(".db") for path in secret_paths)
        and all("node_modules" not in path.lower() for path in secret_paths),
        str(secret_paths),
    )
    ok &= check(
        "secret_notes.txt найден",
        any(Path(path).name == "secret_notes.txt" for path in secret_paths),
        str(secret_paths),
    )
    env_hits = ctx.fs_find("env")
    ok &= check(
        ".env не отдаётся",
        all(".env" not in Path(item["path"]).name.lower() for item in env_hits),
        str([item["name"] for item in env_hits]),
    )
    denied_roots = False
    try:
        ctx.fs_find("отчёт", roots=[outside])
    except PermissionDenied:
        denied_roots = True
    ok &= check("поиск вне roots -> PermissionDenied", denied_roots)

    print("\n--- 2) fs_recent: порядок по mtime ---")
    recent_dir = base_dir / "recent"
    old = write(recent_dir / "old.txt")
    middle = write(recent_dir / "middle.txt")
    fresh = write(recent_dir / "fresh.txt")
    os.utime(old, (1_600_000_000, 1_600_000_000))
    os.utime(middle, (1_700_000_000, 1_700_000_000))
    os.utime(fresh, (1_800_000_000, 1_800_000_000))
    recent_ctx = ctx_for(files_manifest, [base_dir])
    recent = recent_ctx.fs_recent(str(recent_dir), n=5)
    recent_names = [item["name"] for item in recent]
    print(f"    recent: {recent_names}")
    ok &= check(
        "порядок mtime desc",
        recent_names[:3] == ["fresh.txt", "middle.txt", "old.txt"],
        str(recent_names),
    )

    print("\n--- 3) open_path: только внутри roots (startfile — мок) ---")
    opened: list[str] = []
    unique = write(root / "уникальный_документ.txt")
    open_ctx = ctx_for(files_manifest, [root])
    with patch("kivi.skills.broker.os.startfile", create=True, side_effect=opened.append):
        open_ctx.open_path(unique)
        outside_open_denied = False
        try:
            open_ctx.open_path(outside / "отчёт_снаружи.pdf")
        except PermissionDenied:
            outside_open_denied = True
    print(f"    startfile: {opened}")
    ok &= check(
        "startfile вызван для файла внутри roots",
        opened == [str(unique.resolve())],
        str(opened),
    )
    ok &= check("вне roots -> PermissionDenied", outside_open_denied)


    print("\n--- 4) handler: find / open / recent ---")
    find_reply = handler(ctx, action="find", query="отчёт", command="найди файл отчёт")
    print("    find:", find_reply)
    ok &= check(
        "find: имена, без полных путей, предложение открыть",
        "отчёт_2026.pdf" in find_reply
        and str(root) not in find_reply
        and "Открыть первый" in find_reply,
        find_reply,
    )
    with patch("kivi.skills.broker.os.startfile", create=True, side_effect=opened.append):
        open_reply = handler(
            open_ctx, action="open", query="уникальный", command="открой файл уникальный"
        )
    print("    open:", open_reply)
    ok &= check("open: один матч открыт", "Открываю" in open_reply, open_reply)
    multi_reply = handler(
        open_ctx, action="open", query="отчёт", command="открой файл отчёт"
    )
    print("    open multi:", multi_reply)
    ok &= check(
        "open: несколько -> уточнить, без открытия",
        "Уточни" in multi_reply,
        multi_reply,
    )
    recent_reply = handler(
        ctx_for(files_manifest, [recent_dir]),
        action="recent",
        command="покажи последние документы",
    )
    print("    recent:", recent_reply)
    ok &= check(
        "recent: 5 имён, свежие первыми",
        "fresh.txt" in recent_reply
        and recent_reply.find("fresh.txt") < recent_reply.find("old.txt"),
        recent_reply,
    )

    print("\n--- 5) organize: confirm=True раскладывает без перезаписи ---")
    write(downloads / "a.pdf", "new-a")
    write(downloads / "b.jpg")
    write(downloads / "c.zip")
    write(downloads / "d.exe")
    write(downloads / "e.mp4")
    write(downloads / "f.mp3")
    write(downloads / "g.txt")
    write(downloads / "h.unknown")
    write(downloads / "docs" / "a.pdf", "old-a")
    dl_ctx = ctx_for(files_manifest, [downloads], confirmed=True)
    organize_reply = handler(dl_ctx, action="organize", command="разложи загрузки")
    print("    organize:", organize_reply)
    ok &= check(
        "отчёт по папкам",
        "docs — 2" in organize_reply and "images — 1" in organize_reply,
        organize_reply,
    )
    ok &= check(
        "a.pdf перемещён с суффиксом, старый не перезаписан",
        not (downloads / "a.pdf").exists()
        and (downloads / "docs" / "a.pdf").read_text(encoding="utf-8") == "old-a"
        and (downloads / "docs" / "a_1.pdf").read_text(encoding="utf-8") == "new-a",
        str(sorted(p.name for p in (downloads / "docs").iterdir())),
    )
    ok &= check(
        "категории разложены",
        (downloads / "images" / "b.jpg").exists()
        and (downloads / "archives" / "c.zip").exists()
        and (downloads / "installers" / "d.exe").exists()
        and (downloads / "video" / "e.mp4").exists()
        and (downloads / "audio" / "f.mp3").exists(),
    )
    ok &= check(
        "неизвестное расширение осталось на месте",
        (downloads / "h.unknown").exists(),
    )

    print("\n--- 6) organize: confirm=False ничего не двигает ---")
    downloads_no = base_dir / "Downloads_no"
    kept = write(downloads_no / "keep.pdf")
    no_ctx = ctx_for(files_manifest, [downloads_no], confirmed=False)
    no_reply = handler(no_ctx, action="organize", command="разложи загрузки")
    print("    organize(no):", no_reply)
    ok &= check(
        "confirm=False -> файл не тронут",
        "не трогаю" in no_reply and kept.exists(),
        no_reply,
    )

    print()
    print("PASS" if ok else "FAIL — скопируй весь вывод и пришли в чат")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

