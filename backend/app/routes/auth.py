import json
import random
from datetime import datetime, timedelta
import bcrypt
from flask import Blueprint, request, jsonify
from flask_jwt_extended import create_access_token, jwt_required, get_jwt_identity
from app.models import db, User, StudentProfile
from app.services.email_service import notify_user, send_email

auth_bp = Blueprint("auth", __name__)


def generate_otp():
    return f"{random.randint(100000, 999999)}"


def _parse_skills(raw):
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(s).strip() for s in raw if str(s).strip()]
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [str(s).strip() for s in parsed if str(s).strip()]
    except Exception:
        pass
    return [s.strip() for s in str(raw).split(",") if s.strip()]


def _serialize_skills(raw):
    return json.dumps(_parse_skills(raw))


@auth_bp.route("/register", methods=["POST"])
def register():
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""
    role = (data.get("role") or "student").strip().lower()

    if role not in ("student", "hr"):
        return jsonify({"error": "Invalid role. Allowed roles: student, hr"}), 400

    if not email or not password:
        return jsonify({"error": "Email and password are required"}), 400

    existing = User.query.filter_by(email=email).first()
    if existing and existing.is_verified:
        return jsonify({"error": "Email already registered"}), 400

    pw_hash = bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")
    otp = generate_otp()
    expiry = datetime.utcnow() + timedelta(minutes=10)

    if existing:
        user = existing
        user.password_hash = pw_hash
        user.role = role
        user.otp_code = otp
        user.otp_expiry = expiry
    else:
        user = User(
            email=email,
            password_hash=pw_hash,
            role=role,
            is_verified=False,
            otp_code=otp,
            otp_expiry=expiry,
        )
        db.session.add(user)
        db.session.flush()

    if role == "student":
        prof = StudentProfile.query.filter_by(user_id=user.id).first()
        if not prof:
            prof = StudentProfile(
                user_id=user.id,
                full_name=data.get("full_name", "Student"),
                phone=data.get("phone", ""),
                college=data.get("college", ""),
                branch=data.get("branch", ""),
                year=data.get("year", ""),
                skills_json=_serialize_skills(data.get("skills", [])),
            )
            db.session.add(prof)
        else:
            prof.full_name = data.get("full_name", prof.full_name)
            prof.phone = data.get("phone", prof.phone)
            prof.college = data.get("college", prof.college)
            prof.branch = data.get("branch", prof.branch)
            prof.year = data.get("year", prof.year)
            if "skills" in data:
                prof.skills_json = _serialize_skills(data.get("skills"))

    db.session.commit()

    send_email(
        email,
        "InternTrack - Verify Your Account",
        f"Hello {data.get('full_name', '')},\n\nYour InternTrack verification OTP code is: {otp}\nThis code is valid for 10 minutes.",
    )

    return jsonify({"message": "OTP sent to email", "email": email}), 201


@auth_bp.route("/verify-otp", methods=["POST"])
def verify_otp():
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    otp = (data.get("otp") or "").strip()

    user = User.query.filter_by(email=email).first()
    if (
        not user
        or not user.otp_code
        or user.otp_code != otp
        or not user.otp_expiry
        or datetime.utcnow() > user.otp_expiry
    ):
        return jsonify({"error": "Invalid or expired OTP"}), 400

    user.is_verified = True
    user.otp_code = None
    user.otp_expiry = None
    db.session.commit()
    return jsonify({"message": "Email verified successfully. You can now log in."}), 200


@auth_bp.route("/login", methods=["POST"])
def login():
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""

    if not email or not password:
        return jsonify({"error": "Email and password are required"}), 400

    user = User.query.filter_by(email=email).first()
    if not user or not bcrypt.checkpw(password.encode("utf-8"), user.password_hash.encode("utf-8")):
        return jsonify({"error": "Invalid email or password"}), 401

    if not user.is_verified:
        return jsonify({"error": "Please verify your email via OTP first", "needs_verification": True}), 403

    token = create_access_token(identity=str(user.id), additional_claims={"role": user.role})
    return jsonify({
        "access_token": token,
        "user": {"id": user.id, "email": user.email, "role": user.role}
    }), 200


@auth_bp.route("/forgot-password", methods=["POST"])
def forgot_password():
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    user = User.query.filter_by(email=email).first() if email else None
    if user:
        otp = generate_otp()
        user.otp_code = otp
        user.otp_expiry = datetime.utcnow() + timedelta(minutes=10)
        db.session.commit()
        notify_user(user.id, email, "InternTrack - Password Reset OTP", f"Your password reset OTP is: {otp}")
    return jsonify({"message": "If the email exists, a reset OTP has been sent."}), 200


@auth_bp.route("/reset-password", methods=["POST"])
def reset_password():
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    otp = (data.get("otp") or "").strip()
    new_password = data.get("new_password") or ""

    if not email or not otp or not new_password:
        return jsonify({"error": "Email, OTP, and new password are required"}), 400

    user = User.query.filter_by(email=email).first()
    if (
        not user
        or not user.otp_code
        or user.otp_code != otp
        or not user.otp_expiry
        or datetime.utcnow() > user.otp_expiry
    ):
        return jsonify({"error": "Invalid or expired OTP"}), 400

    user.password_hash = bcrypt.hashpw(new_password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")
    user.otp_code = None
    user.otp_expiry = None
    db.session.commit()
    return jsonify({"message": "Password reset successful."}), 200


@auth_bp.route("/profile", methods=["GET", "PUT"])
@jwt_required()
def profile():
    user_id = int(get_jwt_identity())
    user = User.query.get_or_404(user_id)
    prof = StudentProfile.query.filter_by(user_id=user.id).first()

    if request.method == "PUT":
        data = request.get_json(silent=True) or {}
        if not prof:
            prof = StudentProfile(user_id=user.id, full_name=data.get("full_name") or user.email.split("@")[0])
            db.session.add(prof)
        for field in ["full_name", "phone", "college", "branch", "year"]:
            if field in data:
                setattr(prof, field, data[field] or "")
        if "skills" in data:
            prof.skills_json = _serialize_skills(data["skills"])
        db.session.commit()

    skills_list = _parse_skills(getattr(prof, "skills_json", "[]") if prof else "[]")

    profile_dict = {
        "full_name": getattr(prof, "full_name", "") if prof else "",
        "phone": getattr(prof, "phone", "") if prof else "",
        "college": getattr(prof, "college", "") if prof else "",
        "branch": getattr(prof, "branch", "") if prof else "",
        "year": getattr(prof, "year", "") if prof else "",
        "skills": skills_list,
        "resume_url": getattr(prof, "resume_url", "") or "" if prof else "",
    }

    return jsonify({
        "id": user.id,
        "email": user.email,
        "role": user.role,
        **profile_dict,
        "profile": profile_dict,
    }), 200