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
        if current is None:
            current = {
                "id": 0,
                "name": "",
                "sr": int(audio.capture_samplerate),
                "hostapi": "",
            }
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
        self.on_notice: Any = None  # callable(text) -> тост в UI
        self.device_hostapi = ""
        self._ready = threading.Event()
        self._shutdown = False
        self._watchdog_stop = threading.Event()
        self._watchdog_thread: threading.Thread | None = None
        self._pending_payload: dict[str, Any] | None = None
        self._pending_timer: threading.Timer | None = None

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

    def _resolve_device(
        self, device: int | str | dict[str, Any] | None
    ) -> dict[str, Any] | None:
        """Разрешить вход ТОЛЬКО из фильтрованного WASAPI-списка.

        None — текущий системный/ручной WASAPI-выбор.
        Явно заданный id/имя не из WASAPI -> None (цель недоступна).
        """
        if device is None:
            return self.manager.current("input")
        if isinstance(device, dict):
            raw_id = device.get("id")
            if raw_id is not None:
                try:
                    found = self.manager.by_id("input", int(raw_id))
                except (TypeError, ValueError):
                    found = None
                if found is not None:
                    return found
                logger.warning(
                    "аудио: id={} отсутствует в WASAPI-списке — цель недоступна",
                    raw_id,
                )
                return None
            name = str(device.get("name") or "").strip()
            if name:
                found = self.manager.find("input", name)
                if found is not None:
                    return found
            logger.warning(
                "аудио: вход {!r} отсутствует в WASAPI-списке — цель недоступна",
                name or device,
            )
            return None
        if isinstance(device, str):
            found = self.manager.find("input", device)
            if found is not None:
                return found
            logger.warning(
                "аудио: вход {!r} отсутствует в WASAPI-списке — цель недоступна",
                device,
            )
            return None
        try:
            found = self.manager.by_id("input", int(device))
        except (TypeError, ValueError):
            found = None
        if found is not None:
            return found
        logger.warning(
            "аудио: id={} отсутствует в WASAPI-списке — цель недоступна", device
        )
        return None

    def _system_default(self) -> dict[str, Any] | None:
        """Системный WASAPI-дефолт входа (игнорируя ручной пин)."""
        try:
            items = self.manager.enumerate()["inputs"]
        except Exception as exc:  # noqa: BLE001 - enumerate мог упасть
            logger.warning("аудио: enumerate для system fallback: {}", exc)
            return None
        for item in items:
            if item.get("is_default"):
                return item
        return dict(items[0]) if items else None

    def _apply_device(
        self,
        current: dict[str, Any],
        *,
        reset_ring: bool,
        samplerate: int | None = None,
    ) -> None:
        self.device_index = int(current["id"])
        self.device_name = str(current.get("name") or "")
        self.device_hostapi = str(current.get("hostapi") or "")
        native = int(samplerate or current.get("sr") or self._audio.capture_samplerate)
        self.samplerate = native if native > 0 else int(self._audio.capture_samplerate)
        self.block_frames = self._block_frames_for(self.samplerate)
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

    def _block_frames_for(self, samplerate: int) -> int:
        return int(round(int(samplerate) * self._audio.block_ms / 1000))

    def _sr_candidates(self, entry: dict[str, Any]) -> list[int]:
        """Цепочка native -> 48000 -> 44100 (без дублей и нулей)."""
        values = [
            int(entry.get("sr") or 0),
            48000,
            44100,
            int(self._audio.capture_samplerate or 0),
        ]
        result: list[int] = []
        for value in values:
            if value > 0 and value not in result:
                result.append(value)
        return result

    @staticmethod
    def _label(entry: dict[str, Any] | None) -> str:
        if not entry:
            return "устройство"
        name = str(entry.get("name") or "").strip()
        return f"[{entry.get('id')}] {name}" if name else f"id={entry.get('id')}"

    def _notify_failure(self, target_label: str, old_label: str | None) -> None:
        if old_label:
            text = f"Не удалось открыть {target_label}, осталась на {old_label}"
        else:
            text = f"Не удалось открыть {target_label}, микрофон не запущен"
        logger.warning("аудио: {}", text)
        callback = self.on_notice
        if callable(callback):
            try:
                callback(text)
            except Exception as exc:  # noqa: BLE001 - тост не должен ломать звук
                logger.debug("аудио: on_notice упал: {}", exc)

    def _emit_device_changed(self, reason: str) -> None:
        callback = self.on_device_changed
        if not callable(callback):
            return
        try:
            callback("input", self.device_index, self.device_name, reason)
        except Exception as exc:  # noqa: BLE001 - колбэк не должен ломать звук
            logger.warning("аудио: on_device_changed упал: {}", exc)


    def _on_manager_event(self, payload: dict[str, Any]) -> None:
        """Смена входа из DeviceManager -> hot-swap (до готовности — defer)."""
        if str(payload.get("kind") or "") != "input":
            return
        reason = str(payload.get("reason") or "system")
        target = self._resolve_device(payload)
        if target is not None and self._running.is_set():
            if int(target["id"]) == self.device_index:
                return
        if not self._ready.is_set():
            self._pending_payload = dict(payload)
            self._schedule_pending()
            logger.info(
                "аудио: смена входа отложена до готовности хаба (target={}, reason={})",
                target.get("name") if target else "недоступен",
                reason,
            )
            # Совместимость: выбранное устройство обновляем, поток не открываем.
            try:
                self.reopen(reason=reason)
            except Exception as exc:  # noqa: BLE001 - событие не должно ронять хаб
                logger.warning("аудио: отложенная смена входа: {}", exc)
            return
        self._cancel_pending()
        try:
            self.reopen(reason=reason)
        except Exception as exc:  # noqa: BLE001 - событие не должно ронять хаб
            logger.warning("аудио: hot-swap входа не удался: {}", exc)
    def _cancel_pending(self) -> None:
        timer = self._pending_timer
        if timer is not None:
            timer.cancel()
            self._pending_timer = None
        self._pending_payload = None

    def _schedule_pending(self, delay: float = 0.5) -> None:
        """Debounce boot-событий: применить последнее через 500 мс."""
        timer = self._pending_timer
        if timer is not None:
            timer.cancel()
        timer = threading.Timer(delay, self._apply_pending)
        timer.daemon = True
        self._pending_timer = timer
        timer.start()

    def _apply_pending(self) -> None:
        if self._shutdown:
            return
        if not self._ready.is_set():
            self._schedule_pending()
            return
        payload = self._pending_payload
        self._pending_payload = None
        if not payload:
            return
        try:
            raw_id = payload.get("id")
            self.hot_swap(
                int(raw_id) if raw_id is not None else None,
                reason=str(payload.get("reason") or "system"),
            )
        except Exception as exc:  # noqa: BLE001 - отложенное событие не должно падать
            logger.warning("аудио: отложенная смена входа не удалась: {}", exc)

    # --- callback (никогда не блокируется) ---

    def _make_callback(
        self, generation: int, raw_queue: "queue.Queue[tuple[int, np.ndarray]]"
    ):
        """Callback конкретного потока: только очередь, без блокировок."""

        def callback(indata, frames: int, time_info, status) -> None:  # noqa: ANN001
            if status:
                self._xruns += 1
                self.last_status = str(status)
            mono = indata[:, 0] if getattr(indata, "ndim", 1) > 1 else indata
            block = np.array(mono, dtype=np.int16, copy=True)
            if not _put_drop_oldest(raw_queue, (generation, block)):
                self._dropped += 1

        return callback

    def _callback(self, indata, frames: int, time_info, status) -> None:  # noqa: ANN001
        """Совместимость: callback текущего потока."""
        self._make_callback(self._generation, self._raw)(
            indata, frames, time_info, status
        )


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

    def _pump(
        self,
        generation: int,
        stop_event: threading.Event,
        raw_queue: "queue.Queue[tuple[int, np.ndarray]]",
    ) -> None:
        while not stop_event.is_set():
            try:
                item = raw_queue.get(timeout=0.1)
            except queue.Empty:
                continue
            if item is None:
                return
            gen, block = item
            if gen != generation:
                continue
            try:
                processed = self._process(block)
            except Exception as exc:  # noqa: BLE001 - pump не должен умирать
                logger.warning("аудио: обработка кадра упала: {}", exc)
                continue
            _put_drop_oldest(self.frames, (generation, processed))
            self._read_total += int(processed.size)

    # --- жизненный цикл (только под _swap_lock) ---

    @staticmethod
    def _close_stream_safe(stream: sd.InputStream | None) -> None:
        if stream is None:
            return
        try:
            stream.stop()
        except Exception as exc:  # noqa: BLE001 - поток мог умереть сам
            logger.debug("аудио: stream.stop: {}", exc)
        try:
            stream.close()
        except Exception as exc:  # noqa: BLE001
            logger.debug("аудио: stream.close: {}", exc)

    def _try_open(
        self,
        entry: dict[str, Any] | None,
        generation: int,
        raw_queue: "queue.Queue[tuple[int, np.ndarray]]",
    ) -> tuple[sd.InputStream, int, int, dict[str, Any]] | None:
        """Попробовать открыть WASAPI-вход: native -> 48000 -> 44100."""
        if entry is None:
            return None
        hostapi = str(entry.get("hostapi") or "")
        if hostapi and "wasapi" not in hostapi.lower():
            logger.warning(
                "аудио: отказ открывать не-WASAPI вход [{}] {} (hostapi={})",
                entry.get("id"),
                entry.get("name"),
                hostapi,
            )
            return None
        for samplerate in self._sr_candidates(entry):
            block_frames = self._block_frames_for(samplerate)
            stream: sd.InputStream | None = None
            try:
                stream = sd.InputStream(
                    samplerate=samplerate,
                    blocksize=block_frames,
                    device=int(entry["id"]),
                    channels=self.channels,
                    dtype="int16",
                    callback=self._make_callback(generation, raw_queue),
                )
                stream.start()
            except Exception as exc:  # noqa: BLE001 - PortAudioError и всё остальное
                self._close_stream_safe(stream)
                logger.warning(
                    "аудио: вход [{}] {} (hostapi={}) не открылся на {} Гц: {}: {}",
                    entry.get("id"),
                    entry.get("name"),
                    hostapi or "?",
                    samplerate,
                    type(exc).__name__,
                    exc,
                )
                continue
            logger.info(
                "аудио: открыт вход [{}] {} (hostapi={}, {} Гц, generation={})",
                entry.get("id"),
                entry.get("name"),
                hostapi or "?",
                samplerate,
                generation,
            )
            return stream, samplerate, block_frames, entry
        return None

    def _stop_pump_locked(self, *, join_ms: int = int(PUMP_JOIN_S * 1000)) -> None:
        self._pump_stop.set()
        pump, self._pump_thread = self._pump_thread, None
        if pump is not None and pump.is_alive() and pump is not threading.current_thread():
            pump.join(timeout=max(0.05, join_ms / 1000.0))
            if pump.is_alive():
                logger.warning("аудио: pump-поток не завершился за {} мс", join_ms)

    def _install_locked(
        self,
        stream: sd.InputStream,
        samplerate: int,
        block_frames: int,
        entry: dict[str, Any],
        raw_queue: "queue.Queue[tuple[int, np.ndarray]]",
        generation: int,
        old_stream: sd.InputStream | None,
    ) -> None:
        """Новый поток уже открыт: останавливаем pump и только потом старый."""
        self._stop_pump_locked()
        self._close_stream_safe(old_stream)
        if self._stream is not old_stream:
            self._close_stream_safe(self._stream)
        self._stream = stream
        self._raw = raw_queue
        self._apply_device(entry, reset_ring=True, samplerate=samplerate)
        self.block_frames = int(block_frames)
        self._generation = int(generation)
        self._pump_stop = threading.Event()
        self._running.set()
        self.state = "LISTENING"
        self._pump_thread = threading.Thread(
            target=self._pump,
            args=(generation, self._pump_stop, raw_queue),
            name="kivi-capture-pump",
            daemon=True,
        )
        self._pump_thread.start()
        _clear_queue(self.frames)
        logger.debug(
            "Захват запущен: device=[{}] {}, {} Гц, блок {} сэмплов, generation={}",
            self.device_index,
            self.device_name,
            self.samplerate,
            self.block_frames,
            generation,
        )

    def _stop_stream_locked(self, *, join_ms: int = int(PUMP_JOIN_S * 1000)) -> None:
        """Остановить поток и pump. Вызывать только под _swap_lock."""
        self._stop_pump_locked(join_ms=join_ms)
        stream, self._stream = self._stream, None
        self._running.clear()
        self._close_stream_safe(stream)
        _clear_queue(self._raw)


    # --- публичный API ---

    def start(self) -> None:
        """Открыть WASAPI-вход (native -> 48000 -> 44100) и начать захват."""
        with self._swap_lock:
            if self._running.is_set():
                return
            self._shutdown = False
            target: dict[str, Any] | None = None
            try:
                target = self._resolve_device(None)
            except Exception as exc:  # noqa: BLE001 - нет WASAPI/менеджер упал
                logger.warning("аудио: текущий вход недоступен: {}", exc)
            generation = self._generation + 1
            raw_queue: "queue.Queue[tuple[int, np.ndarray]]" = queue.Queue(
                maxsize=self._queue_size
            )
            opened = self._try_open(target, generation, raw_queue)
            opened_entry = target
            if opened is None:
                fallback = self._system_default()
                if fallback is not None and (
                    target is None or int(fallback["id"]) != int(target["id"])
                ):
                    opened = self._try_open(fallback, generation, raw_queue)
                    if opened is not None:
                        opened_entry = fallback
            if opened is None:
                self._running.clear()
                self.state = "ERROR"
                self._ready.set()
                self._start_watchdog_locked()
                self._notify_failure(self._label(target), None)
                logger.error("аудио: не удалось открыть ни один WASAPI-вход")
                return
            stream, samplerate, block_frames, opened_entry = opened
            self._install_locked(
                stream,
                samplerate,
                block_frames,
                opened_entry,
                raw_queue,
                generation,
                None,
            )
            self._ready.set()
            self._start_watchdog_locked()
            self._cancel_pending()  # start уже взял актуальный выбор менеджера
            self._emit_device_changed(str(opened_entry.get("mode") or "system"))
            logger.info("input_gain = {}", self.input_gain)

    def _requested_label(self, device: object) -> str:
        if isinstance(device, dict):
            name = str(device.get("name") or "").strip()
            if name:
                return f"[{device.get('id')}] {name}" if device.get("id") is not None else name
            if device.get("id") is not None:
                return f"id={device.get('id')}"
        if device is not None:
            return str(device)
        return "устройство"

    def hot_swap(
        self,
        device: int | str | dict[str, Any] | None = None,
        *,
        reason: str = "system",
    ) -> None:
        """open-before-close: pause/ack -> new open -> close old -> resume."""
        target = self._resolve_device(device)
        target_label = self._label(target) if target else self._requested_label(device)
        with self._swap_lock:
            old_stream = self._stream
            old_alive = bool(old_stream is not None and self._running.is_set())
            old_label = (
                f"[{self.device_index}] {self.device_name}" if old_stream else None
            )
            if not self._ready.is_set() and not old_alive:
                # Boot-гонка: UI успел выбрать устройство до открытия хаба.
                if target is not None:
                    self._apply_device(target, reset_ring=True)
                self.state = "IDLE"
                self.ack_event.clear()
                self.pause_event.clear()
                logger.info(
                    "аудио: вход отложен до готовности хаба (target={}, reason={})",
                    target_label,
                    reason,
                )
                return
            if (
                old_alive
                and device is not None
                and target is not None
                and int(target["id"]) == self.device_index
            ):
                self.state = "LISTENING"
                self.ack_event.clear()
                self.pause_event.clear()
                logger.info("аудио: вход {} уже открыт, swap не нужен", target_label)
                return

            self.state = "SWITCHING"
            self.pause_event.set()
            logger.info("аудио: hot-swap pause (generation={})", self._generation)
            if old_alive:
                self.ack_event.clear()
                if self.ack_event.wait(timeout=ACK_TIMEOUT_S):
                    logger.info("аудио: hot-swap ack получен")
                else:
                    logger.warning(
                        "аудио: consumer не подтвердил паузу за {:.1f} с — продолжаю swap",
                        ACK_TIMEOUT_S,
                    )

            generation = self._generation + 1
            raw_queue: "queue.Queue[tuple[int, np.ndarray]]" = queue.Queue(
                maxsize=self._queue_size
            )
            opened = self._try_open(target, generation, raw_queue)
            fallback_used = False
            if opened is not None:
                logger.info("аудио: цель {} открыта — можно закрывать старый", target_label)
            if opened is None:
                fallback = self._system_default()
                if fallback is not None and target is not None:
                    if int(fallback["id"]) == int(target["id"]):
                        fallback = None
                if fallback is not None and old_alive:
                    if int(fallback["id"]) == self.device_index:
                        fallback = None  # старый поток уже и есть system default
                if fallback is not None:
                    logger.info("аудио: fallback на system {}", self._label(fallback))
                    opened = self._try_open(fallback, generation, raw_queue)
                    fallback_used = opened is not None

            if opened is None:
                # Ничего не закрываем: старый поток остаётся живым.
                if old_alive:
                    self.state = "LISTENING"
                    self.pause_event.clear()
                    logger.info("аудио: hot-swap resume старого (generation={})", self._generation)
                else:
                    self.state = "ERROR"
                    # Пауза остаётся до тех пор, пока watchdog не откроет живой поток.
                    self._start_watchdog_locked()
                self.ack_event.clear()
                self._notify_failure(target_label, old_label if old_alive else None)
                return

            stream, samplerate, block_frames, opened_entry = opened
            self._install_locked(
                stream,
                samplerate,
                block_frames,
                opened_entry,
                raw_queue,
                generation,
                old_stream,
            )
            self.pause_event.clear()
            self.ack_event.clear()
            self.state = "LISTENING"
            logger.info("аудио: hot-swap resume (generation={})", self._generation)

        logger.info(
            "аудио: вход сменился на [{}] {} ({}, hostapi={}, {} Гц, generation={})",
            self.device_index,
            self.device_name,
            "system" if fallback_used else reason,
            self.device_hostapi or "?",
            self.samplerate,
            self._generation,
        )
        if self.state == "LISTENING":
            self._emit_device_changed("system" if fallback_used else reason)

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
        self.hot_swap(current, reason="manual")
        return self

    def stop(self) -> None:
        """Остановить захват, закрыть поток, отписаться от менеджера."""
        self._shutdown = True
        self._watchdog_stop.set()
        timer = self._pending_timer
        if timer is not None:
            timer.cancel()
            self._pending_timer = None
        try:
            self.manager.unsubscribe(self._on_manager_event)
        except Exception:  # noqa: BLE001 - менеджер мог быть заменён
            pass
        with self._swap_lock:
            self._stop_stream_locked()
            self.state = "IDLE"
            _clear_queue(self.frames)
        watchdog, self._watchdog_thread = self._watchdog_thread, None
        if watchdog is not None and watchdog is not threading.current_thread():
            watchdog.join(timeout=1.0)
        self._ready.clear()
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

    # --- watchdog: поднимает хаб только если поток реально умер ---

    def _start_watchdog_locked(self) -> None:
        if self._watchdog_thread is not None and self._watchdog_thread.is_alive():
            return
        self._watchdog_stop = threading.Event()
        self._watchdog_thread = threading.Thread(
            target=self._watchdog_loop,
            name="kivi-capture-watchdog",
            daemon=True,
        )
        self._watchdog_thread.start()

    def _watchdog_loop(self) -> None:
        while not self._watchdog_stop.wait(1.0):
            try:
                self._watchdog_tick()
            except Exception as exc:  # noqa: BLE001 - watchdog не должен падать
                logger.warning("аудио: watchdog: {}", exc)

    def _watchdog_tick(self) -> None:
        if self._shutdown or not self._ready.is_set():
            return
        with self._swap_lock:
            if self._shutdown or self.state == "SWITCHING":
                return
            stream = self._stream
            active = bool(
                stream is not None
                and self._running.is_set()
                and getattr(stream, "active", True)
            )
            if active:
                return
            logger.warning(
                "аудио: watchdog: поток не активен (device=[{}] {}), перезапускаю на system",
                self.device_index,
                self.device_name,
            )
            self._running.clear()
            self.state = "ERROR"
            target = self._system_default()
            generation = self._generation + 1
            raw_queue: "queue.Queue[tuple[int, np.ndarray]]" = queue.Queue(
                maxsize=self._queue_size
            )
            opened = self._try_open(target, generation, raw_queue)
            if opened is None:
                logger.warning("аудио: watchdog: system-вход не открылся, повтор через 1 с")
                return
            new_stream, samplerate, block_frames, entry = opened
            self._install_locked(
                new_stream,
                samplerate,
                block_frames,
                entry,
                raw_queue,
                generation,
                self._stream,
            )
            self.pause_event.clear()
            self.ack_event.clear()
            self.state = "LISTENING"
            logger.info(
                "аудио: watchdog поднял вход [{}] {} ({} Гц, generation={})",
                self.device_index,
                self.device_name,
                self.samplerate,
                self._generation,
            )
        self._emit_device_changed("watchdog")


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

