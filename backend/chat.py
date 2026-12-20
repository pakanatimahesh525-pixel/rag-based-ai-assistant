"""Chat pages, conversation APIs, document APIs, and SSE streaming endpoints."""

from __future__ import annotations

import json
import logging
import os
import re
from io import BytesIO
from pathlib import Path
from uuid import uuid4

from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    jsonify,
    render_template,
    request,
    send_file,
    stream_with_context,
)
from flask_login import current_user, login_required
from sqlalchemy import func

from backend.auth import limiter, validate_csrf
from backend.conversation import (
    DEFAULT_TITLES,
    clear_messages,
    export_conversation,
    get_history,
    get_owned_conversation,
    get_owned_message,
    list_conversations,
    make_title,
    touch_conversation,
)
from backend.database import Conversation, Document, DocumentChunk, Message, db, utcnow
from backend.embeddings import get_vector_store
from backend.pdf_processor import start_document_processing
from backend.rag_engine import (
    LLMNotConfiguredError,
    build_prompt_messages,
    friendly_llm_error,
    llm_configured,
    llm_status,
    no_context_answer,
    prepare_document_context,
    stream_llm_tokens,
)

logger = logging.getLogger(__name__)
chat_bp = Blueprint("chat", __name__)

_WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _error(message: str, status: int = 400, code: str | None = None, **extra):
    payload = {"error": message}
    if code:
        payload["code"] = code
    payload.update(extra)
    return jsonify(payload), status


def _parse_json() -> dict | None:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else None


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, separators=(',', ':'))}\n\n"


@chat_bp.before_request
def _csrf_for_api_writes():
    if request.path.startswith("/api/") and request.method in _WRITE_METHODS:
        if not validate_csrf():
            return _error("Your session token is invalid or expired. Refresh the page and try again.", 400, "csrf")


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------


@chat_bp.route("/chat")
@chat_bp.route("/chat/<int:conversation_id>")
@login_required
def chat_page(conversation_id: int | None = None):
    conversation = None
    if conversation_id is not None:
        conversation = get_owned_conversation(conversation_id, current_user.id)
        if conversation is None:
            abort(404)
    bootstrap = {
        "user": current_user.to_dict(),
        "conversation_id": conversation.id if conversation else None,
        "conversation_mode": conversation.mode if conversation else "general",
        "llm": llm_status(),
        "max_upload_bytes": int(current_app.config["MAX_UPLOAD_BYTES"]),
        "max_upload_mb": int(current_app.config["MAX_UPLOAD_MB"]),
    }
    return render_template("chat.html", bootstrap=bootstrap)


# ---------------------------------------------------------------------------
# Conversation APIs
# ---------------------------------------------------------------------------


@chat_bp.get("/api/conversations")
@login_required
def api_list_conversations():
    query = request.args.get("q", "")
    return jsonify(conversations=list_conversations(current_user.id, query))


@chat_bp.post("/api/conversations")
@login_required
def api_create_conversation():
    data = _parse_json()
    if data is None:
        return _error("Send a valid JSON body.")
    mode = data.get("mode") or "general"
    if mode not in Conversation.MODES:
        return _error("Mode must be 'general' or 'document'.")
    conversation = Conversation(user_id=current_user.id, title="New chat", mode=mode)
    db.session.add(conversation)
    db.session.commit()
    return jsonify(conversation=conversation.to_dict(0)), 201


@chat_bp.get("/api/conversations/<int:conversation_id>")
@login_required
def api_get_conversation(conversation_id: int):
    conversation = get_owned_conversation(conversation_id, current_user.id)
    if conversation is None:
        return _error("Conversation not found.", 404, "not_found")
    messages = list(conversation.messages)
    return jsonify(
        conversation=conversation.to_dict(len(messages)),
        messages=[message.to_dict() for message in messages],
    )


