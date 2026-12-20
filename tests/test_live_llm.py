"""Optional live LLM smoke test.

Skipped unless RUN_LIVE_LLM_TESTS=1 and a real LLM_API_KEY (or OPENAI_API_KEY)
is configured in the environment or .env file. This test makes one small,
billable request to your configured provider.
"""

from __future__ import annotations

import os
import re
import uuid

import pytest

from app import create_app
from tests.conftest import events_named, parse_sse

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_LIVE_LLM_TESTS") != "1",
    reason="Set RUN_LIVE_LLM_TESTS=1 to run the live LLM smoke test.",
)


def test_live_general_chat_stream(tmp_path):
    from config import Config

    api_key = os.getenv("LLM_API_KEY") or os.getenv("OPENAI_API_KEY") or Config.LLM_API_KEY
    if not api_key:
        pytest.skip("No LLM_API_KEY is configured.")

    application = create_app(
        {
            "TESTING": True,
            "DEBUG": False,
            "SECRET_KEY": "live-smoke-test-secret",
            "SQLALCHEMY_DATABASE_URI": "sqlite:///" + (tmp_path / "live.db").as_posix(),
            "INSTANCE_DIR": tmp_path / "instance",
            "UPLOAD_FOLDER": tmp_path / "uploads",
            "VECTOR_STORE_DIR": tmp_path / "vector_store",
            "RATELIMIT_ENABLED": False,
            "LLM_API_KEY": api_key,
            "LLM_BASE_URL": os.getenv("LLM_BASE_URL") or os.getenv("OPENAI_BASE_URL") or Config.LLM_BASE_URL,
            "LLM_MODEL": os.getenv("LLM_MODEL") or os.getenv("OPENAI_MODEL") or Config.LLM_MODEL,
            "LLM_MAX_TOKENS": 40,
            "LLM_MAX_RETRIES": 0,
        }
    )
    client = application.test_client()
    username = "live" + uuid.uuid4().hex[:8]
    client.get("/register")
    with client.session_transaction() as session:
        token = session["_csrf_token"]
    registered = client.post(
        "/register",
        data={
            "csrf_token": token,
            "username": username,
            "email": f"{username}@example.com",
            "password": "StrongPass123!",
            "confirm_password": "StrongPass123!",
        },
    )
    assert registered.status_code == 302

    chat_page = client.get("/chat").get_data(as_text=True)
    header_token = re.search(r'<meta name="csrf-token" content="([^"]+)"', chat_page).group(1)
    response = client.post(
        "/api/chat/stream",
        json={"message": "Reply with exactly: LIVE_OK", "mode": "general"},
        headers={"X-CSRF-Token": header_token, "Accept": "text/event-stream"},
    )
    assert response.status_code == 200
    events = parse_sse(response.get_data(as_text=True))
    assert events_named(events, "error") == [], events_named(events, "error")
    done = events_named(events, "done")
    assert done, "The live model did not finish the response."
    answer = done[0]["assistant_message"]["content"]
    print("LIVE_LLM_ANSWER:", answer)
    assert "LIVE_OK" in answer
