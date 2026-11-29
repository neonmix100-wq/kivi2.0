"""CaptureHub: единственный владелец InputStream и безопасный hot-swap.

PortAudio callback -> raw Queue(64) -> pump-поток -> frames Queue -> consumer.
Callback никогда не блокируется: при переполнении drop-oldest.
Все open/stop/close sounddevice — только внутри CaptureHub под RLock.
"""

from __future__ import annotations

import queue
import threading
import time
from typing import Any

import numpy as np
import sounddevice as sd

from kivi.audio.devices import DeviceManager, get_device_manager
from kivi.audio.echo import EchoSuppressor, reset_playback_ref
from kivi.config import AudioConfig
from kivi.log import logger

__all__ = ["AudioCapture", "CaptureError", "CaptureHub", "FRAME_QUEUE_SIZE"]

FRAME_QUEUE_SIZE = 64
ACK_TIMEOUT_S = 1.0
PUMP_JOIN_S = 1.0


class CaptureError(RuntimeError):
    """Не удалось открыть поток захвата."""


def _put_drop_oldest(target: "queue.Queue[Any]", item: Any) -> bool:
    """put_nowait; при Full выбросить самый старый и повторить."""
    try:
        target.put_nowait(item)
        return True
    except queue.Full:
        try:
            target.get_nowait()
        except queue.Empty:
            pass
        try:
            target.put_nowait(item)
            return True
        except queue.Full:
            return False


def _clear_queue(target: "queue.Queue[Any]") -> int:
    dropped = 0
    while True:
        try:
            target.get_nowait()
            dropped += 1
        except queue.Empty:
            return dropped


