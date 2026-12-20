"""End-to-end chat tests against a local fake OpenAI-compatible server.

These tests do not monkeypatch the LLM layer. The real ChatOpenAI client and
its HTTP/SSE parsing run against ``FakeLLMServer`` on 127.0.0.1, so no real
API key or internet access is needed.
"""

from __future__ import annotations

import json

import pytest

from backend.database import Message, db
from tests.conftest import events_named, parse_sse
from tests.fake_llm import FakeLLMServer

FAKE_KEY = "sk-fake-test-key"


@pytest.fixture
def fake_llm(app):
    server = FakeLLMServer()
    keys = ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL", "LLM_MAX_RETRIES", "LLM_TIMEOUT_SECONDS")
    original = {key: app.config.get(key) for key in keys}
    app.config.update(
        {
            "LLM_BASE_URL": server.base_url,
            "LLM_API_KEY": FAKE_KEY,
            "LLM_MODEL": "test-model",
            "LLM_MAX_RETRIES": 0,
            "LLM_TIMEOUT_SECONDS": 5,
        }
    )
    try:
        yield server
    finally:
        app.config.update(original)
        server.close()


def _headers(token):
    return {"X-CSRF-Token": token, "Accept": "text/event-stream"}


def _event_names(events):
    return [name for name, _data in events]


def _drain_until_tokens(response, wanted_tokens: int):
    """Read a streaming test response until enough token events arrived.

    Returns ``(events, remainder)`` where ``remainder`` is the raw iterator for
    the caller to close.
    """
    iterator = iter(response.response)
    events: list[tuple[str, dict]] = []
    buffer = ""
    tokens = 0

    def consume(block: str) -> None:
        nonlocal tokens
        event = "message"
        data_lines: list[str] = []
        for line in block.split("\n"):
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
        if not data_lines:
            return
        events.append((event, json.loads("\n".join(data_lines))))
        if event == "token":
            tokens += 1

    for raw in iterator:
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        buffer += raw
        while "\n\n" in buffer:
            block, buffer = buffer.split("\n\n", 1)
            consume(block)
            if tokens >= wanted_tokens:
                return events, buffer
    raise AssertionError("Stream ended before enough token events arrived")


def test_real_client_streams_tokens_and_sse_events(app, client, register_user, csrf, fake_llm):
    register_user(client)
    token = csrf(client)
    fake_llm.queue({"kind": "ok", "chunks": ["Hello", " from", " the", " fake", " server."]})

    response = client.post(
        "/api/chat/stream",
        json={"message": "Say hello to the test", "mode": "general"},
        headers=_headers(token),
    )
    assert response.status_code == 200
    assert response.mimetype == "text/event-stream"
    body = response.get_data(as_text=True)
    events = parse_sse(body)
    names = _event_names(events)

    # SSE events arrive in order: start, sources, tokens..., done.
    assert names[0] == "start"
    assert names[1] == "sources"
    assert names[-1] == "done"
    assert names[2:-1] == ["token"] * (len(names) - 3)
    assert "error" not in names
    assert len(events_named(events, "token")) >= 2

    start = events_named(events, "start")[0]
    assert start["mode"] == "general"
    assert start["conversation"]["title"] == "Say hello to the test"
    assert start["assistant_message"]["status"] == "streaming"
    assert start["user_message"]["content"] == "Say hello to the test"
    assert events_named(events, "sources")[0]["sources"] == []

    streamed = "".join(item["content"] for item in events_named(events, "token"))
    assert streamed == "Hello from the fake server."
    done = events_named(events, "done")[0]
    assert done["assistant_message"]["content"] == streamed
    assert done["assistant_message"]["status"] == "complete"
    assert done["assistant_message"]["error"] is None
    assert done["conversation"]["message_count"] == 2

    # The real client sent one OpenAI-style streaming request with the server key.
    assert len(fake_llm.requests) == 1
    sent = fake_llm.requests[0]
    assert sent["path"].endswith("/chat/completions")
    assert sent["headers"]["authorization"] == f"Bearer {FAKE_KEY}"
    assert sent["payload"]["model"] == "test-model"
    assert sent["payload"]["stream"] is True
    roles = [message["role"] for message in sent["payload"]["messages"]]
    assert roles == ["system", "user"]
    assert "Nira" in sent["payload"]["messages"][0]["content"]
    assert sent["payload"]["messages"][-1]["content"] == "Say hello to the test"

    # Stored history matches what the user saw.
    detail = client.get(f"/api/conversations/{start['conversation']['id']}").get_json()
    assert [message["content"] for message in detail["messages"]] == ["Say hello to the test", streamed]
    assert detail["messages"][1]["status"] == "complete"


