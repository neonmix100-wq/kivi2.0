"""Живой дефолт Windows через COM (ctypes, без сторонних зависимостей).

IMMDeviceEnumerator::GetDefaultAudioEndpoint даёт имя устройства, выбранного
в «Параметрах Windows» (роль eConsole) — единственный источник истины.
Любая ошибка/HRESULT != 0 -> None, вызывающий делает fallback на WASAPI-хост.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from typing import Any

from kivi.log import logger

__all__ = ["windows_default_name"]

HRESULT = ctypes.c_long
VT_LPWSTR = 31
CLSCTX_INPROC_SERVER = 1
CLSID_MMDeviceEnumerator = "{BCDE0395-E52F-467C-8E3D-C4579291692E}"
IID_IMMDeviceEnumerator = "{A95664D2-9614-4F35-A746-DE8DB63617E6}"
PKEY_Device_FriendlyName = "{a45c254e-df1c-4efd-8020-67d146a850e0}"
PKEY_FRIENDLY_NAME_PID = 14
FLOW_RENDER = 0
FLOW_CAPTURE = 1
ROLE_CONSOLE = 0
STGM_READ = 0

try:
    ole32 = ctypes.OleDLL("ole32")  # type: ignore[attr-defined]
except (AttributeError, OSError):  # не Windows/нет ole32
    ole32 = None


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class PROPERTYKEY(ctypes.Structure):
    _fields_ = [("fmtid", GUID), ("pid", wintypes.DWORD)]


class PROPVARIANT(ctypes.Structure):
    # x64: vt(2) + 3 резервных USHORT = 8, указатель лежит по смещению 8.
    _fields_ = [
        ("vt", ctypes.c_ushort),
        ("r1", ctypes.c_ushort),
        ("r2", ctypes.c_ushort),
        ("r3", ctypes.c_ushort),
        ("p", ctypes.c_void_p),
    ]


def _guid(text: str) -> GUID:
    value = GUID()
    hr = ole32.IIDFromString(text, ctypes.byref(value))
    if hr != 0:
        raise OSError(f"IIDFromString({text}) -> HRESULT {hr:#x}")
    return value


def _vt_call(pointer: Any, index: int, restype: Any, argtypes: list[Any], *args: Any) -> Any:
    """Вызвать метод COM-интерфейса по индексу vtable."""
    vtable = ctypes.cast(pointer, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    prototype = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return prototype(vtable[index])(pointer, *args)


def _release(pointer: Any) -> None:
    if pointer is None:
        return
    try:
        _vt_call(pointer, 2, ctypes.c_ulong, [])
    except Exception:  # noqa: BLE001 - освобождение не должно падать
        pass


def _com_default_name(flow: str) -> str | None:
    """Имя дефолтного устройства через IMMDeviceEnumerator (или None)."""
    if ole32 is None:
        return None
    render = str(flow).lower() == "render"
    co_initialized = False
    enumerator = None
    device = None
    store = None
    prop = PROPVARIANT()
    try:
        hr = ole32.CoInitializeEx(None, 0)
        if hr == 0:
            co_initialized = True
        elif hr not in (1, -2147417850):  # S_FALSE / RPC_E_CHANGED_MODE
            return None

        clsid = _guid(CLSID_MMDeviceEnumerator)
        iid = _guid(IID_IMMDeviceEnumerator)
        enumerator = ctypes.c_void_p()
        hr = ole32.CoCreateInstance(
            ctypes.byref(clsid),
            None,
            CLSCTX_INPROC_SERVER,
            ctypes.byref(iid),
            ctypes.byref(enumerator),
        )
        if hr != 0:
            return None

        device = ctypes.c_void_p()
        hr = _vt_call(
            enumerator,
            4,  # GetDefaultAudioEndpoint
            HRESULT,
            [ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)],
            FLOW_RENDER if render else FLOW_CAPTURE,
            ROLE_CONSOLE,
            ctypes.byref(device),
        )
        if hr != 0:
            return None

        store = ctypes.c_void_p()
        hr = _vt_call(
            device,
            4,  # OpenPropertyStore
            HRESULT,
            [wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)],
            STGM_READ,
            ctypes.byref(store),
        )
        if hr != 0:
            return None

        key = PROPERTYKEY(_guid(PKEY_Device_FriendlyName), PKEY_FRIENDLY_NAME_PID)
        hr = _vt_call(
            store,
            5,  # GetValue
            HRESULT,
            [ctypes.POINTER(PROPERTYKEY), ctypes.POINTER(PROPVARIANT)],
            ctypes.byref(key),
            ctypes.byref(prop),
        )
        if hr != 0 or prop.vt != VT_LPWSTR or not prop.p:
            return None
        name = " ".join(str(ctypes.wstring_at(prop.p)).split())
        return name or None
    except Exception as exc:  # noqa: BLE001 - COM не должен ронять watcher
        logger.debug("аудио: COM-дефолт недоступен: {}: {}", type(exc).__name__, exc)
        return None
    finally:
        try:
            if prop.vt and ole32 is not None:
                ole32.PropVariantClear(ctypes.byref(prop))
        except Exception:  # noqa: BLE001
            pass
        _release(store)
        _release(device)
        _release(enumerator)
        if co_initialized and ole32 is not None:
            try:
                ole32.CoUninitialize()
            except Exception:  # noqa: BLE001
                pass


def _wasapi_fallback_name(flow: str) -> str | None:
    """Fallback: default_input/output_device из WASAPI-хост-API PortAudio."""
    try:
        import sounddevice as sd

        hostapis = list(sd.query_hostapis())
        devices = list(sd.query_devices())
        key = (
            "default_output_device"
            if str(flow).lower() == "render"
            else "default_input_device"
        )
        for api in hostapis:
            if "wasapi" not in str(api.get("name") or "").lower():
                continue
            try:
                idx = int(api.get(key))
            except (TypeError, ValueError):
                continue
            if 0 <= idx < len(devices):
                name = " ".join(str(devices[idx].get("name") or "").split())
                if name:
                    return name
    except Exception as exc:  # noqa: BLE001 - fallback тоже может не сработать
        logger.debug("аудио: fallback дефолта недоступен: {}", exc)
    return None


def windows_default_name(flow: str) -> str | None:
    """Имя live-дефолта Windows: COM, затем fallback WASAPI PortAudio."""
    value = str(flow or "").lower()
    if value not in ("render", "capture"):
        raise ValueError(f"windows_default_name: неизвестный flow={flow!r}")
    name = _com_default_name(value)
    if name:
        return name
    return _wasapi_fallback_name(value)

