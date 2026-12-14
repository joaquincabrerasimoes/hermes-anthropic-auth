"""Mirrors opencode-anthropic-auth's src/tests/config.test.ts and version-rejection tests."""

import json

import pytest

from hermes_anthropic_auth.version import (
    ANTHROPIC_CLAUDE_CODE_VERSION_ENV_VAR,
    CLAUDE_CODE_VERSION,
    ClaudeCodeVersionState,
    compare_claude_code_versions,
    format_user_agent,
    get_version_state,
    parse_version_rejection,
    resolve_claude_code_version,
)


def test_bundled_version_is_current():
    # opencode-anthropic-auth 2.0.0-next.8; needed for Claude Fable 5.2.
    assert compare_claude_code_versions(CLAUDE_CODE_VERSION, "2.1.322") >= 0


def test_user_agent_format_matches_genuine_claude_code():
    assert format_user_agent("2.1.322") == "claude-cli/2.1.322 (external, cli)"


def test_unset_uses_bundled():
    assert resolve_claude_code_version(None).version == CLAUDE_CODE_VERSION
    assert resolve_claude_code_version(None).type == "success"


def test_reads_env_when_raw_omitted(monkeypatch):
    monkeypatch.setenv(ANTHROPIC_CLAUDE_CODE_VERSION_ENV_VAR, "9.0.0")
    assert resolve_claude_code_version().version == "9.0.0"


@pytest.mark.parametrize("raw", ["2.9.99", "  2.9.99  ", CLAUDE_CODE_VERSION, "3.0.0"])
def test_valid_override_at_or_above_bundled_succeeds(raw):
    result = resolve_claude_code_version(raw)
    assert result.type == "success"
    assert result.version == raw.strip()


def test_older_override_is_honoured_with_warning():
    result = resolve_claude_code_version("2.1.87")
    assert result.type == "outdated"
    assert result.version == "2.1.87"
    assert ANTHROPIC_CLAUDE_CODE_VERSION_ENV_VAR in result.message


@pytest.mark.parametrize(
    "raw",
    ["", "nonsense", "2.1", "2.1.3.4", "v2.1.300", "2.9.99-beta.1", "02.1.321", "2.1.x", "9" * 70],
)
def test_invalid_override_has_no_version_and_does_not_echo(raw):
    result = resolve_claude_code_version(raw)
    assert result.type == "invalid"
    assert result.version is None
    # Same message whatever the value, so nothing of it is reflected into logs.
    assert result.message == resolve_claude_code_version("x").message


def test_numeric_not_lexical_comparison():
    assert compare_claude_code_versions("2.1.99", "2.1.280") == -1
    assert compare_claude_code_versions("2.1.280", "2.1.99") == 1
    assert compare_claude_code_versions("2.1.5", "2.1.5") == 0
    assert compare_claude_code_versions("bad", "2.1.5") is None


# -- state ---------------------------------------------------------------


def test_state_prefers_newer_detected_install():
    state = ClaudeCodeVersionState(None, detected_provider=lambda: "9.0.0")
    assert state.current() == "9.0.0"


def test_state_ignores_older_or_invalid_detection():
    assert ClaudeCodeVersionState(None, detected_provider=lambda: "2.1.74").current() == CLAUDE_CODE_VERSION
    assert ClaudeCodeVersionState(None, detected_provider=lambda: "9.9.9-test").current() == CLAUDE_CODE_VERSION


def test_state_survives_detector_raising():
    def boom():
        raise RuntimeError("no claude binary")

    assert ClaudeCodeVersionState(None, detected_provider=boom).current() == CLAUDE_CODE_VERSION


def test_explicit_override_beats_detection_and_adoption():
    state = ClaudeCodeVersionState("2.1.300", detected_provider=lambda: "9.0.0")
    assert state.explicit_override is True
    assert state.current() == "2.1.300"
    assert state.adopt_required("9.9.9") is False
    assert state.current() == "2.1.300"


def test_invalid_override_falls_back_and_allows_adoption():
    state = ClaudeCodeVersionState("garbage")
    assert state.explicit_override is False
    assert state.current() == CLAUDE_CODE_VERSION
    assert state.adopt_required("9.0.0") is True
    assert state.current() == "9.0.0"


def test_adoption_never_goes_backwards():
    state = ClaudeCodeVersionState(None)
    assert state.adopt_required("1.0.0") is False
    assert state.current() == CLAUDE_CODE_VERSION


def test_get_version_state_reads_env_once(monkeypatch):
    monkeypatch.setenv(ANTHROPIC_CLAUDE_CODE_VERSION_ENV_VAR, "3.0.0")
    state = get_version_state()
    monkeypatch.setenv(ANTHROPIC_CLAUDE_CODE_VERSION_ENV_VAR, "4.0.0")
    assert get_version_state() is state
    assert state.current() == "3.0.0"


# -- rejection parsing ---------------------------------------------------


def rejection_body(sent="2.1.87", required="2.1.400", code="claude_code_version_too_old"):
    return json.dumps(
        {
            "type": "error",
            "error": {
                "type": "invalid_request_error",
                "message": f"Claude Code {sent} does not support this model; version {required} or newer is required.",
                "details": {"error_code": code},
            },
        }
    )


def test_parses_structured_rejection():
    rejection = parse_version_rejection(rejection_body(), "2.1.87")
    assert rejection.rejected_version == "2.1.87"
    assert rejection.required_version == "2.1.400"


@pytest.mark.parametrize(
    "body, sent",
    [
        (rejection_body(), "2.1.88"),  # not what we sent
        (rejection_body(required="2.1.80"), "2.1.87"),  # not newer
        (rejection_body(code="something_else"), "2.1.87"),
        ("not json", "2.1.87"),
        (json.dumps({"type": "error", "error": {"type": "invalid_request_error", "message": "You're out of extra usage."}}), "2.1.87"),
        (rejection_body() + " " * 20000, "2.1.87"),  # oversized
    ],
)
def test_ignores_anything_else(body, sent):
    assert parse_version_rejection(body, sent) is None
