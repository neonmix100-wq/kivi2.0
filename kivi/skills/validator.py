"""Детерминированный валидатор сгенерированного скилла.

Проверяет контракт манифеста, безопасность handler.py, вызов без args,
покрытие триггеров, Planner.match и тест скилла. Никаких сетевых вызовов,
установок или изменений в проекте валидатор не делает.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

import yaml

__all__ = ["validate_generated_skill"]

FORBIDDEN_IMPORTS = (
    "os",
    "subprocess",
    "socket",
    "requests",
    "httpx",
    "urllib",
    "http",
    "ftplib",
    "smtplib",
    "ctypes",
    "multiprocessing",
)
FORBIDDEN_CALLS = (
    "os.system",
    "os.popen",
    "eval(",
    "exec(",
    "__import__(",
    "open(",
    "ctx.http_",
    "ctx.fs_",
)
PERMISSION_KEYS = {"network", "filesystem", "tools", "risk"}
REQUIRES_KEYS = {"python", "binaries", "env", "hardware"}


def _new_result() -> dict[str, Any]:
    return {
        "ok": False,
        "name": "",
        "errors": [],
        "warnings": [],
        "match": "",
        "output": "",
    }


def _error(result: dict[str, Any], text: str) -> None:
    result["errors"].append(str(text))


def _static_errors(code: str) -> list[str]:
    errors: list[str] = []
    if "def handle(" not in code:
        errors.append("handler.py: нет def handle(")
    for module in FORBIDDEN_IMPORTS:
        if f"import {module}" in code or f"from {module}" in code:
            errors.append(f"handler.py: запрещён импорт {module}")
    for needle in FORBIDDEN_CALLS:
        if needle in code:
            errors.append(f"handler.py: запрещён вызов {needle}")
    return errors


def _call_handler(manifest: Any, timeout: float) -> tuple[str, str]:
    """Вернуть (output, error). Исключения не выходят наружу."""
    from kivi.skills.broker import SkillContext
    from kivi.skills.loader import load

    try:
        func = load(manifest)
    except Exception as exc:  # noqa: BLE001
        return "", f"handler: {type(exc).__name__}: {exc}"
    box: dict[str, Any] = {}

    def target() -> None:
        try:
            box["result"] = func(SkillContext(manifest))
        except BaseException as exc:  # noqa: BLE001 - ошибка скилла не выходит
            box["error"] = exc

    thread = threading.Thread(target=target, name="validator-handler", daemon=True)
    thread.start()
    thread.join(max(0.1, float(timeout)))
    if thread.is_alive():
        return "", f"handler не уложился в {timeout:.1f} с"
    if "error" in box:
        exc = box["error"]
        return "", f"handler: {type(exc).__name__}: {exc}"
    value = box.get("result")
    if not isinstance(value, str) or not value.strip():
        return "", "handler вернул пустой или не строковый результат"
    return value.strip(), ""


def validate_generated_skill(
    skill_dir: str | Path,
    original_request: str,
    *,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Проверить сгенерированный скилл; вернуть отчёт без исключений наружу."""
    result = _new_result()
    try:
        from kivi.skills.registry import phrase_score, SkillManifest

        path = Path(skill_dir).resolve()
        if path.parent.name != "installed" or path.parent.parent.name != "skills":
            _error(result, "скилл должен лежать в skills/installed/<name>")
            return result

        manifest_path = path / "skill.yaml"
        if not manifest_path.is_file():
            _error(result, "нет skill.yaml")
            return result
        try:
            raw = yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError) as exc:
            _error(result, f"skill.yaml: не удалось прочитать: {exc}")
            return result
        if not isinstance(raw, dict):
            _error(result, "skill.yaml: ожидался словарь")
            return result
        try:
            manifest = SkillManifest.model_validate(raw).model_copy(
                update={"path": path}
            )
        except Exception as exc:  # noqa: BLE001 - ValidationError и др.
            _error(result, f"skill.yaml: {type(exc).__name__}: {exc}")
            return result
        result["name"] = manifest.name

        if manifest.name != path.name:
            _error(result, f"name не совпадает с папкой: {manifest.name} != {path.name}")
        if re.fullmatch(r"[a-z][a-z0-9_]{2,40}", manifest.name) is None:
            _error(result, f"name не является slug: {manifest.name!r}")
        if manifest.source.kind != "generated":
            _error(result, "source.kind должен быть generated")
        if manifest.enabled is not True:
            _error(result, "скилл должен быть enabled: true")
        if not str(manifest.description or "").strip():
            _error(result, "description пустой")
        if len(manifest.triggers) < 3:
            _error(result, "triggers: нужно не меньше 3")
        if len(manifest.intents) < 2:
            _error(result, "intents: нужно не меньше 2")

        permissions = manifest.permissions
        requires = manifest.requires
        if permissions.risk != "safe":
            _error(result, "permissions.risk должен быть safe")
        if permissions.network:
            _error(result, "permissions.network должен быть пустым")
        if permissions.filesystem:
            _error(result, "permissions.filesystem должен быть пустым")
        if permissions.tools:
            _error(result, "permissions.tools должен быть пустым")
        if requires.binaries:
            _error(result, "requires.binaries должен быть пустым")
        if requires.env:
            _error(result, "requires.env должен быть пустым")
        if requires.hardware:
            _error(result, "requires.hardware должен быть пустым")
        extra_permissions = set((permissions.model_extra or {}).keys())
        extra_requires = set((requires.model_extra or {}).keys())
        if extra_permissions - PERMISSION_KEYS:
            _error(
                result,
                "permissions: лишние ключи "
                + ", ".join(sorted(extra_permissions - PERMISSION_KEYS)),
            )
        if extra_requires - REQUIRES_KEYS:
            _error(
                result,
                "requires: лишние ключи "
                + ", ".join(sorted(extra_requires - REQUIRES_KEYS)),
            )

        if result["errors"]:
            return result

        handler_path = path / "handler.py"
        try:
            code = handler_path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            _error(result, f"handler.py: не удалось прочитать: {exc}")
            return result
        if len(code.encode("utf-8")) > 200_000:
            _error(result, "handler.py: слишком большой файл")
            return result
        result["errors"].extend(_static_errors(code))
        if result["errors"]:
            return result

        output, handler_error = _call_handler(manifest, float(timeout))
        if handler_error:
            _error(result, handler_error)
            return result
        result["output"] = output


        phrases = [*manifest.triggers, *manifest.intents]
        best = max(
            (phrase_score(item, original_request) for item in phrases), default=0.0
        )
        if best < 0.85:
            _error(result, "triggers не покрывают исходную фразу")
            return result

        try:
            from kivi.skills.registry import get_registry, normalize_text

            existing = get_registry()
            own = {normalize_text(item) for item in manifest.triggers}
            for other in existing.list_enabled():
                if other.name == manifest.name:
                    continue
                foreign = {normalize_text(item) for item in other.triggers}
                overlap = own & foreign
                if overlap:
                    _error(
                        result,
                        f"triggers пересекаются с {other.name}: "
                        + ", ".join(sorted(overlap)[:3]),
                    )
                    break
        except Exception:  # noqa: BLE001 - проверка пересечения не должна падать
            pass
        if result["errors"]:
            return result

        from kivi.skills.planner import Planner
        from kivi.skills.registry import SkillRegistry

        with tempfile.TemporaryDirectory(prefix="kivi_validator_") as tmp:
            registry = SkillRegistry(
                skills_dir=Path(tmp) / "skills",
                installed_dir=path.parent,
                db_path=Path(tmp) / "skills.db",
            )
            registry.scan()
            planner = Planner(registry, gaps=object())
            found = planner.match(original_request)
        if found is None:
            _error(result, "Planner.match не нашёл скилл")
        elif found[0].name != manifest.name:
            _error(result, f"Planner.match выбрал {found[0].name}")
        else:
            result["match"] = found[0].name
        if result["errors"]:
            return result

        worktree = path.parents[2]
        test_path = worktree / "tests" / f"test_{manifest.name}.py"
        if not test_path.is_file():
            _error(result, f"нет tests/test_{manifest.name}.py")
            return result
        env = {
            **os.environ,
            "PYTHONPATH": str(worktree)
            + os.pathsep
            + os.environ.get("PYTHONPATH", ""),
            "PYTHONIOENCODING": "utf-8",
        }
        try:
            completed = subprocess.run(
                [sys.executable, str(test_path)],
                cwd=str(worktree),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=float(timeout),
                env=env,
            )
        except subprocess.TimeoutExpired:
            _error(result, f"тест не уложился в {float(timeout):.1f} с")
            return result
        except OSError as exc:
            _error(result, f"тест не запустился: {exc}")
            return result
        test_output = (completed.stdout or "") + (completed.stderr or "")
        if completed.returncode != 0 or "PASS" not in test_output:
            tail = test_output[-500:].strip()
            _error(result, f"тест: rc={completed.returncode}; {tail}")
            return result

        result["ok"] = not result["errors"]
        return result
    except Exception as exc:  # noqa: BLE001 - наружу исключения не отдаём
        _error(result, f"validator: {type(exc).__name__}: {exc}")
        result["ok"] = False
        return result


def main() -> int:
    """CLI: python -m kivi.skills.validator <skill_dir> [original_request]."""
    if len(sys.argv) < 2:
        result = _new_result()
        _error(result, "usage: validator.py <skill_dir> [original_request]")
    else:
        request = " ".join(sys.argv[2:]).strip()
        result = validate_generated_skill(sys.argv[1], request)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

