"""Смоук hot-swap: CaptureHub, очередь, pause/ack, 20 переключений, вывод.

Запуск:
    python tests/smoke_hotswap.py
"""

from __future__ import annotations

import queue
import sys
import threading
import time
import uuid
from pathlib import Path
from unittest.mock import patch

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import kivi.audio.capture_hub as capture_hub_module
import kivi.audio.devices as devices_module
import kivi.audio.output as output_module
import kivi.prefs as prefs_module
from kivi.audio.capture_hub import CaptureHub
from kivi.audio.devices import DeviceManager
from kivi.config import load_config
from kivi.log import setup_logging

TMP = PROJECT_ROOT / "data" / "tmp"


def check(label: str, condition: bool, detail: str = "") -> bool:
    print(("OK  " if condition else "X   ") + label + (f" — {detail}" if detail else ""))
    return bool(condition)


class LogCatcher:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def __enter__(self) -> "LogCatcher":
        from loguru import logger

        self._logger = logger
        self._sink = logger.add(
            lambda message: self.messages.append(str(message).strip()), level="INFO"
        )
        return self

    def __exit__(self, *exc_info: object) -> bool:
        if getattr(self, "_sink", None) is not None:
            self._logger.remove(self._sink)
            self._sink = None
        return False

    def has(self, needle: str) -> bool:
        return any(needle in message for message in self.messages)


class FakeStream:
    def __init__(self, sd: "FakeSD", kwargs: dict) -> None:
        self.sd = sd
        self.kwargs = dict(kwargs)
        self.callback = kwargs.get("callback")
        self.frames = int(kwargs.get("blocksize") or 480)
        self.device = kwargs.get("device")
        self.samplerate = kwargs.get("samplerate")
        self.closed = False
        self.stopped = False
        self._run = threading.Event()
        self._thread: threading.Thread | None = None
        self.callbacks = 0
        sd.events.append(("open", self.device, self.samplerate))

    def start(self) -> None:
        self.sd.events.append(("start", self.device))
        self._run.set()
        self._thread = threading.Thread(
            target=self._feed, name=f"fake-input-{self.device}", daemon=True
        )
        self._thread.start()

    def _feed(self) -> None:
        block = np.zeros(self.frames, dtype=np.int16)
        while self._run.is_set():
            callback = self.callback
            if callback is not None:
                callback(block.reshape(-1, 1), int(self.frames), None, None)
                self.callbacks += 1
            time.sleep(0.002)

    def stop(self) -> None:
        self.sd.events.append(("stop", self.device))
        self._run.clear()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            if self._thread.is_alive():
                raise RuntimeError("callback не завершился за 2 с")
        self.stopped = True

    def close(self) -> None:
        self.sd.events.append(("close", self.device))
        self.closed = True


