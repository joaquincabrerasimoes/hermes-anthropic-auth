import pytest
import json

import httpx

from hermes_anthropic_auth.transport import OAuthRequestSanitizingTransport


class _RecordingTransport(httpx.BaseTransport):
    """Stub 'real' transport that records what it receives and echoes 200 OK."""

    def __init__(self) -> None:
        self.received: list[httpx.Request] = []
        self._pool = "sentinel-pool"  # for __getattr__ passthrough test

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.received.append(request)
        return httpx.Response(200, request=request, json={"ok": True})

    def close(self) -> None:
        pass


def _version_provider() -> str:
    return "2.1.87"


def test_rewrites_messages_post_body():
    wrapped = _RecordingTransport()
    transport = OAuthRequestSanitizingTransport(wrapped, version_provider=_version_provider)
    body = json.dumps(
        {
            "model": "claude-sonnet-4-6",
            "messages": [{"role": "user", "content": "hello world test message"}],
            "system": [{"type": "text", "text": "hi"}],
        }
    ).encode()
    request = httpx.Request(
        "POST", "https://api.anthropic.com/v1/messages", content=body
    )

    with httpx.Client(transport=transport) as client:
        response = client.send(request)

    assert response.status_code == 200
    assert len(wrapped.received) == 1
    sent_body = json.loads(wrapped.received[0].content)
    assert sent_body["system"][0]["text"].startswith("x-anthropic-billing-header: ")


def test_passes_through_non_messages_requests_untouched():
    wrapped = _RecordingTransport()
    transport = OAuthRequestSanitizingTransport(wrapped, version_provider=_version_provider)
    request = httpx.Request("GET", "https://api.anthropic.com/v1/models")

    with httpx.Client(transport=transport) as client:
        client.send(request)

    assert wrapped.received[0].method == "GET"
    assert wrapped.received[0].url.path == "/v1/models"


def test_passes_through_non_post_to_messages_path():
    wrapped = _RecordingTransport()
    transport = OAuthRequestSanitizingTransport(wrapped, version_provider=_version_provider)
    request = httpx.Request("GET", "https://api.anthropic.com/v1/messages")

    with httpx.Client(transport=transport) as client:
        client.send(request)

    assert wrapped.received[0].method == "GET"


def test_getattr_proxies_to_wrapped_transport():
    wrapped = _RecordingTransport()
    transport = OAuthRequestSanitizingTransport(wrapped, version_provider=_version_provider)
    assert transport._pool == "sentinel-pool"


def test_fails_open_on_malformed_json_body():
    wrapped = _RecordingTransport()
    transport = OAuthRequestSanitizingTransport(wrapped, version_provider=_version_provider)
    request = httpx.Request(
        "POST", "https://api.anthropic.com/v1/messages", content=b"not valid json"
    )

    with httpx.Client(transport=transport) as client:
        response = client.send(request)

    assert response.status_code == 200
    assert wrapped.received[0].content == b"not valid json"


def test_fails_open_when_version_provider_raises():
    wrapped = _RecordingTransport()

    def _broken_version_provider() -> str:
        raise RuntimeError("boom")

    transport = OAuthRequestSanitizingTransport(
        wrapped, version_provider=_broken_version_provider
    )
    body = json.dumps(
        {
            "model": "claude-sonnet-4-6",
            "messages": [{"role": "user", "content": "hello world test message"}],
            "system": [{"type": "text", "text": "hi"}],
        }
    ).encode()
    request = httpx.Request(
        "POST", "https://api.anthropic.com/v1/messages", content=body
    )

    with httpx.Client(transport=transport) as client:
        response = client.send(request)

    # Falls back to FALLBACK_CLAUDE_CODE_VERSION rather than crashing the request.
    assert response.status_code == 200
    sent_body = json.loads(wrapped.received[0].content)
    assert sent_body["system"][0]["text"].startswith("x-anthropic-billing-header: ")


def test_close_delegates_to_wrapped():
    wrapped = _RecordingTransport()
    closed = {"called": False}

    def fake_close():
        closed["called"] = True

    wrapped.close = fake_close
    transport = OAuthRequestSanitizingTransport(wrapped, version_provider=_version_provider)
    transport.close()
    assert closed["called"] is True


# -- headers, URL, version gate -------------------------------------------

import gzip

from hermes_anthropic_auth.version import ClaudeCodeVersionState


def _messages_request(**kwargs):
    body = json.dumps(
        {
            "model": "claude-fable-5-2",
            "messages": [{"role": "user", "content": "hello world test message"}],
            "system": [{"type": "text", "text": "hi"}],
        }
    ).encode()
    return httpx.Request(
        "POST", "https://api.anthropic.com/v1/messages", content=body, **kwargs
    )


def test_sets_claude_code_headers_and_beta_query():
    wrapped = _RecordingTransport()
    transport = OAuthRequestSanitizingTransport(wrapped, version_provider=_version_provider)
    request = _messages_request(
        headers={
            "user-agent": "claude-code/2.1.74 (external, cli)",
            "anthropic-beta": "fine-grained-tool-streaming-2025-05-14,oauth-2025-04-20",
            "x-api-key": "should-not-be-sent",
        }
    )
    with httpx.Client(transport=transport) as client:
        client.send(request)

    sent = wrapped.received[0]
    assert sent.headers["user-agent"] == "claude-cli/2.1.87 (external, cli)"
    assert sent.headers["anthropic-beta"] == (
        "oauth-2025-04-20,interleaved-thinking-2025-05-14,fine-grained-tool-streaming-2025-05-14"
    )
    assert "x-api-key" not in sent.headers
    assert sent.url.params["beta"] == "true"
    assert int(sent.headers["content-length"]) == len(sent.content)


