import os
import json
import uuid
from datetime import datetime
from flask import Blueprint, request, jsonify, current_app
from flask_jwt_extended import jwt_required, get_jwt_identity
from werkzeug.utils import secure_filename
from app.models import (
    db, User, StudentProfile, Company, Internship,
    Application, ApplicationHistory, Interview, Offer, Notification
)
from app.services.ai_screener import calculate_resume_match
from app.services.email_service import notify_user

student_bp = Blueprint("student", __name__)

HistoryModel = ApplicationHistory


def safe_create(model_cls, **kwargs):
    valid_cols = {c.key for c in model_cls.__table__.columns}
    return model_cls(**{k: v for k, v in kwargs.items() if k in valid_cols})


def parse_json_list(raw):
    if not raw:
        return []
    if isinstance(raw, list):
        return raw
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return parsed
        return [str(parsed)] if parsed else []
    except Exception:
        return [s.strip() for s in str(raw).split(",") if s.strip()]


def _serialize_internship(intern):
    return {
        "id": intern.id,
        "title": intern.title,
        "description": intern.description,
        "is_paid": intern.is_paid,
        "stipend": intern.stipend,
        "duration": intern.duration,
        "work_mode": intern.work_mode,
        "eligibility": intern.eligibility,
        "required_skills": parse_json_list(intern.required_skills_json),
        "deadline": intern.deadline,
        "vacancies": intern.vacancies,
        "applicant_count": len(intern.applications),
        "hiring_stages": parse_json_list(intern.hiring_stages_json),
        "required_docs": parse_json_list(intern.required_docs_json),
        "instructions": intern.instructions,
    }


@student_bp.route("/companies", methods=["GET"])
def list_companies():
    search = (request.args.get("search") or request.args.get("q") or "").strip().lower()
    mode = (request.args.get("mode") or "").strip()
    paid = request.args.get("paid")

    companies = Company.query.filter_by(is_verified=True).all()
    results = []

    for comp in companies:
        internships = Internship.query.filter_by(company_id=comp.id).all()
        filtered_interns = []
        for intern in internships:
            if mode and intern.work_mode.lower() != mode.lower():
                continue
            if paid == "true" and not intern.is_paid:
                continue
            if paid == "false" and intern.is_paid:
                continue
            filtered_interns.append(_serialize_internship(intern))

        if search:
            comp_match = search in comp.name.lower() or search in (comp.description or "").lower()
            role_match = any(
                search in i["title"].lower()
                or any(search in sk.lower() for sk in i["required_skills"])
                for i in filtered_interns
            )
            if not (comp_match or role_match):
                continue

        if filtered_interns or not (mode or paid):
            results.append({
                "id": comp.id,
                "name": comp.name,
                "logo_url": comp.logo_url,
                "description": comp.description,
                "website": comp.website,
                "internships": filtered_interns,
            })

    return jsonify(results), 200

@student_bp.route("/companies/<int:company_id>", methods=["GET"])
def get_company_detail(company_id):
    comp = Company.query.get_or_404(company_id)
    internships = Internship.query.filter_by(company_id=comp.id).all()
    return jsonify({
        "id": comp.id,
        "name": comp.name,
        "logo_url": comp.logo_url,
        "description": comp.description,
        "website": comp.website,
        "internships": [_serialize_internship(intern) for intern in internships],
    }), 200


@student_bp.route("/internships/<int:internship_id>", methods=["GET"])
def get_internship(internship_id):
    intern = Internship.query.get_or_404(internship_id)
    comp = intern.company
    data = _serialize_internship(intern)
    data["company"] = {
        "id": comp.id,
        "name": comp.name,
        "logo_url": comp.logo_url,
        "description": comp.description,
        "website": comp.website,
    } if comp else None
    return jsonify(data), 200


