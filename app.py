"""Nira AI Assistant - Flask application entry point."""

from __future__ import annotations

import logging
from pathlib import Path

from flask import Flask, jsonify, render_template, request
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

from backend.auth import auth_bp, generate_csrf_token, limiter, login_manager
from backend.chat import chat_bp
from backend.database import db, init_db, recover_interrupted_work
from config import BASE_DIR, Config

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)

CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "script-src 'self' https://cdn.jsdelivr.net; "
    "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://fonts.googleapis.com; "
    "font-src 'self' https://cdn.jsdelivr.net https://fonts.gstatic.com data:; "
    "img-src 'self' data: blob:; "
    "connect-src 'self'; "
    "frame-src 'self' blob:; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'self'"
)

HTTP_ERROR_MESSAGES = {
    400: "The request could not be processed. Check the information and try again.",
    403: "You do not have permission to open this page.",
    404: "We could not find the page you were looking for.",
    405: "That action is not allowed on this address.",
    413: "The upload is too large. Choose smaller files and try again.",
    429: "Too many requests. Wait a moment and try again.",
}


def create_app(config_overrides: dict | None = None) -> Flask:
    app = Flask(__name__, template_folder="templates", static_folder="static")
    app.config.from_object(Config)
    if config_overrides:
        app.config.update(config_overrides)
    if app.config.get("TRUST_PROXY"):
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

    # Make sure numeric limits stay consistent after configuration overrides.
    app.config["MAX_UPLOAD_MB"] = max(1, int(app.config["MAX_UPLOAD_MB"]))
    app.config["MAX_UPLOAD_BYTES"] = app.config["MAX_UPLOAD_MB"] * 1024 * 1024
    app.config["MAX_REQUEST_MB"] = max(app.config["MAX_UPLOAD_MB"], int(app.config["MAX_REQUEST_MB"]))
    app.config["MAX_CONTENT_LENGTH"] = app.config["MAX_REQUEST_MB"] * 1024 * 1024
    if int(app.config["CHUNK_OVERLAP"]) >= int(app.config["CHUNK_SIZE"]):
        logger.warning("CHUNK_OVERLAP must be smaller than CHUNK_SIZE; using a safe default.")
        app.config["CHUNK_OVERLAP"] = max(0, int(app.config["CHUNK_SIZE"]) // 5)

    for key in ("INSTANCE_DIR", "UPLOAD_FOLDER", "VECTOR_STORE_DIR"):
        Path(app.config[key]).mkdir(parents=True, exist_ok=True)

    if str(app.config["SQLALCHEMY_DATABASE_URI"]).startswith("sqlite"):
        app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
            "connect_args": {"timeout": 30, "check_same_thread": False}
        }

    db.init_app(app)
    login_manager.init_app(app)
    limiter.init_app(app)

    app.register_blueprint(auth_bp)
    app.register_blueprint(chat_bp)

    if app.config.get("SECRET_KEY_IS_GENERATED") and not app.config.get("DEBUG") and not app.config.get("TESTING"):
        logger.warning("SECRET_KEY is not set. Sessions will be invalid after a restart. Set SECRET_KEY in .env.")

    @app.context_processor
    def inject_template_helpers():
        return {"csrf_token": generate_csrf_token, "app_name": "Nira"}

    @app.after_request
    def security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        if response.mimetype == "text/html":
            response.headers.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
        if request.path.startswith("/api/") and not response.direct_passthrough:
            response.headers["Cache-Control"] = "no-store"
        return response

    def _wants_json() -> bool:
        return request.path.startswith("/api/")

    @app.errorhandler(HTTPException)
    def handle_http_error(error: HTTPException):
        code = error.code or 500
        if _wants_json():
            message = HTTP_ERROR_MESSAGES.get(code, error.description or error.name)
            return jsonify(error=message, code=code), code
        message = HTTP_ERROR_MESSAGES.get(code) or error.description or "Something went wrong."
        title = error.name or "Error"
        return render_template("error.html", code=code, title=title, message=message), code

    @app.errorhandler(Exception)
    def handle_unexpected_error(error: Exception):
        logger.exception("Unhandled server error")
        try:
            db.session.rollback()
        except Exception:
            pass
        if _wants_json():
            return jsonify(error="An unexpected server error occurred. Try again.", code=500), 500
        return (
            render_template(
                "error.html",
                code=500,
                title="Server error",
                message="Something went wrong on our side. Go back and try again.",
            ),
            500,
        )

    @app.cli.command("init-db")
    def init_db_command():
        """Create database tables."""
        init_db()
        print("Database tables are ready.")

    @app.cli.command("reindex")
    def reindex_command():
        """Rebuild the FAISS index for every user from stored chunk embeddings."""
        from backend.database import User
        from backend.embeddings import get_vector_store

        store = get_vector_store()
        count = 0
        for user in User.query.all():
            count += store.rebuild_user_index(user.id)
        print(f"Rebuilt vector indexes for {count} chunks.")

    with app.app_context():
        init_db()
        recover_interrupted_work()

    return app


app = create_app()


if __name__ == "__main__":
    app.run(
        host=app.config["HOST"],
        port=int(app.config["PORT"]),
        debug=bool(app.config["DEBUG"]),
        threaded=True,
    )