@chat_bp.patch("/api/conversations/<int:conversation_id>")
@login_required
def api_update_conversation(conversation_id: int):
    conversation = get_owned_conversation(conversation_id, current_user.id)
    if conversation is None:
        return _error("Conversation not found.", 404, "not_found")
    data = _parse_json()
    if data is None:
        return _error("Send a valid JSON body.")
    title_value = data.get("title")
    mode_value = data.get("mode")
    if title_value is None and mode_value is None:
        return _error("Send a title or a mode to update.")
    if title_value is not None:
        title = re.sub(r"\s+", " ", str(title_value)).strip()
        if not title:
            return _error("Title cannot be empty.")
        if len(title) > int(current_app.config["MAX_TITLE_CHARS"]):
            return _error(f"Title must be {current_app.config['MAX_TITLE_CHARS']} characters or fewer.")
        conversation.title = title
    if mode_value is not None:
        if mode_value not in Conversation.MODES:
            return _error("Mode must be 'general' or 'document'.")
        conversation.mode = mode_value
    db.session.commit()
    count = db.session.scalar(db.select(func.count(Message.id)).where(Message.conversation_id == conversation.id)) or 0
    return jsonify(conversation=conversation.to_dict(int(count)))


@chat_bp.delete("/api/conversations/<int:conversation_id>")
@login_required
def api_delete_conversation(conversation_id: int):
    conversation = get_owned_conversation(conversation_id, current_user.id)
    if conversation is None:
        return _error("Conversation not found.", 404, "not_found")
    db.session.delete(conversation)
    db.session.commit()
    return jsonify(deleted=True, id=conversation_id)


@chat_bp.post("/api/conversations/<int:conversation_id>/clear")
@login_required
def api_clear_conversation(conversation_id: int):
    conversation = get_owned_conversation(conversation_id, current_user.id)
    if conversation is None:
        return _error("Conversation not found.", 404, "not_found")
    clear_messages(conversation)
    return jsonify(conversation=conversation.to_dict(0), messages=[])


@chat_bp.get("/api/conversations/<int:conversation_id>/export")
@login_required
def api_export_conversation(conversation_id: int):
    conversation = get_owned_conversation(conversation_id, current_user.id)
    if conversation is None:
        abort(404)
    fmt = (request.args.get("format") or "md").lower()
    try:
        content, filename, mimetype = export_conversation(conversation, list(conversation.messages), fmt)
    except ValueError as exc:
        abort(400, description=str(exc))
    return send_file(
        BytesIO(content.encode("utf-8")),
        mimetype=mimetype,
        as_attachment=True,
        download_name=filename,
        max_age=0,
    )


# ---------------------------------------------------------------------------
# Document APIs
# ---------------------------------------------------------------------------


def _clean_filename(filename: str | None) -> str:
    name = (filename or "").replace("\\", "/").split("/")[-1]
    name = "".join(ch for ch in name if ch.isprintable() and ch not in '<>:"/\\|?*')
    name = name.strip().strip(".")
    if len(name) > 180:
        stem = name[:-4] if name.lower().endswith(".pdf") else name
        name = stem[:176] + ".pdf"
    return name


def _user_upload_dir(user_id: int) -> Path:
    path = Path(current_app.config["UPLOAD_FOLDER"]) / f"user_{int(user_id)}"
    path.mkdir(parents=True, exist_ok=True)
    return path


@chat_bp.get("/api/documents")
@login_required
def api_list_documents():
    documents = (
        Document.query.filter_by(user_id=current_user.id)
        .order_by(Document.created_at.desc(), Document.id.desc())
        .all()
    )
    return jsonify(documents=[document.to_dict() for document in documents])


