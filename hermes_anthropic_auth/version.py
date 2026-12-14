"""The Claude Code version this plugin reports to Anthropic.

Anthropic gates model access on the reported Claude Code version, server
side. A model newer than the reported client is rejected with HTTP 400
``claude_code_version_too_old``, for example "Claude Code 2.1.87 does not
support this model; version 2.1.251 or newer is required". That gate moves
on Anthropic's schedule, not this plugin's, so the version comes from, in
order of priority:

1. ``ANTHROPIC_CLAUDE_CODE_VERSION``: an explicit override. It always wins,
   even when it is older than the bundled version (that gets a warning). A
   malformed value is logged as an error and ignored.
2. Otherwise the newest of: the bundled ``CLAUDE_CODE_VERSION``, the version
   Hermes detected from a locally installed ``claude`` CLI, and any minimum
   Anthropic named in a ``claude_code_version_too_old`` rejection during this
   process (see ``transport.py``).

Ported from ``opencode-anthropic-auth`` (``src/config.ts``,
``src/constants.ts``, ``src/version-rejection.ts``); the env var name is the
same so one setting works for both tools.

The same resolved value must be used for the ``user-agent`` header and the
billing header's ``cc_version``. Both read it from one ``ClaudeCodeVersionState``
so they cannot disagree.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from dataclasses import dataclass
from typing import Callable, Literal, Optional

logger = logging.getLogger(__name__)

# Keep at or above the latest published @anthropic-ai/claude-code release.
# Matches opencode-anthropic-auth v2.0.0-next.8 (needed for Claude Fable 5.2).
CLAUDE_CODE_VERSION = "2.1.322"
CLAUDE_CODE_ENTRYPOINT = "sdk-cli"

ANTHROPIC_CLAUDE_CODE_VERSION_ENV_VAR = "ANTHROPIC_CLAUDE_CODE_VERSION"

# Claude Code releases are major.minor.patch, numeric, no leading zeros.
_VERSION_PATTERN = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
MAX_VERSION_LENGTH = 64

_VERSION_TOO_OLD_CODE = "claude_code_version_too_old"
MAX_REJECTION_BODY_BYTES = 16 * 1024
_MAX_REJECTION_MESSAGE_LENGTH = 1024
_VERSION_REJECTION_PATTERN = re.compile(
    r"^Claude Code ([0-9.]{1,64}) does not support this model; "
    r"version ([0-9.]{1,64}) or newer is required\."
)


def format_user_agent(version: str) -> str:
    """The ``user-agent`` genuine Claude Code sends."""
    return f"claude-cli/{version} (external, cli)"


def is_valid_claude_code_version(candidate: object) -> bool:
    return (
        isinstance(candidate, str)
        and len(candidate) <= MAX_VERSION_LENGTH
        and _VERSION_PATTERN.match(candidate) is not None
    )


def compare_claude_code_versions(candidate: str, baseline: str) -> Optional[int]:
    """-1, 0 or 1 comparing numerically; None if either is not a valid version.

    Numeric, not lexical: ``2.1.99`` is older than ``2.1.280``.
    """
    if not (
        is_valid_claude_code_version(candidate)
        and is_valid_claude_code_version(baseline)
    ):
        return None
    a = tuple(int(part) for part in candidate.split("."))
    b = tuple(int(part) for part in baseline.split("."))
    return (a > b) - (a < b)


@dataclass(frozen=True)
class VersionResolution:
    """Outcome of reading the override.

    ``invalid`` carries no version, so a malformed value can never reach a
    request. ``outdated`` carries one (an explicit older value is still
    honoured) plus the warning explaining why it is risky.
    """

    type: Literal["success", "outdated", "invalid"]
    version: Optional[str] = None
    message: Optional[str] = None


_UNSET = object()


def resolve_claude_code_version(raw=_UNSET) -> VersionResolution:
    """Resolve the override (read from the environment if ``raw`` is omitted).

    Never raises. Never echoes a malformed value into the message.
    """
    if raw is _UNSET:
        raw = os.environ.get(ANTHROPIC_CLAUDE_CODE_VERSION_ENV_VAR)
    if raw is None:
        return VersionResolution("success", CLAUDE_CODE_VERSION)

    trimmed = raw.strip() if isinstance(raw, str) and len(raw) <= MAX_VERSION_LENGTH else ""
    if not is_valid_claude_code_version(trimmed):
        return VersionResolution(
            "invalid",
            message=(
                f"{ANTHROPIC_CLAUDE_CODE_VERSION_ENV_VAR} is not a valid Claude Code "
                f"version. Expected major.minor.patch (for example, {CLAUDE_CODE_VERSION}). "
                f"Reporting the bundled version {CLAUDE_CODE_VERSION} instead; correct or "
                f"unset {ANTHROPIC_CLAUDE_CODE_VERSION_ENV_VAR} and restart Hermes to use "
                "the override."
            ),
        )

    if compare_claude_code_versions(trimmed, CLAUDE_CODE_VERSION) == -1:
        return VersionResolution(
            "outdated",
            trimmed,
            message=(
                f"{ANTHROPIC_CLAUDE_CODE_VERSION_ENV_VAR} is set to {json.dumps(trimmed)}, "
                f"which is older than the bundled Claude Code version {CLAUDE_CODE_VERSION}. "
                "Anthropic gates model access on the reported version, so reporting an "
                "older one can make newer models reject the request. Set "
                f"{ANTHROPIC_CLAUDE_CODE_VERSION_ENV_VAR} to {CLAUDE_CODE_VERSION} or newer "
                "(or unset it to use the bundled version) and restart Hermes."
            ),
        )

    return VersionResolution("success", trimmed)


@dataclass(frozen=True)
class VersionRejection:
    rejected_version: str
    required_version: str


def parse_version_rejection(
    body: str, reported_version: str
) -> Optional[VersionRejection]:
    """Parse Anthropic's structured ``claude_code_version_too_old`` 400 body.

    The error code is authoritative; the message supplies the versions. The
    rejected version must equal what was actually sent, and the required one
    must be newer, so an unrelated or stale response can't move the version.
    """
    if not isinstance(body, str) or len(body) > MAX_REJECTION_BODY_BYTES:
        return None
    try:
        decoded = json.loads(body)
    except ValueError:
        return None
    if not isinstance(decoded, dict) or decoded.get("type") != "error":
        return None
    error = decoded.get("error")
    if not isinstance(error, dict) or error.get("type") != "invalid_request_error":
        return None
    details = error.get("details")
    if not isinstance(details, dict) or details.get("error_code") != _VERSION_TOO_OLD_CODE:
        return None
    message = error.get("message")
    if not isinstance(message, str) or len(message) > _MAX_REJECTION_MESSAGE_LENGTH:
        return None
    match = _VERSION_REJECTION_PATTERN.match(message)
    if not match:
        return None
    rejected, required = match.group(1), match.group(2)
    if (
        not is_valid_claude_code_version(rejected)
        or not is_valid_claude_code_version(required)
        or rejected != reported_version
        or compare_claude_code_versions(required, reported_version) != 1
    ):
        return None
    return VersionRejection(rejected, required)


class ClaudeCodeVersionState:
    """The one version every OAuth request in this process reports.

    The override is read once, at construction. ``current()`` never raises.
    """

    def __init__(
        self,
        raw_override=_UNSET,
        detected_provider: Optional[Callable[[], str]] = None,
    ) -> None:
        if raw_override is _UNSET:
            raw_override = os.environ.get(ANTHROPIC_CLAUDE_CODE_VERSION_ENV_VAR)
        resolution = resolve_claude_code_version(raw_override)
        if resolution.type == "invalid":
            logger.error("hermes-anthropic-auth: %s", resolution.message)
        elif resolution.type == "outdated":
            logger.warning("hermes-anthropic-auth: %s", resolution.message)

        # A valid override is absolute: no detection, no automatic adoption.
        self.explicit_override = raw_override is not None and resolution.type != "invalid"
        self._lock = threading.Lock()
        self._version = resolution.version or CLAUDE_CODE_VERSION
        self._detected_provider = detected_provider
        self._detected_checked = False

    def current(self) -> str:
        if self.explicit_override:
            return self._version
        self._merge_detected()
        return self._version

    def adopt_required(self, required: str) -> bool:
        """Adopt Anthropic's stated minimum. Returns True if the version moved."""
        if self.explicit_override:
            return False
        with self._lock:
            if compare_claude_code_versions(required, self._version) == 1:
                logger.warning(
                    "hermes-anthropic-auth: Anthropic requires Claude Code %s or newer; "
                    "now reporting %s (was %s). Set %s to pin a version.",
                    required,
                    required,
                    self._version,
                    ANTHROPIC_CLAUDE_CODE_VERSION_ENV_VAR,
                )
                self._version = required
                return True
        return False

    def _merge_detected(self) -> None:
        # Hermes detects a locally installed `claude` CLI once per process (and
        # caches it), so asking once is enough. A real, newer install wins over
        # the bundled value; an old install or Hermes's 2.1.74 fallback loses.
        if self._detected_checked or self._detected_provider is None:
            return
        self._detected_checked = True
        try:
            detected = self._detected_provider()
        except Exception:  # noqa: BLE001 - detection is best-effort
            return
        if isinstance(detected, str):
            detected = detected.strip()
        with self._lock:
            if compare_claude_code_versions(detected, self._version) == 1:
                self._version = detected


_state: Optional[ClaudeCodeVersionState] = None
_state_lock = threading.Lock()


def get_version_state(
    detected_provider: Optional[Callable[[], str]] = None,
) -> ClaudeCodeVersionState:
    """The process-wide state, created on first use (reading the env var then)."""
    global _state
    with _state_lock:
        if _state is None:
            _state = ClaudeCodeVersionState(detected_provider=detected_provider)
        elif detected_provider is not None and _state._detected_provider is None:
            _state._detected_provider = detected_provider
        return _state


def reset_version_state() -> None:
    """Forget the process-wide state. For tests."""
    global _state
    with _state_lock:
        _state = None