@student_bp.route("/internships/<int:internship_id>/apply", methods=["POST"])
@jwt_required()
def apply_internship(internship_id):
    user_id = int(get_jwt_identity())
    user = User.query.get_or_404(user_id)
    internship = Internship.query.get_or_404(internship_id)
    prof = StudentProfile.query.filter_by(user_id=user.id).first()

    existing = Application.query.filter_by(
        student_id=user.id, internship_id=internship.id
    ).first()
    if existing:
        return jsonify({"error": "You have already applied for this internship"}), 400

    upload_dir = current_app.config["UPLOAD_FOLDER"]
    os.makedirs(upload_dir, exist_ok=True)
    resume_filename = getattr(prof, "resume_url", "") or ""
    saved_resume_abs = os.path.join(upload_dir, resume_filename) if resume_filename else ""

    if "resume" in request.files and request.files["resume"].filename:
        f = request.files["resume"]
        if not f.filename.lower().endswith(".pdf"):
            return jsonify({"error": "Only PDF resumes are accepted"}), 400
        safe_name = f"{uuid.uuid4().hex[:8]}_{secure_filename(f.filename)}"
        saved_resume_abs = os.path.join(upload_dir, safe_name)
        f.save(saved_resume_abs)
        resume_filename = safe_name

    if not resume_filename:
        return jsonify({"error": "Resume PDF upload is mandatory"}), 400

    form_data = request.form or (request.get_json(silent=True) or {})
    raw_answers = form_data.get("answers")
    answers_obj = {}
    if raw_answers:
        if isinstance(raw_answers, dict):
            answers_obj = raw_answers
        else:
            try:
                answers_obj = json.loads(raw_answers)
            except Exception:
                answers_obj = {"raw": str(raw_answers)}
    else:
        projects = form_data.get("projects", "")
        why_hire = form_data.get("cover_letter") or form_data.get("why_hire") or ""
        answers_obj = {"projects_and_achievements": projects, "why_hire_you": why_hire}

    req_skills_list = parse_json_list(internship.required_skills_json)
    req_skills = {s.lower() for s in req_skills_list}
    cand_skills_list = parse_json_list(getattr(prof, "skills_json", "[]") if prof else "[]")
    cand_skills = {s.strip().lower() for s in cand_skills_list if s.strip()}

    if req_skills:
        overlap = len(req_skills & cand_skills) / len(req_skills)
        skill_score = round(min(98.0, 72.0 + overlap * 26.0), 1)
    else:
        skill_score = 85.0

    pdf_score = 0.0
    if saved_resume_abs and os.path.exists(saved_resume_abs):
        pdf_score = calculate_resume_match(
            saved_resume_abs, internship.title, internship.description, req_skills_list
        )
    ai_score = round(max(skill_score, min(98.0, 50.0 + pdf_score * 0.5)), 1) if pdf_score > 0 else skill_score

    ref_id = f"INT-{datetime.utcnow().year}-{uuid.uuid4().hex[:4].upper()}"
    full_name = (prof.full_name if (prof and prof.full_name) else None) or user.email.split("@")[0]

    app_obj = safe_create(
        Application,
        reference_id=ref_id,
        student_id=user.id,
        internship_id=internship.id,
        resume_path=resume_filename,
        answers_json=json.dumps(answers_obj),
        ai_match_score=ai_score,
        status="Applied",
        applied_at=datetime.utcnow(),
    )
    db.session.add(app_obj)
    db.session.flush()

    db.session.add(safe_create(
        ApplicationHistory,
        application_id=app_obj.id,
        status="Applied",
        remarks="Application submitted by candidate.",
        updated_at=datetime.utcnow(),
    ))
    db.session.commit()

    comp_name = internship.company.name if internship.company else "Company"
    notify_user(
        user.id,
        user.email,
        f"Application Submitted — {comp_name}",
        (
            f"Hi {full_name},\n\n"
            f"Your application ({ref_id}) for {internship.title} at {comp_name} "
            f"has been submitted successfully."
        ),
    )

    return jsonify({
        "message": "Application submitted successfully",
        "reference_id": ref_id,
        "application_id": app_obj.id,
    }), 201


