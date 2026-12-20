"""Authentication, page rendering, security headers, and configuration tests."""

from __future__ import annotations

import re

from backend.database import Conversation, User, db


def _csrf_from_html(html: str) -> str:
    match = re.search(r'<meta name="csrf-token" content="([^"]+)"', html)
    assert match, "CSRF meta tag not found"
    return match.group(1)


def test_anonymous_redirects_and_api_401(client):
    response = client.get("/")
    assert response.status_code == 302
    assert "/login" in response.headers["Location"]

    response = client.get("/chat")
    assert response.status_code == 302
    assert "/login?next=/chat" in response.headers["Location"]

    response = client.get("/dashboard")
    assert response.status_code == 302
    assert "/login?next=/dashboard" in response.headers["Location"]

    response = client.get("/api/conversations")
    assert response.status_code == 401
    assert response.get_json()["code"] == "unauthorized"

    page = client.get("/login")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert "Sign In" in html
    assert "Create Account" in html
    assert 'name="identifier"' in html
    assert 'name="csrf_token"' in html
    assert 'action="/register"' in html
    assert "\"signupPane\" inert" in html


def test_register_page_uses_combined_login_page_and_allows_sign_up_without_confirm(app, client):
    page = client.get("/register")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert 'data-mode="signup"' in html
    assert 'name="username"' in html
    token = _csrf_from_html(html)
    response = client.post(
        "/register",
        data={
            "csrf_token": token,
            "username": "no_confirm_user",
            "email": "no_confirm@example.com",
            "password": "StrongPass123!",
        },
    )
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/dashboard")
    assert client.get("/chat").status_code == 200
    dashboard = client.get("/dashboard").get_data(as_text=True)
    assert "Good " in dashboard and "no_confirm_user" in dashboard
    with app.app_context():
        user = User.query.filter_by(username="no_confirm_user").one()
        assert user.full_name is None
        assert user.display_name == "no_confirm_user"


def test_register_login_logout_flow_and_open_redirect(app, client):
    client.get("/register")
    with client.session_transaction() as session:
        token = session["_csrf_token"]

    # Missing CSRF token is rejected.
    response = client.post(
        "/register",
        data={
            "username": "alice_reader",
            "email": "alice@example.com",
            "password": "StrongPass123!",
            "confirm_password": "StrongPass123!",
        },
    )
    assert response.status_code == 400
    with app.app_context():
        assert User.query.filter_by(username="alice_reader").first() is None

    # Valid registration signs the user in and redirects to the dashboard.
    response = client.post(
        "/register",
        data={
            "csrf_token": token,
            "username": "Alice_Reader",
            "full_name": "  Alice   Reader ",
            "email": "Alice@Example.com",
            "password": "StrongPass123!",
            "confirm_password": "StrongPass123!",
            "next": "/chat",
        },
    )
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/chat")

    dashboard = client.get("/dashboard")
    assert dashboard.status_code == 200
    html = dashboard.get_data(as_text=True)
    assert "Alice Reader" in html
    assert "Recent conversations" in html
    with app.app_context():
        user = User.query.filter_by(username="alice_reader").one()
        assert user.full_name == "Alice Reader"
        assert user.display_name == "Alice Reader"
        assert user.initials == "AR"
    assert "Upload PDFs" in html
    assert "Content-Security-Policy" in dashboard.headers
    assert dashboard.headers["X-Content-Type-Options"] == "nosniff"

    # Duplicate account is refused.
    duplicate_client = app.test_client()
    duplicate_client.get("/register")
    with duplicate_client.session_transaction() as session:
        dup_token = session["_csrf_token"]
    duplicate = duplicate_client.post(
        "/register",
        data={
            "csrf_token": dup_token,
            "username": "alice_reader",
            "email": "another@example.com",
            "password": "StrongPass123!",
            "confirm_password": "StrongPass123!",
        },
    )
    assert duplicate.status_code == 200
    assert "already exists" in duplicate.get_data(as_text=True)

    # Logout needs a valid CSRF token.
    assert client.post("/logout").status_code == 400
    chat_page = client.get("/chat")
    assert chat_page.status_code == 200
    assert "How can I help you today?" in chat_page.get_data(as_text=True)
    logout_token = _csrf_from_html(chat_page.get_data(as_text=True))
    logout = client.post("/logout", data={"csrf_token": logout_token})
    assert logout.status_code == 302
    assert "/login" in logout.headers["Location"]
    assert client.get("/api/conversations").status_code == 401

    # Bad password is rejected, good password signs in again.
    login_page = client.get("/login")
    login_token = _csrf_from_html(login_page.get_data(as_text=True))
    bad = client.post(
        "/login",
        data={"csrf_token": login_token, "identifier": "alice@example.com", "password": "wrong-password"},
    )
    assert bad.status_code == 200
    assert "incorrect" in bad.get_data(as_text=True).lower()
    assert 'value="alice@example.com"' in bad.get_data(as_text=True)

    good = client.post(
        "/login",
        data={
            "csrf_token": login_token,
            "identifier": "alice@example.com",
            "password": "StrongPass123!",
            "next": "https://evil.example/phish",
        },
    )
    assert good.status_code == 302
    assert good.headers["Location"].endswith("/dashboard")
    assert "evil.example" not in good.headers["Location"]


