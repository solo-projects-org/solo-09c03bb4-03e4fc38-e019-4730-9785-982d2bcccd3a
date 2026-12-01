"""Flask 应用工厂。"""
from __future__ import annotations

from flask import Flask

from . import db, routes


def create_app() -> Flask:
    app = Flask(__name__)
    app.config["SECRET_KEY"] = "dev-secret-change-me"
    app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024  # CSV 上限 16MB

    db.init_app(app)
    app.register_blueprint(routes.bp)
    return app
