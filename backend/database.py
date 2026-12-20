"""SQLite models and database helpers for Nira AI Assistant."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

from flask_login import UserMixin
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import event, inspect, text
from sqlalchemy.engine import Engine
from werkzeug.security import check_password_hash, generate_password_hash

db = SQLAlchemy()


def utcnow() -> datetime:
    """Return a naive UTC timestamp (SQLite stores it without a timezone)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def iso_utc(value: datetime | None) -> str | None:
    """Serialize a stored UTC timestamp as an ISO-8601 string with a Z suffix."""
    if value is None:
        return None
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value.isoformat(timespec="milliseconds") + "Z"


@event.listens_for(Engine, "connect")
def _set_sqlite_pragma(dbapi_connection, _connection_record):
    """Enable foreign keys, WAL journaling, and a busy timeout on SQLite."""
    if not isinstance(dbapi_connection, sqlite3.Connection):
        return
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=30000")
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
        except sqlite3.DatabaseError:
            # In-memory databases cannot use WAL; this is safe to ignore.
            pass
    finally:
        cursor.close()


class User(UserMixin, db.Model):
    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(32), unique=True, nullable=False, index=True)
    full_name = db.Column(db.String(80), nullable=True)
    email = db.Column(db.String(255), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    conversations = db.relationship(
        "Conversation", back_populates="user", cascade="all, delete-orphan", lazy="select"
    )
    documents = db.relationship(
        "Document", back_populates="user", cascade="all, delete-orphan", lazy="select"
    )

    def set_password(self, password: str) -> None:
        self.password_hash = generate_password_hash(password)

    def check_password(self, password: str) -> bool:
        return check_password_hash(self.password_hash, password)

    @property
    def display_name(self) -> str:
        name = (self.full_name or "").strip()
        return name or self.username

    @property
    def initials(self) -> str:
        name = (self.full_name or "").strip()
        if name:
            parts = name.split()
            letters = parts[0][:1] + (parts[-1][:1] if len(parts) > 1 else "")
            return letters.upper()
        return (self.username[:2] if self.username else "U").upper()

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "username": self.username,
            "full_name": self.full_name,
            "display_name": self.display_name,
            "email": self.email,
            "initials": self.initials,
            "created_at": iso_utc(self.created_at),
        }


class Conversation(db.Model):
    __tablename__ = "conversations"

    MODES = ("general", "document")

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    title = db.Column(db.String(120), nullable=False, default="New chat")
    mode = db.Column(db.String(16), nullable=False, default="general")
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, index=True)

    user = db.relationship("User", back_populates="conversations")
    messages = db.relationship(
        "Message",
        back_populates="conversation",
        cascade="all, delete-orphan",
        order_by="Message.id",
        lazy="select",
    )

    def to_dict(self, message_count: int | None = None) -> dict:
        data = {
            "id": self.id,
            "title": self.title,
            "mode": self.mode,
            "created_at": iso_utc(self.created_at),
            "updated_at": iso_utc(self.updated_at),
        }
        if message_count is not None:
            data["message_count"] = message_count
        return data


class Message(db.Model):
    __tablename__ = "messages"
    __table_args__ = (db.Index("ix_messages_conversation_id_id", "conversation_id", "id"),)

    id = db.Column(db.Integer, primary_key=True)
    conversation_id = db.Column(
        db.Integer, db.ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    role = db.Column(db.String(16), nullable=False)  # "user" or "assistant"
    content = db.Column(db.Text, nullable=False, default="")
    sources = db.Column(db.JSON, nullable=False, default=list)
    feedback = db.Column(db.Integer, nullable=True)  # 1 = thumbs up, -1 = thumbs down
    status = db.Column(db.String(16), nullable=False, default="complete")
    error = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)

    conversation = db.relationship("Conversation", back_populates="messages")

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "conversation_id": self.conversation_id,
            "role": self.role,
            "content": self.content or "",
            "sources": self.sources or [],
            "feedback": self.feedback,
            "status": self.status,
            "error": self.error,
            "created_at": iso_utc(self.created_at),
            "updated_at": iso_utc(self.updated_at),
        }


