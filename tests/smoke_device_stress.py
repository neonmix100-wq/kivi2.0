"""Стресс устройств: 10 быстрых hot-swap под активным consumer.

Запуск:
    python tests/smoke_device_stress.py

Мок sounddevice берётся из smoke_hotswap, реальные устройства не нужны.
"""

from __future__ import annotations

import queue
import sys
import threading
import time
import uuid
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
for entry in (PROJECT_ROOT, PROJECT_ROOT / "tests"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

import kivi.audio.capture_hub as capture_hub_module
import kivi.audio.devices as devices_module
import kivi.prefs as prefs_module
from kivi.audio.capture_hub import CaptureHub
from kivi.audio.devices import DeviceManager
from kivi.config import load_config
from kivi.log import setup_logging
from smoke_hotswap import FakeSD, check

TMP = PROJECT_ROOT / "data" / "tmp"


def main() -> int:
    setup_logging()
    TMP.mkdir(parents=True, exist_ok=True)
    prefs_file = TMP / f"stress_prefs_{uuid.uuid4().hex[:8]}.json"
    prefs_file.write_text("{}", encoding="utf-8")
    original_prefs = prefs_module.PREFS_PATH
    fake_sd = FakeSD()
    live = {"capture": "Mic A", "render": "Speakers A"}
    results: list[bool] = []

    prefs_module.PREFS_PATH = prefs_file
    prefs_module.reload_prefs()
    try:
        with (
            patch.object(capture_hub_module, "sd", fake_sd),
            patch.object(devices_module, "sd", fake_sd),
            patch.object(
                devices_module,
                "windows_default_name",
                lambda kind: live.get(kind),
            ),
        ):
            manager = DeviceManager(watch=False).ensure_started()
            hub = CaptureHub(load_config().audio, manager=manager)
            hub.start()
            stop = threading.Event()
            state = {"frames": 0, "stale": 0, "ack": 0, "errors": []}

            def consumer() -> None:
                while not stop.is_set():
                    try:
                        if hub.pause_event.is_set():
                            hub.flush_frames()
                            hub.ack_event.set()
                            state["ack"] += 1
                            while hub.pause_event.is_set() and not stop.is_set():
                                time.sleep(0.001)
                            hub.ack_event.clear()
                            continue
                        try:
                            generation, _block = hub.frames.get(timeout=0.01)
                        except queue.Empty:
                            continue
                        if generation == hub.generation:
                            state["frames"] += 1
                        else:
                            state["stale"] += 1
                    except Exception as exc:  # noqa: BLE001 - тест ловит любые срывы
                        state["errors"].append(repr(exc))
                        return

            thread = threading.Thread(target=consumer, name="stress-consumer", daemon=True)
            thread.start()
            generations = [hub.generation]
            started = time.perf_counter()
            for i in range(10):
                target = "Mic B" if i % 2 == 0 else "Mic A"
                found = manager.find("input", target)
                assert found is not None, target
                hub.hot_swap(found, reason="stress")
                generations.append(hub.generation)
                time.sleep(0.005)
            elapsed = time.perf_counter() - started
            time.sleep(0.1)
            stop.set()
            thread.join(timeout=2.0)
            stats = hub.stats
            hub.stop()

        opened = [e for e in fake_sd.events if e[0] == "open"]
        closed = [e for e in fake_sd.events if e[0] == "close"]
        results.append(check("10 переключений без исключений", not state["errors"], str(state["errors"])))
        results.append(check("consumer читал кадры", state["frames"] > 0, str(state["frames"])))
        results.append(check("pause/ack на каждом swap", state["ack"] >= 10, str(state["ack"])))
        results.append(
            check(
                "generation монотонен",
                all(b == a + 1 for a, b in zip(generations, generations[1:])),
                str(generations),
            )
        )
        results.append(check("opened == closed", len(opened) == len(closed) == 11, f"{len(opened)}/{len(closed)}"))
        results.append(check("pump-потоков не осталось", not any(t.name == "kivi-capture-pump" for t in threading.enumerate())))
        results.append(check("успели за разумное время", elapsed < 20.0, f"{elapsed:.2f} с"))
        results.append(check("stats.generation = 11", stats.get("generation") == 11, str(stats)))
    finally:
        prefs_module.PREFS_PATH = original_prefs
        prefs_module.reload_prefs()

    failed = results.count(False)
    print(f"\nSMOKE_DEVICE_STRESS {'PASS' if failed == 0 else 'FAIL'} ({len(results) - failed}/{len(results)})")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
