"""Смоук герметичного гейта агента: манифест, fail-fast, timeout."""

from __future__ import annotations

import sys
import uuid
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from kivi.agent.orchestrator import AgentOrchestrator

TMP = PROJECT_ROOT / "data" / "tmp"


def check(label: str, condition: bool, detail: str = "") -> bool:
    print(("OK  " if condition else "X   ") + label + (f" — {detail}" if detail else ""))
    return bool(condition)


def make_root(token: str) -> Path:
    root = TMP / f"agent_gate_{token}"
    (root / "tests").mkdir(parents=True, exist_ok=True)
    return root


def write_test(root: Path, name: str, body: str) -> None:
    (root / "tests" / f"{name}.py").write_text(body, encoding="utf-8")


def write_gate(root: Path, names: list[str], *, extra: str = "") -> None:
    lines = ["# gate", "", *names, extra, ""]
    (root / "tests" / "agent_gate.txt").write_text("\n".join(lines), encoding="utf-8")


def run_gate(root: Path, **kwargs: Any) -> dict[str, Any]:
    # Важно: unbound-вызов через None, как в worktree-гейте.
    return AgentOrchestrator._default_test_runner(None, root, 0, **kwargs)  # type: ignore[arg-type]


def main() -> int:
    TMP.mkdir(parents=True, exist_ok=True)
    ok = True
    token = uuid.uuid4().hex[:10]

    print("\n--- 1) два проходящих теста ---")
    root1 = make_root(f"{token}_ok")
    write_gate(root1, ["pass_one", "pass_two"])
    write_test(root1, "pass_one", "import sys\nprint('one')\nsys.exit(0)\n")
    write_test(root1, "pass_two", "import sys\nprint('two')\nsys.exit(0)\n")
    result1 = run_gate(root1)
    ok &= check("ok=True", result1.get("ok") is True, str(result1.get("reason")))
    ok &= check("reason пустой", result1.get("reason") == "", str(result1.get("reason")))
    ok &= check("tests содержит оба", set(result1.get("tests", {})) == {"pass_one", "pass_two"}, str(result1.get("tests")))

    print("\n--- 2) pass, fail, pass -> fail-fast ---")
    root2 = make_root(f"{token}_failfast")
    write_gate(root2, ["pass_first", "fail_second", "pass_third"])
    write_test(root2, "pass_first", "print('first')\n")
    write_test(root2, "fail_second", "import sys\nraise SystemExit(1)\n")
    write_test(root2, "pass_third", "open('third_ran', 'w').write('x')\n")
    result2 = run_gate(root2)
    ok &= check("ok=False", result2.get("ok") is False)
    ok &= check("reason=test_failed:fail_second", result2.get("reason") == "test_failed:fail_second", str(result2.get("reason")))
    ok &= check("третий не запускался", not (root2 / "third_ran").exists())
    ok &= check("tests не содержит third", "pass_third" not in result2.get("tests", {}), str(result2.get("tests")))

    print("\n--- 3) нет agent_gate.txt ---")
    root3 = make_root(f"{token}_missing")
    result3 = run_gate(root3)
    ok &= check("ok=False", result3.get("ok") is False)
    ok &= check("reason=agent_gate_missing", result3.get("reason") == "agent_gate_missing", str(result3.get("reason")))

    print("\n--- 4) имя без файла ---")
    root4 = make_root(f"{token}_nofile")
    write_gate(root4, ["ghost_test"])
    result4 = run_gate(root4)
    ok &= check("ok=False", result4.get("ok") is False)
    ok &= check(
        "reason missing_test",
        str(result4.get("reason", "")).startswith("agent_gate_missing_test:"),
        str(result4.get("reason")),
    )

    print("\n--- 5) timeout на одном тесте ---")
    root5 = make_root(f"{token}_timeout")
    write_gate(root5, ["sleepy"])
    write_test(root5, "sleepy", "import time\ntime.sleep(2)\n")
    result5 = run_gate(root5, test_timeout_s=0.5, total_timeout_s=10.0)
    ok &= check("ok=False", result5.get("ok") is False)
    ok &= check(
        "reason timeout",
        str(result5.get("reason", "")).startswith("agent_gate_timeout:"),
        str(result5.get("reason")),
    )

    print("\n--- 6) комментарии и пустые строки ---")
    root6 = make_root(f"{token}_comments")
    write_gate(root6, ["pass_one", "pass_two"], extra="# comment\n\n")
    write_test(root6, "pass_one", "print('one')\n")
    write_test(root6, "pass_two", "print('two')\n")
    result6 = run_gate(root6)
    ok &= check("ok=True", result6.get("ok") is True)
    ok &= check("оба теста запущены", set(result6.get("tests", {})) == {"pass_one", "pass_two"}, str(result6.get("tests")))

    print(f"\nSMOKE_AGENT_GATE {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
