"""Authentication, CSRF protection, rate limiting, and the dashboard route."""

from __future__ import annotations

import hmac
import re
import secrets
from datetime import datetime
from urllib.parse import urlsplit

from flask import Blueprint, abort, flash, jsonify, redirect, render_template, request, session, url_for
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_login import LoginManager, current_user, login_required, login_user, logout_user
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from werkzeug.security import check_password_hash, generate_password_hash

from backend.database import Conversation, Document, User, db
from backend.rag_engine import llm_status

auth_bp = Blueprint("auth", __name__)
login_manager = LoginManager()
limiter = Limiter(key_func=get_remote_address)

USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{3,24}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MAX_PASSWORD_CHARS = 128

# Checked against a throwaway hash when the account does not exist, so that a
# failed sign-in takes about the same time for known and unknown accounts.
_DUMMY_PASSWORD_HASH = generate_password_hash("nira-timing-equalizer")

login_manager.login_view = "auth.login"
login_manager.login_message = None
login_manager.login_message_category = "info"
login_manager.session_protection = "strong"


@login_manager.user_loader
def load_user(user_id: str):
    try:
        return db.session.get(User, int(user_id))
    except (TypeError, ValueError):
        return None


@login_manager.unauthorized_handler
def unauthorized():
    if request.path.startswith("/api/"):
        return jsonify(error="Your session has ended. Sign in again to continue.", code="unauthorized"), 401
    next_target = request.full_path.rstrip("?") if request.method == "GET" else request.path
    return redirect(url_for("auth.login", next=next_target))


# ---------------------------------------------------------------------------
# CSRF helpers
# ---------------------------------------------------------------------------


