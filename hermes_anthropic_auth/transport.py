"""httpx transport wrapper that rewrites outgoing Anthropic OAuth requests.

Wraps an existing ``httpx.BaseTransport`` (whatever the ``anthropic`` SDK's
``httpx.Client`` was already using — normally ``httpx.HTTPTransport``). It is
only ever attached to OAuth clients (see ``patch.py``), and on every request:

- sets the headers genuine Claude Code sends: ``user-agent:
  claude-cli/<version> (external, cli)``, the required OAuth betas, and no
  ``x-api-key``;
- on ``POST /v1/messages`` adds ``?beta=true``, and on ``/v1/messages`` and
  ``/v1/messages/count_tokens`` rewrites the JSON body via
  ``body_rewrite.rewrite_oauth_body``;
- on a ``claude_code_version_too_old`` 400, adopts the version Anthropic
  names (unless ``ANTHROPIC_CLAUDE_CODE_VERSION`` pins one) and retries the
  request once.

Design constraints, all deliberate:

- **Fail-open.** Any exception while inspecting/rewriting a request falls
  back to sending the ORIGINAL, unmodified request, and any exception while
  inspecting a response returns that response untouched. A bug in this
  plugin must never break the user's actual API calls.
- **Attribute passthrough (`__getattr__`).** Hermes's own interrupt-handling
  code walks ``client._client._transport._pool._connections`` to force-close
  sockets (``agent/agent_runtime_helpers.py::_iter_pool_sockets``). Wrapping
  the transport must not hide that internal shape, so any attribute we don't
  explicitly define proxies through to the wrapped transport.
"""

from __future__ import annotations

import json
import logging
from typing import Callable, Iterator, Optional

import httpx

from .body_rewrite import rewrite_oauth_body
from .version import (
    CLAUDE_CODE_VERSION,
    MAX_REJECTION_BODY_BYTES,
    ClaudeCodeVersionState,
    format_user_agent,
    is_valid_claude_code_version,
    parse_version_rejection,
)

logger = logging.getLogger(__name__)

_MESSAGES_PATH_SUFFIX = "/v1/messages"
_COUNT_TOKENS_PATH_SUFFIX = "/v1/messages/count_tokens"

# Betas genuine Claude Code always sends on OAuth requests. Hermes already adds
# these; merging keeps them present if a Hermes release ever drops one.
REQUIRED_BETAS: tuple[str, ...] = (
    "oauth-2025-04-20",
    "interleaved-thinking-2025-05-14",
)

_BODY_HEADERS_TO_DROP = (
    "content-length",
    "content-encoding",
    "content-digest",
    "content-md5",
    "digest",
)


def merge_beta_header(existing: Optional[str]) -> str:
    incoming = [beta.strip() for beta in (existing or "").split(",") if beta.strip()]
    return ",".join(dict.fromkeys([*REQUIRED_BETAS, *incoming]))


class _PrefixedStream(httpx.SyncByteStream):
    """Bytes already read from a response, then the rest of its raw stream."""

    def __init__(self, prefix: bytes, rest: Iterator[bytes], original: httpx.SyncByteStream):
        self._prefix = prefix
        self._rest = rest
        self._original = original

    def __iter__(self) -> Iterator[bytes]:
        if self._prefix:
            yield self._prefix
        yield from self._rest

    def close(self) -> None:
        # Close the network stream underneath, releasing the connection.
        close = getattr(self._original, "close", None)
        if close is not None:
            close()