def test_sign_in_rotates_session_and_ignores_unsafe_next(app, client):
    client.get("/register")
    with client.session_transaction() as session:
        pre_register_token = session["_csrf_token"]

    # An external next target is dropped before the form is rendered.
    page = client.get("/login?next=https://evil.example/phish").get_data(as_text=True)
    assert "evil.example" not in page

    registered = client.post(
        "/register",
        data={
            "csrf_token": pre_register_token,
            "username": "session_rotator",
            "email": "session_rotator@example.com",
            "password": "StrongPass123!",
            "confirm_password": "StrongPass123!",
            "next": "https://evil.example/phish",
        },
    )
    assert registered.status_code == 302
    assert "evil.example" not in registered.headers["Location"]

    # The pre-login CSRF token no longer works after the session was reset.
    stale = client.post(
        "/api/conversations",
        json={"mode": "general"},
        headers={"X-CSRF-Token": pre_register_token, "Accept": "application/json"},
    )
    assert stale.status_code == 400
    assert stale.get_json()["code"] == "csrf"

    # Sign out, then sign in again: the token from before sign-in is replaced again.
    chat_html = client.get("/chat").get_data(as_text=True)
    token = _csrf_from_html(chat_html)
    assert token != pre_register_token
    assert client.post("/logout", data={"csrf_token": token}).status_code == 302

    login_html = client.get("/login").get_data(as_text=True)
    login_token = _csrf_from_html(login_html)
    signed_in = client.post(
        "/login",
        data={
            "csrf_token": login_token,
            "identifier": "session_rotator@example.com",
            "password": "StrongPass123!",
        },
    )
    assert signed_in.status_code == 302
    assert signed_in.headers["Location"].endswith("/dashboard")
    reused = client.post(
        "/api/conversations",
        json={"mode": "general"},
        headers={"X-CSRF-Token": login_token, "Accept": "application/json"},
    )
    assert reused.status_code == 400
    assert reused.get_json()["code"] == "csrf"

    # An over-long password is rejected on sign-in without a server error.
    fresh_html = client.get("/chat").get_data(as_text=True)
    fresh_token = _csrf_from_html(fresh_html)
    assert client.post("/logout", data={"csrf_token": fresh_token}).status_code == 302
    login_token = _csrf_from_html(client.get("/login").get_data(as_text=True))
    too_long = client.post(
        "/login",
        data={"csrf_token": login_token, "identifier": "session_rotator", "password": "x" * 5000},
    )
    assert too_long.status_code == 200
    assert "incorrect" in too_long.get_data(as_text=True).lower()


def test_dashboard_counts_chat_page_bootstrap_and_404s(app, client, register_user):
    account = register_user(client)
    dashboard = client.get("/dashboard").get_data(as_text=True)
    assert account["username"] in dashboard
    assert dashboard.count("stat-card") == 4

    chat_page = client.get("/chat?mode=document")
    assert chat_page.status_code == 200
    html = chat_page.get_data(as_text=True)
    assert '"conversation_mode": "general"' in html or '"conversation_mode":"general"' in html
    assert '"configured": true' in html or '"configured":true' in html
    assert "Search conversations" in html
    assert "Settings" in html
    assert "Content-Security-Policy" in chat_page.headers

    missing_page = client.get("/chat/999999")
    assert missing_page.status_code == 404
    assert "Not Found" in missing_page.get_data(as_text=True)

    missing_api = client.get("/api/conversations/999999")
    assert missing_api.status_code == 404
    assert missing_api.get_json()["code"] == "not_found"
    assert missing_api.headers["Cache-Control"] == "no-store"


def test_llm_not_configured_returns_503_without_saving(app, client, register_user, api_headers):
    register_user(client)
    headers = api_headers()
    with app.app_context():
        conversations_before = Conversation.query.count()
    original_key = app.config["LLM_API_KEY"]
    app.config["LLM_API_KEY"] = ""
    try:
        response = client.post(
            "/api/chat/stream",
            json={"message": "Hello there", "mode": "general"},
            headers=headers,
        )
        assert response.status_code == 503
        assert response.get_json()["code"] == "llm_not_configured"
        with app.app_context():
            assert Conversation.query.count() == conversations_before
    finally:
        app.config["LLM_API_KEY"] = original_key

    headers = api_headers()
    response = client.post(
        "/api/chat/stream",
        json={"message": "   ", "mode": "general"},
        headers=headers,
    )
    assert response.status_code == 400
    response = client.post(
        "/api/chat/stream",
        json={"message": "Hello", "mode": "unknown"},
        headers=headers,
    )
    assert response.status_code == 400