@chat_bp.post("/api/documents")
@login_required
@limiter.limit("20 per minute", methods=["POST"])
def api_upload_documents():
    files = [f for f in request.files.getlist("files") if f and f.filename]
    if not files:
        files = [f for f in request.files.getlist("file") if f and f.filename]
    if not files:
        return _error("Choose at least one PDF file to upload.")
    if len(files) > 10:
        return _error("Upload no more than 10 PDF files at once.")

    max_bytes = int(current_app.config["MAX_UPLOAD_BYTES"])
    max_mb = int(current_app.config["MAX_UPLOAD_MB"])
    user_dir = _user_upload_dir(current_user.id)

    created: list[Document] = []
    errors: list[dict] = []

    for storage in files:
        display_name = _clean_filename(storage.filename)
        if not display_name or not display_name.lower().endswith(".pdf"):
            errors.append({"name": display_name or "Unnamed file", "error": "Only PDF files are allowed."})
            continue
        try:
            stream = storage.stream
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            stream.seek(0)
        except Exception:
            errors.append({"name": display_name, "error": "The uploaded file could not be read."})
            continue
        if size <= 0:
            errors.append({"name": display_name, "error": "The file is empty."})
            continue
        if size > max_bytes:
            errors.append({"name": display_name, "error": f"The file is larger than the {max_mb} MB limit."})
            continue
        try:
            header = stream.read(1024)
            stream.seek(0)
        except Exception:
            errors.append({"name": display_name, "error": "The uploaded file could not be read."})
            continue
        if b"%PDF-" not in header:
            errors.append({"name": display_name, "error": "The file content is not a valid PDF."})
            continue

        stored_name = f"{uuid4().hex}.pdf"
        destination = user_dir / stored_name
        try:
            storage.save(destination)
        except Exception:
            logger.exception("Could not save uploaded file %s", display_name)
            try:
                destination.unlink(missing_ok=True)
            except OSError:
                pass
            errors.append({"name": display_name, "error": "The file could not be saved on the server."})
            continue

        document = Document(
            user_id=current_user.id,
            original_name=display_name,
            stored_name=stored_name,
            file_size=int(size),
            status=Document.STATUS_UPLOADING,
            progress=5,
        )
        db.session.add(document)
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            logger.exception("Could not create document row for %s", display_name)
            try:
                destination.unlink(missing_ok=True)
            except OSError:
                pass
            errors.append({"name": display_name, "error": "The document could not be registered."})
            continue
        created.append(document)

    if not created:
        message = errors[0]["error"] if errors else "No valid PDF files were uploaded."
        return _error(message, 400, "upload_failed", errors=errors)

    payload = [document.to_dict() for document in created]
    app = current_app._get_current_object()
    for document in created:
        start_document_processing(app, document.id)
    return jsonify(documents=payload, errors=errors), 202


@chat_bp.get("/api/documents/<int:document_id>")
@login_required
def api_get_document(document_id: int):
    document = Document.query.filter_by(id=document_id, user_id=current_user.id).first()
    if document is None:
        return _error("Document not found.", 404, "not_found")
    return jsonify(document=document.to_dict())


@chat_bp.get("/api/documents/<int:document_id>/file")
@chat_bp.get("/api/documents/<int:document_id>/file/<path:filename>")
@login_required
def api_document_file(document_id: int, filename: str | None = None):
    document = Document.query.filter_by(id=document_id, user_id=current_user.id).first()
    if document is None:
        abort(404)
    path = _user_upload_dir(current_user.id) / document.stored_name
    if not path.is_file():
        abort(404)
    as_attachment = request.args.get("download") == "1"
    return send_file(
        path,
        mimetype="application/pdf",
        download_name=document.original_name,
        as_attachment=as_attachment,
        conditional=True,
        max_age=0,
    )


@chat_bp.post("/api/documents/<int:document_id>/retry")
@login_required
@limiter.limit("20 per minute", methods=["POST"])
def api_retry_document(document_id: int):
    """Re-run processing for a failed document with the current server settings."""
    document = Document.query.filter_by(id=document_id, user_id=current_user.id).first()
    if document is None:
        return _error("Document not found.", 404, "not_found")
    if document.is_active:
        return _error("This document is still processing. Wait until it finishes.", 409, "processing")
    if document.status != Document.STATUS_FAILED:
        return _error("Only failed documents can be retried.", 400, "not_failed")
    user_id = current_user.id
    stored_path = _user_upload_dir(user_id) / document.stored_name
    if not stored_path.is_file():
        return _error(
            "The stored PDF file is missing on the server. Remove this document and upload it again.",
            409,
            "file_missing",
        )

    store = get_vector_store()
    with store.lock:
        DocumentChunk.query.filter_by(document_id=document.id).delete(synchronize_session=False)
        document.status = Document.STATUS_PROCESSING
        document.progress = 10
        document.error = None
        document.page_count = 0
        document.chunk_count = 0
        document.table_count = 0
        document.updated_at = utcnow()
        db.session.commit()
        try:
            store.rebuild_user_index(user_id)
        except Exception:
            db.session.rollback()
            store.invalidate(user_id)
            logger.exception("Could not rebuild vector index before retrying document id=%s", document_id)

    payload = document.to_dict()
    app = current_app._get_current_object()
    start_document_processing(app, document.id)
    return jsonify(document=payload), 202


