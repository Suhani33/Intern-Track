import os
from flask import Flask, jsonify, send_from_directory
from flask_cors import CORS
from flask_jwt_extended import JWTManager
from sqlalchemy.exc import IntegrityError
from config import Config
from app.models import db
from app.services.email_service import mail
from app.routes.auth import auth_bp
from app.routes.student import student_bp
from app.routes.company import company_bp
from app.routes.admin import admin_bp
from app.seed import seed_initial_data


def create_app(test_config=None):
    app = Flask(__name__)
    app.config.from_object(Config)
    if test_config:
        app.config.update(test_config)
    os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)

    raw_origins = app.config.get("CORS_ORIGINS", "*")
    origins = (
        "*"
        if raw_origins.strip() == "*"
        else [o.strip() for o in raw_origins.split(",") if o.strip()]
    )
    CORS(app, resources={r"/api/*": {"origins": origins}, r"/uploads/*": {"origins": origins}})
    db.init_app(app)
    JWTManager(app)
    mail.init_app(app)

    app.register_blueprint(auth_bp, url_prefix="/api/auth")
    app.register_blueprint(student_bp, url_prefix="/api/student")
    app.register_blueprint(company_bp, url_prefix="/api/company")
    app.register_blueprint(admin_bp, url_prefix="/api/admin")

    @app.route("/api/health", methods=["GET"])
    @app.route("/", methods=["GET"])
    def health_check():
        return jsonify({"status": "ok", "service": "interntrack-backend"}), 200

    @app.route("/api/uploads/<path:filename>", methods=["GET"])
    @app.route("/uploads/<path:filename>", methods=["GET"])
    def serve_upload(filename):
        return send_from_directory(app.config["UPLOAD_FOLDER"], filename)

    with app.app_context():
        db.create_all()
        try:
            seed_initial_data()
        except IntegrityError:
            db.session.rollback()

    return app