def test_count_tokens_body_rewritten_without_beta_query():
    wrapped = _RecordingTransport()
    transport = OAuthRequestSanitizingTransport(wrapped, version_provider=_version_provider)
    body = json.dumps({"messages": [{"role": "user", "content": "x"}]}).encode()
    request = httpx.Request(
        "POST", "https://api.anthropic.com/v1/messages/count_tokens", content=body
    )
    with httpx.Client(transport=transport) as client:
        client.send(request)
    sent = wrapped.received[0]
    assert "beta" not in sent.url.params
    assert json.loads(sent.content)["system"][0]["text"].startswith("x-anthropic-billing-header:")


def test_billing_header_and_user_agent_report_the_same_version():
    wrapped = _RecordingTransport()
    state = ClaudeCodeVersionState("3.4.5")
    transport = OAuthRequestSanitizingTransport(wrapped, version_state=state)
    with httpx.Client(transport=transport) as client:
        client.send(_messages_request())
    sent = wrapped.received[0]
    assert sent.headers["user-agent"] == "claude-cli/3.4.5 (external, cli)"
    assert "cc_version=3.4.5." in json.loads(sent.content)["system"][0]["text"]


def test_env_override_flows_through_default_state(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_CLAUDE_CODE_VERSION", "2.1.999")
    wrapped = _RecordingTransport()
    transport = OAuthRequestSanitizingTransport(wrapped)
    with httpx.Client(transport=transport) as client:
        client.send(_messages_request())
    assert wrapped.received[0].headers["user-agent"] == "claude-cli/2.1.999 (external, cli)"


class _VersionGateTransport(httpx.BaseTransport):
    """Rejects any version below `minimum` the way Anthropic does."""

    def __init__(self, minimum: str, *, gzip_body: bool = False) -> None:
        self.minimum = minimum
        self.gzip_body = gzip_body
        self.received: list[httpx.Request] = []

    def handle_request(self, request):
        self.received.append(request)
        sent = request.headers["user-agent"].split("/")[1].split(" ")[0]
        if tuple(map(int, sent.split("."))) >= tuple(map(int, self.minimum.split("."))):
            return httpx.Response(200, json={"ok": True}, request=request)
        payload = json.dumps(
            {
                "type": "error",
                "error": {
                    "type": "invalid_request_error",
                    "message": f"Claude Code {sent} does not support this model; version {self.minimum} or newer is required.",
                    "details": {"error_code": "claude_code_version_too_old"},
                },
            }
        ).encode()
        if self.gzip_body:
            return httpx.Response(
                400, content=gzip.compress(payload), headers={"content-encoding": "gzip"}, request=request
            )
        return httpx.Response(400, content=payload, request=request)


@pytest.mark.parametrize("gzip_body", [False, True])
def test_adopts_required_version_and_retries_once(gzip_body):
    gate = _VersionGateTransport("2.1.500", gzip_body=gzip_body)
    state = ClaudeCodeVersionState(None)
    transport = OAuthRequestSanitizingTransport(gate, version_state=state)
    with httpx.Client(transport=transport) as client:
        response = client.send(_messages_request())

    assert response.status_code == 200
    assert len(gate.received) == 2
    retried = gate.received[1]
    assert retried.headers["user-agent"] == "claude-cli/2.1.500 (external, cli)"
    assert "cc_version=2.1.500." in json.loads(retried.content)["system"][0]["text"]
    # Later requests start at the adopted version: no second rejection.
    with httpx.Client(transport=transport) as client:
        client.send(_messages_request())
    assert len(gate.received) == 3


def test_explicit_override_is_never_auto_bumped():
    gate = _VersionGateTransport("2.1.500")
    state = ClaudeCodeVersionState("2.1.400")
    transport = OAuthRequestSanitizingTransport(gate, version_state=state)
    with httpx.Client(transport=transport) as client:
        response = client.send(_messages_request())
    assert response.status_code == 400
    assert len(gate.received) == 1
    assert response.json()["error"]["details"]["error_code"] == "claude_code_version_too_old"


def test_unrelated_400_is_returned_intact_without_retry():
    class _Plain400(httpx.BaseTransport):
        calls = 0

        def handle_request(self, request):
            _Plain400.calls += 1
            return httpx.Response(
                400,
                json={"type": "error", "error": {"type": "invalid_request_error", "message": "You're out of extra usage."}},
                request=request,
            )

    transport = OAuthRequestSanitizingTransport(_Plain400(), version_state=ClaudeCodeVersionState(None))
    with httpx.Client(transport=transport) as client:
        response = client.send(_messages_request())
    assert _Plain400.calls == 1
    assert response.json()["error"]["message"] == "You're out of extra usage."


def test_inspected_400_still_closes_the_network_stream():
    closed = {"called": False}

    class _TrackedStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b'{"type":"error","error":{"type":"invalid_request_error","message":"nope"}}'

        def close(self):
            closed["called"] = True

    class _T(httpx.BaseTransport):
        def handle_request(self, request):
            return httpx.Response(400, stream=_TrackedStream(), request=request)

    transport = OAuthRequestSanitizingTransport(_T(), version_state=ClaudeCodeVersionState(None))
    with httpx.Client(transport=transport) as client:
        response = client.send(_messages_request())
    assert response.json()["error"]["message"] == "nope"
    assert closed["called"] is True