def test_real_client_sends_history_for_follow_up(app, client, register_user, csrf, fake_llm):
    register_user(client)
    token = csrf(client)
    fake_llm.queue(
        {"kind": "ok", "chunks": ["Noted ", "the ", "code ", "word."]},
        {"kind": "ok", "chunks": ["The code word is banana."]},
    )

    first = client.post(
        "/api/chat/stream",
        json={"message": "Remember the code word: banana.", "mode": "general"},
        headers=_headers(token),
    )
    first_events = parse_sse(first.get_data(as_text=True))
    conversation_id = events_named(first_events, "start")[0]["conversation"]["id"]

    second = client.post(
        "/api/chat/stream",
        json={"message": "What is the code word?", "mode": "general", "conversation_id": conversation_id},
        headers=_headers(token),
    )
    second_events = parse_sse(second.get_data(as_text=True))
    assert events_named(second_events, "done")[0]["assistant_message"]["content"] == "The code word is banana."

    assert len(fake_llm.requests) == 2
    messages = fake_llm.requests[1]["payload"]["messages"]
    assert [message["role"] for message in messages] == ["system", "user", "assistant", "user"]
    assert messages[1]["content"] == "Remember the code word: banana."
    assert messages[2]["content"] == "Noted the code word."
    assert messages[3]["content"] == "What is the code word?"


def test_real_client_stop_keeps_partial_text_and_allows_next_turn(app, client, register_user, csrf, fake_llm):
    register_user(client)
    token = csrf(client)
    pieces = ["Slow", " token", " one", " two", " three", " four", " five", " six", " seven", " eight"]
    fake_llm.queue(
        {"kind": "ok", "chunks": pieces, "delay": 0.2},
        {"kind": "ok", "chunks": ["Fresh answer."]},
    )

    response = client.post(
        "/api/chat/stream",
        json={"message": "Write a long slow answer", "mode": "general"},
        headers=_headers(token),
        buffered=False,
    )
    assert response.status_code == 200
    events, _remainder = _drain_until_tokens(response, wanted_tokens=2)
    names = _event_names(events)
    assert names[0] == "start"
    start = events_named(events, "start")[0]
    conversation_id = start["conversation"]["id"]
    assistant_id = start["assistant_message"]["id"]

    # The browser "Stop" button aborts the request; closing the response is the
    # server-side equivalent. The generator must save the partial answer.
    response.close()

    with app.app_context():
        message = db.session.get(Message, assistant_id)
        assert message is not None
        assert message.status == "stopped"
        assert message.error is None
        saved_partial = message.content
    full_text = "".join(pieces)
    assert saved_partial
    assert full_text.startswith(saved_partial)
    assert len(saved_partial) < len(full_text)

    # No done event was sent before the stop, and the partial text was streamed.
    assert "done" not in names
    streamed_partial = "".join(item["content"] for item in events_named(events, "token"))
    assert streamed_partial == saved_partial

    # The user can keep chatting in the same conversation afterwards.
    follow = client.post(
        "/api/chat/stream",
        json={"message": "Try a short one instead", "mode": "general", "conversation_id": conversation_id},
        headers=_headers(token),
    )
    follow_events = parse_sse(follow.get_data(as_text=True))
    done = events_named(follow_events, "done")[0]
    assert done["assistant_message"]["content"] == "Fresh answer."
    assert done["assistant_message"]["status"] == "complete"
    assert done["conversation"]["message_count"] == 4

    detail = client.get(f"/api/conversations/{conversation_id}").get_json()
    assert [message["status"] for message in detail["messages"]] == ["complete", "stopped", "complete", "complete"]
    assert detail["messages"][1]["content"] == saved_partial


def test_real_client_auth_error_is_saved_and_regenerate_recovers(app, client, register_user, csrf, fake_llm):
    register_user(client)
    token = csrf(client)
    fake_llm.queue(
        {
            "kind": "status",
            "status": 401,
            "body": {
                "error": {
                    "message": f"Incorrect API key provided: {FAKE_KEY}",
                    "type": "invalid_request_error",
                    "code": "invalid_api_key",
                }
            },
        },
        {"kind": "ok", "chunks": ["Recovered ", "answer."]},
    )

    response = client.post(
        "/api/chat/stream",
        json={"message": "Hello after key rotation", "mode": "general"},
        headers=_headers(token),
    )
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert FAKE_KEY not in body
    events = parse_sse(body)
    names = _event_names(events)
    assert names[0] == "start"
    assert names[1] == "sources"
    assert "token" not in names
    assert "done" not in names
    assert names[-1] == "error"

    error_event = events_named(events, "error")[0]
    assert "api key" in error_event["error"].lower()
    assert FAKE_KEY not in error_event["error"]
    assert error_event["assistant_message"]["status"] == "error"
    assert error_event["conversation"]["id"] == events_named(events, "start")[0]["conversation"]["id"]

    conversation_id = events_named(events, "start")[0]["conversation"]["id"]
    detail = client.get(f"/api/conversations/{conversation_id}").get_json()
    failed = detail["messages"][1]
    assert failed["status"] == "error"
    assert failed["content"] == ""
    assert "api key" in failed["error"].lower()
    assert FAKE_KEY not in failed["error"]

    # Regenerate calls the provider again and succeeds once it answers normally.
    regenerated = client.post(f"/api/messages/{failed['id']}/regenerate", json={}, headers=_headers(token))
    assert regenerated.status_code == 200
    regen_events = parse_sse(regenerated.get_data(as_text=True))
    recovered = events_named(regen_events, "done")[0]["assistant_message"]
    assert recovered["content"] == "Recovered answer."
    assert recovered["status"] == "complete"
    assert recovered["error"] is None
    assert len(fake_llm.requests) == 2

    detail = client.get(f"/api/conversations/{conversation_id}").get_json()
    assert [message["content"] for message in detail["messages"]] == ["Hello after key rotation", "Recovered answer."]


