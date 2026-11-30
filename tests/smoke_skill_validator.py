"""Герметичный смоук контракта и валидатора сгенерированного скилла."""

from __future__ import annotations

import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from kivi.agent.audit import AuditLog
from kivi.agent.orchestrator import AgentConfig, AgentOrchestrator
from kivi.agent.skill_contract import GENERATED_SKILL_CONTRACT
from kivi.skills.validator import validate_generated_skill

TMP = PROJECT_ROOT / "data" / "tmp"
NAME = "dice_roller"


def check(label: str, condition: bool, detail: str = "") -> bool:
    print(("OK  " if condition else "X   ") + label + (f" — {detail}" if detail else ""))
    return bool(condition)


def make_skill(
    root: Path,
    *,
    name: str = NAME,
    folder: str | None = None,
    network: list[str] | None = None,
    triggers: list[str] | None = None,
    source_kind: str = "generated",
    handler: str | None = None,
    test_code: str | None = None,
) -> Path:
    folder_name = folder or name
    skill_dir = root / "skills" / "installed" / folder_name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (root / "tests").mkdir(parents=True, exist_ok=True)
    manifest = {
        "name": name,
        "version": "1.0.0",
        "description": "Бросок кубика",
        "category": "system",
        "triggers": triggers
        or ["брось кубик", "кубик рандомайзер", "случайное число от 1 до 6"],
        "intents": ["сгенерировать случайное число", "получить случайное число"],
        "requires": {"python": ">=3.10", "binaries": [], "env": [], "hardware": []},
        "permissions": {
            "network": network or [],
            "filesystem": [],
            "tools": [],
            "risk": "safe",
        },
        "entry": "handler.py:handle",
        "enabled": True,
        "source": {"kind": source_kind, "repo": "", "commit": ""},
    }
    (skill_dir / "skill.yaml").write_text(
        yaml.safe_dump(manifest, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    (skill_dir / "handler.py").write_text(
        handler
        or (
            "import random\n\n"
            "def handle(ctx, **args):\n"
            "    sides = int(args.get('sides', 6))\n"
            "    sides = max(2, sides)\n"
            "    return f'Выпало {random.randint(1, sides)}'\n"
        ),
        encoding="utf-8",
    )
    (root / "tests" / f"test_{name}.py").write_text(
        test_code
        or (
            "import sys\n"
            "from pathlib import Path\n"
            "sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skills' / 'installed' / '"
            + name
            + "'))\n"
            "from handler import handle\n"
            "assert handle(None).strip()\n"
            "print('PASS')\n"
        ),
        encoding="utf-8",
    )
    return skill_dir


def run_case(
    *,
    network: list[str] | None = None,
    triggers: list[str] | None = None,
    source_kind: str = "generated",
    handler: str | None = None,
    test_code: str | None = None,
    folder: str | None = None,
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(dir=TMP, prefix="skill_validator_") as tmp:
        skill = make_skill(
            Path(tmp),
            network=network,
            triggers=triggers,
            source_kind=source_kind,
            handler=handler,
            test_code=test_code,
            folder=folder,
        )
        return validate_generated_skill(skill, "брось кубик")


def main() -> int:
    TMP.mkdir(parents=True, exist_ok=True)
    ok = True

    print("\n--- 1) валидный скилл ---")
    valid = run_case()
    ok &= check("ok=True", valid["ok"] is True, str(valid["errors"]))
    ok &= check("match=dice_roller", valid["match"] == NAME, valid["match"])
    ok &= check("output начинается с Выпало", valid["output"].startswith("Выпало"), valid["output"])

    print("\n--- 2) запрещённая сеть ---")
    bad_network = run_case(network=["https://example.com"])
    ok &= check("ok=False", bad_network["ok"] is False)
    ok &= check("errors упоминают network", any("network" in e for e in bad_network["errors"]), str(bad_network["errors"]))

    print("\n--- 3) триггеры не покрывают фразу ---")
    bad_trigger = run_case(triggers=["погода"])
    ok &= check("ok=False", bad_trigger["ok"] is False)
    ok &= check("errors упоминают triggers", any("triggers" in e for e in bad_trigger["errors"]), str(bad_trigger["errors"]))

    print("\n--- 4) handler падает ---")
    bad_handler = run_case(
        handler="def handle(ctx, **args):\n    raise RuntimeError('boom')\n"
    )
    ok &= check("ok=False", bad_handler["ok"] is False)
    ok &= check("errors упоминают boom", any("boom" in e for e in bad_handler["errors"]), str(bad_handler["errors"]))

    print("\n--- 5) тест скилла FAIL ---")
    bad_test = run_case(
        test_code="import sys\nprint('FAIL')\nsys.exit(1)\n"
    )
    ok &= check("ok=False", bad_test["ok"] is False)
    ok &= check(
        "errors упоминают тест/PASS",
        any(("тест" in e or "PASS" in e) for e in bad_test["errors"]),
        str(bad_test["errors"]),
    )

    print("\n--- 6) source.kind не generated ---")
    bad_source = run_case(source_kind="builtin")
    ok &= check("ok=False", bad_source["ok"] is False)
    ok &= check("errors упоминают generated", any("generated" in e for e in bad_source["errors"]), str(bad_source["errors"]))

    print("\n--- 7) имя не совпадает с папкой ---")
    bad_name = run_case(folder="wrong_name")
    ok &= check("ok=False", bad_name["ok"] is False)
    ok &= check("errors упоминают name", any("name" in e for e in bad_name["errors"]), str(bad_name["errors"]))

    print("\n--- 8) контракт в prompt только для generate ---")
    with tempfile.TemporaryDirectory(dir=TMP, prefix="skill_prompt_") as tmp:
        orch = AgentOrchestrator(
            AgentConfig({"tasks_file": Path(tmp) / "tasks.json"}),
            audit=AuditLog(Path(tmp) / "audit.jsonl"),
        )
        prompt = orch._build_prompt("abc12345", "generate", "сделай кубик")
        feature = orch._build_prompt("abc12345", "feature", "сделай кубик")
    ok &= check("контракт в generate", "КОНТРАКТ СГЕНЕРИРОВАННОГО СКИЛЛА" in prompt)
    ok &= check("тема в первой строке", "сделай кубик" in prompt.splitlines()[0])
    ok &= check("контракт не в feature", "КОНТРАКТ СГЕНЕРИРОВАННОГО СКИЛЛА" not in feature)

    print(f"\nSMOKE_SKILL_VALIDATOR {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

