"""General chat streaming, follow-ups, regenerate/edit, feedback, export, and persistence."""

from __future__ import annotations

import re

from backend import chat as chat_module
from backend.database import Conversation, Message, db
from tests.conftest import events_named, parse_sse


def _headers(token):
    return {"X-CSRF-Token": token, "Accept": "application/json"}


def _post_stream(client, headers, payload):
    response = client.post("/api/chat/stream", json=payload, headers=headers)
    return response


def test_general_chat_full_lifecycle(app, client, register_user, csrf, monkeypatch):
    register_user(client)
    token = csrf(client)
    headers = _headers(token)

    captured = []
    responses = [
        ["Hello", " from", " Nira!", "\n\n```python\nprint('hi')\n```"],
        ["Second", " answer."],
        ["Regenerated", " answer."],
        ["Edited", " response."],
    ]

    def fake_stream(messages):
        captured.append(messages)
        tokens = responses.pop(0) if responses else ["Fallback answer."]
        for piece in tokens:
            yield piece

    monkeypatch.setattr(chat_module, "stream_llm_tokens", fake_stream)

    # First turn creates the conversation and streams tokens.
    response = _post_stream(client, headers, {"message": "Explain RAG simply", "mode": "general"})
    assert response.status_code == 200
    assert response.mimetype == "text/event-stream"
    events = parse_sse(response.get_data(as_text=True))
    start = events_named(events, "start")[0]
    conversation_id = start["conversation"]["id"]
    first_user_id = start["user_message"]["id"]
    first_assistant_id = start["assistant_message"]["id"]
    assert start["conversation"]["title"] == "Explain RAG simply"
    assert start["assistant_message"]["status"] == "streaming"
    assert events_named(events, "sources")[0]["sources"] == []

    first_text = "Hello from Nira!\n\n```python\nprint('hi')\n```"
    assert "".join(item["content"] for item in events_named(events, "token")) == first_text
    done = events_named(events, "done")[0]
    assert done["assistant_message"]["content"] == first_text
    assert done["assistant_message"]["status"] == "complete"
    assert done["conversation"]["title"] == "Explain RAG simply"
    assert done["conversation"]["mode"] == "general"
    assert done["conversation"]["message_count"] == 2

    assert len(captured[0]) == 2
    assert captured[0][0].type == "system"
    assert "Nira" in captured[0][0].content
    assert captured[0][1].type == "human"
    assert captured[0][1].content == "Explain RAG simply"

    # Second turn keeps context and does not change the automatic title.
    follow = _post_stream(
        client,
        headers,
        {"message": "Can you give an example?", "mode": "general", "conversation_id": conversation_id},
    )
    follow_events = parse_sse(follow.get_data(as_text=True))
    follow_start = events_named(follow_events, "start")[0]
    assert follow_start["conversation"]["id"] == conversation_id
    assert follow_start["conversation"]["title"] == "Explain RAG simply"
    second_user_id = follow_start["user_message"]["id"]
    second_assistant_id = follow_start["assistant_message"]["id"]
    assert events_named(follow_events, "done")[0]["assistant_message"]["content"] == "Second answer."
    assert [message.type for message in captured[1]] == ["system", "human", "ai", "human"]
    assert captured[1][2].content == first_text
    assert captured[1][3].content == "Can you give an example?"

    detail = client.get(f"/api/conversations/{conversation_id}").get_json()
    assert len(detail["messages"]) == 4
    assert [message["role"] for message in detail["messages"]] == ["user", "assistant", "user", "assistant"]

    # Sidebar search matches conversation titles and message text.
    search = client.get("/api/conversations?q=example").get_json()["conversations"]
    assert [item["id"] for item in search] == [conversation_id]
    assert search[0]["message_count"] == 4
    assert client.get("/api/conversations?q=no-such-term-xyz").get_json()["conversations"] == []

    # Rename, validation, and search by the new title.
    renamed = client.patch(
        f"/api/conversations/{conversation_id}", json={"title": "Renamed chat"}, headers=headers
    )
    assert renamed.status_code == 200
    assert renamed.get_json()["conversation"]["title"] == "Renamed chat"
    assert client.get("/api/conversations?q=Renamed").get_json()["conversations"][0]["title"] == "Renamed chat"
    assert client.patch(
        f"/api/conversations/{conversation_id}", json={"title": "   "}, headers=headers
    ).status_code == 400
    assert client.patch(
        f"/api/conversations/{conversation_id}", json={"title": "x" * 81}, headers=headers
    ).status_code == 400
    assert client.patch(
        f"/api/conversations/{conversation_id}", json={"title": "No CSRF"}
    ).status_code == 400

    # Export as Markdown and text.
    markdown = client.get(f"/api/conversations/{conversation_id}/export?format=md")
    assert markdown.status_code == 200
    assert "attachment" in markdown.headers["Content-Disposition"]
    markdown_text = markdown.get_data(as_text=True)
    assert "# Renamed chat" in markdown_text
    assert "## You" in markdown_text and "## Nira" in markdown_text
    assert "Second answer." in markdown_text
    assert "```python" in markdown_text

    plain = client.get(f"/api/conversations/{conversation_id}/export?format=txt")
    assert plain.status_code == 200
    plain_text = plain.get_data(as_text=True)
    assert "Renamed chat" in plain_text
    assert "You:" in plain_text and "Nira:" in plain_text
    assert "Second answer." in plain_text
    assert client.get(f"/api/conversations/{conversation_id}/export?format=pdf").status_code == 400

    # Earlier answers cannot be regenerated in place.
    not_latest = client.post(f"/api/messages/{first_assistant_id}/regenerate", json={}, headers=headers)
    assert not_latest.status_code == 400
    assert not_latest.get_json()["code"] == "not_latest"

    # Regenerate the latest answer.
    regenerated = client.post(f"/api/messages/{second_assistant_id}/regenerate", json={}, headers=headers)
    assert regenerated.status_code == 200
    regen_events = parse_sse(regenerated.get_data(as_text=True))
    regen_done = events_named(regen_events, "done")[0]
    assert regen_done["assistant_message"]["content"] == "Regenerated answer."
    assert regen_done["assistant_message"]["status"] == "complete"
    assert events_named(regen_events, "start")[0]["user_message"]["id"] == second_user_id
    assert [message.type for message in captured[-1]] == ["system", "human", "ai", "human"]
    assert captured[-1][2].content == first_text
    assert captured[-1][-1].content == "Can you give an example?"

    detail = client.get(f"/api/conversations/{conversation_id}").get_json()
    assert len(detail["messages"]) == 4
    assert detail["messages"][0]["id"] == first_user_id
    assert detail["messages"][1]["content"] == first_text
    assert detail["messages"][2]["content"] == "Can you give an example?"
    regenerated_assistant_id = detail["messages"][3]["id"]
    assert detail["messages"][3]["content"] == "Regenerated answer."

    # Edit the latest user question and regenerate the answer.
    edited = client.post(
        f"/api/messages/{second_user_id}/edit",
        json={"content": "Give a short example of RAG."},
        headers=headers,
    )
    assert edited.status_code == 200
    edit_events = parse_sse(edited.get_data(as_text=True))
    edit_start = events_named(edit_events, "start")[0]
    assert edit_start["user_message"]["content"] == "Give a short example of RAG."
    edit_done = events_named(edit_events, "done")[0]
    assert edit_done["assistant_message"]["content"] == "Edited response."
    assert [message.type for message in captured[-1]] == ["system", "human", "ai", "human"]
    assert captured[-1][2].content == first_text
    assert captured[-1][-1].content == "Give a short example of RAG."

    detail = client.get(f"/api/conversations/{conversation_id}").get_json()
    assert len(detail["messages"]) == 4
    assert detail["messages"][2]["id"] == second_user_id
    assert detail["messages"][2]["content"] == "Give a short example of RAG."
    assert detail["messages"][3]["content"] == "Edited response."
    assert detail["conversation"]["title"] == "Renamed chat"
    edited_assistant_id = detail["messages"][3]["id"]

    # Empty edits and unknown messages are rejected.
    assert client.post(
        f"/api/messages/{second_user_id}/edit", json={"content": "  "}, headers=headers
    ).status_code == 400
    assert client.post(f"/api/messages/999999/edit", json={"content": "Hack"}, headers=headers).status_code == 404

    # Feedback can be set, switched, and cleared.
    feedback = client.post(
        f"/api/messages/{edited_assistant_id}/feedback", json={"feedback": 1}, headers=headers
    )
    assert feedback.status_code == 200 and feedback.get_json()["message"]["feedback"] == 1
    feedback = client.post(
        f"/api/messages/{edited_assistant_id}/feedback", json={"feedback": -1}, headers=headers
    )
    assert feedback.get_json()["message"]["feedback"] == -1
    feedback = client.post(
        f"/api/messages/{edited_assistant_id}/feedback", json={"feedback": 0}, headers=headers
    )
    assert feedback.get_json()["message"]["feedback"] is None
    assert client.post(
        f"/api/messages/{edited_assistant_id}/feedback", json={"feedback": 5}, headers=headers
    ).status_code == 400
    assert client.post(
        f"/api/messages/{edited_assistant_id}/feedback", json={"feedback": "1"}, headers=headers
    ).status_code == 400
    assert client.post(
        f"/api/messages/{second_user_id}/feedback", json={"feedback": 1}, headers=headers
    ).status_code == 404

    # Mode updates are persisted on the conversation.
    mode_update = client.patch(
        f"/api/conversations/{conversation_id}", json={"mode": "document"}, headers=headers
    )
    assert mode_update.status_code == 200
    assert mode_update.get_json()["conversation"]["mode"] == "document"
    assert client.patch(
        f"/api/conversations/{conversation_id}", json={"mode": "other"}, headers=headers
    ).status_code == 400

    # Clear removes all messages but keeps the conversation.
    cleared = client.post(f"/api/conversations/{conversation_id}/clear", json={}, headers=headers)
    assert cleared.status_code == 200
    assert cleared.get_json()["conversation"]["message_count"] == 0
    assert client.get(f"/api/conversations/{conversation_id}").get_json()["messages"] == []
    cleared_export = client.get(f"/api/conversations/{conversation_id}/export?format=md").get_data(as_text=True)
    assert "Edited response." not in cleared_export

    # Delete removes the conversation and its messages.
    deleted = client.delete(f"/api/conversations/{conversation_id}", headers=headers)
    assert deleted.status_code == 200 and deleted.get_json()["deleted"] is True
    assert client.get(f"/api/conversations/{conversation_id}").status_code == 404
    with app.app_context():
        assert db.session.get(Conversation, conversation_id) is None
        assert Message.query.filter_by(conversation_id=conversation_id).count() == 0