@chat_bp.delete("/api/documents/<int:document_id>")
@login_required
def api_delete_document(document_id: int):
    document = Document.query.filter_by(id=document_id, user_id=current_user.id).first()
    if document is None:
        return _error("Document not found.", 404, "not_found")
    if document.is_active:
        return _error("This document is still processing. Wait until it finishes, then remove it.", 409, "processing")
    stored_name = document.stored_name
    user_id = current_user.id
    store = get_vector_store()
    with store.lock:
        DocumentChunk.query.filter_by(document_id=document.id).delete(synchronize_session=False)
        db.session.delete(document)
        db.session.commit()
        try:
            store.rebuild_user_index(user_id)
        except Exception:
            db.session.rollback()
            store.invalidate(user_id)
            logger.exception("Could not rebuild vector index after deleting document id=%s", document_id)
    try:
        (_user_upload_dir(user_id) / stored_name).unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("Could not remove stored PDF %s: %s", stored_name, exc)
    return jsonify(deleted=True, id=document_id)


# ---------------------------------------------------------------------------
# Streaming chat completion
# ---------------------------------------------------------------------------


def _assistant_snapshot(assistant_id: int) -> dict | None:
    message = db.session.get(Message, assistant_id)
    return message.to_dict() if message is not None else None


def _conversation_snapshot(conversation_id: int) -> dict | None:
    conversation = db.session.get(Conversation, conversation_id)
    if conversation is None:
        return None
    count = db.session.scalar(db.select(func.count(Message.id)).where(Message.conversation_id == conversation_id)) or 0
    return conversation.to_dict(int(count))


