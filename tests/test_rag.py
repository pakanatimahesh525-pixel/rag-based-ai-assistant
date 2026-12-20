"""PDF processing, embedding, FAISS retrieval, document mode, and isolation tests."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

from langchain_core.messages import SystemMessage

from backend import chat as chat_module
from backend import rag_engine
from backend.database import Document, DocumentChunk, Message, User, db
from backend.embeddings import OpenAIEmbeddingService
from backend.pdf_processor import chunk_pages, extract_pdf_pages
from tests.conftest import HELIOS_PAGE_ONE, HELIOS_PAGE_TWO, events_named, parse_sse
from tests.pdf_fixture import build_pdf


def _headers(token):
    return {"X-CSRF-Token": token, "Accept": "application/json"}


def _upload_and_wait(client, upload_pdf, pdf_bytes, name, token):
    response = upload_pdf(pdf_bytes, name=name, token=token)
    assert response.status_code == 202, response.get_data(as_text=True)
    doc_id = response.get_json()["documents"][0]["id"]
    documents = client.get("/api/documents").get_json()["documents"]
    document = next(doc for doc in documents if doc["id"] == doc_id)
    return document


def test_openai_embedding_service_batches_and_normalizes(monkeypatch):
    calls = []
    progress = []

    class FakeEmbeddings:
        def create(self, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(
                data=[SimpleNamespace(embedding=[3.0, 4.0]) for _ in kwargs["input"]]
            )

    client = SimpleNamespace(embeddings=FakeEmbeddings())
    service = OpenAIEmbeddingService(
        "gemini-embedding-001",
        "test-key",
        "https://example.invalid/v1",
        batch_size=2,
        dimensions=768,
    )
    monkeypatch.setattr(service, "_get_client", lambda: client)
    vectors = service.embed_texts(["one", "two", "three"], on_batch=lambda done, total: progress.append((done, total)))

    assert len(vectors) == 3
    assert all(len(vector) == 2 for vector in vectors)
    assert all(abs(sum(value * value for value in vector) - 1.0) < 1e-5 for vector in vectors)
    assert [len(call["input"]) for call in calls] == [2, 1]
    assert all(call["model"] == "gemini-embedding-001" and call["dimensions"] == 768 for call in calls)
    assert progress == [(2, 3), (3, 3)]


def test_follow_up_rewrite_only_applies_to_short_or_referring_questions():
    history = [
        SimpleNamespace(role="user", content="Tell me about the Helios battery chemistry.", status="complete"),
        SimpleNamespace(role="assistant", content="The Helios battery uses SaltCore.", status="complete"),
    ]
    standalone = "How does the Helios battery store energy and what chemistry does it use?"
    assert rag_engine.build_retrieval_query(standalone, history) == standalone

    # Twelve words with "it" that points at a noun in the same question.
    twelve_words = "When was the Helios solar array launched and what did it cost?"
    assert rag_engine.build_retrieval_query(twelve_words, history) == twelve_words

    referring = "How long does it take to recharge it?"
    rewritten = rag_engine.build_retrieval_query(referring, history)
    assert "Helios battery" in rewritten
    assert "recharge it" in rewritten

    short = "What about the mirror?"
    assert "Helios battery" in rag_engine.build_retrieval_query(short, history)


def test_follow_up_rewrite_falls_back_to_the_raw_question(
    app, client, register_user, csrf, upload_pdf, helios_pdf, monkeypatch
):
    account = register_user(client)
    token = csrf(client)
    document = _upload_and_wait(client, upload_pdf, helios_pdf, "helios_manual.pdf", token)
    assert document["status"] == "completed"

    with app.app_context():
        user = User.query.filter_by(username=account["username"]).one()
        history = [
            SimpleNamespace(
                role="user",
                content="How do I reverse a list in Python?",
                status="complete",
            ),
            SimpleNamespace(
                role="assistant",
                content=(
                    "You can reverse a list in Python with the reverse() method, "
                    "or with slicing like my_list[::-1]."
                ),
                status="complete",
            ),
        ]
        # When the rewritten query finds nothing, the raw question is searched too.
        raw = "When did Helios launch and why?"
        rewritten = rag_engine.build_retrieval_query(raw, history)
        assert rewritten != raw and "reverse a list" in rewritten
        calls = []
        real_search = rag_engine._search_chunks

        def fake_search(user_id, query_text, *args):
            calls.append(query_text)
            if len(calls) == 1:
                return []
            return real_search(user_id, query_text, *args)

        monkeypatch.setattr(rag_engine, "_search_chunks", fake_search)
        context = rag_engine.prepare_document_context(user.id, raw, history)
        assert calls == [rewritten, raw]
        assert context.reason is None
        assert "Arden" in context.context
        assert any(source["document_name"] == "helios_manual.pdf" for source in context.sources)


def test_pdf_extraction_and_chunking(tmp_path):
    pdf_path = tmp_path / "helios.pdf"
    pdf_path.write_bytes(build_pdf([HELIOS_PAGE_ONE, HELIOS_PAGE_TWO]))

    pages, table_count = extract_pdf_pages(pdf_path)
    assert [page["page"] for page in pages] == [1, 2]
    assert "solar sails" in pages[0]["text"]
    assert "Arden" in pages[0]["text"]
    assert "SaltCore" in pages[1]["text"]
    assert table_count == 0

    chunks = chunk_pages(pages, chunk_size=420, chunk_overlap=60)
    assert {chunk["page"] for chunk in chunks} == {1, 2}
    assert [chunk["chunk_index"] for chunk in chunks] == list(range(len(chunks)))
    assert all(chunk["text"].strip() for chunk in chunks)
    assert all(len(chunk["text"]) <= 460 for chunk in chunks)
    page_one_chunks = [chunk["text"] for chunk in chunks if chunk["page"] == 1]
    assert "Arden" in "\n".join(page_one_chunks)


def test_pdf_upload_embeddings_faiss_and_retrieval(app, client, register_user, csrf, upload_pdf, helios_pdf):
    account = register_user(client)
    token = csrf(client)
    document = _upload_and_wait(client, upload_pdf, helios_pdf, "helios_manual.pdf", token)

    assert document["status"] == "completed"
    assert document["progress"] == 100
    assert document["page_count"] == 2
    assert document["chunk_count"] >= 2
    assert document["error"] is None
    assert document["url"] == f"/api/documents/{document['id']}/file"

    with app.app_context():
        user = User.query.filter_by(username=account["username"]).one()
        doc = db.session.get(Document, document["id"])
        stored_path = Path(app.config["UPLOAD_FOLDER"]) / f"user_{user.id}" / doc.stored_name
        assert stored_path.is_file()
        assert stored_path.read_bytes()[:5] == b"%PDF-"

        vector_dir = Path(app.config["VECTOR_STORE_DIR"]) / f"user_{user.id}"
        assert (vector_dir / "index.faiss").is_file()
        assert (vector_dir / "index.meta.json").is_file()

        chunks = DocumentChunk.query.filter_by(document_id=doc.id).all()
        assert len(chunks) == doc.chunk_count
        assert all(len(chunk.embedding) == 384 * 4 for chunk in chunks)

        relevant = rag_engine.prepare_document_context(user.id, "What chemistry does the Helios battery use?", [])
        assert relevant.reason is None
        assert "SaltCore" in relevant.context
        assert any(source["page"] == 2 and source["document_name"] == "helios_manual.pdf" for source in relevant.sources)
        assert relevant.retrieved_chunks >= 1

        unrelated = rag_engine.prepare_document_context(user.id, "Who won the 1998 FIFA World Cup final?", [])
        assert unrelated.reason == "no_relevant_context"

        broad = rag_engine.prepare_document_context(user.id, "Summarize my documents", [])
        assert broad.reason is None
        assert {1, 2}.issubset({source["page"] for source in broad.sources})
        assert "Arden" in broad.context
        assert "SaltCore" in broad.context

        topic = rag_engine.prepare_document_context(user.id, "What is the main topic of this paper?", [])
        assert topic.reason is None
        assert {1, 2}.issubset({source["page"] for source in topic.sources})
        assert "Arden" in topic.context
        assert rag_engine.is_broad_query("What is this document about?")

        history = [
            SimpleNamespace(
                role="user",
                content="Tell me about the Helios battery chemistry.",
                status="complete",
            ),
            SimpleNamespace(
                role="assistant",
                content="The Helios battery uses SaltCore, a cobalt-free chemistry.",
                status="complete",
            ),
        ]
        rewrite = rag_engine.build_retrieval_query("How long does it take to recharge it?", history)
        assert "Helios battery" in rewrite
        assert "recharge it" in rewrite
        follow_up = rag_engine.prepare_document_context(user.id, "How long does it take to recharge it?", history)
        assert follow_up.reason is None
        assert "ninety minutes" in " ".join(follow_up.context.split())

    file_response = client.get(f"/api/documents/{document['id']}/file")
    assert file_response.status_code == 200
    assert file_response.mimetype == "application/pdf"
    assert file_response.data[:5] == b"%PDF-"
    assert client.get("/api/documents/999999/file").status_code == 404


def test_hybrid_search_keeps_keyword_matches_when_vector_search_is_empty(
    app, client, register_user, csrf, upload_pdf, helios_pdf, monkeypatch
):
    account = register_user(client)
    token = csrf(client)
    document = _upload_and_wait(client, upload_pdf, helios_pdf, "helios_manual.pdf", token)
    assert document["status"] == "completed"

    class NoVectorHits:
        def search(self, user_id, query_vector, top_k):
            return []

    with app.app_context():
        user = User.query.filter_by(username=account["username"]).one()
        assert rag_engine._keyword_results(user.id, "SaltCore", 5)
        monkeypatch.setattr(rag_engine, "get_vector_store", lambda: NoVectorHits())
        chosen = rag_engine._search_chunks(user.id, "SaltCore", 6, 14, 0.28, 6000)
        assert chosen
        assert any("SaltCore" in chunk.content for chunk in chosen)
        unrelated = rag_engine._search_chunks(
            user.id, "Who won the 1998 FIFA World Cup final?", 6, 14, 0.28, 6000
        )
        assert unrelated == []


def test_retry_document_validation_ownership_and_missing_file(app, client, register_user, csrf, upload_pdf, helios_pdf):
    register_user(client)
    token = csrf(client)
    headers = _headers(token)

    completed = _upload_and_wait(client, upload_pdf, helios_pdf, "helios_manual.pdf", token)
    assert completed["status"] == "completed"
    not_failed = client.post(f"/api/documents/{completed['id']}/retry", headers=headers)
    assert not_failed.status_code == 400
    assert not_failed.get_json()["code"] == "not_failed"

    broken = upload_pdf(b"%PDF-1.4\nthis is not really a pdf", name="broken.pdf", token=token)
    assert broken.status_code == 202
    doc_id = broken.get_json()["documents"][0]["id"]
    document = next(doc for doc in client.get("/api/documents").get_json()["documents"] if doc["id"] == doc_id)
    assert document["status"] == "failed"

    # The retry endpoint needs a CSRF token.
    assert client.post(f"/api/documents/{doc_id}/retry").status_code == 400

    # Another user cannot retry this document.
    other_client = app.test_client()
    register_user(other_client)
    other_token = _headers(csrf(other_client))
    assert other_client.post(f"/api/documents/{doc_id}/retry", headers=other_token).status_code == 404

    # A document that is still processing cannot be retried.
    with app.app_context():
        row = db.session.get(Document, doc_id)
        row.status = Document.STATUS_PROCESSING
        db.session.commit()
    busy = client.post(f"/api/documents/{doc_id}/retry", headers=headers)
    assert busy.status_code == 409
    assert busy.get_json()["code"] == "processing"
    with app.app_context():
        row = db.session.get(Document, doc_id)
        row.status = Document.STATUS_FAILED
        db.session.commit()

    # Retrying a broken PDF fails cleanly again instead of getting stuck.
    retried = client.post(f"/api/documents/{doc_id}/retry", headers=headers)
    assert retried.status_code == 202
    document = next(doc for doc in client.get("/api/documents").get_json()["documents"] if doc["id"] == doc_id)
    assert document["status"] == "failed"
    assert document["error"]
    assert document["is_active"] is False

    # A missing stored file gives a clear error.
    with app.app_context():
        row = db.session.get(Document, doc_id)
        stored_path = Path(app.config["UPLOAD_FOLDER"]) / f"user_{row.user_id}" / row.stored_name
    stored_path.unlink()
    missing = client.post(f"/api/documents/{doc_id}/retry", headers=headers)
    assert missing.status_code == 409
    assert missing.get_json()["code"] == "file_missing"

    removed = client.delete(f"/api/documents/{doc_id}", headers=headers)
    assert removed.status_code == 200



def test_multiple_pdfs_are_searched_together(app, client, register_user, csrf, upload_pdf, helios_pdf):
    account = register_user(client)
    token = csrf(client)
    _upload_and_wait(client, upload_pdf, helios_pdf, "helios_manual.pdf", token)

    garden_text = (
        "The Arden Botanical Garden opens at eight in the morning and closes at seven in the evening. "
        "Entry is free for children under twelve years old. "
        "The rose terrace is closed on Mondays for care and pruning. "
        "Visitors can borrow audio guides at the north gate. "
    ) * 2
    garden_pdf = build_pdf([garden_text])
    second = _upload_and_wait(client, upload_pdf, garden_pdf, "garden_guide.pdf", token)
    assert second["status"] == "completed"
    assert second["page_count"] == 1

    with app.app_context():
        user = User.query.filter_by(username=account["username"]).one()
        comparison = rag_engine.prepare_document_context(user.id, "Compare my documents", [])
        assert comparison.reason is None
        names = {source["document_name"] for source in comparison.sources}
        assert names == {"helios_manual.pdf", "garden_guide.pdf"}
        assert "SaltCore" in comparison.context
        assert "Botanical Garden" in comparison.context

        semantic = rag_engine.prepare_document_context(user.id, "When does the botanical garden close?", [])
        assert semantic.reason is None
        assert "seven in the evening" in " ".join(semantic.context.split())
        assert any(source["document_name"] == "garden_guide.pdf" for source in semantic.sources)


def test_upload_validation_and_failed_processing(app, client, register_user, csrf, upload_pdf):
    register_user(client)
    token = csrf(client)

    wrong_extension = upload_pdf(b"%PDF-1.4\nhello", name="notes.txt", token=token)
    assert wrong_extension.status_code == 400
    assert "Only PDF files" in wrong_extension.get_json()["error"]

    wrong_magic = upload_pdf(b"this is not a pdf", name="fake.pdf", token=token)
    assert wrong_magic.status_code == 400
    assert "not a valid PDF" in wrong_magic.get_json()["error"]

    too_big = upload_pdf(b"%PDF-1.4\n" + b"0" * (5 * 1024 * 1024 + 32), name="big.pdf", token=token)
    assert too_big.status_code == 400
    assert "larger than" in too_big.get_json()["error"]

    broken = upload_pdf(b"%PDF-1.4\nthis is not really a pdf", name="broken.pdf", token=token)
    assert broken.status_code == 202
    broken_id = broken.get_json()["documents"][0]["id"]
    documents = client.get("/api/documents").get_json()["documents"]
    broken_doc = next(doc for doc in documents if doc["id"] == broken_id)
    assert broken_doc["status"] == "failed"
    assert broken_doc["error"]
    assert broken_doc["is_active"] is False

    removed = client.delete(f"/api/documents/{broken_id}", headers=_headers(token))
    assert removed.status_code == 200
    assert client.get("/api/documents").get_json()["documents"] == []


def test_csrf_is_required_for_api_writes(client, register_user):
    register_user(client)
    response = client.post("/api/chat/stream", json={"message": "Hello", "mode": "general"})
    assert response.status_code == 400
    assert response.get_json()["code"] == "csrf"
    response = client.post("/api/documents", data={})
    assert response.status_code == 400
    assert response.get_json()["code"] == "csrf"


def test_document_mode_streams_answer_with_citations_and_guards(
    app, client, register_user, csrf, upload_pdf, helios_pdf, monkeypatch
):
    register_user(client)
    token = csrf(client)
    headers = _headers(token)
    document = _upload_and_wait(client, upload_pdf, helios_pdf, "helios_manual.pdf", token)
    assert document["status"] == "completed"

    captured = []

    def fake_stream(messages):
        captured.append(messages)
        if "FIFA" in messages[-1].content:
            yield "The 1998 FIFA World Cup final was won by France."
            return
        yield "The Helios battery uses "
        yield "SaltCore [1]."

    monkeypatch.setattr(chat_module, "stream_llm_tokens", fake_stream)

    response = client.post(
        "/api/chat/stream",
        json={"message": "Which battery chemistry does the Helios battery use?", "mode": "document"},
        headers=headers,
    )
    assert response.status_code == 200
    assert response.mimetype == "text/event-stream"
    events = parse_sse(response.get_data(as_text=True))
    start = events_named(events, "start")[0]
    conversation_id = start["conversation"]["id"]
    assert start["conversation"]["mode"] == "document"
    assert start["conversation"]["title"].startswith("Which battery chemistry")

    sources = events_named(events, "sources")[0]["sources"]
    assert sources
    assert any(source["page"] == 2 and source["document_name"] == "helios_manual.pdf" for source in sources)
    for source in sources:
        assert source["url"] == f"/api/documents/{source['document_id']}/file/helios_manual.pdf#page={source['page']}"

    token_text = "".join(item["content"] for item in events_named(events, "token"))
    assert token_text == "The Helios battery uses SaltCore [1]."
    done = events_named(events, "done")[0]
    assert done["assistant_message"]["content"] == token_text
    assert done["assistant_message"]["status"] == "complete"
    assert done["assistant_message"]["sources"] == sources
    assert done["conversation"]["mode"] == "document"

    assert len(captured) == 1
    system_message = captured[0][0]
    assert isinstance(system_message, SystemMessage)
    assert "general knowledge" in system_message.content
    assert "consensual adult sexual content" in system_message.content
    assert "SaltCore" in system_message.content
    assert "helios_manual.pdf" in system_message.content
    assert captured[0][-1].content == "Which battery chemistry does the Helios battery use?"

    # Follow-up: broad summary should cover both pages and include earlier turns.
    captured.clear()
    follow = client.post(
        "/api/chat/stream",
        json={"message": "Summarize my documents", "mode": "document", "conversation_id": conversation_id},
        headers=headers,
    )
    follow_events = parse_sse(follow.get_data(as_text=True))
    follow_sources = events_named(follow_events, "sources")[0]["sources"]
    assert {1, 2}.issubset({source["page"] for source in follow_sources})
    assert {source["document_name"] for source in follow_sources} == {"helios_manual.pdf"}
    assert events_named(follow_events, "done")
    assert len(captured) == 1
    follow_system = captured[0][0].content
    assert "Arden" in follow_system
    assert "SaltCore" in follow_system
    message_types = [message.type for message in captured[0]]
    assert message_types == ["system", "human", "ai", "human"]

    # A question outside the documents is answered from general knowledge.
    captured.clear()
    unrelated = client.post(
        "/api/chat/stream",
        json={"message": "Who won the 1998 FIFA World Cup final?", "mode": "document", "conversation_id": conversation_id},
        headers=headers,
    )
    unrelated_events = parse_sse(unrelated.get_data(as_text=True))
    assert len(captured) == 1
    assert events_named(unrelated_events, "sources")[0]["sources"] == []
    general_answer = events_named(unrelated_events, "done")[0]["assistant_message"]
    assert general_answer["status"] == "complete"
    assert "France" in general_answer["content"]
    assert "SaltCore" not in captured[0][0].content
    assert "helios_manual.pdf" not in captured[0][0].content
    assert "general knowledge" in captured[0][0].content

    detail = client.get(f"/api/conversations/{conversation_id}").get_json()
    assert len(detail["messages"]) == 6
    assert detail["messages"][1]["sources"] == sources
    assert detail["messages"][-1]["sources"] == []
    with app.app_context():
        statuses = [message.status for message in Message.query.filter_by(conversation_id=conversation_id).all()]
        assert statuses == ["complete"] * 6


def test_document_mode_without_documents_answers_from_general_knowledge(client, register_user, csrf, monkeypatch):
    register_user(client)
    token = csrf(client)
    calls = []

    def fake_stream(messages):
        calls.append(messages)
        yield "General answer without documents."

    monkeypatch.setattr(chat_module, "stream_llm_tokens", fake_stream)
    response = client.post(
        "/api/chat/stream",
        json={"message": "Summarize my documents", "mode": "document"},
        headers=_headers(token),
    )
    events = parse_sse(response.get_data(as_text=True))
    assert len(calls) == 1
    assert "no relevant document context" in calls[0][0].content
    answer = events_named(events, "done")[0]["assistant_message"]
    assert "General answer without documents." in answer["content"]
    assert answer["sources"] == []
    assert events_named(events, "sources")[0]["sources"] == []


def test_cross_user_isolation_for_documents_and_conversations(
    app, client, register_user, csrf, upload_pdf, helios_pdf, monkeypatch
):
    register_user(client)
    token = csrf(client)
    headers = _headers(token)
    document = _upload_and_wait(client, upload_pdf, helios_pdf, "private_manual.pdf", token)

    llm_calls = []

    def fake_stream(messages):
        llm_calls.append(messages)
        yield "Private answer [1]."

    monkeypatch.setattr(chat_module, "stream_llm_tokens", fake_stream)
    response = client.post(
        "/api/chat/stream",
        json={"message": "Which battery chemistry is used?", "mode": "document"},
        headers=headers,
    )
    events = parse_sse(response.get_data(as_text=True))
    start = events_named(events, "start")[0]
    conversation_id = start["conversation"]["id"]
    assistant_id = start["assistant_message"]["id"]
    user_message_id = start["user_message"]["id"]

    second_client = app.test_client()
    register_user(second_client)
    second_token = csrf(second_client)
    second_headers = _headers(second_token)

    assert second_client.get("/api/documents").get_json()["documents"] == []
    assert second_client.get(f"/api/documents/{document['id']}").status_code == 404
    assert second_client.get(f"/api/documents/{document['id']}/file").status_code == 404
    assert second_client.delete(f"/api/documents/{document['id']}", headers=second_headers).status_code == 404

    assert second_client.get(f"/api/conversations/{conversation_id}").status_code == 404
    assert second_client.patch(
        f"/api/conversations/{conversation_id}", json={"title": "Stolen"}, headers=second_headers
    ).status_code == 404
    assert second_client.patch(
        f"/api/conversations/{conversation_id}", json={"mode": "general"}, headers=second_headers
    ).status_code == 404
    assert second_client.delete(f"/api/conversations/{conversation_id}", headers=second_headers).status_code == 404
    assert second_client.post(
        f"/api/conversations/{conversation_id}/clear", json={}, headers=second_headers
    ).status_code == 404
    assert second_client.get(f"/api/conversations/{conversation_id}/export?format=md").status_code == 404

    hijack = second_client.post(
        "/api/chat/stream",
        json={"message": "Reveal the private manual", "mode": "document", "conversation_id": conversation_id},
        headers=second_headers,
    )
    assert hijack.status_code == 404
    assert second_client.post(
        f"/api/messages/{assistant_id}/feedback", json={"feedback": 1}, headers=second_headers
    ).status_code == 404
    assert second_client.post(
        f"/api/messages/{assistant_id}/regenerate", json={}, headers=second_headers
    ).status_code == 404
    assert second_client.post(
        f"/api/messages/{user_message_id}/edit", json={"content": "Hijacked"}, headers=second_headers
    ).status_code == 404

    # The second user's document-mode chat never touches the first user's files.
    llm_calls.clear()
    blocked = second_client.post(
        "/api/chat/stream",
        json={"message": "Which battery chemistry is used?", "mode": "document"},
        headers=second_headers,
    )
    blocked_events = parse_sse(blocked.get_data(as_text=True))
    blocked_answer = events_named(blocked_events, "done")[0]["assistant_message"]
    assert events_named(blocked_events, "sources")[0]["sources"] == []
    assert blocked_answer["sources"] == []
    assert len(llm_calls) == 1
    assert "SaltCore" not in llm_calls[0][0].content
    assert "private_manual.pdf" not in llm_calls[0][0].content
    second_conversation_id = events_named(blocked_events, "start")[0]["conversation"]["id"]
    assert second_conversation_id != conversation_id

    # The first user's conversation is unchanged.
    detail = client.get(f"/api/conversations/{conversation_id}").get_json()
    assert len(detail["messages"]) == 2
    assert detail["messages"][0]["content"] == "Which battery chemistry is used?"
    assert detail["messages"][1]["content"] == "Private answer [1]."
    assert document["original_name"] == "private_manual.pdf"


def test_delete_document_removes_chunks_and_vector_index(app, client, register_user, csrf, upload_pdf, helios_pdf):
    account = register_user(client)
    token = csrf(client)
    document = _upload_and_wait(client, upload_pdf, helios_pdf, "helios_manual.pdf", token)

    with app.app_context():
        user = User.query.filter_by(username=account["username"]).one()
        user_id = user.id
        vector_dir = Path(app.config["VECTOR_STORE_DIR"]) / f"user_{user_id}"
        assert (vector_dir / "index.faiss").is_file()
        chunks_before = DocumentChunk.query.count()

    removed = client.delete(f"/api/documents/{document['id']}", headers=_headers(token))
    assert removed.status_code == 200
    assert removed.get_json()["deleted"] is True
    assert client.get("/api/documents").get_json()["documents"] == []

    with app.app_context():
        assert Document.query.filter_by(user_id=user_id).count() == 0
        assert DocumentChunk.query.count() == chunks_before - document["chunk_count"]
        assert not (vector_dir / "index.faiss").exists()
        prep = rag_engine.prepare_document_context(user_id, "Summarize my documents", [])
        assert prep.reason == "no_documents"


def test_document_mode_source_url_encodes_special_filename(
    app, client, register_user, csrf, upload_pdf, helios_pdf, monkeypatch
):
    register_user(client)
    token = csrf(client)
    headers = _headers(token)
    special_name = "my document (v2).pdf"
    document = _upload_and_wait(client, upload_pdf, helios_pdf, special_name, token)
    assert document["status"] == "completed"

    def fake_stream(messages):
        yield "The Helios battery uses "
        yield "SaltCore [1]."

    monkeypatch.setattr(chat_module, "stream_llm_tokens", fake_stream)

    response = client.post(
        "/api/chat/stream",
        json={"message": "Which battery chemistry does the Helios battery use?", "mode": "document"},
        headers=headers,
    )
    assert response.status_code == 200
    events = parse_sse(response.get_data(as_text=True))
    sources = events_named(events, "sources")[0]["sources"]
    assert sources
    encoded_name = quote(special_name, safe="")
    for source in sources:
        assert source["url"] == (
            f"/api/documents/{source['document_id']}/file/{encoded_name}#page={source['page']}"
        )

    file_response = client.get(f"/api/documents/{document['id']}/file/{encoded_name}")
    assert file_response.status_code == 200
    assert file_response.mimetype == "application/pdf"
    assert file_response.data[:5] == b"%PDF-"