class FakeSD:
    def __init__(self) -> None:
        self.events: list[tuple] = []
        self.streams: list[FakeStream] = []
        self.hostapis = [{"name": "Windows WASAPI"}]
        self.items = [
            self._dev(0, "Mic A", inp=True, sr=48000),
            self._dev(1, "Mic B", inp=True, sr=44100),
            self._dev(2, "Speakers A", out=True, sr=48000),
            self._dev(3, "Speakers B", out=True, sr=44100),
        ]

    @staticmethod
    def _dev(index: int, name: str, *, inp: bool = False, out: bool = False, sr: int) -> dict:
        return {
            "name": name,
            "hostapi": 0,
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
        stream = FakeStream(self, kwargs)
        self.streams.append(stream)
        return stream


class FakeOutStream:
    def __init__(self, sd: "FakeOutSD", kwargs: dict) -> None:
        self.sd = sd
        self.kwargs = dict(kwargs)
        self.device = kwargs.get("device")
        sd.opened.append(self.device)
        self.writes = 0

    def start(self) -> None:
        return None

    def write(self, frames) -> None:
        self.writes += 1
        if self.sd.broken:
            raise RuntimeError("broken pipe / device lost")

    def stop(self) -> None:
        return None

    def close(self) -> None:
        return None


class FakeOutSD:
    def __init__(self, items: list[dict]) -> None:
        self.items = items
        self.broken = False
        self.opened: list[int | None] = []

    def query_devices(self, index=None):  # noqa: ANN001
        return list(self.items) if index is None else self.items[int(index)]

    def check_output_settings(self, **_kw) -> None:  # noqa: ANN003
        return None

    def OutputStream(self, **kwargs) -> FakeOutStream:  # noqa: N802
        return FakeOutStream(self, kwargs)


def main() -> int:
    setup_logging()
    TMP.mkdir(parents=True, exist_ok=True)
    token = uuid.uuid4().hex[:8]
    prefs_file = TMP / f"hotswap_prefs_{token}.json"
    prefs_file.write_text("{}", encoding="utf-8")
    original_prefs = prefs_module.PREFS_PATH
    audio = load_config().audio
    fake_sd = FakeSD()
    live = {"capture": "Mic A", "render": "Speakers A"}
    results: list[bool] = []

    def live_name(kind: str) -> str | None:
        return live.get(kind)

    prefs_module.PREFS_PATH = prefs_file
    prefs_module.reload_prefs()
    try:
        with (
            patch.object(capture_hub_module, "sd", fake_sd),
            patch.object(devices_module, "sd", fake_sd),
            patch.object(devices_module, "windows_default_name", live_name),
            patch.object(output_module, "sd", FakeOutSD(fake_sd.items)),
        ):
            manager = DeviceManager(watch=False).ensure_started()
            assert manager.current("input")["id"] == 0, manager.current("input")
            with patch.object(devices_module, "get_device_manager", lambda: manager):
                hub = CaptureHub(audio, manager=manager)
                hub.start()
                results.append(
                    check("hub стартует на Mic A", hub.is_running and hub.device_index == 0)
                )

                consumer_stop = threading.Event()
                state = {
                    "consumed": 0,
                    "stale": 0,
                    "partials": [],
                    "exceptions": [],
                    "ack": 0,
                    "resume": 0,
                }

                def consumer() -> None:
                    partial = 0
                    while not consumer_stop.is_set():
                        try:
                            pause = hub.pause_event
                            if pause.is_set():
                                state["partials"].append(partial)
                                partial = 0
                                hub.flush_frames()
                                hub.ack_event.set()
                                state["ack"] += 1
                                while pause.is_set() and not consumer_stop.is_set():
                                    time.sleep(0.001)
                                hub.ack_event.clear()
                                state["resume"] += 1
                                continue
                            try:
                                generation, _block = hub.frames.get(timeout=0.02)
                            except queue.Empty:
                                continue
                            if generation == hub.generation:
                                state["consumed"] += 1
                                partial += 1
                            else:
                                state["stale"] += 1
                        except Exception as exc:  # noqa: BLE001 - тест ловит срывы
                            state["exceptions"].append(repr(exc))
                            return

                consumer_thread = threading.Thread(
                    target=consumer, name="smoke-consumer", daemon=True
                )
                with LogCatcher() as logs:
                    consumer_thread.start()
                    generations = [hub.generation]
                    for i in range(20):
                        target = "Mic B" if i % 2 == 0 else "Mic A"
                        if i == 0:
                            live["capture"] = target
                            manager.poll_once()
                        else:
                            found = manager.find("input", target)
                            assert found is not None, target
                            hub.hot_swap(found, reason="manual")
                        generations.append(hub.generation)
                        time.sleep(0.02)
                    time.sleep(0.15)
                    consumer_stop.set()
                    consumer_thread.join(timeout=2.0)
                    hub.stop()

                    results.append(
                        check("consumer без исключений", not state["exceptions"], str(state["exceptions"]))
                    )
                    results.append(
                        check("consumer реально читал кадры", state["consumed"] > 0, str(state["consumed"]))
                    )
                    results.append(
                        check("пауза посреди фразы", any(p > 0 for p in state["partials"]), str(state["partials"][:6]))
                    )
                    results.append(
                        check(
                            "generation монотонен",
                            all(b == a + 1 for a, b in zip(generations, generations[1:])),
                            str(generations),
                        )
                    )
                    opened = [e for e in fake_sd.events if e[0] == "open"]
                    closed = [e for e in fake_sd.events if e[0] == "close"]
                    stopped = [e for e in fake_sd.events if e[0] == "stop"]
                    results.append(
                        check("opened == closed", len(opened) == len(closed), f"{len(opened)}/{len(closed)}")
                    )
                    results.append(
                        check("каждый поток остановлен", len(stopped) == len(opened), f"{len(stopped)}")
                    )
                    order_ok = True
                    opens_count = 0
                    closes_count = 0
                    for idx, event in enumerate(fake_sd.events):
                        if event[0] == "open":
                            opens_count += 1
                        elif event[0] == "close":
                            closes_count += 1
                            if idx == 0 or fake_sd.events[idx - 1][0] != "stop":
                                order_ok = False
                            if opens_count < closes_count:
                                # Новый поток открыт ДО закрытия старого.
                                order_ok = False
                    results.append(
                        check(
                            "порядок open-new -> stop/close-old",
                            order_ok,
                            str(fake_sd.events[:8]),
                        )
                    )
                    pump_alive = [t.name for t in threading.enumerate() if t.name == "kivi-capture-pump"]
                    results.append(
                        check(
                            "pump-потоки не текут",
                            not pump_alive and not consumer_thread.is_alive(),
                            str(pump_alive),
                        )
                    )
                    results.append(
                        check(
                            "лог pause/ack/resume",
                            logs.has("hot-swap pause")
                            and logs.has("hot-swap ack")
                            and logs.has("hot-swap resume"),
                        )
                    )
                    results.append(
                        check(
                            "consumer подтверждал паузу",
                            state["ack"] >= 19 and state["resume"] >= 19,
                            f"{state['ack']}/{state['resume']}",
                        )
                    )

        # --- переполнение очереди: drop-oldest, callback не блокирован ---
        with (
            patch.object(capture_hub_module, "sd", fake_sd),
            patch.object(devices_module, "sd", fake_sd),
            patch.object(devices_module, "windows_default_name", live_name),
        ):
            manager2 = DeviceManager(watch=False).ensure_started()
            hub2 = CaptureHub(audio, manager=manager2, queue_size=4)
            hub2.start()
            stream2 = fake_sd.streams[-1]
            time.sleep(0.2)
            calls_before = stream2.callbacks
            time.sleep(0.2)
            calls_after = stream2.callbacks
            size = hub2.frames.qsize()
            hub2.stop()
        results.append(check("queue <= 4 при переполнении", size <= 4, str(size)))
        results.append(
            check("callback не блокирован", calls_after > calls_before, f"{calls_before}->{calls_after}")
        )

        # --- смена вывода во время play: ядро живо, следующий play на новом ---
        out_sd = FakeOutSD(fake_sd.items)
        with (
            patch.object(devices_module, "sd", fake_sd),
            patch.object(devices_module, "windows_default_name", live_name),
            patch.object(output_module, "sd", out_sd),
        ):
            manager3 = DeviceManager(watch=False).ensure_started()
            output_module._OUTPUT_CACHE = None
            output_module._OUTPUT_LAST = None
            output_module._FOLLOW_WIRED = False
            with patch.object(devices_module, "get_device_manager", lambda: manager3):
                pcm_file = TMP / f"hotswap_{token}.raw"
                pcm_file.write_bytes(np.zeros(4800, dtype=np.int16).tobytes())
                out_sd.broken = True
                crashed = None
                try:
                    output_module.play_file(pcm_file, samplerate=48000)
                except Exception as exc:  # noqa: BLE001 - именно это и проверяем
                    crashed = repr(exc)
                results.append(
                    check("play при смене вывода не валит ядро", crashed is None, crashed or "")
                )
                manager3.set("output", "manual", "Speakers B")
                out_sd.broken = False
                out_sd.opened.clear()
                output_module.play_file(pcm_file, samplerate=48000)
                target_out = manager3.find("output", "Speakers B")
                assert target_out is not None
                results.append(
                    check(
                        "следующий play на новом устройстве",
                        bool(out_sd.opened) and out_sd.opened[-1] == int(target_out["id"]),
                        f"opened={out_sd.opened}, target={target_out['id']}",
                    )
                )
                pcm_file.unlink(missing_ok=True)
                manager3.set("output", "system")
    finally:
        prefs_module.PREFS_PATH = original_prefs
        prefs_module.reload_prefs()

    failed = results.count(False)
    print(
        f"\nSMOKE_HOTSWAP {'PASS' if failed == 0 else 'FAIL'} "
        f"({len(results) - failed}/{len(results)})"
    )
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())



