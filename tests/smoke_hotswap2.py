"""Смоук 2: WASAPI-only и open-before-close hot-swap CaptureHub.

Запуск:
    python tests/smoke_hotswap2.py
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
import kivi.prefs as prefs_module
from kivi.audio.capture_hub import CaptureHub
from kivi.audio.devices import DeviceManager
from kivi.config import load_config
from kivi.log import setup_logging

TMP = PROJECT_ROOT / "data" / "tmp"


def check(label: str, condition: bool, detail: str = "") -> bool:
    print(("OK  " if condition else "X   ") + label + (f" — {detail}" if detail else ""))
    return bool(condition)


class FakeStream:
    def __init__(self, sd: "FakeSD2", kwargs: dict) -> None:
        self.sd = sd
        self.kwargs = dict(kwargs)
        self.device = int(kwargs.get("device"))
        self.samplerate = int(kwargs.get("samplerate"))
        self.callback = kwargs.get("callback")
        self.frames = int(kwargs.get("blocksize") or 480)
        self.active = False
        self.closed = False
        self._run = threading.Event()
        self._thread: threading.Thread | None = None
        sd.events.append(("open", self.device, self.samplerate))

    def start(self) -> None:
        self.sd.events.append(("start", self.device, self.samplerate))
        allowed = self.sd.allowed_sr.get(self.device)
        if self.device in self.sd.fail_ids or (allowed and self.samplerate not in allowed):
            raise RuntimeError("fake PortAudioError")
        self.active = True
        self._run.set()
        self._thread = threading.Thread(
            target=self._feed, name=f"fake2-input-{self.device}", daemon=True
        )
        self._thread.start()

    def _feed(self) -> None:
        block = np.zeros(self.frames, dtype=np.int16)
        while self._run.is_set():
            callback = self.callback
            if callback is not None:
                callback(block.reshape(-1, 1), self.frames, None, None)
            time.sleep(0.002)

    def stop(self) -> None:
        self.sd.events.append(("stop", self.device, self.samplerate))
        self._run.clear()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        self.active = False

    def close(self) -> None:
        self.sd.events.append(("close", self.device, self.samplerate))
        self.closed = True


class FakeSD2:
    def __init__(self) -> None:
        self.events: list[tuple] = []
        self.streams: list[FakeStream] = []
        self.fail_ids: set[int] = set()
        self.allowed_sr: dict[int, set[int]] = {}
        self.hostapis = [
            {"name": "Windows WASAPI"},
            {"name": "Windows WDM-KS"},
        ]
        self.items = [
            self._dev(0, "Mic A", 0, 48000),
            self._dev(1, "Mic B", 0, 48000),
            self._dev(2, "Mic C", 0, 48000),
            self._dev(3, "Mic D", 0, 48000),
            self._dev(4, "Mic E", 0, 48000),
            self._dev(99, "Mic WDM-KS", 1, 48000),
        ]

    @staticmethod
    def _dev(index: int, name: str, hostapi: int, sr: int) -> dict:
        return {
            "name": name,
            "hostapi": hostapi,
            "max_input_channels": 1,
            "max_output_channels": 0,
            "default_samplerate": sr,
        }

    def query_devices(self, index=None):  # noqa: ANN001
        return list(self.items) if index is None else self.items[int(index)]

    def query_hostapis(self):
        return list(self.hostapis)

    def InputStream(self, **kwargs) -> FakeStream:  # noqa: N802
        stream = FakeStream(self, kwargs)
        self.streams.append(stream)
        return stream


def main() -> int:
    setup_logging()
    TMP.mkdir(parents=True, exist_ok=True)
    prefs_file = TMP / f"hotswap2_prefs_{uuid.uuid4().hex[:8]}.json"
    prefs_file.write_text("{}", encoding="utf-8")
    original_prefs = prefs_module.PREFS_PATH
    fake = FakeSD2()
    live = {"capture": "Mic A", "render": "Speakers A"}
    results: list[bool] = []

    def live_name(kind: str) -> str | None:
        return live.get(kind)

    prefs_module.PREFS_PATH = prefs_file
    prefs_module.reload_prefs()
    try:
        with (
            patch.object(capture_hub_module, "sd", fake),
            patch.object(devices_module, "sd", fake),
            patch.object(devices_module, "windows_default_name", live_name),
        ):
            manager = DeviceManager(watch=False).ensure_started()
            audio = load_config().audio

            print("\n--- 0) boot: set_audio_device до готовности хаба отложен ---")
            boot = CaptureHub(audio, manager=manager)
            before = len(fake.streams)
            manager.set("input", "manual", "Mic B")
            time.sleep(0.1)
            results.append(
                check("до start поток не открывается", len(fake.streams) == before)
            )
            boot.start()
            results.append(
                check("start открыл отложенный Mic B", boot.device_index == 1)
            )
            boot.stop()
            manager.set("input", "system")
            fake.fail_ids.clear()

            print("\n--- 1) WDM-KS id отклонён до open, fallback system, старый жив ---")
            hub = CaptureHub(audio, manager=manager)
            notices: list[str] = []
            hub.on_notice = notices.append
            hub.start()
            consumer_stop = threading.Event()
            state = {"frames": 0, "errors": [], "acks": 0}

            def consumer() -> None:
                while not consumer_stop.is_set():
                    try:
                        if hub.pause_event.is_set():
                            hub.flush_frames()
                            hub.ack_event.set()
                            state["acks"] += 1
                            while hub.pause_event.is_set() and not consumer_stop.is_set():
                                time.sleep(0.001)
                            hub.ack_event.clear()
                            continue
                        try:
                            generation, _block = hub.frames.get(timeout=0.02)
                        except queue.Empty:
                            continue
                        if generation == hub.generation:
                            state["frames"] += 1
                    except Exception as exc:  # noqa: BLE001
                        state["errors"].append(repr(exc))
                        return

            consumer_thread = threading.Thread(
                target=consumer, name="hotswap2-consumer", daemon=True
            )
            consumer_thread.start()
            old_stream = hub._stream
            old_generation = hub.generation
            mark = len(fake.events)
            hub.hot_swap(99, reason="system")
            time.sleep(0.05)
            wdm_opens = [
                e for e in fake.events[mark:] if e[0] == "open" and e[1] == 99
            ]
            results.append(check("WDM-KS id не открывался", not wdm_opens, str(wdm_opens)))
            results.append(
                check(
                    "старый поток жив, generation не изменился",
                    hub._stream is old_stream
                    and hub.is_running
                    and hub.generation == old_generation,
                    f"running={hub.is_running} gen={hub.generation}",
                )
            )
            results.append(
                check(
                    "WARNING + тост про fallback",
                    any("Не удалось открыть 99" in text and "осталась на" in text for text in notices),
                    str(notices[-1:]),
                )
            )

            print("\n--- 2) open target падает: старый сохранён, generation не изменился ---")
            fake.fail_ids = {1}
            old_stream = hub._stream
            old_generation = hub.generation
            notices.clear()
            hub.hot_swap(1)
            time.sleep(0.05)
            results.append(
                check(
                    "старый поток сохранён",
                    hub._stream is old_stream and hub.is_running,
                )
            )
            results.append(
                check("generation не изменился", hub.generation == old_generation, str(hub.generation))
            )
            results.append(
                check(
                    "тост объясняет отказ",
                    any("Mic B" in text and "Mic A" in text for text in notices),
                    str(notices[-1:]),
                )
            )


            print("\n--- 3) target падает и system падает: resume старого, ядро живо ---")
            fake.fail_ids.clear()
            hub.hot_swap(2)  # старый теперь Mic C, system остаётся Mic A
            time.sleep(0.05)
            old_stream = hub._stream
            old_generation = hub.generation
            fake.fail_ids = {1, 0}
            notices.clear()
            hub.hot_swap(1)
            time.sleep(0.05)
            results.append(
                check(
                    "старый Mic C жив после двойного отказа",
                    hub._stream is old_stream
                    and hub.is_running
                    and hub.device_index == 2
                    and hub.generation == old_generation,
                    f"device={hub.device_index} gen={hub.generation}",
                )
            )
            results.append(
                check(
                    "тост про отказ target и fallback",
                    any("осталась на [2] Mic C" in text for text in notices),
                    str(notices[-1:]),
                )
            )

            print("\n--- 4) успешный swap: open-new -> stop/close-old, generation+1 ---")
            fake.fail_ids.clear()
            old_stream = hub._stream
            old_generation = hub.generation
            mark = len(fake.events)
            hub.hot_swap(4)
            time.sleep(0.05)
            new_stream = hub._stream
            results.append(
                check(
                    "новый Mic E открыт, generation+1",
                    new_stream is not old_stream
                    and hub.device_index == 4
                    and hub.generation == old_generation + 1,
                    f"device={hub.device_index} gen={hub.generation}",
                )
            )
            seq = fake.events[mark:]
            open_new = next(
                (i for i, e in enumerate(seq) if e[0] == "open" and e[1] == 4), None
            )
            stop_old = next(
                (i for i, e in enumerate(seq) if e[0] == "stop" and e[1] == 2), None
            )
            close_old = next(
                (i for i, e in enumerate(seq) if e[0] == "close" and e[1] == 2), None
            )
            results.append(
                check(
                    "порядок open-new -> stop-old -> close-old",
                    open_new is not None
                    and stop_old is not None
                    and close_old is not None
                    and open_new < stop_old < close_old,
                    str(seq),
                )
            )

            print("\n--- 5) sr fallback native -> 48000 -> 44100 ---")
            fake.allowed_sr = {3: {44100}}
            mark = len(fake.events)
            hub.hot_swap(3)
            time.sleep(0.05)
            attempts = [
                e for e in fake.events[mark:] if e[0] == "open" and e[1] == 3
            ]
            results.append(
                check(
                    "сработал 44100",
                    hub.device_index == 3
                    and hub.samplerate == 44100
                    and hub.echo is not None
                    and hub.echo.samplerate == 44100,
                    f"sr={hub.samplerate}",
                )
            )
            results.append(
                check(
                    "ресемплер/буфер пересобраны под 44100",
                    hub._capacity == 44100
                    and hub.block_frames == int(round(44100 * 0.032)),
                    f"capacity={hub._capacity} block={hub.block_frames}",
                )
            )
            results.append(
                check(
                    "попытки 48000 и 44100",
                    [e[2] for e in attempts][:2] == [48000, 44100],
                    str(attempts),
                )
            )
            fake.allowed_sr.clear()


            print("\n--- 6) 20 переключений с чередующимися падениями ---")
            start_generation = hub.generation
            notices.clear()
            for i in range(20):
                if i % 2 == 0:
                    fake.fail_ids.clear()
                    target = 2 if hub.device_index != 2 else 4
                    hub.hot_swap(target)
                else:
                    fake.fail_ids = {1, 0}
                    hub.hot_swap(1)
                time.sleep(0.01)
            time.sleep(0.1)
            results.append(
                check(
                    "main loop жив (consumer без исключений)",
                    not state["errors"] and consumer_thread.is_alive(),
                    str(state["errors"]),
                )
            )
            results.append(
                check(
                    "10 успешных swap -> generation +10",
                    hub.generation == start_generation + 10,
                    f"{start_generation}->{hub.generation}",
                )
            )
            results.append(
                check("все отказы дали тост", len(notices) >= 10, str(len(notices)))
            )
            results.append(
                check(
                    "consumer читал кадры, pause/ack были",
                    state["frames"] > 0 and state["acks"] >= 20,
                    f"frames={state['frames']} acks={state['acks']}",
                )
            )

            print("\n--- 7) watchdog: поток реально умер -> перезапуск на system ---")
            fake.fail_ids.clear()
            old_stream = hub._stream
            old_generation = hub.generation
            old_device = hub.device_index
            assert old_stream is not None
            old_stream.stop()  # имитируем смерть без close
            time.sleep(1.6)
            results.append(
                check(
                    "watchdog поднял вход на system",
                    hub.is_running
                    and hub.state == "LISTENING"
                    and hub.device_index == 0
                    and hub.generation == old_generation + 1,
                    f"device={hub.device_index} gen={hub.generation} state={hub.state}",
                )
            )
            results.append(
                check("мёртвый старый поток закрыт", old_stream.closed, f"was={old_device}")
            )

            consumer_stop.set()
            consumer_thread.join(timeout=2.0)
            hub.stop()

            opened = [e for e in fake.events if e[0] == "open"]
            closed = [e for e in fake.events if e[0] == "close"]
            results.append(
                check(
                    "opened == closed",
                    len(opened) == len(closed),
                    f"{len(opened)}/{len(closed)}",
                )
            )
            results.append(
                check(
                    "потоки не текут",
                    not any(
                        t.name.startswith("kivi-capture-")
                        for t in threading.enumerate()
                    )
                    and not consumer_thread.is_alive(),
                )
            )
    finally:
        prefs_module.PREFS_PATH = original_prefs
        prefs_module.reload_prefs()

    failed = results.count(False)
    print(
        f"\nSMOKE_HOTSWAP2 {'PASS' if failed == 0 else 'FAIL'} "
        f"({len(results) - failed}/{len(results)})"
    )
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())

