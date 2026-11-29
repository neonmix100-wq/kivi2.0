"""Захват микрофона (WASAPI) + кольцевой буфер на 1 секунду.

Поток открывается на НАТИВНОЙ частоте 48000 Гц (WASAPI shared не даст 16000),
моно, int16, блок 32 мс. Callback PortAudio ничего не ждёт: если буфер занят
читателем, блок просто теряется (лучше потерять 32 мс, чем сорвать аудио-поток).
"""

from __future__ import annotations

import threading
import time
from typing import Any

import numpy as np
import sounddevice as sd

from kivi.config import AudioConfig
from kivi.audio.devices import DeviceManager, get_device_manager
from kivi.audio.echo import EchoSuppressor, reset_playback_ref
from kivi.log import logger

__all__ = ["AudioCapture", "CaptureError"]


class CaptureError(RuntimeError):
    """Не удалось открыть поток захвата."""


class AudioCapture:
    """Поток WASAPI -> кольцевой буфер (1 с) -> блоки для VAD и pre-roll для рекордера."""

    def __init__(
        self,
        audio: AudioConfig,
        device_index: int | None = None,
        *,
        manager: DeviceManager | None = None,
        ring_seconds: float = 1.0,
    ) -> None:
        self._audio = audio
        self.manager = manager or get_device_manager()
        current = self._resolve_device(device_index)
        self.device_index = int(current["id"])
        self.device_name = str(current.get("name") or "")
        # Частота — НАТИВНАЯ для устройства (WASAPI shared не даст 16000).
        self.samplerate = int(current.get("sr") or audio.capture_samplerate)
        if self.samplerate <= 0:
            self.samplerate = int(audio.capture_samplerate)
        self.channels = int(audio.channels)
        self.block_frames = int(round(self.samplerate * audio.block_ms / 1000))
        self.ring_seconds = float(ring_seconds)
        self.input_gain = float(audio.input_gain)
        echo_config = getattr(audio, "echo", None)
        self.echo = (
            EchoSuppressor.from_config(echo_config, self.samplerate)
            if echo_config is not None
            else None
        )

        self._capacity = int(self.samplerate * self.ring_seconds)
        self._buffer = np.zeros(self._capacity, dtype=np.int16)
        self._write_pos = 0
        self._read_pos = 0
        self._filled = 0

        self._lock = threading.Lock()
        self._data_ready = threading.Condition(self._lock)
        self._stream: sd.InputStream | None = None
        self._running = threading.Event()
        self.on_device_changed: Any = None  # callable(kind, index, name, reason)

        self._read_total = 0  # сколько сэмплов уже выдано читателю
        self._written_total = 0  # сколько сэмплов записано в кольцо (для истории)
        self._dropped = 0  # блоки, потерянные из-за занятой блокировки
        self._overflows = 0  # сэмплы, затрёртые поверх непрочитанных
        self._xruns = 0  # статусы PortAudio (переполнения драйвера)
        self.last_status: str = ""
        self.manager.subscribe(self._on_manager_event)

    def _resolve_device(self, device_index: int | None) -> dict[str, Any]:
        """Текущий вход менеджера или конкретный индекс (валидируем по списку)."""
        if device_index is None:
            return self.manager.current("input")
        found = self.manager.by_id("input", int(device_index))
        if found is not None:
            return found
        current = self.manager.current("input")
        logger.warning(
            "аудио: вход [{}] не найден — открываю текущий [{}] {}",
            device_index,
            current.get("id"),
            current.get("name"),
        )
        return current

    def _on_manager_event(self, payload: dict[str, Any]) -> None:
        """Событие менеджера: сменился вход -> переоткрыть поток."""
        if str(payload.get("kind") or "") != "input":
            return
        device_id = payload.get("id")
        if device_id is not None and int(device_id) == self.device_index:
            return
        try:
            self.reopen(reason=str(payload.get("reason") or "system"))
        except Exception as exc:  # noqa: BLE001 - звук не должен падать от события
            logger.warning("аудио: переоткрытие входа не удалось: {}", exc)

    def _new_stream_state(self) -> None:
        """Новый native-буфер и эхо под текущую частоту микрофона."""
        self._capacity = int(self.samplerate * self.ring_seconds)
        self._buffer = np.zeros(self._capacity, dtype=np.int16)
        self._write_pos = self._read_pos = self._filled = 0
        self._read_total = self._written_total = 0
        echo_config = getattr(self._audio, "echo", None)
        reset_playback_ref()
        self.echo = (
            EchoSuppressor.from_config(echo_config, self.samplerate)
            if echo_config is not None
            else None
        )

    def reopen(self, *, device_index: int | None = None, reason: str = "system") -> None:
        """Переоткрыть вход: старый поток закрыт, VAD сбрасывает loop-колбэк."""
        current = self._resolve_device(device_index)
        was_running = self._running.is_set()
        self._close_stream(join_ms=300)
        self.device_index = int(current["id"])
        self.device_name = str(current.get("name") or "")
        self.samplerate = int(current.get("sr") or self._audio.capture_samplerate)
        if self.samplerate <= 0:
            self.samplerate = int(self._audio.capture_samplerate)
        self.block_frames = int(round(self.samplerate * self._audio.block_ms / 1000))
        with self._lock:
            self._new_stream_state()
        if was_running:
            self.start()
        logger.info(
            "аудио: вход сменился на [{}] {} ({}, {} Гц)",
            self.device_index,
            self.device_name,
            reason,
            self.samplerate,
        )
        if callable(self.on_device_changed):
            try:
                self.on_device_changed("input", self.device_index, self.device_name, reason)
            except Exception as exc:  # noqa: BLE001 - колбэк не должен ломать звук
                logger.warning("аудио: on_device_changed упал: {}", exc)

    def _close_stream(self, *, join_ms: int = 300) -> None:
        """Остановить и закрыть поток; ждём закрытия не дольше join_ms."""
        stream, self._stream = self._stream, None
        self._running.clear()
        with self._data_ready:
            self._data_ready.notify_all()
        if stream is None:
            return
        finished = threading.Event()

        def close() -> None:
            try:
                stream.stop()
            except Exception:  # noqa: BLE001 - поток мог уже закрыться
                pass
            try:
                stream.close()
            except Exception:  # noqa: BLE001
                pass
            finished.set()

        thread = threading.Thread(target=close, name="kivi-capture-close", daemon=True)
        thread.start()
        thread.join(timeout=max(0.05, join_ms / 1000.0))
        if not finished.is_set():
            logger.warning("аудио: старый вход не закрылся за {} мс — продолжаю", join_ms)

    # --- callback PortAudio (аудио-поток) ---

    def _callback(self, indata, frames: int, time_info, status) -> None:  # noqa: ANN001
        if status:
            self._xruns += 1
            self.last_status = str(status)
        if not self._lock.acquire(blocking=False):
            # Читатель держит буфер — не блокируем аудио-поток, теряем блок.
            self._dropped += 1
            return
        try:
            mono = indata[:, 0] if getattr(indata, "ndim", 1) > 1 else indata
            self._write_locked(np.asarray(mono, dtype=np.int16))
            self._data_ready.notify_all()
        finally:
            self._lock.release()

    # --- кольцевой буфер (внутреннее, под блокировкой) ---

    def _write_locked(self, block: np.ndarray) -> None:
        count = int(block.size)
        if count <= 0:
            return
        capacity = self._capacity
        if count >= capacity:
            block = block[-capacity:]
            count = capacity
        end = self._write_pos + count
        if end <= capacity:
            self._buffer[self._write_pos : end] = block
        else:
            first = capacity - self._write_pos
            self._buffer[self._write_pos :] = block[:first]
            self._buffer[: end - capacity] = block[first:]
        self._write_pos = end % capacity
        self._filled += count
        self._written_total += count
        if self._filled > capacity:
            # Читатель не успевает: сдвигаем курсор чтения, старые сэмплы теряются.
            lost = self._filled - capacity
            self._overflows += lost
            self._read_pos = (self._read_pos + lost) % capacity
            self._filled = capacity

    def _read_locked(self, count: int) -> np.ndarray:
        capacity = self._capacity
        end = self._read_pos + count
        if end <= capacity:
            block = self._buffer[self._read_pos : end].copy()
        else:
            first = capacity - self._read_pos
            block = np.concatenate(
                (self._buffer[self._read_pos :], self._buffer[: count - first])
            )
        self._read_pos = end % capacity
        self._filled -= count
        self._read_total += count
        return block

    def _apply_gain(self, block: np.ndarray) -> np.ndarray:
        """Входной гейн: int16 -> float, усиление, мягкий лимитер -> int16.

        Применяется к каждому выданному блоку и к pre-roll, поэтому VAD и Recorder
        получают одинаково усиленный сигнал.
        """
        if self.input_gain == 1.0:
            return block
        a = block.astype(np.float32) / 32768.0
        a = a * self.input_gain
        a = np.clip(a, -0.99, 0.99)  # мягкий лимитер, без переполнения int16
        return np.round(a * 32768.0).astype(np.int16)

    # --- публичный интерфейс ---

    def open(self, *, device_name: str | None = None) -> "AudioCapture":
        """Открыть вход по имени из WASAPI-списка (current(input) или find)."""
        current = (
            self.manager.find("input", device_name)
            if device_name
            else self.manager.current("input")
        )
        if current is None:
            raise CaptureError(f"аудио: вход {device_name!r} не найден в WASAPI-списке")
        index = int(current["id"])
        native_sr = int(current.get("sr") or self._audio.capture_samplerate)
        if index != self.device_index or native_sr != self.samplerate:
            self.reopen(device_index=index, reason="manual")
        if not self._running.is_set():
            self.start()
        return self

    def start(self) -> None:
        """Открыть поток WASAPI и начать захват."""
        if self._stream is not None:
            return
        with self._lock:
            self._buffer.fill(0)
            self._write_pos = self._read_pos = self._filled = 0
            self._read_total = 0
            self._written_total = 0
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
            raise CaptureError(
                f"Не удалось открыть микрофон (device {self.device_index}) "
                f"на {self.samplerate} Гц: {exc}"
            ) from exc
        self._stream = stream
        self._running.set()
        logger.info("input_gain = {}", self.input_gain)
        logger.debug(
            "Захват запущен: device={} {} Гц, блок {} сэмплов ({} мс)",
            self.device_index,
            self.samplerate,
            self.block_frames,
            int(round(self.block_frames * 1000 / self.samplerate)),
        )

    def stop(self) -> None:
        """Остановить и закрыть поток, отписаться от менеджера."""
        try:
            self.manager.unsubscribe(self._on_manager_event)
        except Exception:  # noqa: BLE001 - менеджер мог быть заменён
            pass
        self._close_stream(join_ms=300)
        # Отпускаем numpy-буферы, чтобы не тянуть память при выходе процесса.
        import gc

        gc.collect()
        logger.debug(
            "Захват остановлен: device=[{}] {}, xruns={}, потеряно_блоков={}, переполнений={}",
            self.device_index,
            self.device_name,
            self._xruns,
            self._dropped,
            self._overflows,
        )

    def read_block(self, timeout: float | None = 1.0) -> np.ndarray | None:
        """Вернуть очередной блок (int16, моно, 1536 сэмплов).

        None — если за timeout сэмплов не набралось или поток уже остановлен.
        """
        frames = self.block_frames
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._data_ready:
            while self._filled < frames:
                if not self._running.is_set():
                    return None
                if deadline is None:
                    self._data_ready.wait(0.5)
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._data_ready.wait(remaining)
            block = self._apply_gain(self._read_locked(frames))
            return self.echo.process(block, now=time.monotonic()) if self.echo else block

    def snapshot(self, milliseconds: float) -> np.ndarray:
        """Последние `milliseconds` мс из кольцевого буфера. Данные не потребляет.

        История отсчитывается от курсора ЗАПИСИ: читатель к этому моменту мог
        уже забрать блоки, но в кольце они остаются.
        """
        with self._lock:
            count = int(self.samplerate * max(0.0, float(milliseconds)) / 1000.0)
            count = min(count, self._written_total, self._capacity)
            if count <= 0:
                return np.zeros(0, dtype=np.int16)
            start = (self._write_pos - count) % self._capacity
            end = start + count
            if end <= self._capacity:
                block = self._buffer[start:end].copy()
            else:
                first = self._capacity - start
                block = np.concatenate(
                    (self._buffer[start:], self._buffer[: count - first])
                )
            block = self._apply_gain(block)
            return self.echo.process(block, now=time.monotonic()) if self.echo else block

    @property
    def is_running(self) -> bool:
        return self._running.is_set()

    @property
    def read_seconds(self) -> float:
        """Сколько секунд аудио уже выдано читателю."""
        with self._lock:
            return self._read_total / self.samplerate

    @property
    def stats(self) -> dict[str, int]:
        return {
            "xruns": self._xruns,
            "dropped_blocks": self._dropped,
            "overflow_samples": self._overflows,
        }

    def __enter__(self) -> "AudioCapture":
        self.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.stop()
