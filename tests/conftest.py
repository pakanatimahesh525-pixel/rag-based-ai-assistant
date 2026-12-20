"""Shared pytest fixtures for the Nira test suite."""

from __future__ import annotations

import json
import re
import sys
import uuid
from io import BytesIO
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import create_app  # noqa: E402
from tests.pdf_fixture import build_pdf  # noqa: E402


HELIOS_PAGE_ONE = (
    "Project Helios is a deep-space cargo vessel that uses solar sails for propulsion. "
    "It launched from the port of Arden in the year 2031 with a crew of twelve engineers. "
    "The mission goal is to deliver medical supplies to the outer station at Vesta Ridge. "
    "Solar sails reduce fuel use by reflecting sunlight with a thin mirrored membrane. "
) * 2

HELIOS_PAGE_TWO = (
    "The Helios battery stores 48 kilowatt-hours of energy and uses a cobalt-free chemistry called SaltCore. "
    "SaltCore cells operate safely between minus twenty and sixty degrees Celsius. "
    "Engineers can recharge the battery in ninety minutes using the ship's solar sails. "
    "The battery monitoring system reports cell health every thirty seconds. "
) * 2


@pytest.fixture(scope="session")
def test_config(tmp_path_factory):
    base = tmp_path_factory.mktemp("nira_test_app")
    return {
        "TESTING": True,
        "DEBUG": False,
        "SECRET_KEY": "nira-test-secret-key",
        "SQLALCHEMY_DATABASE_URI": "sqlite:///" + (base / "test.db").as_posix(),
        "INSTANCE_DIR": base / "instance",
        "UPLOAD_FOLDER": base / "uploads",
        "VECTOR_STORE_DIR": base / "vector_store",
        "RATELIMIT_ENABLED": False,
        "DOCUMENT_PROCESSING_SYNC": True,
        "LLM_API_KEY": "test-key-not-used",
        "LLM_MODEL": "test-model",
        "LLM_BASE_URL": "https://example.invalid/v1",
        "LLM_TIMEOUT_SECONDS": 5,
        "LLM_MAX_RETRIES": 0,
        "EMBEDDING_DEVICE": "cpu",
        "EMBEDDING_BATCH_SIZE": 16,
        "RAG_SCORE_THRESHOLD": 0.32,
        "RAG_TOP_K": 4,
        "RAG_CANDIDATE_K": 8,
        "MAX_UPLOAD_MB": 5,
        "MAX_REQUEST_MB": 16,
    }


@pytest.fixture(scope="session")
def app(test_config):
    application = create_app(test_config)
    application.config.update({"SERVER_NAME": None})
    yield application


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def register_user(client):
    """Register and sign in a fresh user on the given test client."""

    def _register(target_client=None, username=None, email=None, password="StrongPass123!"):
        target = target_client or client
        username = username or ("u" + uuid.uuid4().hex[:10])
        email = email or f"{username}@example.com"
        target.get("/register")
        with target.session_transaction() as session:
            token = session["_csrf_token"]
        response = target.post(
            "/register",
            data={
                "csrf_token": token,
                "username": username,
                "email": email,
                "password": password,
                "confirm_password": password,
            },
            follow_redirects=False,
        )
        assert response.status_code == 302, response.get_data(as_text=True)[:600]
        assert "/dashboard" in response.headers["Location"]
        return {"username": username, "email": email, "password": password}

    return _register


@pytest.fixture
def csrf(client):
    """Return a fresh CSRF token for the signed-in test client."""

    def _csrf(target_client=None):
        target = target_client or client
        page = target.get("/chat")
        assert page.status_code == 200, page.status_code
        match = re.search(r'<meta name="csrf-token" content="([^"]+)"', page.get_data(as_text=True))
        assert match, "CSRF meta tag missing from /chat"
        return match.group(1)

    return _csrf


@pytest.fixture
def api_headers(client, csrf):
    def _headers(target_client=None):
        return {"X-CSRF-Token": csrf(target_client), "Accept": "application/json"}

    return _headers


@pytest.fixture(scope="session")
def helios_pdf():
    return build_pdf([HELIOS_PAGE_ONE, HELIOS_PAGE_TWO])


@pytest.fixture
def upload_pdf(client, csrf):
    def _upload(pdf_bytes, name="helios_manual.pdf", target_client=None, token=None):
        target = target_client or client
        headers = {"X-CSRF-Token": token or csrf(target), "Accept": "application/json"}
        return target.post(
            "/api/documents",
            data={"files": (BytesIO(pdf_bytes), name)},
            content_type="multipart/form-data",
            headers=headers,
        )

    return _upload


def parse_sse(text: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    normalized = (text or "").replace("\r\n", "\n")
    for block in normalized.split("\n\n"):
        if not block.strip():
            continue
        event = "message"
        data_lines: list[str] = []
        for line in block.split("\n"):
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
        if data_lines:
            events.append((event, json.loads("\n".join(data_lines))))
    return events


def events_named(events: list[tuple[str, dict]], name: str) -> list[dict]:
    return [data for event, data in events if event == name]
