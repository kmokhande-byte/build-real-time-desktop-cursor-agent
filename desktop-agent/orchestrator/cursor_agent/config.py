"""Runtime configuration for the desktop agent."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass

DEFAULT_API_BASE = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_MODEL = "gemini-live-1"
DEFAULT_THINKING_LEVEL = "low"
THINKING_LEVELS = ("minimal", "low", "medium", "high")
DEFAULT_FPS = 1.0
DEFAULT_JPEG_QUALITY = 70
DEFAULT_MAX_WIDTH = 1280
DEFAULT_MAX_HEIGHT = 720
DEFAULT_IDLE_FPS = 0.2
DEFAULT_BURST_FPS = 4.0
DEFAULT_BURST_SECONDS = 1.0
DEFAULT_PUSH_TO_TALK = "ctrl+d"
DEFAULT_ESC_DOUBLE_TAP_SECONDS = 0.6
DEFAULT_KILL_MOVE_PIXELS = 80.0
DEFAULT_AUDIO_CHUNK_MS = 40
AUDIO_INPUT_RATE = 16_000
AUDIO_OUTPUT_RATE = 24_000
DEFAULT_TRANSPORT = "websocket"
TRANSPORTS = ("websocket", "webrtc")
DEFAULT_APPROVAL_TIMEOUT = 120.0
DEFAULT_PLAYBOOK_LIMIT = 5


class ConfigurationError(ValueError):
    """A setting is missing or outside its supported range."""


def _bounded_number(
    name: str,
    value: float,
    *,
    minimum: float,
    maximum: float,
    allow_minimum: bool = True,
) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise ConfigurationError(f"{name} must be a number, got {value!r}")
    too_small = value < minimum if allow_minimum else value <= minimum
    if too_small or value > maximum:
        left = "[" if allow_minimum else "("
        raise ConfigurationError(f"{name} must be in {left}{minimum}, {maximum}], got {value!r}")
    return float(value)


def _bounded_int(name: str, value: int, *, minimum: int, maximum: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ConfigurationError(f"{name} must be an integer, got {value!r}")
    if not minimum <= value <= maximum:
        raise ConfigurationError(f"{name} must be in [{minimum}, {maximum}], got {value!r}")
    return value


def _environment_number(env: Mapping[str, str], name: str, default: float, *, integer: bool) -> float | int:
    raw = env.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw) if integer else float(raw)
    except ValueError as exc:
        raise ConfigurationError(f"{name} must be a number, got {raw!r}") from exc


def _environment_bool(env: Mapping[str, str], name: str, *, default: bool) -> bool:
    raw = env.get(name)
    if raw is None or raw == "":
        return default
    lowered = raw.strip().lower()
    if lowered in ("1", "true", "yes", "on"):
        return True
    if lowered in ("0", "false", "no", "off"):
        return False
    raise ConfigurationError(f"{name} must be a boolean (1/0/true/false), got {raw!r}")


@dataclass(frozen=True, slots=True)
class Settings:
    api_key: str | None = None
    model: str = DEFAULT_MODEL
    api_base: str = DEFAULT_API_BASE
    ws_url: str | None = None
    thinking_level: str = DEFAULT_THINKING_LEVEL
    fps: float = DEFAULT_FPS
    jpeg_quality: int = DEFAULT_JPEG_QUALITY
    max_width: int = DEFAULT_MAX_WIDTH
    max_height: int = DEFAULT_MAX_HEIGHT
    outbox_maxsize: int = 32
    inbound_maxsize: int = 256
    max_text_chars: int = 8_000
    max_frame_bytes: int = 400_000
    max_inbound_bytes: int = 2_000_000
    seen_event_limit: int = 4_096
    send_timeout: float = 2.0
    connect_timeout: float = 15.0
    reconnect_base_delay: float = 0.5
    reconnect_max_delay: float = 20.0
    reconnect_immediate_delay: float = 0.05
    ping_interval: float = 20.0
    ping_timeout: float = 20.0
    input_settle_seconds: float = 0.03
    adaptive_gating: bool = False
    idle_fps: float = DEFAULT_IDLE_FPS
    burst_fps: float = DEFAULT_BURST_FPS
    burst_seconds: float = DEFAULT_BURST_SECONDS
    push_to_talk: str = DEFAULT_PUSH_TO_TALK
    esc_double_tap_seconds: float = DEFAULT_ESC_DOUBLE_TAP_SECONDS
    kill_move_pixels: float = DEFAULT_KILL_MOVE_PIXELS
    audio_chunk_ms: int = DEFAULT_AUDIO_CHUNK_MS
    transport: str = DEFAULT_TRANSPORT
    approval_timeout: float = DEFAULT_APPROVAL_TIMEOUT
    approval_enabled: bool = True
    privacy_blocklist: tuple[str, ...] = ()
    playbook_enabled: bool = True
    playbook_limit: int = DEFAULT_PLAYBOOK_LIMIT

    def __post_init__(self) -> None:
        if not isinstance(self.model, str) or not self.model.strip():
            raise ConfigurationError("model must not be empty")
        if self.thinking_level not in THINKING_LEVELS:
            raise ConfigurationError(
                f"thinking_level must be one of {', '.join(THINKING_LEVELS)}, got {self.thinking_level!r}"
            )
        if not isinstance(self.api_base, str) or not self.api_base.startswith(("http://", "https://")):
            raise ConfigurationError("api_base must be an http(s) URL")
        object.__setattr__(self, "api_base", self.api_base.rstrip("/"))
        if self.ws_url is not None and not self.ws_url.startswith(("ws://", "wss://")):
            raise ConfigurationError("ws_url must be a ws(s) URL")
        object.__setattr__(
            self, "fps", _bounded_number("fps", self.fps, minimum=0.0, maximum=1.0, allow_minimum=False)
        )
        _bounded_int("jpeg_quality", self.jpeg_quality, minimum=1, maximum=95)
        _bounded_int("max_width", self.max_width, minimum=64, maximum=7680)
        _bounded_int("max_height", self.max_height, minimum=64, maximum=4320)
        _bounded_int("outbox_maxsize", self.outbox_maxsize, minimum=1, maximum=4096)
        _bounded_int("inbound_maxsize", self.inbound_maxsize, minimum=1, maximum=65_536)
        _bounded_int("max_text_chars", self.max_text_chars, minimum=1, maximum=100_000)
        _bounded_int("max_frame_bytes", self.max_frame_bytes, minimum=1024, maximum=10_000_000)
        _bounded_int("max_inbound_bytes", self.max_inbound_bytes, minimum=1024, maximum=64_000_000)
        _bounded_int("seen_event_limit", self.seen_event_limit, minimum=16, maximum=1_000_000)
        _bounded_number("send_timeout", self.send_timeout, minimum=0.01, maximum=60.0)
        _bounded_number("connect_timeout", self.connect_timeout, minimum=0.0, maximum=300.0, allow_minimum=False)
        _bounded_number(
            "reconnect_base_delay", self.reconnect_base_delay, minimum=0.0, maximum=300.0, allow_minimum=False
        )
        _bounded_number(
            "reconnect_max_delay", self.reconnect_max_delay, minimum=0.0, maximum=3600.0, allow_minimum=False
        )
        if self.reconnect_max_delay < self.reconnect_base_delay:
            raise ConfigurationError("reconnect_max_delay must be at least reconnect_base_delay")
        _bounded_number(
            "reconnect_immediate_delay",
            self.reconnect_immediate_delay,
            minimum=0.0,
            maximum=60.0,
            allow_minimum=True,
        )
        _bounded_number("ping_interval", self.ping_interval, minimum=0.0, maximum=300.0, allow_minimum=True)
        _bounded_number("ping_timeout", self.ping_timeout, minimum=0.0, maximum=300.0, allow_minimum=True)
        _bounded_number(
            "input_settle_seconds", self.input_settle_seconds, minimum=0.0, maximum=5.0, allow_minimum=True
        )
        if not isinstance(self.adaptive_gating, bool):
            raise ConfigurationError("adaptive_gating must be a boolean")
        _bounded_number("idle_fps", self.idle_fps, minimum=0.0, maximum=1.0, allow_minimum=False)
        _bounded_number("burst_fps", self.burst_fps, minimum=0.0, maximum=8.0, allow_minimum=False)
        _bounded_number("burst_seconds", self.burst_seconds, minimum=0.05, maximum=10.0)
        if not isinstance(self.push_to_talk, str) or not self.push_to_talk.strip():
            raise ConfigurationError("push_to_talk must be a pynput hotkey such as 'ctrl+d'")
        _bounded_number(
            "esc_double_tap_seconds",
            self.esc_double_tap_seconds,
            minimum=0.05,
            maximum=5.0,
        )
        _bounded_number(
            "kill_move_pixels", self.kill_move_pixels, minimum=10.0, maximum=10_000.0, allow_minimum=False
        )
        _bounded_int("audio_chunk_ms", self.audio_chunk_ms, minimum=10, maximum=500)
        if self.transport not in TRANSPORTS:
            raise ConfigurationError(f"transport must be one of {', '.join(TRANSPORTS)}, got {self.transport!r}")
        _bounded_number(
            "approval_timeout", self.approval_timeout, minimum=0.1, maximum=3600.0, allow_minimum=False
        )
        if not isinstance(self.approval_enabled, bool):
            raise ConfigurationError("approval_enabled must be a boolean")
        if not isinstance(self.playbook_enabled, bool):
            raise ConfigurationError("playbook_enabled must be a boolean")
        _bounded_int("playbook_limit", self.playbook_limit, minimum=1, maximum=20)
        if not isinstance(self.privacy_blocklist, tuple):
            raise ConfigurationError("privacy_blocklist must be a tuple of strings")

    @property
    def max_stream_fps(self) -> float:
        """The highest frame rate the client must let through for this mode."""

        return self.burst_fps if self.adaptive_gating else self.fps

    @property
    def interactions_url(self) -> str:
        return f"{self.api_base}/interactions"

    @property
    def live_ws_url(self) -> str:
        if self.ws_url:
            return self.ws_url
        scheme, rest = self.api_base.split("://", 1)
        ws_scheme = "wss" if scheme == "https" else "ws"
        return f"{ws_scheme}://{rest}/interactions/live"

    def require_api_key(self) -> str:
        if not self.api_key or not self.api_key.strip():
            raise ConfigurationError(
                "GEMINI_API_KEY is not set. Export it (or GOOGLE_API_KEY) before starting desktop-agent."
            )
        return self.api_key.strip()

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        **overrides: object,
    ) -> Settings:
        source = os.environ if env is None else env
        values: dict[str, object] = {
            "api_key": source.get("GEMINI_API_KEY") or source.get("GOOGLE_API_KEY"),
            "model": source.get("GEMINI_MODEL") or DEFAULT_MODEL,
            "api_base": source.get("GEMINI_API_BASE") or DEFAULT_API_BASE,
            "ws_url": source.get("GEMINI_LIVE_WS_URL") or None,
            "thinking_level": source.get("GEMINI_THINKING_LEVEL") or DEFAULT_THINKING_LEVEL,
            "fps": _environment_number(source, "DESKTOP_AGENT_FPS", DEFAULT_FPS, integer=False),
            "jpeg_quality": _environment_number(
                source, "DESKTOP_AGENT_JPEG_QUALITY", DEFAULT_JPEG_QUALITY, integer=True
            ),
            "adaptive_gating": _environment_bool(source, "DESKTOP_AGENT_ADAPTIVE", default=True),
            "idle_fps": _environment_number(source, "DESKTOP_AGENT_IDLE_FPS", DEFAULT_IDLE_FPS, integer=False),
            "burst_fps": _environment_number(source, "DESKTOP_AGENT_BURST_FPS", DEFAULT_BURST_FPS, integer=False),
            "burst_seconds": _environment_number(
                source, "DESKTOP_AGENT_BURST_SECONDS", DEFAULT_BURST_SECONDS, integer=False
            ),
            "push_to_talk": source.get("DESKTOP_AGENT_PTT") or DEFAULT_PUSH_TO_TALK,
            "transport": source.get("DESKTOP_AGENT_TRANSPORT") or DEFAULT_TRANSPORT,
            "approval_timeout": _environment_number(
                source, "DESKTOP_AGENT_APPROVAL_TIMEOUT", DEFAULT_APPROVAL_TIMEOUT, integer=False
            ),
            "approval_enabled": _environment_bool(source, "DESKTOP_AGENT_APPROVALS", default=True),
            "playbook_enabled": _environment_bool(source, "DESKTOP_AGENT_PLAYBOOKS", default=True),
            "playbook_limit": _environment_number(
                source, "DESKTOP_AGENT_PLAYBOOK_LIMIT", DEFAULT_PLAYBOOK_LIMIT, integer=True
            ),
        }
        blocked = source.get("DESKTOP_AGENT_BLOCKLIST")
        if blocked:
            values["privacy_blocklist"] = tuple(
                pattern.strip() for pattern in blocked.split(",") if pattern.strip()
            )
        values.update({key: value for key, value in overrides.items() if value is not None})
        return cls(**values)