def test_real_client_rate_limit_and_server_error_then_recovery(app, client, register_user, csrf, fake_llm):
    register_user(client)
    token = csrf(client)
    fake_llm.queue(
        {
            "kind": "status",
            "status": 429,
            "body": {
                "error": {
                    "message": "Rate limit reached for model test-model.",
                    "type": "requests",
                    "code": "rate_limit_exceeded",
                }
            },
        },
        {
            "kind": "status",
            "status": 500,
            "body": {"error": {"message": "Internal fake server error with key " + FAKE_KEY, "type": "server_error"}},
        },
        {"kind": "ok", "chunks": ["Third ", "time ", "works."]},
    )

    first = client.post(
        "/api/chat/stream",
        json={"message": "First attempt", "mode": "general"},
        headers=_headers(token),
    )
    first_body = first.get_data(as_text=True)
    assert FAKE_KEY not in first_body
    first_events = parse_sse(first_body)
    conversation_id = events_named(first_events, "start")[0]["conversation"]["id"]
    first_error = events_named(first_events, "error")[0]
    assert "rate limit" in first_error["error"].lower()
    assert events_named(first_events, "done") == []

    second = client.post(
        "/api/chat/stream",
        json={"message": "Second attempt", "mode": "general", "conversation_id": conversation_id},
        headers=_headers(token),
    )
    second_body = second.get_data(as_text=True)
    assert FAKE_KEY not in second_body
    second_events = parse_sse(second_body)
    second_error = events_named(second_events, "error")[0]
    assert "AI service could not complete" in second_error["error"]
    assert events_named(second_events, "done") == []

    third = client.post(
        "/api/chat/stream",
        json={"message": "Third attempt", "mode": "general", "conversation_id": conversation_id},
        headers=_headers(token),
    )
    third_events = parse_sse(third.get_data(as_text=True))
    done = events_named(third_events, "done")[0]
    assert done["assistant_message"]["content"] == "Third time works."
    assert done["assistant_message"]["status"] == "complete"
    assert done["conversation"]["message_count"] == 6
    assert len(fake_llm.requests) == 3

    detail = client.get(f"/api/conversations/{conversation_id}").get_json()
    assert [message["status"] for message in detail["messages"]] == [
        "complete",
        "error",
        "complete",
        "error",
        "complete",
        "complete",
    ]


def test_real_client_broken_stream_reports_error_and_next_turn_works(app, client, register_user, csrf, fake_llm):
    register_user(client)
    token = csrf(client)
    fake_llm.queue(
        {"kind": "broken_stream", "chunks": ["Half ", "an ", "answer"]},
        {"kind": "ok", "chunks": ["Complete ", "second ", "answer."]},
    )

    response = client.post(
        "/api/chat/stream",
        json={"message": "Start a reply that gets cut off", "mode": "general"},
        headers=_headers(token),
    )
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert FAKE_KEY not in body
    events = parse_sse(body)
    names = _event_names(events)
    assert names[0] == "start"
    assert "done" not in names
    assert names[-1] == "error"

    streamed = "".join(item["content"] for item in events_named(events, "token"))
    assert "Half " in streamed
    error_event = events_named(events, "error")[0]
    assert error_event["error"]
    assert error_event["assistant_message"]["status"] == "error"
    assert streamed in error_event["assistant_message"]["content"]

    conversation_id = events_named(events, "start")[0]["conversation"]["id"]
    detail = client.get(f"/api/conversations/{conversation_id}").get_json()
    failed = detail["messages"][1]
    assert failed["status"] == "error"
    assert failed["content"] == streamed
    assert failed["error"] == error_event["error"]
    assert FAKE_KEY not in failed["error"]

    # The next turn works, so the connection problem does not poison the chat.
    follow = client.post(
        "/api/chat/stream",
        json={"message": "Now answer normally", "mode": "general", "conversation_id": conversation_id},
        headers=_headers(token),
    )
    follow_events = parse_sse(follow.get_data(as_text=True))
    done = events_named(follow_events, "done")[0]
    assert done["assistant_message"]["content"] == "Complete second answer."
    assert done["assistant_message"]["status"] == "complete"
    assert done["conversation"]["message_count"] == 4
    assert len(fake_llm.requests) == 2