@student_bp.route("/applications", methods=["GET"])
@jwt_required()
def my_applications():
    user_id = int(get_jwt_identity())
    apps = Application.query.filter_by(student_id=user_id).order_by(Application.applied_at.desc()).all()

    output = []
    for a in apps:
        intern = a.internship
        comp = intern.company if intern else None
        rows = (
            ApplicationHistory.query.filter_by(application_id=a.id)
            .order_by(ApplicationHistory.updated_at.asc())
            .all()
        )
        history_items = [
            {
                "status": h.status,
                "remarks": h.remarks,
                "updated_at": h.updated_at.isoformat() if h.updated_at else "",
                "changed_at": h.updated_at.isoformat() if h.updated_at else "",
            }
            for h in rows
        ]

        sub_dt = a.applied_at
        role_title = intern.title if intern else ""
        output.append({
            "id": a.id,
            "reference_id": a.reference_id,
            "status": a.status,
            "ai_match_score": a.ai_match_score,
            "feedback": a.feedback or "",
            "hr_remarks": a.feedback or "",
            "resume_path": a.resume_path,
            "applied_at": sub_dt.isoformat() if sub_dt else "",
            "submitted_at": sub_dt.isoformat() if sub_dt else "",
            "role": role_title,
            "internship_title": role_title,
            "stipend": intern.stipend if intern else "",
            "duration": intern.duration if intern else "",
            "work_mode": intern.work_mode if intern else "",
            "company_name": comp.name if comp else "",
            "company_logo": comp.logo_url if comp else "",
            "history": history_items,
        })

    return jsonify(output), 200


@student_bp.route("/applications/<int:app_id>/withdraw", methods=["POST"])
@jwt_required()
def withdraw_application(app_id):
    user_id = int(get_jwt_identity())
    app_obj = Application.query.get_or_404(app_id)
    if app_obj.student_id != user_id:
        return jsonify({"error": "Unauthorized"}), 403
    if app_obj.status in ("Selected", "Rejected", "Withdrawn", "Offer Accepted"):
        return jsonify({"error": f"Cannot withdraw application in '{app_obj.status}' state"}), 400

    app_obj.status = "Withdrawn"
    db.session.add(ApplicationHistory(
        application_id=app_obj.id,
        status="Withdrawn",
        remarks="Application withdrawn by candidate.",
        updated_at=datetime.utcnow(),
    ))
    db.session.commit()
    return jsonify({"message": "Application withdrawn", "status": "Withdrawn"}), 200


@student_bp.route("/interviews", methods=["GET"])
@jwt_required()
def my_interviews():
    user_id = int(get_jwt_identity())
    apps = Application.query.filter_by(student_id=user_id).all()
    app_ids = [a.id for a in apps]

    interviews = Interview.query.filter(Interview.application_id.in_(app_ids)).all() if app_ids else []
    results = []
    for iv in interviews:
        app_obj = Application.query.get(iv.application_id)
        intern = app_obj.internship if app_obj else None
        comp = intern.company if intern else None
        role_title = intern.title if intern else ""
        results.append({
            "id": iv.id,
            "application_id": iv.application_id,
            "reference_id": app_obj.reference_id if app_obj else "",
            "company_name": comp.name if comp else "",
            "company_logo": comp.logo_url if comp else "",
            "role": role_title,
            "internship_title": role_title,
            "round_name": iv.round_name,
            "scheduled_at": iv.scheduled_at,
            "meeting_link_or_venue": iv.meeting_link_or_venue,
            "instructions": iv.instructions,
            "status": iv.status,
        })

    return jsonify(results), 200