class Document(db.Model):
    __tablename__ = "documents"

    STATUS_UPLOADING = "uploading"
    STATUS_PROCESSING = "processing"
    STATUS_EMBEDDING = "embedding"
    STATUS_COMPLETED = "completed"
    STATUS_FAILED = "failed"
    ACTIVE_STATUSES = (STATUS_UPLOADING, STATUS_PROCESSING, STATUS_EMBEDDING)
    STATUS_LABELS = {
        STATUS_UPLOADING: "Uploading",
        STATUS_PROCESSING: "Processing",
        STATUS_EMBEDDING: "Generating embeddings",
        STATUS_COMPLETED: "Completed",
        STATUS_FAILED: "Failed",
    }

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    original_name = db.Column(db.String(255), nullable=False)
    stored_name = db.Column(db.String(80), nullable=False, unique=True)
    file_size = db.Column(db.Integer, nullable=False, default=0)
    page_count = db.Column(db.Integer, nullable=False, default=0)
    chunk_count = db.Column(db.Integer, nullable=False, default=0)
    status = db.Column(db.String(16), nullable=False, default=STATUS_UPLOADING, index=True)
    progress = db.Column(db.Integer, nullable=False, default=5)
    error = db.Column(db.Text, nullable=True)
    table_count = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)

    user = db.relationship("User", back_populates="documents")
    chunks = db.relationship(
        "DocumentChunk", back_populates="document", cascade="all, delete-orphan", lazy="select"
    )

    @property
    def is_active(self) -> bool:
        return self.status in self.ACTIVE_STATUSES

    def to_dict(self) -> dict:
        filename = self.stored_name or ""
        return {
            "id": self.id,
            "original_name": self.original_name,
            "file_size": self.file_size,
            "page_count": self.page_count,
            "chunk_count": self.chunk_count,
            "table_count": self.table_count,
            "status": self.status,
            "status_label": self.STATUS_LABELS.get(self.status, self.status.title()),
            "progress": self.progress,
            "error": self.error,
            "is_active": self.is_active,
            "url": f"/api/documents/{self.id}/file" if filename else "",
            "created_at": iso_utc(self.created_at),
            "updated_at": iso_utc(self.updated_at),
        }


class DocumentChunk(db.Model):
    __tablename__ = "document_chunks"
    __table_args__ = (db.Index("ix_document_chunks_document_id_chunk_index", "document_id", "chunk_index"),)

    id = db.Column(db.Integer, primary_key=True)
    document_id = db.Column(
        db.Integer, db.ForeignKey("documents.id", ondelete="CASCADE"), nullable=False, index=True
    )
    page_number = db.Column(db.Integer, nullable=False)
    chunk_index = db.Column(db.Integer, nullable=False)
    content = db.Column(db.Text, nullable=False)
    embedding = db.Column(db.LargeBinary, nullable=False)

    document = db.relationship("Document", back_populates="chunks")


def init_db() -> None:
    """Create all tables. Safe to call on every startup."""
    db.create_all()
    # Add newer columns to existing SQLite databases without a migration tool.
    columns = {column["name"] for column in inspect(db.engine).get_columns("users")}
    if "full_name" not in columns:
        with db.engine.begin() as connection:
            connection.execute(text("ALTER TABLE users ADD COLUMN full_name VARCHAR(80)"))


def recover_interrupted_work() -> None:
    """Close out rows that were left in progress by a previous server process."""
    stale_messages = Message.query.filter_by(status="streaming").all()
    for message in stale_messages:
        message.status = "stopped"
        if message.content:
            message.error = None
        message.updated_at = utcnow()

    stale_documents = Document.query.filter(Document.status.in_(Document.ACTIVE_STATUSES)).all()
    for document in stale_documents:
        document.status = Document.STATUS_FAILED
        document.error = "Processing was interrupted by a server restart. Remove this PDF and upload it again."
        document.updated_at = utcnow()

    if stale_messages or stale_documents:
        db.session.commit()


def check_database() -> bool:
    """Return True when SQLite responds to a trivial query."""
    try:
        db.session.execute(text("SELECT 1"))
        return True
    except Exception:  # pragma: no cover - defensive health check
        db.session.rollback()
        return False
