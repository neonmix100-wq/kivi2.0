"""Единый менеджер аудио-устройств: системный дефолт, ручной пин, hotplug.

При старте берём системные дефолты Windows (sounddevice.default.device);
имена из config.yaml — только fallback, если enumerate недоступен.

data/prefs.json: audio_input/audio_output {mode: system|manual, device_name}.
Watcher (daemon, 2 с): смена системного дефолта -> mode=system (reason=system);
исчез ручной пин -> fallback system (reason=unplug).
"""

from __future__ import annotations

import threading
from typing import Any, Callable

import sounddevice as sd

from kivi.log import logger
from kivi.prefs import get_audio_pref, set_audio_pref

__all__ = [
    "AUDIO_KINDS",
    "DeviceManager",
    "get_device_manager",
    "reset_device_manager",
]

AUDIO_KINDS = ("input", "output")
POLL_S = 2.0


class DeviceManager:
    """Список устройств, текущий выбор и watcher hotplug/смены дефолта."""

    def __init__(self, *, poll_s: float = POLL_S, watch: bool = True) -> None:
        self.poll_s = max(0.01, float(poll_s))
        self.watch = bool(watch)
        self.inputs: list[dict[str, Any]] = []
        self.outputs: list[dict[str, Any]] = []
        self._lock = threading.RLock()
        self._audio_subs: list[Callable[[dict[str, Any]], None]] = []
        self._devices_subs: list[Callable[[dict[str, Any]], None]] = []
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._last_defaults: tuple[int | None, int | None] = (None, None)
        self._last_list_key: tuple | None = None

    # --- перечисление ---

    @staticmethod
    def _device_entry(index: int, info: dict[str, Any]) -> dict[str, Any]:
        try:
            sr = int(round(float(info.get("default_samplerate") or 0)))
        except (TypeError, ValueError):
            sr = 0
        return {
            "id": int(index),
            "name": str(info.get("name") or f"device {index}"),
            "sr": sr,
            "is_default": False,
        }

    def defaults(self) -> tuple[int | None, int | None]:
        """Системные дефолты Windows: (input_id, output_id)."""
        try:
            pair = sd.default.device
        except Exception as exc:  # noqa: BLE001 - PortAudio мог не инициализироваться
            logger.debug("аудио: sd.default недоступен: {}", exc)
            return None, None
        if pair is None:
            return None, None
        try:
            raw_in = pair[0]
            raw_out = pair[1]
        except (TypeError, IndexError):  # noqa: PERF203 - пара может быть пустой
            return None, None

        def valid(value: object) -> int | None:
            try:
                number = int(value)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                return None
            return number if number >= 0 else None

        return valid(raw_in), valid(raw_out)

    def enumerate(self) -> dict[str, list[dict[str, Any]]]:
        """Список устройств: [{id,name,sr,is_default}] для input/output."""
        try:
            raw = sd.query_devices()
        except Exception as exc:  # noqa: BLE001 - нет PortAudio/устройств
            raise RuntimeError(f"аудио: enumerate недоступен: {exc}") from exc
        in_default, out_default = self.defaults()
        inputs: list[dict[str, Any]] = []
        outputs: list[dict[str, Any]] = []
        for index, info in enumerate(list(raw)):
            if not isinstance(info, dict):
                continue
            entry = self._device_entry(index, info)
            try:
                max_in = int(info.get("max_input_channels") or 0)
                max_out = int(info.get("max_output_channels") or 0)
            except (TypeError, ValueError):
                max_in = max_out = 0
            if max_in > 0:
                item = dict(entry)
                item["is_default"] = index == in_default
                inputs.append(item)
            if max_out > 0:
                item = dict(entry)
                item["is_default"] = index == out_default
                outputs.append(item)
        with self._lock:
            self.inputs = inputs
            self.outputs = outputs
        return {"inputs": list(inputs), "outputs": list(outputs)}

    def _list(self, kind: str) -> list[dict[str, Any]]:
        devices = self.enumerate()
        return devices["inputs" if str(kind).lower() == "input" else "outputs"]

    @staticmethod
    def _norm(text: object) -> str:
        return " ".join(str(text or "").replace("ё", "е").lower().split())

    def find(self, kind: str, device_name: str) -> dict[str, Any] | None:
        """Устройство по имени (без учёта регистра), первое совпадение."""
        wanted = self._norm(device_name)
        if not wanted:
            return None
        for item in self._list(kind):
            if self._norm(item["name"]) == wanted:
                return item
        return None

    def by_id(self, kind: str, device_id: int) -> dict[str, Any] | None:
        """Устройство по индексу PortAudio (мог устареть — тогда None)."""
        for item in self._list(kind):
            if int(item["id"]) == int(device_id):
                return item
        return None

    # --- текущий выбор ---

    def current(self, kind: str) -> dict[str, Any]:
        """Текущее устройство: ручной пин (если жив) или системный дефолт."""
        side = "input" if str(kind).lower() == "input" else "output"
        devices = self._list(side)
        pref = get_audio_pref(side)
        if pref["mode"] == "manual" and pref["device_name"]:
            found = self.find(side, pref["device_name"])
            if found is not None:
                return {**found, "mode": "manual", "device_name": pref["device_name"]}
            logger.warning(
                "аудио: ручной выбор {!r} не найден — беру системный дефолт",
                pref["device_name"],
            )
        default_id = self.defaults()[0 if side == "input" else 1]
        chosen = next((item for item in devices if item["id"] == default_id), None)
        if chosen is None:
            chosen = next((item for item in devices if item["is_default"]), None)
        if chosen is None and devices:
            chosen = devices[0]
        if chosen is None:
            raise RuntimeError(f"аудио: нет доступных устройств ({side})")
        return {**chosen, "mode": "system", "device_name": chosen["name"]}

    def current_pair(self) -> dict[str, dict[str, Any]]:
        return {"input": self.current("input"), "output": self.current("output")}

    # --- выбор и события ---

    def _event_payload(self, kind: str, reason: str) -> dict[str, Any]:
        try:
            device = self.current(kind)
        except Exception as exc:  # noqa: BLE001 - событие не должно падать
            logger.warning("аудио: current({}) не получен: {}", kind, exc)
            return {"kind": kind, "id": None, "name": "", "mode": "system", "reason": reason}
        return {
            "kind": kind,
            "id": device.get("id"),
            "name": device.get("name", ""),
            "mode": device.get("mode", "system"),
            "reason": reason,
        }

    def _emit_audio(self, kind: str, reason: str) -> dict[str, Any]:
        payload = self._event_payload(kind, reason)
        logger.info(
            "аудио: {} сменился на [{}] {} (mode={}, reason={})",
            kind,
            payload.get("id"),
            payload.get("name"),
            payload.get("mode"),
            reason,
        )
        for callback in list(self._audio_subs):
            try:
                callback(dict(payload))
            except Exception as exc:  # noqa: BLE001 - подписчик не должен ломать watcher
                logger.warning("аудио: подписчик события упал: {}", exc)
        return payload

    def _emit_devices(self) -> dict[str, Any]:
        payload = {"inputs": list(self.inputs), "outputs": list(self.outputs)}
        for callback in list(self._devices_subs):
            try:
                callback(dict(payload))
            except Exception as exc:  # noqa: BLE001
                logger.warning("аудио: подписчик devices_changed упал: {}", exc)
        return payload

    def subscribe(self, callback: Callable[[dict[str, Any]], None]) -> None:
        """Подписка на audio_device_changed."""
        with self._lock:
            if callback not in self._audio_subs:
                self._audio_subs.append(callback)

    def unsubscribe(self, callback: Callable[[dict[str, Any]], None]) -> None:
        with self._lock:
            if callback in self._audio_subs:
                self._audio_subs.remove(callback)

    def subscribe_devices(self, callback: Callable[[dict[str, Any]], None]) -> None:
        """Подписка на devices_changed (hotplug/список)."""
        with self._lock:
            if callback not in self._devices_subs:
                self._devices_subs.append(callback)

    def set(self, kind: str, mode: str, device_name: str = "") -> dict[str, Any]:
        """Пользовательский выбор: system | manual (имя обязано существовать)."""
        raw_kind = str(kind).lower()
        if raw_kind not in AUDIO_KINDS:
            raise ValueError(f"аудио: неизвестный kind={kind!r}")
        side = raw_kind
        chosen = str(mode or "system").strip().lower()
        if chosen not in ("system", "manual"):
            raise ValueError(f"аудио: неизвестный mode={mode!r}")
        name = ""
        if chosen == "manual":
            device = self.find(side, device_name)
            if device is None:
                raise ValueError(f"аудио: устройство {device_name!r} не найдено ({side})")
            name = str(device["name"])
        set_audio_pref(side, chosen, name)
        self._emit_audio(side, "manual")
        return self.current(side)


    # --- watcher ---

    @staticmethod
    def _list_key(inputs: list[dict[str, Any]], outputs: list[dict[str, Any]]) -> tuple:
        def pack(items: list[dict[str, Any]]) -> tuple:
            return tuple((item["id"], item["name"], item["sr"]) for item in items)

        return pack(inputs), pack(outputs)

    def poll_once(self) -> None:
        """Один шаг watcher: список, смена дефолта, unplug пина."""
        devices = self.enumerate()
        key = self._list_key(devices["inputs"], devices["outputs"])
        if self._last_list_key is None:
            self._last_list_key = key
        elif key != self._last_list_key:
            self._last_list_key = key
            logger.info(
                "аудио: список устройств изменился (in={}, out={})",
                len(devices["inputs"]),
                len(devices["outputs"]),
            )
            self._emit_devices()

        defaults = self.defaults()
        previous = self._last_defaults
        for position, side in enumerate(AUDIO_KINDS):
            new_id = defaults[position]
            old_id = previous[position]
            if old_id is not None and new_id != old_id:
                if get_audio_pref(side)["mode"] == "manual":
                    set_audio_pref(side, "system", "")
                self._emit_audio(side, "system")
        self._last_defaults = defaults

        for side in AUDIO_KINDS:
            pref = get_audio_pref(side)
            if pref["mode"] != "manual" or not pref["device_name"]:
                continue
            if self.find(side, pref["device_name"]) is None:
                logger.warning(
                    "аудио: {} {!r} отключён — перехожу на системный",
                    side,
                    pref["device_name"],
                )
                set_audio_pref(side, "system", "")
                self._emit_audio(side, "unplug")

    def ensure_started(self) -> "DeviceManager":
        """Скан при старте + запуск daemon-потока (первый вызов)."""
        with self._lock:
            if self._last_list_key is None:
                devices = self.enumerate()
                self._last_list_key = self._list_key(
                    devices["inputs"], devices["outputs"]
                )
                self._last_defaults = self.defaults()
            thread = self._thread
            if thread is not None and thread.is_alive():
                return self
            if not self.watch:
                return self
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._watch, name="kivi-devices", daemon=True
            )
            self._thread.start()
        return self

    def _watch(self) -> None:
        while not self._stop.wait(self.poll_s):
            try:
                self.poll_once()
            except Exception as exc:  # noqa: BLE001 - watcher не должен умирать
                logger.warning(
                    "аудио: watcher шаг не удался: {}: {}", type(exc).__name__, exc
                )

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        self._thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.0)


_manager: DeviceManager | None = None
_manager_lock = threading.Lock()


def get_device_manager() -> DeviceManager:
    """Singleton менеджера (watcher запускается при первом обращении)."""
    global _manager
    with _manager_lock:
        if _manager is None:
            _manager = DeviceManager()
        return _manager.ensure_started()


def reset_device_manager() -> None:
    """Остановить и забыть singleton (тесты/перезапуск)."""
    global _manager
    with _manager_lock:
        if _manager is not None:
            _manager.stop()
        _manager = None