def _completion_response(
    conversation_id: int,
    user_message_id: int,
    assistant_message_id: int,
    history_before_id: int,
):
    conversation = db.session.get(Conversation, conversation_id)
    user_message = db.session.get(Message, user_message_id)
    assistant_message = db.session.get(Message, assistant_message_id)
    if conversation is None or user_message is None or assistant_message is None:
        abort(500)

    history = get_history(conversation_id, before_id=history_before_id)
    user_id = conversation.user_id
    user_text = user_message.content
    mode = conversation.mode
    start_payload = {
        "conversation": _conversation_snapshot(conversation_id),
        "user_message": user_message.to_dict(),
        "assistant_message": assistant_message.to_dict(),
        "mode": mode,
    }

    def generate():
        accumulated = ""
        sources: list[dict] = []
        terminal = False

        def save_final(status: str, error: str | None = None) -> dict | None:
            nonlocal terminal
            terminal = True
            try:
                db.session.rollback()
                row = db.session.get(Message, assistant_message_id)
                if row is None:
                    return None
                row.content = accumulated
                row.sources = sources
                row.status = status
                row.error = error
                row.updated_at = utcnow()
                db.session.commit()
                return row.to_dict()
            except Exception:
                db.session.rollback()
                logger.exception("Could not save assistant message id=%s", assistant_message_id)
                return {
                    "id": assistant_message_id,
                    "conversation_id": conversation_id,
                    "role": "assistant",
                    "content": accumulated,
                    "sources": sources,
                    "feedback": None,
                    "status": status,
                    "error": error,
                    "created_at": None,
                    "updated_at": None,
                }

        try:
            yield _sse("start", start_payload)

            if mode == "document":
                prepared = prepare_document_context(user_id, user_text, history)
                if prepared.reason:
                    sources = []
                    answer = no_context_answer(prepared.reason)
                    yield _sse("sources", {"sources": []})
                    accumulated = answer
                    yield _sse("token", {"content": answer})
                    saved = save_final("complete")
                    yield _sse("done", {"assistant_message": saved, "conversation": _conversation_snapshot(conversation_id)})
                    return
                sources = prepared.sources
                yield _sse("sources", {"sources": sources})
                prompt_messages = build_prompt_messages("document", user_text, history, context=prepared.context)
            else:
                yield _sse("sources", {"sources": []})
                prompt_messages = build_prompt_messages("general", user_text, history)

            try:
                for token in stream_llm_tokens(prompt_messages):
                    accumulated += token
                    yield _sse("token", {"content": token})
            except GeneratorExit:
                raise
            except LLMNotConfiguredError:
                message = "The AI service is not configured on the server. Add LLM_API_KEY and restart the app."
                saved = save_final("error", message)
                yield _sse("error", {"error": message, "assistant_message": saved, "conversation": _conversation_snapshot(conversation_id)})
                return
            except Exception as exc:
                logger.exception("LLM stream failed for conversation id=%s", conversation_id)
                message = friendly_llm_error(exc)
                saved = save_final("error", message)
                yield _sse("error", {"error": message, "assistant_message": saved, "conversation": _conversation_snapshot(conversation_id)})
                return

            saved = save_final("complete")
            yield _sse("done", {"assistant_message": saved, "conversation": _conversation_snapshot(conversation_id)})

        except GeneratorExit:
            if not terminal:
                save_final("stopped")
            raise
        except Exception as exc:
            logger.exception("Streaming failed for conversation id=%s", conversation_id)
            if mode == "document" and not terminal:
                message = "Document search failed. Check that the embedding model is available on the server and try again."
            elif isinstance(exc, LLMNotConfiguredError):
                message = "The AI service is not configured on the server. Add LLM_API_KEY and restart the app."
            else:
                message = "The response could not be completed because of a server error. Try again."
            saved = _assistant_snapshot(assistant_message_id) if terminal else save_final("error", message)
            try:
                yield _sse("error", {"error": message, "assistant_message": saved, "conversation": _conversation_snapshot(conversation_id)})
            except GeneratorExit:
                raise

    response = Response(stream_with_context(generate()), mimetype="text/event-stream")
    response.headers["Cache-Control"] = "no-cache, no-transform"
    response.headers["X-Accel-Buffering"] = "no"
    return response


@chat_bp.post("/api/chat/stream")
@login_required
@limiter.limit("60 per minute", methods=["POST"])
def api_stream_chat():
    data = _parse_json()
    if data is None:
        return _error("Send a valid JSON body.")

    content = data.get("message")
    if not isinstance(content, str) or not content.strip():
        return _error("Type a message before you send.")
    content = content.strip()
    if len(content) > int(current_app.config["MAX_MESSAGE_CHARS"]):
        return _error(f"Messages must be {current_app.config['MAX_MESSAGE_CHARS']} characters or fewer.")

    conversation_id = data.get("conversation_id")
    conversation = None
    if conversation_id not in (None, ""):
        try:
            conversation_id = int(conversation_id)
        except (TypeError, ValueError):
            return _error("Invalid conversation id.")
        conversation = get_owned_conversation(conversation_id, current_user.id)
        if conversation is None:
            return _error("Conversation not found.", 404, "not_found")

    mode = data.get("mode") or (conversation.mode if conversation else "general")
    if mode not in Conversation.MODES:
        return _error("Mode must be 'general' or 'document'.")

    if not llm_configured():
        return _error(
            "The AI service is not configured. Add LLM_API_KEY to the .env file and restart the app.",
            503,
            "llm_not_configured",
        )

    if conversation is None:
        conversation = Conversation(user_id=current_user.id, title=make_title(content), mode=mode)
        db.session.add(conversation)
        db.session.flush()
    else:
        if (conversation.title or "").strip().lower() in DEFAULT_TITLES:
            conversation.title = make_title(content)
        conversation.mode = mode
        touch_conversation(conversation)

    user_message = Message(conversation_id=conversation.id, role="user", content=content, status="complete")
    db.session.add(user_message)
    db.session.flush()

    assistant_message = Message(
        conversation_id=conversation.id, role="assistant", content="", sources=[], status="streaming"
    )
    db.session.add(assistant_message)
    db.session.commit()

    return _completion_response(conversation.id, user_message.id, assistant_message.id, history_before_id=user_message.id)