class OAuthRequestSanitizingTransport(httpx.BaseTransport):
    """Wraps a real transport; makes OAuth requests look like genuine Claude Code."""

    def __init__(
        self,
        wrapped: httpx.BaseTransport,
        *,
        version_state: Optional[ClaudeCodeVersionState] = None,
        version_provider: Optional[Callable[[], str]] = None,
    ) -> None:
        self._wrapped = wrapped
        if version_state is None:
            # A fixed provider (tests, or a caller that wants one) acts as an
            # explicit pin; otherwise use the process-wide state.
            if version_provider is not None:
                version_state = _FixedVersionState(version_provider)
            else:
                from .version import get_version_state

                version_state = get_version_state()
        self._version_state = version_state

    def __getattr__(self, name: str):
        # Proxy anything we don't define (e.g. `_pool`) to the real transport
        # so introspection code that assumes the default transport shape
        # keeps working.
        return getattr(self._wrapped, name)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        version = self._safe_version()
        response = self._wrapped.handle_request(self._safe_rewrite(request, version))

        try:
            retry_version = self._version_to_retry_with(response, version)
        except Exception:  # noqa: BLE001 - never break a real response
            logger.exception("hermes-anthropic-auth: response inspection failed")
            return response
        if retry_version is None:
            return response

        response.close()
        logger.info(
            "hermes-anthropic-auth: retrying once with Claude Code %s", retry_version
        )
        return self._wrapped.handle_request(self._safe_rewrite(request, retry_version))

    def close(self) -> None:
        self._wrapped.close()

    # -- request ---------------------------------------------------------

    def _safe_rewrite(self, request: httpx.Request, version: str) -> httpx.Request:
        try:
            return self._rewrite(request, version)
        except Exception:  # noqa: BLE001 - fail-open by design, see module docstring
            logger.exception(
                "hermes-anthropic-auth: request sanitization failed, "
                "sending request unmodified"
            )
            return request

    def _rewrite(self, request: httpx.Request, version: str) -> httpx.Request:
        headers = httpx.Headers(request.headers)
        headers["user-agent"] = format_user_agent(version)
        headers["anthropic-beta"] = merge_beta_header(headers.get("anthropic-beta"))
        headers.pop("x-api-key", None)

        url = request.url
        content: Optional[bytes] = None
        path = url.path
        if request.method == "POST" and (
            path.endswith(_MESSAGES_PATH_SUFFIX) or path.endswith(_COUNT_TOKENS_PATH_SUFFIX)
        ):
            if path.endswith(_MESSAGES_PATH_SUFFIX) and "beta" not in url.params:
                url = url.copy_add_param("beta", "true")
            content = self._rewrite_body(request, version)

        if content is None:
            # Headers/URL only: keep the original body stream as it is.
            return httpx.Request(
                method=request.method,
                url=url,
                headers=headers,
                stream=request.stream,
                extensions=request.extensions,
            )

        for name in _BODY_HEADERS_TO_DROP:
            headers.pop(name, None)
        return httpx.Request(
            method=request.method,
            url=url,
            headers=headers,
            content=content,
            extensions=request.extensions,
        )

    @staticmethod
    def _rewrite_body(request: httpx.Request, version: str) -> Optional[bytes]:
        if request.headers.get("content-encoding"):
            return None  # compressed body: leave it alone
        raw = request.content
        if not raw:
            return None
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict):
            return None
        rewritten = rewrite_oauth_body(parsed, version=version)
        return json.dumps(rewritten).encode("utf-8")

    def _safe_version(self) -> str:
        try:
            version = self._version_state.current()
        except Exception:  # noqa: BLE001
            return CLAUDE_CODE_VERSION
        if isinstance(version, str) and version:
            return version
        return CLAUDE_CODE_VERSION

    # -- response --------------------------------------------------------

    def _version_to_retry_with(
        self, response: httpx.Response, sent_version: str
    ) -> Optional[str]:
        """The version to retry with after a version-gate 400, else None.

        Reads at most ``MAX_REJECTION_BODY_BYTES`` of the body. Whatever was
        read is put back, so the caller still gets the whole response.
        """
        if response.status_code != 400 or self._version_state.explicit_override:
            return None
        declared = response.headers.get("content-length")
        if declared is not None and declared.isdigit() and int(declared) > MAX_REJECTION_BODY_BYTES:
            return None

        original_stream = response.stream
        raw_iter = iter(original_stream)
        prefix = b""
        complete = True
        for chunk in raw_iter:
            prefix += chunk
            if len(prefix) > MAX_REJECTION_BODY_BYTES:
                complete = False
                break
        response.stream = _PrefixedStream(prefix, raw_iter, original_stream)
        if not complete:
            return None

        # Decode (gzip etc.) through httpx itself, from a copy.
        decoded = httpx.Response(
            response.status_code,
            headers=response.headers,
            stream=httpx.ByteStream(prefix),
        )
        body = decoded.read().decode("utf-8", errors="replace")
        rejection = parse_version_rejection(body, sent_version)
        if rejection is None:
            return None
        self._version_state.adopt_required(rejection.required_version)
        # Retry only if the state actually moved past what was sent.
        new_version = self._safe_version()
        if new_version != sent_version and is_valid_claude_code_version(new_version):
            return new_version
        return None


class _FixedVersionState:
    """Adapts a plain ``() -> str`` provider: a pinned version, no adoption."""

    explicit_override = True

    def __init__(self, provider: Callable[[], str]) -> None:
        self._provider = provider

    def current(self) -> str:
        return self._provider()

    def adopt_required(self, required: str) -> bool:
        return False
