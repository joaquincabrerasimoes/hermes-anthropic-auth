"""Rewrite a parsed Anthropic ``/v1/messages`` OAuth request body in place.

Pure-dict transform, deliberately decoupled from JSON encoding/httpx so it's
directly unit-testable. Combines:

1. System layout — ``[billing header, Agent SDK identity, ...rest]``, the
   shape genuine ``sdk-cli`` Claude Code sends (``billing_header.py``).
2. System-prompt sanitization (``sanitize.py``) — anchor-based paragraph
   removal + phrase replacement on every ``system`` text block.
3. Tool description sanitization — phrase replacement only (never removes
   content) on ``tools[].description`` and
   ``tools[].input_schema.properties.*.description``.

Never touches ``messages[].content`` (user/assistant/tool_result content) —
that's dynamic data (user input, file contents, command output) and is out
of scope; mangling it would corrupt real conversation data for a cosmetic
branding fix.
"""

from __future__ import annotations

from typing import Any

from .billing_header import build_billing_header_value, has_user_message
from .sanitize import sanitize_description_text, sanitize_system_text


def _sanitize_system_field(parsed: dict[str, Any]) -> None:
    system = parsed.get("system")
    if isinstance(system, list):
        for block in system:
            if (
                isinstance(block, dict)
                and block.get("type") == "text"
                and isinstance(block.get("text"), str)
            ):
                block["text"] = sanitize_system_text(block["text"])
    elif isinstance(system, str) and system:
        parsed["system"] = sanitize_system_text(system)


def _sanitize_tool_descriptions(parsed: dict[str, Any]) -> None:
    tools = parsed.get("tools")
    if not isinstance(tools, list):
        return
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        if isinstance(tool.get("description"), str) and tool["description"]:
            tool["description"] = sanitize_description_text(tool["description"])
        schema = tool.get("input_schema")
        if not isinstance(schema, dict):
            continue
        properties = schema.get("properties")
        if not isinstance(properties, dict):
            continue
        for prop in properties.values():
            if (
                isinstance(prop, dict)
                and isinstance(prop.get("description"), str)
                and prop["description"]
            ):
                prop["description"] = sanitize_description_text(prop["description"])


# Hermes prepends this for OAuth (agent/anthropic_adapter.py
# ``_CLAUDE_CODE_SYSTEM_PREFIX``). It is the interactive CLI's identity, which
# genuine Claude Code pairs with ``cc_entrypoint=cli``. The billing header we
# send says ``cc_entrypoint=sdk-cli``, and genuine sdk-cli traffic (see
# opencode-anthropic-auth's captures/claude-code-v2.1.87.txt) carries the
# Agent SDK identity instead, so we swap it to keep the fingerprint consistent.
HERMES_CLAUDE_CODE_IDENTITY = "You are Claude Code, Anthropic's official CLI for Claude."
CLAUDE_CODE_IDENTITY = "You are a Claude agent, built on Anthropic's Claude Agent SDK."
_IDENTITIES = (HERMES_CLAUDE_CODE_IDENTITY, CLAUDE_CODE_IDENTITY)
_BILLING_HEADER_PREFIX = "x-anthropic-billing-header:"


def _is_text_block(block: Any) -> bool:
    return (
        isinstance(block, dict)
        and block.get("type") == "text"
        and isinstance(block.get("text"), str)
    )


def _strip_leading_identity(text: str) -> str:
    for identity in _IDENTITIES:
        if text.startswith(identity):
            return text[len(identity):].lstrip()
    return text


def _rebuild_system(parsed: dict[str, Any], *, version: str) -> None:
    """Lay ``system`` out as genuine Claude Code does: [billing, identity, ...rest].

    Drops any earlier billing block and any identity (Hermes's or ours), so
    rewriting is idempotent. The first identity block found is reused, keeping
    any extra keys Hermes put on it (``cache_control``).
    """
    system = parsed.get("system")
    if isinstance(system, str):
        system = [{"type": "text", "text": system}] if system else []
    elif not isinstance(system, list):
        system = []

    identity_block: dict[str, Any] | None = None
    rest: list[Any] = []
    for block in system:
        if not _is_text_block(block):
            rest.append(block)
            continue
        text = block["text"]
        if text.startswith(_BILLING_HEADER_PREFIX):
            continue
        if text.strip() in _IDENTITIES:
            if identity_block is None:
                identity_block = block
            continue
        stripped = _strip_leading_identity(text)
        if stripped != text:
            if not stripped:
                continue
            block["text"] = stripped
        rest.append(block)

    if identity_block is None:
        identity_block = {"type": "text"}
    identity_block["text"] = CLAUDE_CODE_IDENTITY

    new_system: list[Any] = []
    messages = parsed.get("messages")
    if has_user_message(messages):
        header_text = build_billing_header_value(messages, version=version)
        new_system.append({"type": "text", "text": header_text})
    new_system.append(identity_block)
    new_system.extend(rest)
    parsed["system"] = new_system


def rewrite_oauth_body(parsed: dict[str, Any], *, version: str) -> dict[str, Any]:
    """Rewrite a parsed OAuth request body in place. Returns the same dict.

    Order matters: sanitize the ORIGINAL Hermes-authored system text first,
    then rebuild the layout — the billing header and identity are synthetic and
    must never be run through the branding sanitizer.
    """
    if not isinstance(parsed, dict):
        return parsed

    _sanitize_system_field(parsed)
    _sanitize_tool_descriptions(parsed)
    _rebuild_system(parsed, version=version)

    return parsed