@chat_bp.post("/api/messages/<int:message_id>/regenerate")
@login_required
@limiter.limit("30 per minute", methods=["POST"])
def api_regenerate_message(message_id: int):
    message = get_owned_message(message_id, current_user.id)
    if message is None or message.role != "assistant":
        return _error("Assistant message not found.", 404, "not_found")
    conversation = message.conversation
    latest = db.session.execute(
        db.select(Message).where(Message.conversation_id == conversation.id).order_by(Message.id.desc()).limit(1)
    ).scalar_one_or_none()
    if latest is None or latest.id != message.id:
        return _error("Only the latest answer in a conversation can be regenerated.", 400, "not_latest")
    if not llm_configured():
        return _error(
            "The AI service is not configured. Add LLM_API_KEY to the .env file and restart the app.",
            503,
            "llm_not_configured",
        )
    user_message = db.session.execute(
        db.select(Message)
        .where(
            Message.conversation_id == conversation.id,
            Message.id < message.id,
            Message.role == "user",
        )
        .order_by(Message.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    if user_message is None:
        return _error("There is no question to regenerate an answer for.", 400, "no_question")

    db.session.delete(message)
    assistant_message = Message(
        conversation_id=conversation.id, role="assistant", content="", sources=[], status="streaming"
    )
    db.session.add(assistant_message)
    touch_conversation(conversation)
    db.session.commit()
    return _completion_response(
        conversation.id,
        user_message.id,
        assistant_message.id,
        history_before_id=user_message.id,
    )


@chat_bp.post("/api/messages/<int:message_id>/edit")
@login_required
@limiter.limit("30 per minute", methods=["POST"])
def api_edit_message(message_id: int):
    message = get_owned_message(message_id, current_user.id)
    if message is None or message.role != "user":
        return _error("User message not found.", 404, "not_found")
    data = _parse_json()
    if data is None:
        return _error("Send a valid JSON body.")
    content = data.get("content")
    if not isinstance(content, str) or not content.strip():
        return _error("Message cannot be empty.")
    content = content.strip()
    if len(content) > int(current_app.config["MAX_MESSAGE_CHARS"]):
        return _error(f"Messages must be {current_app.config['MAX_MESSAGE_CHARS']} characters or fewer.")
    if not llm_configured():
        return _error(
            "The AI service is not configured. Add LLM_API_KEY to the .env file and restart the app.",
            503,
            "llm_not_configured",
        )

    conversation = message.conversation
    later = Message.query.filter(
        Message.conversation_id == conversation.id, Message.id > message.id
    ).delete(synchronize_session=False)
    message.content = content
    message.updated_at = utcnow()
    message.status = "complete"
    message.error = None
    assistant_message = Message(
        conversation_id=conversation.id, role="assistant", content="", sources=[], status="streaming"
    )
    db.session.add(assistant_message)
    touch_conversation(conversation)
    db.session.commit()
    logger.info("Edited user message id=%s and removed %s later messages", message.id, later)
    return _completion_response(
        conversation.id,
        message.id,
        assistant_message.id,
        history_before_id=message.id,
    )


@chat_bp.post("/api/messages/<int:message_id>/feedback")
@login_required
def api_message_feedback(message_id: int):
    message = get_owned_message(message_id, current_user.id)
    if message is None or message.role != "assistant":
        return _error("Assistant message not found.", 404, "not_found")
    data = _parse_json()
    if data is None:
        return _error("Send a valid JSON body.")
    value = data.get("feedback")
    if isinstance(value, bool) or value not in (1, -1, 0):
        return _error("Feedback must be 1 (thumbs up), -1 (thumbs down), or 0 (clear).")
    message.feedback = None if value == 0 else int(value)
    message.updated_at = utcnow()
    db.session.commit()
    return jsonify(message=message.to_dict())