class CaptureHub:
    """Владелец InputStream, очередей кадров и pre-roll кольца."""

    def __init__(
        self,
        audio: AudioConfig,
        device_index: int | None = None,
        *,
        manager: DeviceManager | None = None,
        ring_seconds: float = 1.0,
        queue_size: int = FRAME_QUEUE_SIZE,
    ) -> None:
        self._audio = audio
        self.manager = manager or get_device_manager()
        current = self._resolve_device(device_index)
        self.channels = int(audio.channels)
        self.ring_seconds = float(ring_seconds)
        self.input_gain = float(audio.input_gain)
        self._queue_size = max(4, int(queue_size))
        self.device_index = 0
        self.device_name = ""
        self.samplerate = 0
        self.block_frames = 0

        self.frames: "queue.Queue[tuple[int, np.ndarray]]" = queue.Queue(
            maxsize=self._queue_size
        )
        self.pause_event = threading.Event()
        self.ack_event = threading.Event()
        self._raw: "queue.Queue[tuple[int, np.ndarray] | None]" = queue.Queue(
            maxsize=self._queue_size
        )
        self._swap_lock = threading.RLock()  # open/stop/close ТОЛЬКО под ним
        self._data_lock = threading.RLock()  # кольцо + эхо + snapshot
        self._stream: sd.InputStream | None = None
        self._pump_thread: threading.Thread | None = None
        self._pump_stop = threading.Event()
        self._running = threading.Event()
        self._generation = 0
        self.state = "IDLE"
        self.on_device_changed: Any = None  # callable(kind, index, name, reason)

        self._capacity = 0
        self._buffer = np.zeros(0, dtype=np.int16)
        self._write_pos = 0
        self._written_total = 0
        self._read_total = 0
        self._xruns = 0
        self._dropped = 0  # кадры, потерянные в callback (очередь полна)
        self._overflows = 0  # переполнения кольца pre-roll
        self.last_status = ""
        self.echo: EchoSuppressor | None = None
        self._apply_device(current, reset_ring=True)
        self.manager.subscribe(self._on_manager_event)

    # --- устройства ---

    def _resolve_device(self, device: int | dict[str, Any] | None) -> dict[str, Any]:
        if isinstance(device, dict) and "id" in device:
            return dict(device)
        if device is not None:
            found = self.manager.by_id("input", int(device))
            if found is not None:
                return found
            logger.warning("аудио: вход [{}] не найден — беру current(input)", device)
        return self.manager.current("input")

    def _apply_device(self, current: dict[str, Any], *, reset_ring: bool) -> None:
        self.device_index = int(current["id"])
        self.device_name = str(current.get("name") or "")
        native = int(current.get("sr") or self._audio.capture_samplerate)
        self.samplerate = native if native > 0 else int(self._audio.capture_samplerate)
        self.block_frames = int(round(self.samplerate * self._audio.block_ms / 1000))
        if reset_ring:
            with self._data_lock:
                self._capacity = int(self.samplerate * self.ring_seconds)
                self._buffer = np.zeros(max(0, self._capacity), dtype=np.int16)
                self._write_pos = self._written_total = self._read_total = 0
                echo_config = getattr(self._audio, "echo", None)
                reset_playback_ref()
                self.echo = (
                    EchoSuppressor.from_config(echo_config, self.samplerate)
                    if echo_config is not None
                    else None
                )

    def _on_manager_event(self, payload: dict[str, Any]) -> None:
        """Смена входа из DeviceManager -> безопасный hot-swap."""
        if str(payload.get("kind") or "") != "input":
            return
        device_id = payload.get("id")
        if device_id is not None and int(device_id) == self.device_index:
            return
        try:
            self.reopen(reason=str(payload.get("reason") or "system"))
        except Exception as exc:  # noqa: BLE001 - событие не должно ронять ядро
            logger.warning("аудио: hot-swap входа не удался: {}", exc)

    # --- callback (никогда не блокируется) ---

    def _callback(self, indata, frames: int, time_info, status) -> None:  # noqa: ANN001
        if status:
            self._xruns += 1
            self.last_status = str(status)
        mono = indata[:, 0] if getattr(indata, "ndim", 1) > 1 else indata
        block = np.array(mono, dtype=np.int16, copy=True)
        if not _put_drop_oldest(self._raw, (self._generation, block)):
            self._dropped += 1


    # --- pump: raw -> gain/echo/ring -> frames ---

    def _process(self, block: np.ndarray) -> np.ndarray:
        with self._data_lock:
            if self.input_gain != 1.0:
                data = block.astype(np.float32) / 32768.0 * self.input_gain
                block = np.round(np.clip(data, -0.99, 0.99) * 32768.0).astype(np.int16)
            self._write_ring(block)
            if self.echo is not None:
                try:
                    block = self.echo.process(block, now=time.monotonic())
                except Exception as exc:  # noqa: BLE001 - эхо не должно убивать pump
                    logger.warning("аудио: echo.process упал: {}", exc)
            return block

    def _write_ring(self, block: np.ndarray) -> None:
        count = int(block.size)
        if count <= 0 or self._capacity <= 0:
            return
        if count >= self._capacity:
            block = block[-self._capacity :]
            count = self._capacity
        end = self._write_pos + count
        if end <= self._capacity:
            self._buffer[self._write_pos : end] = block
        else:
            first = self._capacity - self._write_pos
            self._buffer[self._write_pos :] = block[:first]
            self._buffer[: end - self._capacity] = block[first:]
        self._write_pos = end % self._capacity
        self._written_total += count
        if self._written_total > self._capacity:
            self._overflows += 1

    def _pump(self, generation: int, stop_event: threading.Event) -> None:
        while not stop_event.is_set():
            try:
                item = self._raw.get(timeout=0.1)
            except queue.Empty:
                if not self._running.is_set():
                    return
                continue
            if item is None:
                return
            gen, block = item
            if gen != generation:
                continue
            processed = self._process(block)
            _put_drop_oldest(self.frames, (generation, processed))
            self._read_total += int(processed.size)

    # --- жизненный цикл (только под _swap_lock) ---

    def _open_stream_locked(self, *, bump: bool = True) -> None:
        if bump:
            self._generation += 1
        generation = self._generation
        _clear_queue(self._raw)
        _clear_queue(self.frames)
        try:
            stream = sd.InputStream(
                samplerate=self.samplerate,
                blocksize=self.block_frames,
                device=self.device_index,
                channels=self.channels,
                dtype="int16",
                callback=self._callback,
            )
            stream.start()
        except Exception as exc:  # noqa: BLE001 - PortAudioError и всё остальное
            self._stream = None
            self._running.clear()
            self.state = "IDLE"
            raise CaptureError(
                f"Не удалось открыть микрофон (device {self.device_index}) "
                f"на {self.samplerate} Гц: {exc}"
            ) from exc
        self._stream = stream
        self._pump_stop = threading.Event()
        self._running.set()
        self.state = "LISTENING"
        self._pump_thread = threading.Thread(
            target=self._pump,
            args=(generation, self._pump_stop),
            name="kivi-capture-pump",
            daemon=True,
        )
        self._pump_thread.start()
        logger.debug(
            "Захват запущен: device=[{}] {}, {} Гц, блок {} сэмплов, generation={}",
            self.device_index,
            self.device_name,
            self.samplerate,
            self.block_frames,
            generation,
        )

    def _stop_stream_locked(self, *, join_ms: int = int(PUMP_JOIN_S * 1000)) -> None:
        """stop -> close -> join pump. Вызывать только под _swap_lock."""
        stream, self._stream = self._stream, None
        self._running.clear()
        if stream is not None:
            try:
                stream.stop()  # ждёт завершения callback
            except Exception as exc:  # noqa: BLE001 - поток мог умереть сам
                logger.warning("аудио: stream.stop: {}", exc)
            try:
                stream.close()
            except Exception as exc:  # noqa: BLE001
                logger.warning("аудио: stream.close: {}", exc)
        self._pump_stop.set()
        pump, self._pump_thread = self._pump_thread, None
        if pump is not None and pump.is_alive() and pump is not threading.current_thread():
            pump.join(timeout=max(0.05, join_ms / 1000.0))
            if pump.is_alive():
                logger.warning("аудио: pump-поток не завершился за {} мс", join_ms)
        _clear_queue(self._raw)


    # --- публичный API ---

    def start(self) -> None:
        """Открыть поток WASAPI и начать захват (initial open)."""
        with self._swap_lock:
            if self._running.is_set():
                return
            current = self._resolve_device(None)
            self._apply_device(current, reset_ring=True)
            self._open_stream_locked()
            logger.info("input_gain = {}", self.input_gain)

    def hot_swap(
        self,
        device: int | dict[str, Any] | None = None,
        *,
        reason: str = "system",
    ) -> None:
        """Безопасно заменить вход: pause -> ack -> stop/close -> join -> open."""
        current = self._resolve_device(device)
        with self._swap_lock:
            was_running = self._running.is_set()
            self.state = "SWITCHING"
            self.pause_event.set()
            logger.info("аудио: hot-swap pause (generation={})", self._generation)
            if was_running:
                self.ack_event.clear()
                if self.ack_event.wait(timeout=ACK_TIMEOUT_S):
                    logger.info("аудио: hot-swap ack получен")
                else:
                    logger.warning(
                        "аудио: consumer не подтвердил паузу за {:.1f} с — продолжаю swap",
                        ACK_TIMEOUT_S,
                    )
            self._stop_stream_locked()
            self._apply_device(current, reset_ring=True)
            if was_running:
                try:
                    self._open_stream_locked()
                except CaptureError as exc:
                    self.state = "IDLE"
                    logger.error("аудио: новый вход не открылся: {}", exc)
            else:
                self._generation += 1
                _clear_queue(self.frames)
                self.state = "IDLE"
            self.pause_event.clear()
            self.ack_event.clear()
            logger.info("аудио: hot-swap resume (generation={})", self._generation)
        logger.info(
            "аудио: вход сменился на [{}] {} ({}, {} Гц, generation={})",
            self.device_index,
            self.device_name,
            reason,
            self.samplerate,
            self._generation,
        )
        if self.state == "LISTENING" and callable(self.on_device_changed):
            try:
                self.on_device_changed(
                    "input", self.device_index, self.device_name, reason
                )
            except Exception as exc:  # noqa: BLE001 - колбэк не должен ломать звук
                logger.warning("аудио: on_device_changed упал: {}", exc)

    def reopen(self, *, device_index: int | None = None, reason: str = "system") -> None:
        """Переоткрыть вход по индексу/текущему дефолту через hot_swap."""
        self.hot_swap(device_index, reason=reason)

    def open(self, *, device_name: str | None = None) -> "CaptureHub":
        """Открыть вход по имени из WASAPI-списка (или текущий дефолт)."""
        current = (
            self.manager.find("input", device_name)
            if device_name
            else self.manager.current("input")
        )
        if current is None:
            raise CaptureError(f"аудио: вход {device_name!r} не найден в WASAPI-списке")
        if self._running.is_set():
            if int(current["id"]) != self.device_index:
                self.hot_swap(current, reason="manual")
        else:
            with self._swap_lock:
                self._apply_device(current, reset_ring=True)
                self._open_stream_locked()
        return self

    def stop(self) -> None:
        """Остановить захват, закрыть поток, отписаться от менеджера."""
        try:
            self.manager.unsubscribe(self._on_manager_event)
        except Exception:  # noqa: BLE001 - менеджер мог быть заменён
            pass
        with self._swap_lock:
            self._stop_stream_locked()
            self.state = "IDLE"
            _clear_queue(self.frames)
        logger.debug(
            "Захват остановлен: device=[{}] {}, generation={}, xruns={}, "
            "потеряно_блоков={}, переполнений_кольца={}",
            self.device_index,
            self.device_name,
            self._generation,
            self._xruns,
            self._dropped,
            self._overflows,
        )


    # --- consumer API ---

    def flush_frames(self) -> int:
        """Выбросить кадры из очереди consumer (пауза/смена устройства)."""
        return _clear_queue(self.frames)

    def read_block(self, timeout: float | None = 1.0) -> np.ndarray | None:
        """Очередной кадр текущего generation (None — таймаут/остановка)."""
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            if deadline is None:
                wait = 0.5
            else:
                wait = max(0.0, deadline - time.monotonic())
                if wait <= 0:
                    return None
            try:
                generation, block = self.frames.get(timeout=wait)
            except queue.Empty:
                return None
            if generation == self._generation:
                return block

    def snapshot(self, milliseconds: float) -> np.ndarray:
        """Последние `milliseconds` мс pre-roll (уже с gain/echo), без потребления."""
        with self._data_lock:
            count = int(self.samplerate * max(0.0, float(milliseconds)) / 1000.0)
            count = min(count, self._written_total, self._capacity)
            if count <= 0:
                return np.zeros(0, dtype=np.int16)
            start = (self._write_pos - count) % self._capacity
            end = start + count
            if end <= self._capacity:
                return self._buffer[start:end].copy()
            first = self._capacity - start
            return np.concatenate(
                (self._buffer[start:], self._buffer[: count - first])
            )

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def is_running(self) -> bool:
        return self._running.is_set()

    @property
    def read_seconds(self) -> float:
        if self.samplerate <= 0:
            return 0.0
        return self._read_total / self.samplerate

    @property
    def stats(self) -> dict[str, int]:
        return {
            "xruns": self._xruns,
            "dropped_blocks": self._dropped,
            "overflow_samples": self._overflows,
            "generation": self._generation,
        }

    def __enter__(self) -> "CaptureHub":
        self.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.stop()


AudioCapture = CaptureHub