def test_stream_error_keeps_partial_text_and_can_be_regenerated(
    app, client, register_user, csrf, monkeypatch
):
    register_user(client)
    token = csrf(client)
    headers = _headers(token)

    def failing_stream(messages):
        yield "Partial "
        raise RuntimeError("429 rate limit exceeded for secret-key sk-do-not-leak")

    monkeypatch.setattr(chat_module, "stream_llm_tokens", failing_stream)
    response = _post_stream(client, headers, {"message": "Tell me something", "mode": "general"})
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "sk-do-not-leak" not in body
    events = parse_sse(body)
    start = events_named(events, "start")[0]
    conversation_id = start["conversation"]["id"]
    assert "".join(item["content"] for item in events_named(events, "token")) == "Partial "
    assert events_named(events, "done") == []
    error_event = events_named(events, "error")[0]
    assert "rate limit" in error_event["error"].lower()
    assert "sk-do-not-leak" not in error_event["error"]

    detail = client.get(f"/api/conversations/{conversation_id}").get_json()
    failed_message = detail["messages"][1]
    assert failed_message["role"] == "assistant"
    assert failed_message["status"] == "error"
    assert failed_message["content"] == "Partial "
    assert "rate limit" in failed_message["error"].lower()

    monkeypatch.setattr(chat_module, "stream_llm_tokens", lambda messages: iter(["Recovered answer."]))
    regenerated = client.post(
        f"/api/messages/{failed_message['id']}/regenerate", json={}, headers=headers
    )
    assert regenerated.status_code == 200
    regen_events = parse_sse(regenerated.get_data(as_text=True))
    recovered = events_named(regen_events, "done")[0]["assistant_message"]
    assert recovered["content"] == "Recovered answer."
    assert recovered["status"] == "complete"
    assert recovered["error"] is None