@student_bp.route("/offers", methods=["GET"])
@jwt_required()
def my_offers():
    user_id = int(get_jwt_identity())
    apps = Application.query.filter_by(student_id=user_id).all()
    app_ids = [a.id for a in apps]

    offers = Offer.query.filter(Offer.application_id.in_(app_ids)).all() if app_ids else []
    results = []
    today = datetime.utcnow().date()
    dirty = False

    for of in offers:
        current_status = of.status or "Offer Received"
        if current_status == "Offer Received" and of.acceptance_deadline:
            try:
                deadline_dt = datetime.strptime(str(of.acceptance_deadline)[:10], "%Y-%m-%d").date()
                if today > deadline_dt:
                    of.status = "Offer Expired"
                    current_status = "Offer Expired"
                    dirty = True
            except ValueError:
                pass

        app_obj = Application.query.get(of.application_id)
        intern = app_obj.internship if app_obj else None
        comp = intern.company if intern else None
        role_title = intern.title if intern else ""
        docs = (
            parse_json_list(of.joining_docs_json)
            or (parse_json_list(intern.required_docs_json) if intern else [])
            or ["College ID Card", "Government ID Proof", "Updated Resume"]
        )
        results.append({
            "id": of.id,
            "application_id": of.application_id,
            "reference_id": app_obj.reference_id if app_obj else "",
            "company_name": comp.name if comp else "",
            "company_logo": comp.logo_url if comp else "",
            "role": role_title,
            "internship_title": role_title,
            "stipend": of.stipend,
            "duration": of.duration,
            "acceptance_deadline": of.acceptance_deadline,
            "joining_date": of.joining_date,
            "joining_instructions": of.joining_instructions,
            "joining_docs": docs,
            "offer_letter_url": of.offer_letter_url or "",
            "status": current_status,
            "decision": current_status,
        })

    if dirty:
        db.session.commit()

    return jsonify(results), 200


@student_bp.route("/offers/<int:offer_id>/respond", methods=["POST"])
@jwt_required()
def respond_offer(offer_id):
    user_id = int(get_jwt_identity())
    offer = Offer.query.get_or_404(offer_id)
    app_obj = Application.query.get_or_404(offer.application_id)
    if app_obj.student_id != user_id:
        return jsonify({"error": "Unauthorized"}), 403

    data = request.get_json(silent=True) or {}
    raw_decision = (data.get("decision") or data.get("action") or "accept").strip().lower()
    is_accepted = raw_decision in ("accept", "accepted")

    if is_accepted and offer.acceptance_deadline:
        try:
            deadline_dt = datetime.strptime(str(offer.acceptance_deadline)[:10], "%Y-%m-%d").date()
            if datetime.utcnow().date() > deadline_dt:
                offer.status = "Offer Expired"
                db.session.add(ApplicationHistory(
                    application_id=app_obj.id,
                    status="Offer Expired",
                    remarks=f"Offer lapsed after acceptance deadline ({offer.acceptance_deadline}).",
                    updated_at=datetime.utcnow(),
                ))
                db.session.commit()
                return jsonify({
                    "error": f"Offer acceptance deadline ({offer.acceptance_deadline}) has passed."
                }), 400
        except ValueError:
            pass

    status_label = "Offer Accepted" if is_accepted else "Offer Declined"
    offer.status = status_label
    app_obj.status = status_label

    db.session.add(ApplicationHistory(
        application_id=app_obj.id,
        status=status_label,
        remarks=f"Candidate {'accepted' if is_accepted else 'declined'} the offer.",
        updated_at=datetime.utcnow(),
    ))

    db.session.commit()
    return jsonify({"message": status_label, "status": status_label}), 200


@student_bp.route("/notifications", methods=["GET"])
@jwt_required()
def get_notifications():
    user_id = int(get_jwt_identity())
    notifs = Notification.query.filter_by(user_id=user_id).order_by(Notification.created_at.desc()).all()
    return jsonify([
        {
            "id": n.id,
            "title": n.title,
            "message": n.message,
            "is_read": n.is_read,
            "created_at": n.created_at.isoformat() if n.created_at else "",
        }
        for n in notifs
    ]), 200


@student_bp.route("/notifications/<int:notif_id>/read", methods=["POST"])
@jwt_required()
def mark_single_notification_read(notif_id):
    user_id = int(get_jwt_identity())
    notif = Notification.query.filter_by(id=notif_id, user_id=user_id).first_or_404()
    notif.is_read = True
    db.session.commit()
    return jsonify({"message": "Marked as read"}), 200


@student_bp.route("/notifications/read", methods=["POST"])
@jwt_required()
def mark_notifications_read():
    user_id = int(get_jwt_identity())
    Notification.query.filter_by(user_id=user_id, is_read=False).update({"is_read": True})
    db.session.commit()
    return jsonify({"message": "Marked as read"}), 200