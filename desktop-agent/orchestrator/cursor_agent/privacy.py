"""Window-title privacy blocklist: pause video streaming over private apps."""

from __future__ import annotations

from dataclasses import dataclass, field

DEFAULT_BLOCKED_PATTERNS: tuple[str, ...] = (
    "password",
    "1password",
    "keepass",
    "bitwarden",
    "keychain",
    "incognito",
    "private browsing",
    "inprivate",
    "wallet",
    "credential",
)


@dataclass(frozen=True, slots=True)
class PrivacyMatch:
    """Why streaming is paused right now."""

    pattern: str
    title: str
    app: str

    def __str__(self) -> str:
        window = " ".join(f"{self.title} {self.app}".split()) or "unknown window"
        return f"blocked pattern {self.pattern!r} matched {window!r}"


@dataclass
class PrivacyBlocklist:
    """Case-insensitive substring patterns checked against the foreground window."""

    patterns: list[str] = field(default_factory=lambda: list(DEFAULT_BLOCKED_PATTERNS))
    extra_patterns: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        self.patterns.extend(self.extra_patterns)
        self.patterns = [pattern.lower() for pattern in self.patterns if pattern.strip()]
        self.extra_patterns = ()

    def add(self, pattern: str) -> None:
        lowered = pattern.strip().lower()
        if lowered and lowered not in self.patterns:
            self.patterns.append(lowered)

    def match(self, title: str | None, app: str | None) -> PrivacyMatch | None:
        if not self.patterns:
            return None
        haystack = " ".join(f"{title or ''} {app or ''}".lower().split())
        if not haystack:
            return None
        for pattern in self.patterns:
            if pattern in haystack:
                return PrivacyMatch(pattern=pattern, title=title or "", app=app or "")
        return None