def generate_csrf_token() -> str:
    token = session.get("_csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["_csrf_token"] = token
    return token


def validate_csrf(supplied: str | None = None) -> bool:
    expected = session.get("_csrf_token") or ""
    if supplied is None:
        supplied = (
            request.headers.get("X-CSRF-Token")
            or request.form.get("csrf_token")
            or ""
        )
    return bool(expected and supplied and hmac.compare_digest(str(expected), str(supplied)))


def _safe_next(target: str | None) -> str | None:
    if not target:
        return None
    target = target.strip()
    if not target.startswith("/") or target.startswith("//") or "\\" in target:
        return None
    parts = urlsplit(target)
    if parts.scheme or parts.netloc:
        return None
    return target


def _form_value(name: str, default: str = "") -> str:
    return (request.form.get(name) or default).strip()


# ---------------------------------------------------------------------------
# Public routes
# ---------------------------------------------------------------------------


@auth_bp.route("/")
def index():
    if current_user.is_authenticated:
        return redirect(url_for("auth.dashboard"))
    return redirect(url_for("auth.login"))


@auth_bp.route("/register", methods=["GET", "POST"])
@limiter.limit("10 per minute", methods=["POST"])
def register():
    next_target = _safe_next(request.values.get("next")) or ""
    if current_user.is_authenticated:
        return redirect(url_for("auth.dashboard"))

    if request.method == "POST":
        if not validate_csrf():
            flash("Your form expired. Please try again.", "error")
            return render_template("login.html", mode="signup", form={}, next_target=next_target), 400

        username = _form_value("username").lower()
        full_name = " ".join(_form_value("full_name").split())
        email = _form_value("email").lower()
        password = request.form.get("password") or ""
        confirm = request.form.get("confirm_password")
        form = {"username": username, "full_name": full_name, "email": email}

        error = None
        if not USERNAME_RE.match(username):
            error = "Username must be 3 to 24 characters and use only letters, numbers, or underscores."
        elif len(full_name) > 80:
            error = "Full name must be 80 characters or fewer."
        elif not EMAIL_RE.match(email) or len(email) > 254:
            error = "Enter a valid email address."
        elif len(password) < 8:
            error = "Password must be at least 8 characters long."
        elif len(password) > MAX_PASSWORD_CHARS:
            error = f"Password must be {MAX_PASSWORD_CHARS} characters or fewer."
        elif confirm is not None and password != confirm:
            error = "The passwords do not match."

        if error is None:
            if User.query.filter_by(username=username).first() or User.query.filter_by(email=email).first():
                error = "An account with that username or email already exists."
            else:
                user = User(username=username, email=email, full_name=full_name or None)
                user.set_password(password)
                db.session.add(user)
                try:
                    db.session.commit()
                except IntegrityError:
                    db.session.rollback()
                    error = "An account with that username or email already exists."
                else:
                    session.clear()
                    login_user(user)
                    session.permanent = True
                    flash("Welcome to Nira. Your account is ready.", "success")
                    return redirect(_safe_next(next_target) or url_for("auth.dashboard"))

        flash(error, "error")
        return render_template("login.html", mode="signup", form=form, next_target=next_target)

    return render_template("login.html", mode="signup", form={}, next_target=next_target)


@auth_bp.route("/login", methods=["GET", "POST"])
@limiter.limit("20 per minute", methods=["POST"])
def login():
    next_target = _safe_next(request.values.get("next")) or ""
    if current_user.is_authenticated:
        return redirect(_safe_next(next_target) or url_for("auth.dashboard"))

    if request.method == "POST":
        if not validate_csrf():
            flash("Your form expired. Please try again.", "error")
            return render_template("login.html", mode="signin", form={}, next_target=next_target), 400

        identifier = _form_value("identifier").lower()
        password = request.form.get("password") or ""
        remember = request.form.get("remember") == "on"
        form = {"identifier": identifier}

        if len(password) > MAX_PASSWORD_CHARS:
            flash("The username/email or password is incorrect.", "error")
            return render_template("login.html", mode="signin", form=form, next_target=next_target)

        user = None
        if identifier:
            user = User.query.filter(
                (func.lower(User.email) == identifier) | (func.lower(User.username) == identifier)
            ).first()

        if user is None:
            check_password_hash(_DUMMY_PASSWORD_HASH, password)
            password_ok = False
        else:
            password_ok = user.check_password(password)

        if not password_ok:
            flash("The username/email or password is incorrect.", "error")
            return render_template("login.html", mode="signin", form=form, next_target=next_target)

        # Start a fresh session after sign-in to prevent session fixation.
        session.clear()
        login_user(user, remember=remember)
        session.permanent = True
        return redirect(_safe_next(next_target) or url_for("auth.dashboard"))

    return render_template("login.html", mode="signin", form={}, next_target=next_target)


@auth_bp.route("/logout", methods=["POST"])
def logout():
    if not validate_csrf():
        abort(400, description="Your session expired. Refresh the page and try again.")
    logout_user()
    session.clear()
    flash("You have been signed out.", "success")
    return redirect(url_for("auth.login"))


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------


def _greeting() -> str:
    hour = datetime.now().hour
    if hour < 12:
        return "Good morning"
    if hour < 18:
        return "Good afternoon"
    return "Good evening"


@auth_bp.route("/dashboard")
@login_required
def dashboard():
    user_id = current_user.id

    conversation_count = db.session.scalar(
        db.select(func.count(Conversation.id)).where(Conversation.user_id == user_id)
    ) or 0
    completed_filter = (Document.user_id == user_id, Document.status == Document.STATUS_COMPLETED)
    document_count = db.session.scalar(db.select(func.count(Document.id)).where(*completed_filter)) or 0
    total_pages = db.session.scalar(db.select(func.coalesce(func.sum(Document.page_count), 0)).where(*completed_filter)) or 0
    total_chunks = db.session.scalar(db.select(func.coalesce(func.sum(Document.chunk_count), 0)).where(*completed_filter)) or 0

    recent_conversations = (
        Conversation.query.filter_by(user_id=user_id)
        .order_by(Conversation.updated_at.desc(), Conversation.id.desc())
        .limit(6)
        .all()
    )
    recent_documents = (
        Document.query.filter_by(user_id=user_id)
        .order_by(Document.created_at.desc(), Document.id.desc())
        .limit(6)
        .all()
    )
    stats = {
        "conversations": conversation_count,
        "documents": document_count,
        "pages": int(total_pages),
        "chunks": int(total_chunks),
    }
    return render_template(
        "dashboard.html",
        greeting=_greeting(),
        stats=stats,
        recent_conversations=recent_conversations,
        recent_documents=recent_documents,
        llm=llm_status(),
    )
