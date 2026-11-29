"""Смоук 2: WASAPI-фильтр списка, live-дефолт Windows (COM), watcher.

Запуск:
    python tests/smoke_devices2.py

sounddevice и windows_default_name подменены; реальные устройства не нужны.
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import sounddevice as real_sd

import kivi.audio.capture as capture_module
import kivi.audio.capture_hub as capture_hub_module
import kivi.audio.devices as devices_module
import kivi.audio.windows_default as windows_default
import kivi.prefs as prefs_module
from kivi.audio.capture import AudioCapture
from kivi.audio.devices import DeviceManager
from kivi.api.server import ApiServer
from kivi.config import load_config
from kivi.log import setup_logging

TMP = PROJECT_ROOT / "data" / "tmp"


def check(label: str, condition: bool, detail: str = "") -> bool:
    print(("OK  " if condition else "X   ") + label + (f" — {detail}" if detail else ""))
    return bool(condition)


class Pair:
    def __init__(self, in_id: int, out_id: int) -> None:
        self._items = (in_id, out_id)

    def __getitem__(self, index: int) -> int:
        return self._items[index]


class FakeStream:
    def __init__(self, kwargs: dict) -> None:
        self.kwargs = dict(kwargs)
        self.closed = False
        self.started = False

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.started = False

    def close(self) -> None:
        self.closed = True


class FakeSD:
    """WASAPI + чужие host API, дубли/пустые имена и «Input ()»."""

    def __init__(self) -> None:
        self.hostapis = [
            {"name": "Windows WASAPI", "default_input_device": 0, "default_output_device": 1},
            {"name": "MME", "default_input_device": 4, "default_output_device": 5},
            {"name": "Windows DirectSound", "default_input_device": -1, "default_output_device": 5},
            {"name": "Windows WDM-KS", "default_input_device": 9, "default_output_device": -1},
        ]
        self.items = [
            self._dev(0, " Mic A ", 0, inp=True, sr=44100),
            self._dev(1, "Speakers A", 0, out=True, sr=48000),
            self._dev(2, "mic a", 0, inp=True, sr=48000),          # дубль по имени
            self._dev(3, "", 0, inp=True, sr=48000),                # пустое имя
            self._dev(4, "MME Mic", 1, inp=True, sr=44100),         # не WASAPI
            self._dev(5, "Input ()", 1, inp=True, sr=44100),        # MME-мусор
            self._dev(6, "Mic B", 0, inp=True, sr=48000),
            self._dev(7, "Speakers B", 0, out=True, sr=44100),
            self._dev(8, "Input ()", 1, out=False, inp=True, sr=44100),
            self._dev(9, "Mic C", 3, inp=True, sr=48000),           # WDM-KS
            self._dev(10, "Speakers C", 2, out=True, sr=48000),     # DirectSound
        ]
        self.default = SimpleNamespace(device=Pair(6, 7))
        self.streams: list[FakeStream] = []

    @staticmethod
    def _dev(index: int, name: str, hostapi: int, *, inp: bool = False, out: bool = False, sr: int) -> dict:
        return {
            "name": name,
            "hostapi": hostapi,
            "max_input_channels": 1 if inp else 0,
            "max_output_channels": 1 if out else 0,
            "default_samplerate": sr,
        }

    def query_devices(self, index=None):  # noqa: ANN001
        return list(self.items) if index is None else self.items[int(index)]

    def query_hostapis(self):
        return list(self.hostapis)

    def check_output_settings(self, **_kw) -> None:  # noqa: ANN003
        return None

    def InputStream(self, **kwargs) -> FakeStream:  # noqa: N802
        stream = FakeStream(kwargs)
        self.streams.append(stream)
        return stream


def main() -> int:
    setup_logging()
    print("=== SMOKE 2: WASAPI-список + live-дефолт Windows ===")
    TMP.mkdir(parents=True, exist_ok=True)
    token = uuid.uuid4().hex
    prefs_file = TMP / f"devices2_prefs_{token}.json"
    fake = FakeSD()
    live = {"capture": "Mic B", "render": "Speakers B"}
    originals = (
        devices_module.sd,
        capture_hub_module.sd,
        prefs_module.PREFS_PATH,
        devices_module.windows_default_name,
        windows_default.windows_default_name,
    )
    devices_module.sd = fake
    capture_hub_module.sd = fake
    prefs_module.PREFS_PATH = prefs_file
    prefs_module.load_prefs(force=True)

    def fake_default_name(flow: str) -> str | None:
        return live.get(str(flow))

    devices_module.windows_default_name = fake_default_name
    windows_default.windows_default_name = fake_default_name
    manager = DeviceManager(poll_s=0.05, watch=False).ensure_started()
    ok = True
    try:
        print("\n--- 1) enumerate: только WASAPI, без пустых и дублей ---")
        found = manager.enumerate()
        inputs = [item["name"] for item in found["inputs"]]
        outputs = [item["name"] for item in found["outputs"]]
        print("    inputs:", inputs)
        print("    outputs:", outputs)
        ok &= check(
            "MME/DirectSound/WDM-KS отсечены, пустые/дубли убраны",
            inputs == ["Mic B", "Mic A"] and outputs == ["Speakers B", "Speakers A"],
            f"{inputs} / {outputs}",
        )
        ok &= check(
            "default первым (Mic B / Speakers B)",
            found["inputs"][0]["is_default"]
            and found["inputs"][0]["name"] == "Mic B"
            and found["outputs"][0]["is_default"]
            and found["outputs"][0]["name"] == "Speakers B",
        )
        ok &= check(
            "нет «Input ()» и пустых имён",
            all(name.strip() and "input ()" not in name.lower() for name in inputs + outputs),
        )
        ok &= check(
            "счётчики как в фильтре: 2 входа / 2 выхода",
            len(inputs) == 2 and len(outputs) == 2,
        )
        ok &= check(
            "defaults() -> ids live-дефолтов",
            manager.defaults() == (6, 7),
            str(manager.defaults()),
        )

        print("\n--- 2) watcher: смена live-дефолта -> reason=system + reopen ---")
        manager.set("input", "manual", "Mic B")
        events: list[dict] = []
        manager.subscribe(events.append)
        capture = AudioCapture(load_config().audio, manager=manager)
        reopened: list[dict] = []
        original_reopen = capture.reopen

        def spy_reopen(**kwargs):  # noqa: ANN003
            reopened.append(dict(kwargs))
            original_reopen(**kwargs)

        capture.reopen = spy_reopen  # type: ignore[method-assign]
        live["capture"] = "Mic A"  # Windows переключил микрофон
        manager.poll_once()
        current = manager.current("input")
        print("    current:", current, "reopen:", reopened, "event:", events[-1:] if events else [])
        ok &= check(
            "manual-пин сброшен на system",
            current["mode"] == "system"
            and current["name"] == "Mic A"
            and prefs_module.get_audio_pref("input")["mode"] == "system",
            str(current),
        )
        ok &= check(
            "capture.reopen(reason=system)",
            bool(reopened) and reopened[-1].get("reason") == "system",
            str(reopened[-1] if reopened else None),
        )
        ok &= check(
            "событие audio_device_changed reason=system",
            any(e.get("kind") == "input" and e.get("reason") == "system" for e in events),
        )
        capture.stop()

        print("\n--- 3) COM: мок ole32 (HR!=0 -> None -> fallback WASAPI) ---")
        class FakeOle:
            def CoInitializeEx(self, *_a):
                return 0

            def CoUninitialize(self):
                return None

            def IIDFromString(self, *_a):
                return -1  # заведомо ошибка -> COM вернёт None

            def PropVariantClear(self, *_a):
                return 0

        with patch.object(windows_default, "ole32", FakeOle()):
            with patch.object(real_sd, "query_hostapis", fake.query_hostapis):
                with patch.object(real_sd, "query_devices", fake.query_devices):
                    fallback = originals[4]("render")
        print("    fallback:", fallback)
        ok &= check(
            "HR!=0 -> COM None -> fallback hostapi name",
            fallback == "Speakers A",
            str(fallback),
        )
        with patch.object(
            windows_default, "_com_default_name", lambda flow: "Live Speakers"
        ):
            com_name = originals[4]("render")
        ok &= check(
            "COM вернул имя (мок) без fallback",
            com_name == "Live Speakers",
            str(com_name),
        )


        print("\n--- 4) API/UI: фильтрованный список, live-дефолт в статусе ---")
        original_get_manager = devices_module.get_device_manager
        devices_module.get_device_manager = lambda: manager  # type: ignore[assignment]
        try:
            payload = ApiServer(config={}).devices_payload()
        finally:
            devices_module.get_device_manager = original_get_manager  # type: ignore[assignment]
        print("    payload counts:", len(payload["inputs"]), len(payload["outputs"]))
        print("    defaults:", payload.get("defaults"))
        ok &= check(
            "get_devices: 2 входа / 2 выхода, без дублей",
            len(payload["inputs"]) == 2 and len(payload["outputs"]) == 2,
            str([item["name"] for item in payload["inputs"]]),
        )
        ok &= check(
            "current/defaults — live-имена Windows",
            payload["defaults"]["input"] == "Mic A"
            and payload["defaults"]["output"] == "Speakers B"
            and payload["current"]["input"]["name"] == "Mic A",
            str(payload["defaults"]),
        )
        ui = (PROJECT_ROOT / "app" / "renderer" / "app.js").read_text(encoding="utf-8")
        ok &= check(
            "UI: строка статуса содержит live-дефолт и фильтрованные счётчики",
            "По умолчанию Windows" in ui
            and "reply.defaults" in ui
            and "(reply.inputs || []).length" in ui,
        )
    finally:
        manager.stop()
        devices_module.sd = originals[0]
        capture_hub_module.sd = originals[1]
        prefs_module.PREFS_PATH = originals[2]
        devices_module.windows_default_name = originals[3]
        windows_default.windows_default_name = originals[4]
        prefs_module.load_prefs(force=True)

    print()
    print("PASS" if ok else "FAIL — скопируй весь вывод и пришли в чат")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

