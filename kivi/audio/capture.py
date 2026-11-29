"""Захват микрофона: CaptureHub — единственный владелец InputStream.

Реализация в kivi/audio/capture_hub.py: callback -> raw Queue -> pump ->
frames Queue -> consumer. hot_swap безопасно меняет устройство (pause/ack).
"""

from kivi.audio.capture_hub import (
    FRAME_QUEUE_SIZE,
    AudioCapture,
    CaptureError,
    CaptureHub,
)

__all__ = ["AudioCapture", "CaptureError", "CaptureHub", "FRAME_QUEUE_SIZE"]