def test_conversation_persists_across_app_restart(
    test_config, client, register_user, csrf, monkeypatch
):
    account = register_user(client)
    token = csrf(client)
    headers = _headers(token)
    monkeypatch.setattr(chat_module, "stream_llm_tokens", lambda messages: iter(["Persisted ", "answer."]))

    response = _post_stream(client, headers, {"message": "Remember this conversation", "mode": "general"})
    events = parse_sse(response.get_data(as_text=True))
    conversation_id = events_named(events, "start")[0]["conversation"]["id"]

    from app import create_app

    restarted_app = create_app(dict(test_config))
    restarted_client = restarted_app.test_client()
    login_page = restarted_client.get("/login").get_data(as_text=True)
    login_token = re.search(r'<meta name="csrf-token" content="([^"]+)"', login_page).group(1)
    login = restarted_client.post(
        "/login",
        data={
            "csrf_token": login_token,
            "identifier": account["username"],
            "password": account["password"],
        },
    )
    assert login.status_code == 302

    detail = restarted_client.get(f"/api/conversations/{conversation_id}")
    assert detail.status_code == 200
    payload = detail.get_json()
    assert [message["content"] for message in payload["messages"]] == [
        "Remember this conversation",
        "Persisted answer.",
    ]
    chat_html = restarted_client.get(f"/chat/{conversation_id}")
    assert chat_html.status_code == 200
    assert "bootstrapData" in chat_html.get_data(as_text=True)
