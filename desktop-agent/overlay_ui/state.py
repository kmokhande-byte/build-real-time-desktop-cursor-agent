"""Thread-safe, Qt-independent HUD state (cursor halo, ripples, annotations)."""

from __future__ import annotations

import itertools
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

RIPPLE_SECONDS = 0.55
ANNOTATION_SECONDS = 3.0
MAX_ANNOTATIONS = 24


@dataclass(frozen=True, slots=True)
class CursorHalo:
    x: float
    y: float
    updated_at: float


@dataclass(frozen=True, slots=True)
class ClickRipple:
    x: float
    y: float
    button: str
    started_at: float
    duration: float


@dataclass(frozen=True, slots=True)
class Annotation:
    annotation_id: int
    x: float
    y: float
    shape: str
    label: str
    started_at: float
    ttl: float


@dataclass(frozen=True, slots=True)
class HudSnapshot:
    now: float
    cursor: CursorHalo | None
    ripples: tuple[ClickRipple, ...]
    annotations: tuple[Annotation, ...]


class HudState:
    """Overlay model updated from any thread and read by the Qt paint loop."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._cursor: CursorHalo | None = None
        self._ripples: deque[ClickRipple] = deque(maxlen=32)
        self._annotations: list[Annotation] = []
        self._ids = itertools.count(1)

    def set_cursor(self, x: float, y: float, *, now: float | None = None) -> None:
        stamp = self._clock() if now is None else now
        with self._lock:
            self._cursor = CursorHalo(x=float(x), y=float(y), updated_at=stamp)

    def click(self, x: float, y: float, button: str = "left", *, now: float | None = None) -> ClickRipple:
        stamp = self._clock() if now is None else now
        ripple = ClickRipple(x=float(x), y=float(y), button=button, started_at=stamp, duration=RIPPLE_SECONDS)
        with self._lock:
            self._ripples.append(ripple)
        return ripple

    def annotate(
        self,
        x: float,
        y: float,
        shape: str = "ring",
        label: str = "",
        *,
        ttl: float = ANNOTATION_SECONDS,
        now: float | None = None,
    ) -> Annotation:
        stamp = self._clock() if now is None else now
        annotation = Annotation(
            annotation_id=next(self._ids),
            x=float(x),
            y=float(y),
            shape=shape,
            label=label,
            started_at=stamp,
            ttl=ttl,
        )
        with self._lock:
            self._annotations.append(annotation)
            if len(self._annotations) > MAX_ANNOTATIONS:
                del self._annotations[: len(self._annotations) - MAX_ANNOTATIONS]
        return annotation

    def clear_annotations(self) -> None:
        with self._lock:
            self._annotations.clear()

    def clear_all(self) -> None:
        with self._lock:
            self._ripples.clear()
            self._annotations.clear()
            self._cursor = None

    def snapshot(self, now: float | None = None) -> HudSnapshot:
        stamp = self._clock() if now is None else now
        with self._lock:
            ripples = tuple(r for r in self._ripples if stamp - r.started_at < r.duration)
            self._ripples = deque(ripples, maxlen=self._ripples.maxlen)
            annotations = tuple(a for a in self._annotations if stamp - a.started_at < a.ttl)
            self._annotations = list(annotations)
            cursor = self._cursor
        return HudSnapshot(now=stamp, cursor=cursor, ripples=ripples, annotations=annotations)

    @staticmethod
    def ripple_alpha(ripple: ClickRipple, now: float) -> float:
        progress = (now - ripple.started_at) / ripple.duration
        if progress < 0 or progress >= 1:
            return 0.0
        return (1.0 - progress) * 0.8

    @staticmethod
    def ripple_radius(ripple: ClickRipple, now: float) -> float:
        progress = max(0.0, min(1.0, (now - ripple.started_at) / ripple.duration))
        return 10.0 + 34.0 * progress

    @staticmethod
    def annotation_alpha(annotation: Annotation, now: float) -> float:
        age = now - annotation.started_at
        if age < 0 or age >= annotation.ttl:
            return 0.0
        fade = annotation.ttl - age
        if fade < 0.5:
            return max(0.0, fade / 0.5)
        return 1.0
