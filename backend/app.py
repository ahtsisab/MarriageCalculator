"""
Marriage Calculator – Flask application entry point.
"""

from flask import Flask, send_from_directory
from flask_cors import CORS
import os

from database import init_db
from routes import api

FRONTEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def _debug_enabled() -> bool:
    return os.environ.get("FLASK_DEBUG", "").lower() in ("1", "true", "yes")


def create_app() -> Flask:
    # Tokens are signed with SECRET_KEY; a known fallback would let anyone forge
    # a login, so only allow it when explicitly running in debug mode.
    if not os.environ.get("SECRET_KEY") and not _debug_enabled():
        raise RuntimeError(
            "SECRET_KEY is not set. Set it to a long random string, "
            "or set FLASK_DEBUG=1 for local development."
        )

    # The frontend is a single index.html at the repo root. Serve only that file:
    # making the repo root a static folder would also expose backend/*.py,
    # the SQLite database and .git.
    app = Flask(__name__, static_folder=None)

    allowed_origins = os.environ.get(
        "CORS_ORIGINS",
        "http://localhost:5000,https://ahtsisab.github.io",
    ).split(",")
    CORS(app, origins=[o.strip() for o in allowed_origins])

    app.secret_key = os.environ.get("SECRET_KEY") or "dev-secret-change-in-production"

    init_db()
    app.register_blueprint(api)

    @app.get("/")
    def serve_index():
        return send_from_directory(FRONTEND_DIR, "index.html")

    return app


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app = create_app()
    # Never enable the Werkzeug debugger by default: it allows remote code execution.
    app.run(host="0.0.0.0", port=port, debug=_debug_enabled())
