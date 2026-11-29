"""Смоук устройств: системный дефолт, ручной пин, unplug, native sr, UI.

Запуск:
    python tests/smoke_devices.py

sounddevice полностью подменён (FakeSD) — реальные устройства не нужны.
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import kivi.audio.capture as capture_module
import kivi.audio.capture_hub as capture_hub_module
import kivi.audio.devices as devices_module
import kivi.audio.output as output_module
import kivi.config as config_module
import kivi.prefs as prefs_module
from kivi.audio.capture import AudioCapture
from kivi.audio.devices import DeviceManager
from kivi.audio.recorder import Recorder
from kivi.config import load_config
from kivi.log import setup_logging

TMP = PROJECT_ROOT / "data" / "tmp"


def check(label: str, condition: bool, detail: str = "") -> bool:
    print(("OK  " if condition else "X   ") + label + (f" — {detail}" if detail else ""))
    return bool(condition)


class Pair:
    """Как sounddevice._InputOutputPair: индексация есть, len() нет."""

    def __init__(self, in_id: int, out_id: int) -> None:
        self._items = (in_id, out_id)

    def __getitem__(self, index: int) -> int:
        return self._items[index]


class FakeStream:
    def __init__(self, sd: "FakeSD", kwargs: dict) -> None:
        self.sd = sd
        self.kwargs = dict(kwargs)
        self.started = False
        self.closed = False

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.started = False

    def close(self) -> None:
        self.closed = True


class FakeSD:
    """Мини-заглушка sounddevice: query_devices/default/InputStream."""

    def __init__(self, items: list[dict], default: tuple[int, int]) -> None:
        self.items = list(items)
        self.default = SimpleNamespace(device=Pair(*default))
        self.streams: list[FakeStream] = []

    def query_devices(self, index=None):  # noqa: ANN001
        return list(self.items) if index is None else self.items[int(index)]

    def query_hostapis(self):
        return [
            {
                "name": "Windows WASAPI",
                "default_input_device": 0,
                "default_output_device": 1,
            }
        ]

    def check_output_settings(self, **_kw) -> None:  # noqa: ANN003
        return None

    def InputStream(self, **kwargs) -> FakeStream:  # noqa: N802
        stream = FakeStream(self, kwargs)
        self.streams.append(stream)
        return stream

    def OutputStream(self, **kwargs) -> FakeStream:  # noqa: N802
        return FakeStream(self, kwargs)


def device(index: int, name: str, *, inp: bool, out: bool, sr: int) -> dict:
    return {
        "name": name,
        "hostapi": 0,
        "max_input_channels": 1 if inp else 0,
        "max_output_channels": 1 if out else 0,
        "default_samplerate": sr,
    }


def main() -> int:
    setup_logging()
    print("=== SMOKE: аудио-устройства (DeviceManager) ===")
    TMP.mkdir(parents=True, exist_ok=True)
    token = uuid.uuid4().hex
    prefs_file = TMP / f"devices_prefs_{token}.json"
    ok = True

    items = [
        device(0, "Mic A", inp=True, out=False, sr=44100),
        device(1, "Speakers A", inp=False, out=True, sr=48000),
        device(2, "Mic B", inp=True, out=False, sr=48000),
        device(3, "Speakers B", inp=False, out=True, sr=44100),
    ]
    fake = FakeSD(items, default=(0, 1))
    originals = (
        devices_module.sd,
        capture_hub_module.sd,
        output_module.sd,
        prefs_module.PREFS_PATH,
        config_module._settings,
    )
    devices_module.sd = fake
    capture_hub_module.sd = fake
    output_module.sd = fake
    prefs_module.PREFS_PATH = prefs_file
    prefs_module.load_prefs(force=True)
    config_module._settings = None
    original_default_name = devices_module.windows_default_name

    def fake_default_name(flow: str) -> str | None:
        pair = fake.default.device
        index = pair[0] if flow == "capture" else pair[1]
        try:
            idx = int(index)
        except (TypeError, ValueError):
            return None
        if 0 <= idx < len(fake.items):
            return " ".join(str(fake.items[idx].get("name") or "").split()) or None
        return None

    devices_module.windows_default_name = fake_default_name
    manager = DeviceManager(poll_s=0.05, watch=False).ensure_started()
    try:
        print("\n--- 1) enumerate/defaults/current ---")
        found = manager.enumerate()
        print("    inputs:", [(d["id"], d["name"], d["sr"]) for d in found["inputs"]])
        print("    outputs:", [(d["id"], d["name"], d["sr"]) for d in found["outputs"]])
        ok &= check(
            "enumerate: 2 входа + 2 выхода, sr native",
            [d["name"] for d in found["inputs"]] == ["Mic A", "Mic B"]
            and [d["name"] for d in found["outputs"]] == ["Speakers A", "Speakers B"]
            and found["inputs"][0]["sr"] == 44100,
        )
        ok &= check("defaults() = (0, 1)", manager.defaults() == (0, 1), str(manager.defaults()))
        current_in = manager.current("input")
        current_out = manager.current("output")
        ok &= check(
            "current = системные дефолты (mode=system)",
            current_in["id"] == 0
            and current_in["mode"] == "system"
            and current_out["id"] == 1
            and current_out["mode"] == "system",
            f"{current_in} / {current_out}",
        )

        print("\n--- 2) старт игнорирует config-имена (системный дефолт) ---")
        devices_module.get_device_manager = lambda: manager  # type: ignore[assignment]
        settings = config_module.get_settings(refresh=True)
        print(
            f"    settings: in=[{settings.devices.input_index}] {settings.devices.input_name}, "
            f"out=[{settings.devices.output_index}] {settings.devices.output_name}"
        )
        ok &= check(
            "get_settings: Mic A / Speakers A, а не fifine/Temple из config",
            settings.devices.input_index == 0
            and settings.devices.input_name == "Mic A"
            and settings.devices.output_index == 1
            and settings.devices.output_name == "Speakers A",
            repr(settings.devices),
        )
    finally:
        config_module._settings = originals[4]

    events: list[dict] = []
    devices_events: list[dict] = []
    manager.subscribe(events.append)
    manager.subscribe_devices(devices_events.append)
    audio_config = load_config().audio

    print("\n--- 3) manual-пин живёт, пока системный дефолт не менялся ---")
    manager.set("input", "manual", "Mic B")
    manual = manager.current("input")
    manager.poll_once()
    ok &= check(
        "manual Mic B уважается после poll",
        manual["id"] == 2
        and manual["mode"] == "manual"
        and manager.current("input")["mode"] == "manual",
        str(manager.current("input")),
    )

    print("\n--- 4) смена системного input: mode=system + reopen + reason=system ---")
    fake.default.device = (2, 1)  # Windows переключил микрофон на Mic B
    manager.poll_once()
    current = manager.current("input")
    print("    after default change:", current)
    ok &= check(
        "системный default сменился -> mode=system",
        current["mode"] == "system" and current["id"] == 2,
        str(current),
    )
    ok &= check(
        "событие audio_device_changed reason=system",
        any(e.get("kind") == "input" and e.get("reason") == "system" for e in events),
        str(events[-1] if events else None),
    )

    capture = AudioCapture(audio_config, manager=manager)
    reopened: list[dict] = []
    original_reopen = capture.reopen

    def spy_reopen(**kwargs):  # noqa: ANN003
        reopened.append(dict(kwargs))
        original_reopen(**kwargs)

    capture.reopen = spy_reopen  # type: ignore[method-assign]
    fake.default.device = (0, 1)  # Windows вернул Mic A
    manager.poll_once()
    print("    capture device:", capture.device_index, "reopen:", reopened)
    ok &= check(
        "capture.reopen вызван с reason=system",
        bool(reopened) and reopened[-1].get("reason") == "system"
        and capture.device_index == 0,
        str(reopened[-1] if reopened else None),
    )
    capture.stop()

    print("\n--- 5) unplug ручного пина -> fallback system, reason=unplug ---")
    manager.set("input", "manual", "Mic B")
    fake.items = [item for item in fake.items if item["name"] != "Mic B"]
    fake.default.device = (0, 1)
    manager.poll_once()
    current = manager.current("input")
    print("    after unplug:", current, "events:", events[-2:])
    ok &= check(
        "unplug -> системный Mic A, mode=system",
        current["mode"] == "system" and current["name"] == "Mic A",
        str(current),
    )
    ok &= check(
        "событие reason=unplug",
        any(e.get("kind") == "input" and e.get("reason") == "unplug" for e in events),
        str(events[-1] if events else None),
    )
    ok &= check(
        "devices_changed при hotplug",
        bool(devices_events),
        f"{len(devices_events)} событий",
    )


    print("\n--- 6) set с несуществующим именем -> error ---")
    error = ""
    try:
        manager.set("input", "manual", "Нет такого микрофона")
    except ValueError as exc:
        error = str(exc)
    ok &= check("неизвестное имя отклонено", bool(error), error)

    print("\n--- 7) output resolver следует current(output) ---")
    output_module._OUTPUT_CACHE = None
    output_module._OUTPUT_LAST = None
    manager.set("output", "manual", "Speakers B")
    resolved = output_module.resolve_output_device(force=True)
    print("    manual output:", resolved)
    ok &= check(
        "manual-пин выхода: Speakers B",
        resolved[1] == "Speakers B"
        and resolved[0] == manager.find("output", "Speakers B")["id"],
        str(resolved),
    )
    manager.set("output", "system")
    output_module._OUTPUT_CACHE = None
    resolved_system = output_module.resolve_output_device(force=True)
    print("    system output:", resolved_system)
    ok &= check(
        "system -> системный Speakers A",
        resolved_system[0] == 1 and resolved_system[1] == "Speakers A",
        str(resolved_system),
    )

    print("\n--- 8) native sr микрофона + recorder 16 кГц ---")
    import numpy as np

    fake.default.device = (0, 1)
    manager.poll_once()
    capture2 = AudioCapture(audio_config, manager=manager)
    capture2.start()
    print(
        f"    capture: device=[{capture2.device_index}] sr={capture2.samplerate}, "
        f"block={capture2.block_frames}, stream_sr={fake.streams[-1].kwargs.get('samplerate')}"
    )
    ok &= check(
        "sr микрофона = native 44100",
        capture2.samplerate == 44100
        and fake.streams[-1].kwargs.get("samplerate") == 44100,
        str(capture2.samplerate),
    )
    capture2.reopen(reason="system")
    ok &= check(
        "reopen закрыл старый поток и открыл новый",
        len(fake.streams) >= 2 and fake.streams[-2].closed,
        f"streams={len(fake.streams)}",
    )
    capture2.stop()
    wav_path = TMP / f"devices_utterance_{token}.wav"
    recorder = Recorder(audio_config, output_path=wav_path)
    recorder.set_input_samplerate(44100)
    recorder.start(0.0, pre_roll=np.zeros(4000, dtype="int16"))
    recorder.push(np.zeros(8000, dtype="int16"))
    utterance = recorder.stop(0.5)
    print("    utterance:", utterance)
    ok &= check(
        "recorder ресемплит 44100 -> 16000",
        utterance is not None and utterance.samplerate == 16000 and wav_path.exists(),
        str(utterance),
    )

    print("\n--- 9) UI: select sel-input/sel-output и __system__ ---")
    html = (PROJECT_ROOT / "app" / "renderer" / "index.html").read_text(encoding="utf-8")
    js = (PROJECT_ROOT / "app" / "renderer" / "app.js").read_text(encoding="utf-8")
    ok &= check("HTML: id=sel-input", 'id="sel-input"' in html)
    ok &= check("HTML: id=sel-output", 'id="sel-output"' in html)
    ok &= check(
        "HTML: подпись про ручной выбор",
        "Ручной выбор действует до смены" in html,
    )
    ok &= check(
        "JS: option __system__ «Как в системе (авто)»",
        "__system__" in js and "Как в системе (авто)" in js,
    )
    ok &= check(
        "JS: set_audio_device + audio_device_changed",
        "set_audio_device" in js and "audio_device_changed" in js,
    )
    ok &= check(
        "JS: кнопка обновления списка",
        "btn-devices-refresh" in html and "loadDevices" in js,
    )

    manager.stop()
    devices_module.sd = originals[0]
    capture_hub_module.sd = originals[1]
    output_module.sd = originals[2]
    prefs_module.PREFS_PATH = originals[3]
    devices_module.windows_default_name = original_default_name
    prefs_module.load_prefs(force=True)

    print()
    print("PASS" if ok else "FAIL — скопируй весь вывод и пришли в чат")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

