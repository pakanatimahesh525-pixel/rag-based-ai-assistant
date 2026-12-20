"""Conversation helpers shared by the API routes."""

from __future__ import annotations

import re
from datetime import datetime, timezone

from sqlalchemy import func, or_
from sqlalchemy.orm import joinedload

from backend.database import Conversation, Message, db, utcnow

DEFAULT_TITLES = {"", "new chat", "untitled chat", "untitled"}


def make_title(content: str, max_length: int = 48) -> str:
    """Build a short, plain-text conversation title from the first user message."""
    text = re.sub(r"```.*?```", " ", content or "", flags=re.S)
    text = re.sub(r"[#*_`>~\[\]()!]", " ", text)
    text = re.sub(r"https?://\S+", " ", text)
    text = re.sub(r"\s+", " ", text).strip(" -:;,.")
    if not text:
        return "New chat"
    if len(text) <= max_length:
        return text
    shortened = text[:max_length].rsplit(" ", 1)[0].rstrip(" ,.;:-")
    if not shortened:
        shortened = text[:max_length]
    return shortened + "…"


def touch_conversation(conversation: Conversation) -> None:
    conversation.updated_at = utcnow()


def get_owned_conversation(conversation_id: int, user_id: int) -> Conversation | None:
    return db.session.execute(
        db.select(Conversation).where(Conversation.id == conversation_id, Conversation.user_id == user_id)
    ).scalar_one_or_none()


def get_owned_message(message_id: int, user_id: int) -> Message | None:
    return db.session.execute(
        db.select(Message)
        .join(Conversation, Message.conversation_id == Conversation.id)
        .options(joinedload(Message.conversation))
        .where(Message.id == message_id, Conversation.user_id == user_id)
    ).scalar_one_or_none()


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def list_conversations(user_id: int, query: str | None = None) -> list[dict]:
    stmt = db.select(Conversation).where(Conversation.user_id == user_id)
    cleaned = (query or "").strip()[:100]
    if cleaned:
        pattern = f"%{_escape_like(cleaned)}%"
        stmt = stmt.where(
            or_(
                Conversation.title.ilike(pattern, escape="\\"),
                Conversation.messages.any(Message.content.ilike(pattern, escape="\\")),
            )
        )
    stmt = stmt.order_by(Conversation.updated_at.desc(), Conversation.id.desc()).limit(200)
    conversations = list(db.session.execute(stmt).scalars().all())
    if not conversations:
        return []
    ids = [conversation.id for conversation in conversations]
    counts = dict(
        db.session.execute(
            db.select(Message.conversation_id, func.count(Message.id))
            .where(Message.conversation_id.in_(ids))
            .group_by(Message.conversation_id)
        ).all()
    )
    return [conversation.to_dict(message_count=int(counts.get(conversation.id, 0))) for conversation in conversations]


def get_history(conversation_id: int, before_id: int | None = None) -> list[Message]:
    """Return user/assistant messages in order, optionally strictly before an id."""
    stmt = db.select(Message).where(
        Message.conversation_id == conversation_id,
        Message.role.in_(("user", "assistant")),
    )
    if before_id is not None:
        stmt = stmt.where(Message.id < before_id)
    stmt = stmt.order_by(Message.id.asc())
    return list(db.session.execute(stmt).scalars().all())


def sources_as_text(sources: list[dict]) -> str:
    lines: list[str] = []
    for source in sources or []:
        index = source.get("index", "?")
        name = source.get("document_name", "Document")
        page = source.get("page", "?")
        lines.append(f"[{index}] {name}, page {page}")
    return "\n".join(lines)


def export_conversation(conversation: Conversation, messages: list[Message], fmt: str = "md") -> tuple[str, str, str]:
    """Return (file content, download name, mimetype)."""
    fmt = (fmt or "md").lower()
    if fmt not in {"md", "txt"}:
        raise ValueError("Unsupported export format.")
    mode_label = "Document AI" if conversation.mode == "document" else "General AI"
    exported_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    slug = re.sub(r"[^a-z0-9]+", "-", conversation.title.lower()).strip("-")[:40] or "conversation"

    lines: list[str] = []
    if fmt == "md":
        lines.append(f"# {conversation.title}")
        lines.append("")
        lines.append(f"_Mode: {mode_label} · Exported: {exported_at}_")
        lines.append("")
        for message in messages:
            if message.role == "user":
                lines.append("## You")
            else:
                lines.append("## Nira")
            lines.append("")
            lines.append((message.content or "").strip())
            if message.role == "assistant" and message.sources:
                lines.append("")
                lines.append("**Sources**")
                for source in message.sources:
                    lines.append(f"- [{source.get('index', '?')}] {source.get('document_name', 'Document')}, page {source.get('page', '?')}")
            lines.append("")
        content = "\n".join(lines).rstrip() + "\n"
        mimetype = "text/markdown; charset=utf-8"
    else:
        lines.append(conversation.title)
        lines.append("=" * min(len(conversation.title), 72))
        lines.append(f"Mode: {mode_label} | Exported: {exported_at}")
        lines.append("")
        for message in messages:
            speaker = "You" if message.role == "user" else "Nira"
            lines.append(f"{speaker}:")
            lines.append((message.content or "").strip())
            if message.role == "assistant" and message.sources:
                lines.append("Sources:")
                lines.append(sources_as_text(message.sources))
            lines.append("")
        content = "\n".join(lines).rstrip() + "\n"
        mimetype = "text/plain; charset=utf-8"

    filename = f"nira-chat-{conversation.id}-{slug}.{fmt}"
    return content, filename, mimetype


def clear_messages(conversation: Conversation) -> int:
    deleted = Message.query.filter_by(conversation_id=conversation.id).delete(synchronize_session=False)
    touch_conversation(conversation)
    db.session.commit()
    return int(deleted or 0)
