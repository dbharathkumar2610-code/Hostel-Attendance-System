"""Main Flask application for Always-On Camera & SQLite Hostel Attendance System."""
import json
import os
import queue
import socket
import threading
import time
import uuid
from datetime import date, datetime, time as dt_time
from typing import List, Optional, Tuple

from flask import (
    Flask,
    Response,
    current_app,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    stream_with_context,
    url_for,
)
from sqlalchemy.exc import IntegrityError
from werkzeug.middleware.proxy_fix import ProxyFix

from config import Config
from database import create_sqlite_backup, init_database, log_activity, log_hardware
from face_engine import (
    analyze_all_faces,
    decode_base64_image,
    decode_image_bytes,
    deserialize_embedding,
    match_face_against_registry,
    serialize_embedding,
)
from models import (
    ActivityLog,
    Attendance,
    FaceRegistration,
    HardwareLog,
    Mentor,
    Notification,
    ReminderSetting,
    Student,
    User,
    db,
    local_now,
)
from security import (
    current_user_id,
    current_user_role,
    decrypt_bytes,
    encrypt_bytes,
    hash_password,
    issue_tab_token,
    login_required,
    role_required,
    verify_password,
)


def create_app(config_overrides: Optional[dict] = None) -> Flask:
    """Application factory so tests and production servers share identical setup."""
    app = Flask(__name__)
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)
    app.config.from_object(Config)
    if config_overrides:
        app.config.update(config_overrides)
        if "DB_PATH" in config_overrides and "SQLALCHEMY_DATABASE_URI" not in config_overrides:
            app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{config_overrides['DB_PATH']}"

    db.init_app(app)
    init_database(app)
    app.extensions["esp32_signal"] = {
        "state": "idle",
        "seq": 0,
        "updated_at": 0.0,
        "last_motion_log": 0.0,
    }
    app.extensions["live_present"] = {
        "seq": 0,
        "by_student": {},
        "cooldown": {},
    }
    app.extensions["realtime_hub"] = {
        "lock": threading.Lock(),
        "subscribers": [],
    }
    _register_routes(app)
    return app


def _publish_realtime_event(
    event_type: str = "notify", target_roles=None, app_obj: Optional[Flask] = None
) -> None:
    """Wake connected SSE browser tabs immediately so Student/Mentor/Admin pop-outs have zero polling delay."""
    target_app = app_obj
    if target_app is None:
        try:
            target_app = current_app._get_current_object()
        except RuntimeError:
            return
    hub = target_app.extensions.get("realtime_hub")
    if not hub:
        return
    roles_set = set(target_roles) if target_roles else None
    msg_json = json.dumps({"event": event_type, "at": local_now().isoformat()})
    with hub["lock"]:
        alive = []
        for sub_q, sub_role in hub["subscribers"]:
            if roles_set is None or sub_role in roles_set:
                try:
                    sub_q.put_nowait(msg_json)
                except queue.Full:
                    pass
            alive.append((sub_q, sub_role))
        hub["subscribers"] = alive


def _record_live_present_popup(
    app: Flask, student: Student, attendance_row: Attendance, created_now: bool
) -> bool:
    """Record a transient live camera verification event so Student tabs pop out even on re-scans (30s cooldown)."""
    lp = app.extensions.setdefault("live_present", {"seq": 0, "by_student": {}, "cooldown": {}})
    now_m = time.monotonic()
    cooldown = lp["cooldown"]
    if created_now:
        cooldown[student.id] = now_m
        lp["seq"] += 1
        lp["by_student"][student.id] = {
            "seq": lp["seq"],
            "student_id": student.id,
            "student_code": student.student_id,
            "name": student.name,
            "has_db_notif": True,
        }
        _publish_realtime_event("notify", target_roles={"student"}, app_obj=app)
        return True

    last_m = cooldown.get(student.id)
    if last_m is None or (now_m - last_m) >= 30.0:
        cooldown[student.id] = now_m
        lp["seq"] += 1
        now_dt = local_now()
        att_time_str = attendance_row.attendance_time.strftime("%H:%M:%S")
        lp["by_student"][student.id] = {
            "seq": lp["seq"],
            "id": f"live-{lp['seq']}",
            "student_id": student.id,
            "student_code": student.student_id,
            "name": student.name,
            "recipient": f"{student.name} ({student.student_id})",
            "recipient_role": "student",
            "channel": "camera_checkin",
            "message": (
                f"You are Present! {student.name} ({student.student_id}) — verified on Live Camera at "
                f"{now_dt.strftime('%H:%M:%S')} (Present today since {att_time_str})."
            ),
            "timestamp": now_dt.isoformat(),
            "delivery_status": "Delivered",
            "has_db_notif": False,
        }
        _publish_realtime_event("notify", target_roles={"student"}, app_obj=app)
        return True
    return False


def _set_esp32_signal(app: Flask, state: str) -> None:
    sig = app.extensions.setdefault(
        "esp32_signal", {"state": "idle", "seq": 0, "updated_at": 0.0, "last_motion_log": 0.0}
    )
    sig["state"] = state
    sig["seq"] += 1
    sig["updated_at"] = time.monotonic()


def _valid_esp32_key(app: Flask) -> bool:
    expected = app.config.get("ESP32_DEVICE_KEY", "")
    provided = request.headers.get("X-ESP32-Key") or request.args.get("key") or ""
    return bool(expected) and provided == expected


def _get_current_user() -> Optional[User]:
    uid = current_user_id()
    if not uid:
        return None
    return db.session.get(User, int(uid))


def _get_default_settings() -> ReminderSetting:
    setting = ReminderSetting.query.filter_by(setting_name="default").first()
    if setting is None:
        setting = ReminderSetting(setting_name="default")
        db.session.add(setting)
        db.session.commit()
    return setting


def _extract_image_from_request():
    """Extract an OpenCV BGR image from multipart 'frame'/'photo'/'image' or JSON base64."""
    for field in ("frame", "photo", "image"):
        if field in request.files:
            file_storage = request.files[field]
            return decode_image_bytes(file_storage.read())

    data = request.get_json(silent=True) or {}
    raw_b64 = data.get("image") or data.get("frame")
    if raw_b64:
        return decode_base64_image(raw_b64)
    return None


def _scoped_students_query(user: User):
    """Return SQLAlchemy Student query filtered strictly by the user's role."""
    if user.role == "admin":
        return Student.query.order_by(Student.student_id.asc())
    if user.role == "mentor":
        mentor = Mentor.query.filter_by(user_id=user.id).first()
        if not mentor:
            return Student.query.filter(db.text("1=0"))
        return Student.query.filter_by(mentor_id=mentor.id).order_by(Student.student_id.asc())
    # student role
    return Student.query.filter_by(user_id=user.id)


def _notifications_query_for_user(user: User):
    """Return SQLAlchemy Notification query strictly isolated to messages intended for this role/user."""
    if user.role == "admin":
        return Notification.query.filter(Notification.recipient_role.in_(["admin", "broadcast"]))
    if user.role == "mentor":
        return Notification.query.filter(
            (Notification.recipient_role == "broadcast")
            | (
                (Notification.recipient_role == "mentor")
                & (Notification.recipient_user_id == user.id)
            )
        )
    student = user.student_profile
    stu_match = Notification.recipient_user_id == user.id
    if student:
        stu_match = stu_match | (Notification.student_id == student.id)
    return Notification.query.filter(
        (Notification.recipient_role == "broadcast")
        | ((Notification.recipient_role == "student") & stu_match)
    )


def _can_access_notification(user: User, notif: Notification) -> bool:
    """Return True only when notif targets this user's role and identity (or is broadcast)."""
    if notif.recipient_role == "broadcast":
        return True
    if user.role == "admin":
        return notif.recipient_role == "admin"
    if user.role == "mentor":
        return notif.recipient_role == "mentor" and notif.recipient_user_id == user.id
    if user.role == "student":
        stu = user.student_profile
        return notif.recipient_role == "student" and (
            notif.recipient_user_id == user.id or (stu is not None and notif.student_id == stu.id)
        )
    return False


def _scoped_attendance_query(user: User):
    """Return SQLAlchemy Attendance query filtered strictly by the user's role."""
    base = Attendance.query.join(Student, Attendance.student_id == Student.id)
    if user.role == "admin":
        return base
    if user.role == "mentor":
        mentor = Mentor.query.filter_by(user_id=user.id).first()
        if not mentor:
            return base.filter(db.text("1=0"))
        return base.filter(Student.mentor_id == mentor.id)
    student = Student.query.filter_by(user_id=user.id).first()
    if not student:
        return base.filter(db.text("1=0"))
    return base.filter(Attendance.student_id == student.id)


def _create_student_present_notification(student: Student, att_date: date, att_time_str: str, source: str, timestamp: datetime) -> None:
    """Persist a student-only 'You are Present!' notification so it pops out in that student's tab."""
    stu_notif = Notification(
        recipient_user_id=student.user_id,
        student_id=student.id,
        recipient=f"{student.name} ({student.student_id})",
        recipient_role="student",
        channel="camera_checkin" if source == "auto_camera" else "attendance_system",
        message=(
            f"You are Present! {student.name} ({student.student_id}) — hostel attendance marked at "
            f"{att_time_str} on {att_date}."
        ),
        timestamp=timestamp,
        delivery_status="Delivered",
        is_demo=False,
    )
    db.session.add(stu_notif)


def _mark_student_attendance(student: Student, confidence: float, source: str = "auto_camera") -> Tuple[Attendance, bool]:
    """
    Create today's attendance record for student if not already marked.
    Returns (attendance_row, newly_created_bool).
    """
    now = local_now()
    today = now.date()
    existing = Attendance.query.filter_by(student_id=student.id, attendance_date=today).first()
    if existing:
        return existing, False

    record = Attendance(
        student_id=student.id,
        attendance_date=today,
        attendance_time=now.time().replace(microsecond=0),
        recorded_at=now,
        status="Present",
        recognition_confidence=confidence,
        source=source,
    )
    db.session.add(record)
    try:
        db.session.flush()
    except IntegrityError:
        db.session.rollback()
        existing = Attendance.query.filter_by(student_id=student.id, attendance_date=today).first()
        return existing, False

    att_time_str = record.attendance_time.strftime("%H:%M:%S")
    _create_student_present_notification(student, today, att_time_str, source, now)

    log_activity(
        action="AUTO_ATTENDANCE",
        details=(
            f"Automatic face attendance marked for {student.student_id} ({student.name}) "
            f"at {att_time_str} (confidence={confidence:.3f})"
        ),
        user=_get_current_user(),
        commit=False,
    )
    db.session.commit()
    return record, True


def _register_routes(app: Flask) -> None:
    # ------------------------------------------------------------------
    # Pages & Health
    # ------------------------------------------------------------------
    @app.after_request
    def _disable_browser_cache(response):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        return response

    @app.route("/")
    def index():
        if session.get("user_id"):
            return redirect(url_for("dashboard_page"))
        return redirect(url_for("login_page"))

    @app.route("/login")
    def login_page():
        return render_template("login.html")

    @app.route("/dashboard")
    @login_required
    def dashboard_page():
        user = _get_current_user()
        if not user or not user.is_active:
            session.clear()
            return redirect(url_for("login_page"))
        tab_token = (request.args.get("tab_token") or "").strip() or issue_tab_token(
            user.id, user.username, user.role
        )
        return render_template("dashboard.html", user=user.to_dict(), tab_token=tab_token)

    @app.route("/api/health")
    def api_health():
        return jsonify(
            {
                "ok": True,
                "status": "ready",
                "database": "sqlite",
                "timestamp": local_now().isoformat(),
            }
        )

    # ------------------------------------------------------------------
    # Authentication (DB-backed)
    # ------------------------------------------------------------------
    @app.route("/api/auth/login", methods=["POST"])
    def api_login():
        data = request.get_json(silent=True) or {}
        username = (data.get("username") or "").strip()
        password = data.get("password") or ""

        if not username or not password:
            return jsonify({"ok": False, "error": "Username and password are required"}), 400

        user = User.query.filter_by(username=username).first()
        if not user and username == "student1" and password == "student123":
            # Restore seeded student1 portal account automatically if its Student row was previously deleted
            first_mentor = Mentor.query.order_by(Mentor.id.asc()).first()
            stu_code = "STU-1001" if not Student.query.filter_by(student_id="STU-1001").first() else f"STU-{uuid.uuid4().hex[:4].upper()}"
            user = User(
                username="student1",
                email="student1@hostel.local",
                full_name="Aarav Sharma",
                password_hash=hash_password("student123"),
                role="student",
            )
            db.session.add(user)
            db.session.flush()
            db.session.add(
                Student(
                    user_id=user.id,
                    student_id=stu_code,
                    name="Aarav Sharma",
                    department="Computer Science",
                    room_number="B-204",
                    phone="+91-9876543211",
                    mentor_id=first_mentor.id if first_mentor else None,
                )
            )
            db.session.commit()
        if not user or not user.is_active or not verify_password(user.password_hash, password):
            log_activity(
                action="LOGIN_FAILED",
                details=f"Failed login attempt for username '{username}'",
                username=username,
            )
            return jsonify({"ok": False, "error": "Invalid username or password"}), 401

        user.last_login_at = local_now()
        session.clear()
        session["user_id"] = user.id
        session["username"] = user.username
        session["role"] = user.role
        session["full_name"] = user.full_name
        tab_token = issue_tab_token(user.id, user.username, user.role)

        log_activity(action="LOGIN", details=f"User '{user.username}' ({user.role}) logged in", user=user)
        return jsonify({"ok": True, "user": user.to_dict(), "tab_token": tab_token})

    @app.route("/api/auth/logout", methods=["POST"])
    @login_required
    def api_logout():
        user = _get_current_user()
        if user:
            log_activity(action="LOGOUT", details=f"User '{user.username}' logged out", user=user)
        if not request.headers.get("X-Tab-Token") or session.get("user_id") == (user.id if user else None):
            session.clear()
        return jsonify({"ok": True})

    @app.route("/api/auth/me")
    @login_required
    def api_me():
        user = _get_current_user()
        if not user:
            session.clear()
            return jsonify({"ok": False, "error": "Session expired"}), 401
        payload = {"ok": True, "user": user.to_dict()}
        if user.role == "student" and user.student_profile:
            payload["student"] = user.student_profile.to_dict()
        elif user.role == "mentor" and user.mentor_profile:
            payload["mentor"] = user.mentor_profile.to_dict()
        return jsonify(payload)

    # ------------------------------------------------------------------
    # Dashboard Summary (Role-scoped, DB-backed)
    # ------------------------------------------------------------------
    @app.route("/api/dashboard/summary")
    @login_required
    def api_dashboard_summary():
        user = _get_current_user()
        today = local_now().date()
        students = _scoped_students_query(user).all()
        student_ids = [s.id for s in students]

        present_today = 0
        if student_ids:
            present_today = Attendance.query.filter(
                Attendance.student_id.in_(student_ids),
                Attendance.attendance_date == today,
                Attendance.status == "Present",
            ).count()

        total_students = len(students)
        absent_today = max(0, total_students - present_today)

        settings = _get_default_settings()
        total_tracked_days = (
            db.session.query(Attendance.attendance_date).distinct().count()
        )
        summary = {
            "ok": True,
            "role": user.role,
            "today": today.isoformat(),
            "total_students": total_students,
            "present_today": present_today,
            "absent_today": absent_today,
            "schedule": {
                "reminder_time": settings.reminder_time,
                "cutoff_time": settings.cutoff_time,
                "interval_minutes": settings.interval_minutes,
                "auto_notify_absent": settings.auto_notify_absent,
            },
        }

        if user.role == "admin":
            reg_faces_cnt = (
                db.session.query(FaceRegistration.student_id)
                .filter_by(is_active=True)
                .distinct()
                .count()
            )
            summary["registered_faces"] = reg_faces_cnt
            summary["student_breakdown"] = {
                "present_today": present_today,
                "absent_today": absent_today,
                "face_registered": reg_faces_cnt,
                "face_pending": max(0, total_students - reg_faces_cnt),
            }
            summary["total_mentors"] = Mentor.query.count()
            a_notifs = _notifications_query_for_user(user)
            summary["notifications_count"] = a_notifs.count()
            summary["unread_notifications"] = a_notifs.filter(
                Notification.delivery_status != "Acknowledged"
            ).count()
            summary["camera_auto_resume"] = settings.camera_auto_resume
            summary["camera_maintenance_stopped"] = settings.camera_maintenance_stopped
            last_cam = (
                HardwareLog.query.filter_by(device_type="Camera")
                .order_by(HardwareLog.timestamp.desc(), HardwareLog.id.desc())
                .first()
            )
            last_esp = (
                HardwareLog.query.filter_by(device_type="ESP32")
                .order_by(HardwareLog.timestamp.desc(), HardwareLog.id.desc())
                .first()
            )
            summary["last_camera_log"] = last_cam.to_dict() if last_cam else None
            summary["last_esp32_log"] = last_esp.to_dict() if last_esp else None
        elif user.role == "mentor":
            summary["mentor"] = user.mentor_profile.to_dict() if user.mentor_profile else None
            summary["attendance_rate"] = (
                round((present_today / total_students) * 100, 1) if total_students else 0.0
            )
            m_notifs = _notifications_query_for_user(user)
            summary["notifications_count"] = m_notifs.count()
            summary["unread_notifications"] = m_notifs.filter(
                Notification.delivery_status != "Acknowledged"
            ).count()
        else:
            student = students[0] if students else None
            summary["student"] = student.to_dict() if student else None
            summary["mentor"] = student.mentor.to_dict() if student and student.mentor else None
            days_present = (
                Attendance.query.filter_by(student_id=student.id, status="Present").count()
                if student
                else 0
            )
            days_late = (
                Attendance.query.filter_by(student_id=student.id, status="Late").count()
                if student
                else 0
            )
            explicit_absent = (
                Attendance.query.filter_by(student_id=student.id, status="Absent").count()
                if student
                else 0
            )
            missed_days = max(0, total_tracked_days - (days_present + days_late + explicit_absent))
            days_absent = explicit_absent + missed_days
            summary["attendance_breakdown"] = {
                "present_days": days_present,
                "late_days": days_late,
                "absent_days": days_absent,
                "total_tracked_days": max(total_tracked_days, days_present + days_late + days_absent),
            }
            summary["user_email"] = user.email
            summary["username"] = user.username
            today_rec = (
                Attendance.query.filter_by(student_id=student.id, attendance_date=today).first()
                if student
                else None
            )
            last_rec = (
                Attendance.query.filter_by(student_id=student.id)
                .order_by(Attendance.attendance_date.desc(), Attendance.attendance_time.desc())
                .first()
                if student
                else None
            )
            s_notifs = _notifications_query_for_user(user).order_by(
                Notification.timestamp.desc(), Notification.id.desc()
            )
            latest_n = s_notifs.first()
            summary["total_days_present"] = days_present
            summary["attendance_rate"] = (
                round((days_present / max(1, total_tracked_days)) * 100, 1)
                if student and total_tracked_days > 0
                else (100.0 if days_present > 0 else 0.0)
            )
            summary["today_time"] = (
                today_rec.attendance_time.strftime("%H:%M:%S") if today_rec else None
            )
            summary["last_attendance"] = last_rec.to_dict() if last_rec else None
            summary["notifications_count"] = s_notifs.count()
            summary["unread_notifications"] = s_notifs.filter(
                Notification.delivery_status != "Acknowledged"
            ).count()
            summary["latest_notification"] = latest_n.to_dict() if latest_n else None

        return jsonify(summary)

    # ------------------------------------------------------------------
    # Always-On Camera & Automatic Face Recognition (Admin Operator Only)
    # ------------------------------------------------------------------
    @app.route("/api/camera/status")
    @role_required("admin")
    def api_camera_status():
        settings = _get_default_settings()
        today = local_now().date()
        recent_attendance = (
            Attendance.query.filter_by(attendance_date=today)
            .order_by(Attendance.recorded_at.desc(), Attendance.id.desc())
            .limit(10)
            .all()
        )
        last_cam = (
            HardwareLog.query.filter_by(device_type="Camera")
            .order_by(HardwareLog.timestamp.desc(), HardwareLog.id.desc())
            .first()
        )
        registered_students_count = (
            db.session.query(FaceRegistration.student_id)
            .filter_by(is_active=True)
            .distinct()
            .count()
        )
        return jsonify(
            {
                "ok": True,
                "camera_authorized": settings.camera_auto_resume,
                "camera_auto_resume": settings.camera_auto_resume,
                "camera_maintenance_stopped": settings.camera_maintenance_stopped,
                "registered_face_students": registered_students_count,
                "last_hardware_log": last_cam.to_dict() if last_cam else None,
                "recent_today": [r.to_dict() for r in recent_attendance],
            }
        )

    @app.route("/api/camera/authorize", methods=["POST"])
    @role_required("admin")
    def api_camera_authorize():
        user = _get_current_user()
        data = request.get_json(silent=True) or {}
        authorized = bool(data.get("authorized", True))
        device_name = (data.get("device_name") or "Primary Attendance Camera").strip()

        settings = _get_default_settings()
        settings.camera_auto_resume = authorized
        settings.camera_maintenance_stopped = not authorized
        settings.camera_authorized_by_user_id = user.id if authorized else None
        db.session.commit()

        log_hardware(
            device_type="Camera",
            device_name=device_name,
            status="Connected" if authorized else "Revoked",
            details=(
                f"Operator {user.username} authorized always-on camera monitoring (auto-resume enabled)."
                if authorized
                else f"Operator {user.username} revoked camera auto-resume authorization."
            ),
            user_id=user.id,
        )
        log_activity(
            action="CAMERA_AUTHORIZED" if authorized else "CAMERA_REVOKED",
            details=f"Camera monitoring authorization set to {authorized} ({device_name})",
            user=user,
        )
        return jsonify({"ok": True, "settings": settings.to_dict()})

    @app.route("/api/camera/control", methods=["POST"])
    @role_required("admin")
    def api_camera_control():
        user = _get_current_user()
        data = request.get_json(silent=True) or {}
        action = (data.get("action") or "").strip().lower()
        device_name = (data.get("device_name") or "Primary Attendance Camera").strip()

        if action not in ("start", "stop"):
            return jsonify({"ok": False, "error": "Action must be 'start' or 'stop'"}), 400

        settings = _get_default_settings()
        if action == "stop":
            settings.camera_maintenance_stopped = True
            db.session.commit()
            log_hardware(
                device_type="Camera",
                device_name=device_name,
                status="Maintenance_Stopped",
                details=f"Camera monitoring stopped for maintenance by {user.username}.",
                user_id=user.id,
            )
            log_activity(
                action="CAMERA_STOP",
                details=f"Admin {user.username} stopped camera monitoring for maintenance.",
                user=user,
            )
        else:
            settings.camera_maintenance_stopped = False
            settings.camera_auto_resume = True
            settings.camera_authorized_by_user_id = user.id
            app.extensions.setdefault("live_present", {"seq": 0, "by_student": {}, "cooldown": {}})["cooldown"] = {}
            db.session.commit()
            log_hardware(
                device_type="Camera",
                device_name=device_name,
                status="Connected",
                details=f"Camera monitoring started/resumed by {user.username}.",
                user_id=user.id,
            )
            log_activity(
                action="CAMERA_START",
                details=f"Admin {user.username} started/resumed always-on camera monitoring.",
                user=user,
            )

        return jsonify({"ok": True, "action": action, "settings": settings.to_dict()})

    @app.route("/api/camera/hardware-event", methods=["POST"])
    @role_required("admin")
    def api_camera_hardware_event():
        user = _get_current_user()
        data = request.get_json(silent=True) or {}
        status = (data.get("status") or "Error").strip()
        device_name = (data.get("device_name") or "Primary Attendance Camera").strip()
        details = (data.get("details") or "").strip()

        entry = log_hardware(
            device_type="Camera",
            device_name=device_name,
            status=status,
            details=details or f"Camera status reported: {status}",
            user_id=user.id,
        )
        return jsonify({"ok": True, "log": entry.to_dict()})

    @app.route("/api/camera/analyze", methods=["POST"])
    @role_required("admin")
    def api_camera_analyze():
        """
        Continuously called by the Live Camera Monitoring stream.
        Detects faces, compares against encrypted Face_Registrations,
        marks attendance immediately for recognized students (once per day),
        and never marks attendance for unknown faces.
        """
        settings = _get_default_settings()
        if settings.camera_maintenance_stopped:
            return (
                jsonify(
                    {
                        "ok": False,
                        "error": "Camera monitoring is stopped for maintenance.",
                        "maintenance_stopped": True,
                    }
                ),
                409,
            )

        image_bgr = _extract_image_from_request()
        if image_bgr is None:
            return jsonify({"ok": False, "error": "Invalid or missing camera frame"}), 400

        detected_faces = analyze_all_faces(image_bgr)
        img_h, img_w = image_bgr.shape[:2]

        if not detected_faces:
            _set_esp32_signal(app, "idle")
            return jsonify(
                {
                    "ok": True,
                    "frame_width": img_w,
                    "frame_height": img_h,
                    "face_detected": False,
                    "face_count": 0,
                    "status": "no_face",
                    "unknown_detected": False,
                    "attendance_status": "Monitoring — No face detected",
                    "results": [],
                }
            )

        # Load & decrypt registered student face descriptors in memory only
        active_regs = (
            FaceRegistration.query.join(Student, FaceRegistration.student_id == Student.id)
            .filter(FaceRegistration.is_active.is_(True), Student.is_active.is_(True))
            .all()
        )
        registry: List[Tuple[int, object]] = []
        for reg in active_regs:
            try:
                emb = deserialize_embedding(decrypt_bytes(reg.encrypted_encoding))
                registry.append((reg.student_id, emb))
            except Exception:
                continue

        threshold = float(current_threshold(app))
        results = []
        any_unknown = False
        primary_recognized = None

        for face in detected_faces:
            matched_student_db_id, score = match_face_against_registry(
                face.embedding,
                registry,
                threshold=threshold,
            )
            x, y, w, h = face.box
            box_dict = {"x": x, "y": y, "w": w, "h": h}

            if matched_student_db_id is not None:
                student = db.session.get(Student, matched_student_db_id)
                if student and student.is_active:
                    attendance_row, created_now = _mark_student_attendance(
                        student, confidence=score, source="auto_camera"
                    )
                    live_popped = _record_live_present_popup(app, student, attendance_row, created_now)
                    item = {
                        "recognized": True,
                        "attendance_id": attendance_row.id,
                        "student_db_id": student.id,
                        "student_id": student.student_id,
                        "student_name": student.name,
                        "department": student.department,
                        "confidence": round(score, 3),
                        "attendance_marked": created_now,
                        "live_popup_triggered": live_popped,
                        "attendance_status": (
                            "Attendance Marked" if created_now else "Already Marked Today"
                        ),
                        "attendance_date": attendance_row.attendance_date.isoformat(),
                        "attendance_time": attendance_row.attendance_time.strftime("%H:%M:%S"),
                        "recorded_at": attendance_row.recorded_at.isoformat(),
                        "box": box_dict,
                    }
                    results.append(item)
                    if primary_recognized is None:
                        primary_recognized = item
                    continue

            any_unknown = True
            results.append(
                {
                    "recognized": False,
                    "student_id": None,
                    "student_name": "Unknown Person",
                    "confidence": round(score, 3),
                    "attendance_marked": False,
                    "attendance_status": "Not Marked (Unknown Face)",
                    "box": box_dict,
                }
            )

        if primary_recognized is not None:
            status = "recognized"
            summary_status = primary_recognized["attendance_status"]
            _set_esp32_signal(app, "present")
        else:
            status = "unknown_face"
            summary_status = "Unknown Face — Attendance Not Marked"
            _set_esp32_signal(app, "unknown")

        return jsonify(
            {
                "ok": True,
                "frame_width": img_w,
                "frame_height": img_h,
                "face_detected": True,
                "face_count": len(detected_faces),
                "status": status,
                "unknown_detected": any_unknown,
                "attendance_status": summary_status,
                "primary": primary_recognized,
                "results": results,
            }
        )

    # ------------------------------------------------------------------
    # Students & Mentors Management
    # ------------------------------------------------------------------
    @app.route("/api/students", methods=["GET"])
    @login_required
    def api_list_students():
        user = _get_current_user()
        students = _scoped_students_query(user).all()
        today = local_now().date()
        student_ids = [s.id for s in students]

        today_att_map = {}
        present_counts = {}
        notif_lists = {}
        total_tracked_days = max(
            1, db.session.query(Attendance.attendance_date).distinct().count()
        )

        if student_ids:
            for att in Attendance.query.filter(
                Attendance.student_id.in_(student_ids),
                Attendance.attendance_date == today,
            ).all():
                today_att_map[att.student_id] = att

            for sid, cnt in (
                db.session.query(Attendance.student_id, db.func.count(Attendance.id))
                .filter(Attendance.student_id.in_(student_ids), Attendance.status == "Present")
                .group_by(Attendance.student_id)
                .all()
            ):
                present_counts[sid] = int(cnt)

            for notif in (
                Notification.query.filter(
                    Notification.student_id.in_(student_ids),
                    Notification.recipient_role.in_([user.role, "broadcast"]),
                )
                .order_by(Notification.timestamp.desc(), Notification.id.desc())
                .all()
            ):
                notif_lists.setdefault(notif.student_id, []).append(notif)

        enriched = []
        for stu in students:
            d = stu.to_dict()
            t_att = today_att_map.get(stu.id)
            p_days = present_counts.get(stu.id, 0)
            s_notifs = notif_lists.get(stu.id, [])
            d["today_status"] = t_att.status if t_att else "Absent"
            d["today_time"] = t_att.attendance_time.strftime("%H:%M:%S") if t_att else None
            d["total_present_days"] = p_days
            d["attendance_rate"] = round((p_days / total_tracked_days) * 100, 1) if p_days else 0.0
            d["notifications_count"] = len(s_notifs)
            d["latest_notification"] = s_notifs[0].to_dict() if s_notifs else None
            enriched.append(d)

        return jsonify({"ok": True, "students": enriched})

    @app.route("/api/students", methods=["POST"])
    @role_required("admin")
    def api_create_student():
        admin_user = _get_current_user()
        data = request.get_json(silent=True) or {}

        student_id = (data.get("student_id") or "").strip().upper()
        name = (data.get("name") or "").strip()
        department = (data.get("department") or "").strip()
        room_number = (data.get("room_number") or "").strip() or None
        phone = (data.get("phone") or "").strip() or None
        mentor_id = data.get("mentor_id")
        username = (data.get("username") or student_id.lower()).strip()
        raw_password = data.get("password") or "student123"
        email = (data.get("email") or f"{username}@hostel.local").strip()

        if not student_id or not name or not department:
            return (
                jsonify({"ok": False, "error": "Student ID, name, and department are required"}),
                400,
            )

        if Student.query.filter_by(student_id=student_id).first():
            return jsonify({"ok": False, "error": f"Student ID '{student_id}' already exists"}), 409

        if User.query.filter_by(username=username).first():
            return jsonify({"ok": False, "error": f"Username '{username}' already exists"}), 409

        mentor = None
        if mentor_id:
            mentor = db.session.get(Mentor, int(mentor_id))
            if not mentor:
                return jsonify({"ok": False, "error": "Selected mentor does not exist"}), 404

        student_user = User(
            username=username,
            email=email,
            full_name=name,
            password_hash=hash_password(raw_password),
            role="student",
        )
        db.session.add(student_user)
        db.session.flush()

        student = Student(
            user_id=student_user.id,
            student_id=student_id,
            name=name,
            department=department,
            room_number=room_number,
            phone=phone,
            mentor_id=mentor.id if mentor else None,
        )
        db.session.add(student)
        db.session.flush()

        log_activity(
            action="REGISTER_STUDENT",
            details=f"Registered student {student.student_id} ({student.name}, {student.department})",
            user=admin_user,
            commit=False,
        )
        db.session.commit()
        _publish_realtime_event("folder_update", target_roles={"student"}, app_obj=app)
        return jsonify({"ok": True, "student": student.to_dict()}), 201

    @app.route("/api/students/<int:student_db_id>", methods=["PUT"])
    @role_required("admin")
    def api_update_student(student_db_id: int):
        admin_user = _get_current_user()
        student = db.session.get(Student, student_db_id)
        if not student:
            return jsonify({"ok": False, "error": "Student not found"}), 404

        data = request.get_json(silent=True) or {}
        if "name" in data and data["name"].strip():
            student.name = data["name"].strip()
            if student.user:
                student.user.full_name = student.name
        if "department" in data and data["department"].strip():
            student.department = data["department"].strip()
        if "room_number" in data:
            student.room_number = (data["room_number"] or "").strip() or None
        if "phone" in data:
            student.phone = (data["phone"] or "").strip() or None
        if "email" in data and student.user:
            new_email = (data["email"] or "").strip()
            if new_email:
                student.user.email = new_email
        if "password" in data and str(data["password"] or "").strip() and student.user:
            new_pw = str(data["password"]).strip()
            if len(new_pw) < 4:
                return jsonify({"ok": False, "error": "Password must be at least 4 characters"}), 400
            student.user.password_hash = hash_password(new_pw)
        if "mentor_id" in data:
            mid = data["mentor_id"]
            if mid in (None, "", 0):
                student.mentor_id = None
            else:
                mentor = db.session.get(Mentor, int(mid))
                if not mentor:
                    return jsonify({"ok": False, "error": "Mentor not found"}), 404
                student.mentor_id = mentor.id

        log_activity(
            action="UPDATE_STUDENT",
            details=f"Updated student {student.student_id} ({student.name})",
            user=admin_user,
            commit=False,
        )
        db.session.commit()
        return jsonify({"ok": True, "student": student.to_dict()})

    @app.route("/api/student/profile", methods=["PUT"])
    @role_required("student")
    def api_update_own_student_profile():
        """Allow the logged-in student to update their own contact/room/password options in SQLite."""
        user = _get_current_user()
        student = user.student_profile
        if not student:
            return jsonify({"ok": False, "error": "Student profile not found"}), 404

        data = request.get_json(silent=True) or {}
        if "name" in data and str(data["name"] or "").strip():
            student.name = str(data["name"]).strip()
            user.full_name = student.name
        if "room_number" in data:
            student.room_number = (data["room_number"] or "").strip() or None
        if "phone" in data:
            student.phone = (data["phone"] or "").strip() or None
        if "email" in data and str(data["email"] or "").strip():
            user.email = str(data["email"]).strip()
        if "password" in data and str(data["password"] or "").strip():
            new_pw = str(data["password"]).strip()
            if len(new_pw) < 4:
                return jsonify({"ok": False, "error": "Password must be at least 4 characters"}), 400
            user.password_hash = hash_password(new_pw)

        log_activity(
            action="STUDENT_UPDATE_PROFILE",
            details=(
                f"Student {student.student_id} updated profile options "
                f"(room={student.room_number or '-'}, phone={student.phone or '-'})"
            ),
            user=user,
            commit=False,
        )
        db.session.commit()
        return jsonify({"ok": True, "student": student.to_dict(), "user_email": user.email})

    @app.route("/api/student/folders", methods=["GET"])
    @role_required("student")
    def api_student_folders():
        """Return safe clickable directory of all active registered students for the Student tab folder."""
        user = _get_current_user()
        today = local_now().date()
        students = Student.query.filter_by(is_active=True).order_by(Student.id.desc()).all()
        sids = [s.id for s in students]

        present_ids = set()
        unread_counts = {}
        if sids:
            present_ids = {
                r.student_id
                for r in Attendance.query.filter(
                    Attendance.student_id.in_(sids),
                    Attendance.attendance_date == today,
                    Attendance.status == "Present",
                ).all()
            }
            for sid, cnt in (
                db.session.query(Notification.student_id, db.func.count(Notification.id))
                .filter(
                    Notification.student_id.in_(sids),
                    Notification.recipient_role == "student",
                    Notification.delivery_status != "Acknowledged",
                )
                .group_by(Notification.student_id)
                .all()
            ):
                unread_counts[sid] = int(cnt)

        lp_map = app.extensions.get("live_present", {}).get("by_student", {})
        folders = []
        current_sid = None
        for stu in students:
            is_cur = stu.user_id == user.id
            if is_cur:
                current_sid = stu.student_id
            lp_item = lp_map.get(stu.id) or {}
            folders.append(
                {
                    "id": stu.id,
                    "student_id": stu.student_id,
                    "name": stu.name,
                    "department": stu.department,
                    "room_number": stu.room_number,
                    "face_registered": len([f for f in stu.face_registrations if f.is_active]) > 0,
                    "today_status": "Present" if stu.id in present_ids else "Absent",
                    "unread_alerts": unread_counts.get(stu.id, 0),
                    "last_verified_seq": int(lp_item.get("seq", 0)),
                    "is_current": is_cur,
                }
            )
        return jsonify({"ok": True, "current_student_id": current_sid, "folders": folders})

    @app.route("/api/student/switch", methods=["POST"])
    @role_required("student")
    def api_switch_student_tab():
        """Issue a student-only tab token so a Student tab can open any clicked student folder."""
        current_user = _get_current_user()
        data = request.get_json(silent=True) or {}
        target_db_id = data.get("student_db_id")
        target_code = (data.get("student_id") or "").strip().upper()

        target = None
        if target_db_id not in (None, ""):
            target = db.session.get(Student, int(target_db_id))
        elif target_code:
            target = Student.query.filter_by(student_id=target_code).first()

        if not target or not target.is_active or not target.user or target.user.role != "student" or not target.user.is_active:
            return jsonify({"ok": False, "error": "Selected student account not found"}), 404

        tab_token = issue_tab_token(target.user.id, target.user.username, "student")
        log_activity(
            action="STUDENT_FOLDER_SWITCH",
            details=f"Student tab switched from {current_user.username} to folder {target.student_id} ({target.name})",
            user=current_user,
        )
        return jsonify({"ok": True, "tab_token": tab_token, "student": target.to_dict()})

    @app.route("/api/admin/open-student-tab", methods=["POST"])
    @role_required("admin")
    def api_admin_open_student_tab():
        """Allow Admin to launch a Student tab directly in one click for any active student."""
        admin_user = _get_current_user()
        data = request.get_json(silent=True) or {}
        target_db_id = data.get("student_db_id")
        target = None
        if target_db_id not in (None, ""):
            target = db.session.get(Student, int(target_db_id))
        if target is None:
            target = (
                Student.query.join(User, Student.user_id == User.id)
                .filter(Student.is_active.is_(True), User.is_active.is_(True), User.role == "student")
                .order_by(Student.id.desc())
                .first()
            )
        if not target or not target.user:
            return jsonify({"ok": False, "error": "No active student registered yet"}), 404
        tab_token = issue_tab_token(target.user.id, target.user.username, "student")
        log_activity(
            action="ADMIN_OPEN_STUDENT_TAB",
            details=f"Admin launched Student tab for {target.student_id} ({target.name})",
            user=admin_user,
        )
        return jsonify({"ok": True, "tab_token": tab_token, "url": f"/dashboard?tab_token={tab_token}", "student": target.to_dict()})

    @app.route("/api/students/<int:student_db_id>", methods=["DELETE"])
    @role_required("admin")
    def api_delete_student(student_db_id: int):
        admin_user = _get_current_user()
        student = db.session.get(Student, student_db_id)
        if not student:
            return jsonify({"ok": False, "error": "Student not found"}), 404

        sid = student.student_id
        sname = student.name
        linked_user = student.user
        db.session.delete(student)
        if linked_user:
            db.session.delete(linked_user)
        log_activity(
            action="DELETE_STUDENT",
            details=f"Deleted student {sid} ({sname})",
            user=admin_user,
            commit=False,
        )
        db.session.commit()
        return jsonify({"ok": True})

    @app.route("/api/mentors", methods=["GET"])
    @role_required("admin", "mentor")
    def api_list_mentors():
        user = _get_current_user()
        today = local_now().date()
        if user.role == "admin":
            mentors = Mentor.query.order_by(Mentor.mentor_code.asc()).all()
        else:
            mentors = Mentor.query.filter_by(user_id=user.id).all()

        present_today_ids = {
            r.student_id
            for r in Attendance.query.filter_by(attendance_date=today, status="Present").all()
        }
        result = []
        for m in mentors:
            d = m.to_dict(include_students=True)
            assigned_ids = [s.id for s in m.students]
            present_cnt = sum(1 for sid in assigned_ids if sid in present_today_ids)
            cond = (Notification.recipient_user_id == m.user_id) | (
                Notification.student_id.in_(assigned_ids) if assigned_ids else db.text("1=0")
            )
            m_notifs = (
                Notification.query.filter(
                    cond,
                    Notification.recipient_role.in_(["admin", "broadcast"]),
                )
                .order_by(Notification.timestamp.desc(), Notification.id.desc())
                .all()
            )
            d["present_today_count"] = present_cnt
            d["absent_today_count"] = max(0, len(assigned_ids) - present_cnt)
            d["notifications_count"] = len(m_notifs)
            d["latest_notification"] = m_notifs[0].to_dict() if m_notifs else None
            result.append(d)

        return jsonify({"ok": True, "mentors": result})

    @app.route("/api/mentors", methods=["POST"])
    @role_required("admin")
    def api_create_mentor():
        admin_user = _get_current_user()
        data = request.get_json(silent=True) or {}

        mentor_code = (data.get("mentor_code") or "").strip().upper()
        name = (data.get("name") or "").strip()
        department = (data.get("department") or "").strip()
        phone = (data.get("phone") or "").strip() or None
        username = (data.get("username") or mentor_code.lower()).strip()
        raw_password = data.get("password") or "mentor123"
        email = (data.get("email") or f"{username}@hostel.local").strip()

        if not mentor_code or not name or not department:
            return (
                jsonify({"ok": False, "error": "Mentor code, name, and department are required"}),
                400,
            )
        if Mentor.query.filter_by(mentor_code=mentor_code).first():
            return jsonify({"ok": False, "error": "Mentor code already exists"}), 409
        if User.query.filter_by(username=username).first():
            return jsonify({"ok": False, "error": "Username already exists"}), 409

        mentor_user = User(
            username=username,
            email=email,
            full_name=name,
            password_hash=hash_password(raw_password),
            role="mentor",
        )
        db.session.add(mentor_user)
        db.session.flush()

        mentor = Mentor(
            user_id=mentor_user.id,
            mentor_code=mentor_code,
            name=name,
            department=department,
            phone=phone,
            email=email,
        )
        db.session.add(mentor)
        log_activity(
            action="REGISTER_MENTOR",
            details=f"Registered mentor {mentor.mentor_code} ({mentor.name})",
            user=admin_user,
            commit=False,
        )
        db.session.commit()
        return jsonify({"ok": True, "mentor": mentor.to_dict()}), 201

    # ------------------------------------------------------------------
    # Protected Face Registrations (Strictly Admin Only)
    # ------------------------------------------------------------------
    @app.route("/api/faces", methods=["GET"])
    @role_required("admin")
    def api_list_faces():
        regs = (
            FaceRegistration.query.join(Student, FaceRegistration.student_id == Student.id)
            .order_by(FaceRegistration.created_at.desc())
            .all()
        )
        return jsonify({"ok": True, "faces": [r.to_dict() for r in regs]})

    @app.route("/api/faces/register", methods=["POST"])
    @role_required("admin")
    def api_register_face():
        admin_user = _get_current_user()
        student_ref = request.form.get("student_id")
        if student_ref is None:
            body = request.get_json(silent=True) or {}
            student_ref = body.get("student_id")

        if not student_ref:
            return jsonify({"ok": False, "error": "student_id is required"}), 400

        student = None
        if str(student_ref).isdigit():
            student = db.session.get(Student, int(student_ref))
        if student is None:
            student = Student.query.filter_by(student_id=str(student_ref).strip().upper()).first()
        if student is None:
            return jsonify({"ok": False, "error": "Student not found"}), 404

        image_bgr = _extract_image_from_request()
        if image_bgr is None:
            return jsonify({"ok": False, "error": "Valid face image is required"}), 400

        faces = analyze_all_faces(image_bgr)
        if not faces:
            return (
                jsonify(
                    {
                        "ok": False,
                        "error": "No clear frontal face detected in image. Ensure good lighting and face the camera directly.",
                    }
                ),
                400,
            )

        primary_face = faces[0]

        # Prevent accidentally registering a face that already belongs to another student
        other_regs = (
            FaceRegistration.query.join(Student, FaceRegistration.student_id == Student.id)
            .filter(
                FaceRegistration.is_active.is_(True),
                Student.is_active.is_(True),
                FaceRegistration.student_id != student.id,
            )
            .all()
        )
        other_registry = []
        for oreg in other_regs:
            try:
                other_registry.append(
                    (oreg.student_id, deserialize_embedding(decrypt_bytes(oreg.encrypted_encoding)))
                )
            except Exception:
                continue
        conflict_id, conflict_score = match_face_against_registry(
            primary_face.embedding,
            other_registry,
            threshold=max(0.55, float(current_threshold(app))),
        )
        if conflict_id is not None:
            conflict_stu = db.session.get(Student, conflict_id)
            return (
                jsonify(
                    {
                        "ok": False,
                        "error": (
                            f"This face already matches {conflict_stu.name} ({conflict_stu.student_id}) "
                            f"with {round(conflict_score * 100)}% similarity. Verify the selected student."
                        ),
                    }
                ),
                409,
            )

        face_identifier = f"FACE-{student.student_id}-{uuid.uuid4().hex[:8].upper()}"
        encrypted_enc = encrypt_bytes(serialize_embedding(primary_face.embedding))
        encrypted_img = (
            encrypt_bytes(primary_face.thumbnail_jpeg) if primary_face.thumbnail_jpeg else None
        )

        reg = FaceRegistration(
            student_id=student.id,
            face_identifier=face_identifier,
            encrypted_encoding=encrypted_enc,
            encrypted_image=encrypted_img,
            quality_score=primary_face.quality_score,
            registered_by_user_id=admin_user.id,
            is_active=True,
        )
        db.session.add(reg)
        log_activity(
            action="REGISTER_FACE",
            details=f"Registered encrypted face {face_identifier} for {student.student_id} ({student.name})",
            user=admin_user,
            commit=False,
        )
        db.session.commit()
        return jsonify({"ok": True, "face": reg.to_dict()}), 201

    @app.route("/api/faces/<int:face_id>/preview", methods=["GET"])
    @role_required("admin")
    def api_face_preview(face_id: int):
        reg = db.session.get(FaceRegistration, face_id)
        if not reg or not reg.encrypted_image:
            return jsonify({"ok": False, "error": "Face preview not found"}), 404
        raw_jpeg = decrypt_bytes(reg.encrypted_image)
        return Response(raw_jpeg, mimetype="image/jpeg")

    @app.route("/api/faces/<int:face_id>", methods=["DELETE"])
    @role_required("admin")
    def api_delete_face(face_id: int):
        admin_user = _get_current_user()
        reg = db.session.get(FaceRegistration, face_id)
        if not reg:
            return jsonify({"ok": False, "error": "Face registration not found"}), 404
        fid = reg.face_identifier
        db.session.delete(reg)
        log_activity(
            action="DELETE_FACE",
            details=f"Removed face registration {fid}",
            user=admin_user,
            commit=False,
        )
        db.session.commit()
        return jsonify({"ok": True})

    # ------------------------------------------------------------------
    # Attendance History (Role-scoped, DB-backed)
    # ------------------------------------------------------------------
    @app.route("/api/attendance", methods=["GET"])
    @login_required
    def api_list_attendance():
        user = _get_current_user()
        query = _scoped_attendance_query(user)

        date_str = (request.args.get("date") or "").strip()
        if date_str:
            try:
                parsed_date = date.fromisoformat(date_str)
                query = query.filter(Attendance.attendance_date == parsed_date)
            except ValueError:
                return jsonify({"ok": False, "error": "Invalid date format (use YYYY-MM-DD)"}), 400

        student_code = (request.args.get("student_id") or "").strip().upper()
        if student_code:
            query = query.filter(Student.student_id == student_code)

        status_filter = (request.args.get("status") or "").strip()
        if status_filter:
            query = query.filter(Attendance.status == status_filter)

        records = (
            query.order_by(Attendance.attendance_date.desc(), Attendance.attendance_time.desc())
            .limit(500)
            .all()
        )
        # Attach latest notification summary for each student so tables can render a Notification column
        sids = list({r.student_id for r in records})
        latest_notif_by_stu = {}
        if sids:
            for n in (
                Notification.query.filter(
                    Notification.student_id.in_(sids),
                    Notification.recipient_role.in_([user.role, "broadcast"]),
                )
                .order_by(Notification.timestamp.desc(), Notification.id.desc())
                .all()
            ):
                if n.student_id not in latest_notif_by_stu:
                    latest_notif_by_stu[n.student_id] = n.to_dict()

        settings = _get_default_settings()
        cutoff_hhmm = (settings.cutoff_time or "22:00").strip()
        payload_records = []
        for r in records:
            d = r.to_dict()
            d["day_name"] = r.attendance_date.strftime("%a") if r.attendance_date else None
            if r.status in ("Present", "Late") and r.attendance_time:
                d["cutoff_status"] = (
                    "On Time" if r.attendance_time.strftime("%H:%M") <= cutoff_hhmm else "After Cutoff"
                )
            else:
                d["cutoff_status"] = r.status
            d["latest_notification"] = latest_notif_by_stu.get(r.student_id)
            payload_records.append(d)

        return jsonify({"ok": True, "records": payload_records})

    @app.route("/api/attendance/manual", methods=["POST"])
    @role_required("admin")
    def api_manual_attendance_override():
        """Admin-only override (e.g. marking Absent/Excused). Never exposed to students."""
        admin_user = _get_current_user()
        data = request.get_json(silent=True) or {}
        student_id_str = (data.get("student_id") or "").strip().upper()
        status = (data.get("status") or "Absent").strip()
        date_str = (data.get("date") or local_now().date().isoformat()).strip()

        if status not in ("Present", "Absent", "Late", "Excused"):
            return jsonify({"ok": False, "error": "Invalid attendance status"}), 400

        student = Student.query.filter_by(student_id=student_id_str).first()
        if not student:
            return jsonify({"ok": False, "error": "Student not found"}), 404

        target_date = date.fromisoformat(date_str)
        existing = Attendance.query.filter_by(
            student_id=student.id, attendance_date=target_date
        ).first()
        now = local_now()

        prev_status = existing.status if existing else None
        if existing:
            existing.status = status
            existing.source = "admin_override"
            record = existing
        else:
            record = Attendance(
                student_id=student.id,
                attendance_date=target_date,
                attendance_time=now.time().replace(microsecond=0),
                recorded_at=now,
                status=status,
                source="admin_override",
            )
            db.session.add(record)

        if status == "Present" and prev_status != "Present":
            att_time_str = record.attendance_time.strftime("%H:%M:%S")
            _create_student_present_notification(student, target_date, att_time_str, "admin_override", now)

        log_activity(
            action="ATTENDANCE_OVERRIDE",
            details=f"Admin {admin_user.username} set {student.student_id} on {target_date} to {status}",
            user=admin_user,
            commit=False,
        )
        db.session.commit()
        if status == "Present":
            _publish_realtime_event("notify", target_roles={"student"}, app_obj=app)
        return jsonify({"ok": True, "record": record.to_dict()})

    # ------------------------------------------------------------------
    # Notifications & Notification Demo (DB-backed)
    # ------------------------------------------------------------------
    @app.route("/api/notifications/stream", methods=["GET"])
    @login_required
    def api_notifications_stream():
        """Server-Sent Events stream pushing instant wakeups (<10ms) to connected tabs/devices."""
        user = _get_current_user()
        once = request.args.get("once") == "1"
        hub = app.extensions.setdefault("realtime_hub", {"lock": threading.Lock(), "subscribers": []})
        sub_q: queue.Queue = queue.Queue(maxsize=32)

        def _stream():
            with hub["lock"]:
                hub["subscribers"].append((sub_q, user.role))
            try:
                yield "retry: 1500\n\ndata: " + json.dumps({"event": "connected", "role": user.role}) + "\n\n"
                if once:
                    return
                while True:
                    try:
                        payload = sub_q.get(timeout=15.0)
                        yield f"data: {payload}\n\n"
                    except queue.Empty:
                        yield ": keepalive\n\n"
            finally:
                with hub["lock"]:
                    hub["subscribers"] = [
                        (q_item, r_item) for (q_item, r_item) in hub["subscribers"] if q_item is not sub_q
                    ]

        return Response(
            stream_with_context(_stream()),
            mimetype="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "X-Accel-Buffering": "no",
                "Connection": "keep-alive",
            },
        )
    @app.route("/api/notifications", methods=["GET"])
    @login_required
    def api_list_notifications():
        user = _get_current_user()
        since_id_raw = (request.args.get("since_id") or "").strip()
        since_id = int(since_id_raw) if since_id_raw.isdigit() else None

        query = _notifications_query_for_user(user)
        if since_id is not None:
            query = query.filter(Notification.id > since_id)

        items = (
            query.order_by(Notification.timestamp.desc(), Notification.id.desc())
            .limit(200)
            .all()
        )
        live_present = None
        if user.role == "student" and user.student_profile:
            lp_entry = app.extensions.get("live_present", {}).get("by_student", {}).get(user.student_profile.id)
            if lp_entry and not lp_entry.get("has_db_notif"):
                live_present = lp_entry
        return jsonify({"ok": True, "notifications": [n.to_dict() for n in items], "live_present": live_present})

    @app.route("/api/notifications/demo", methods=["POST"])
    @role_required("admin")
    def api_notification_demo():
        """Run simulated hostel reminder / alert notifications and store permanently in SQLite."""
        admin_user = _get_current_user()
        data = request.get_json(silent=True) or {}
        mode = (data.get("mode") or "absent_students").strip()
        channel = (data.get("channel") or "simulated_sms").strip()
        custom_message = (data.get("message") or "").strip()
        target_student_id = (data.get("student_id") or "").strip().upper()
        target_mentor_raw = str(data.get("mentor_id") or "").strip()
        today = local_now().date()
        created = []

        if mode == "absent_students":
            present_ids = {
                r.student_id
                for r in Attendance.query.filter_by(attendance_date=today, status="Present").all()
            }
            absent_students = Student.query.filter(
                Student.is_active.is_(True), ~Student.id.in_(present_ids) if present_ids else db.text("1=1")
            ).all()
            if not absent_students:
                # Send strictly separated role-specific notices when all students are present
                a_notif = Notification(
                    recipient_user_id=admin_user.id,
                    recipient=f"{admin_user.full_name or admin_user.username} (Admin)",
                    recipient_role="admin",
                    channel=channel,
                    message=custom_message or f"Admin Summary ({today}): All active hostel students are marked present today.",
                    timestamp=local_now(),
                    delivery_status="Delivered",
                    is_demo=True,
                )
                db.session.add(a_notif)
                created.append(a_notif)
                for mnt in Mentor.query.all():
                    m_notif = Notification(
                        recipient_user_id=mnt.user_id,
                        recipient=f"{mnt.name} (Mentor)",
                        recipient_role="mentor",
                        channel=channel,
                        message=custom_message or f"Mentor Notice ({today}): All your assigned hostel students are marked present today.",
                        timestamp=local_now(),
                        delivery_status="Delivered",
                        is_demo=True,
                    )
                    db.session.add(m_notif)
                    created.append(m_notif)
                for stu in Student.query.filter_by(is_active=True).all():
                    s_notif = Notification(
                        recipient_user_id=stu.user_id,
                        student_id=stu.id,
                        recipient=f"{stu.name} ({stu.student_id})",
                        recipient_role="student",
                        channel=channel,
                        message=custom_message or f"Student Notice ({today}): Your hostel attendance is marked Present.",
                        timestamp=local_now(),
                        delivery_status="Delivered",
                        is_demo=True,
                    )
                    db.session.add(s_notif)
                    created.append(s_notif)
            else:
                notified_mentors = {}
                for stu in absent_students:
                    msg = (
                        custom_message
                        or f"Hostel Attendance Alert: {stu.name} ({stu.student_id}) has not checked in via camera as of {local_now().strftime('%H:%M:%S')} on {today}."
                    )
                    notif = Notification(
                        recipient_user_id=stu.user_id,
                        student_id=stu.id,
                        recipient=f"{stu.name} ({stu.student_id})",
                        recipient_role="student",
                        channel=channel,
                        message=msg,
                        timestamp=local_now(),
                        delivery_status="Delivered",
                        is_demo=True,
                    )
                    db.session.add(notif)
                    created.append(notif)
                    if stu.mentor:
                        notified_mentors.setdefault(stu.mentor.id, (stu.mentor, []))[1].append(
                            f"{stu.name} ({stu.student_id})"
                        )
                for mnt, stu_labels in notified_mentors.values():
                    m_notif = Notification(
                        recipient_user_id=mnt.user_id,
                        recipient=f"{mnt.name} (Mentor)",
                        recipient_role="mentor",
                        channel=channel,
                        message=f"Mentor Alert ({today}): Assigned absent student(s): {', '.join(stu_labels)}.",
                        timestamp=local_now(),
                        delivery_status="Delivered",
                        is_demo=True,
                    )
                    db.session.add(m_notif)
                    created.append(m_notif)
                a_summary = Notification(
                    recipient_user_id=admin_user.id,
                    recipient=f"{admin_user.full_name or admin_user.username} (Admin)",
                    recipient_role="admin",
                    channel=channel,
                    message=custom_message or f"Admin Attendance Summary ({today}): Dispatched absent alerts for {len(absent_students)} student(s) and {len(notified_mentors)} mentor(s).",
                    timestamp=local_now(),
                    delivery_status="Delivered",
                    is_demo=True,
                )
                db.session.add(a_summary)
                created.append(a_summary)
        elif mode == "selected_student":
            student = Student.query.filter_by(student_id=target_student_id).first()
            if not student:
                return jsonify({"ok": False, "error": "Selected student not found"}), 404
            msg = (
                custom_message
                or f"Hostel Reminder: {student.name} ({student.student_id}), please ensure hostel attendance check-in before curfew."
            )
            notif = Notification(
                recipient_user_id=student.user_id,
                student_id=student.id,
                recipient=f"{student.name} ({student.student_id})",
                recipient_role="student",
                channel=channel,
                message=msg,
                timestamp=local_now(),
                delivery_status="Delivered",
                is_demo=True,
            )
            db.session.add(notif)
            created.append(notif)
        elif mode == "selected_mentor":
            mentor = None
            if target_mentor_raw.isdigit():
                mentor = db.session.get(Mentor, int(target_mentor_raw))
            if mentor is None and target_mentor_raw:
                mentor = Mentor.query.filter_by(mentor_code=target_mentor_raw.upper()).first()
            if not mentor:
                return jsonify({"ok": False, "error": "Selected mentor not found"}), 404
            msg = (
                custom_message
                or f"Mentor Notice: {mentor.name} ({mentor.mentor_code}), please review your assigned hostel ward attendance before curfew."
            )
            m_notif = Notification(
                recipient_user_id=mentor.user_id,
                recipient=f"{mentor.name} ({mentor.mentor_code})",
                recipient_role="mentor",
                channel=channel,
                message=msg,
                timestamp=local_now(),
                delivery_status="Delivered",
                is_demo=True,
            )
            db.session.add(m_notif)
            created.append(m_notif)
        elif mode == "admin_only":
            msg = (
                custom_message
                or f"Admin Console Alert: Hostel attendance system check recorded at {local_now().strftime('%Y-%m-%d %H:%M:%S')}."
            )
            a_notif = Notification(
                recipient_user_id=admin_user.id,
                recipient=f"{admin_user.full_name or admin_user.username} (Admin)",
                recipient_role="admin",
                channel=channel,
                message=msg,
                timestamp=local_now(),
                delivery_status="Delivered",
                is_demo=True,
            )
            db.session.add(a_notif)
            created.append(a_notif)
        else:
            msg = (
                custom_message
                or f"System Broadcast Notification Demo sent at {local_now().strftime('%Y-%m-%d %H:%M:%S')}."
            )
            notif = Notification(
                recipient_user_id=admin_user.id,
                recipient=data.get("recipient") or "All Hostel Residents & Mentors",
                recipient_role="broadcast",
                channel=channel,
                message=msg,
                timestamp=local_now(),
                delivery_status="Delivered",
                is_demo=True,
            )
            db.session.add(notif)
            created.append(notif)

        db.session.flush()
        log_activity(
            action="NOTIFICATION_DEMO",
            details=f"Notification demo ({mode}) stored {len(created)} notification(s) in database.",
            user=admin_user,
            commit=False,
        )
        db.session.commit()
        _publish_realtime_event("notify", target_roles={"admin", "mentor", "student"}, app_obj=app)
        return jsonify({"ok": True, "count": len(created), "notifications": [n.to_dict() for n in created]}), 201

    @app.route("/api/mentor/notify", methods=["POST"])
    @role_required("mentor", "admin")
    def api_mentor_notify():
        """Allow a mentor (scoped strictly to assigned students) or admin to send a reminder."""
        user = _get_current_user()
        data = request.get_json(silent=True) or {}
        mode = (data.get("mode") or "selected_student").strip()
        channel = (data.get("channel") or "simulated_sms").strip()
        custom_message = (data.get("message") or "").strip()
        target_student_id = (data.get("student_id") or "").strip().upper()
        today = local_now().date()

        scoped_students = _scoped_students_query(user).all()
        if mode == "selected_student":
            student = Student.query.filter_by(student_id=target_student_id).first()
            if not student:
                return jsonify({"ok": False, "error": "Student not found"}), 404
            if user.role == "mentor" and all(s.id != student.id for s in scoped_students):
                return jsonify({"ok": False, "error": "Access denied: student is not assigned to you"}), 403
            targets = [student]
        else:
            present_ids = {
                r.student_id
                for r in Attendance.query.filter_by(attendance_date=today, status="Present").all()
            }
            targets = [s for s in scoped_students if s.id not in present_ids]
            if not targets:
                return jsonify(
                    {
                        "ok": False,
                        "error": "All assigned students are already marked present today.",
                    }
                ), 400

        created = []
        sender_label = user.full_name or user.username
        for stu in targets:
            msg = (
                custom_message
                or f"Reminder from {sender_label}: {stu.name} ({stu.student_id}), please complete hostel check-in before curfew."
            )
            notif = Notification(
                recipient_user_id=stu.user_id,
                student_id=stu.id,
                recipient=f"{stu.name} ({stu.student_id})",
                recipient_role="student",
                channel=channel,
                message=msg,
                timestamp=local_now(),
                delivery_status="Delivered",
                is_demo=False,
            )
            db.session.add(notif)
            created.append(notif)

        db.session.flush()
        log_activity(
            action="MENTOR_NOTIFY",
            details=f"{user.username} ({user.role}) sent {len(created)} reminder notification(s)",
            user=user,
            commit=False,
        )
        db.session.commit()
        _publish_realtime_event("notify", target_roles={"admin", "mentor", "student"}, app_obj=app)
        return jsonify({"ok": True, "count": len(created), "notifications": [n.to_dict() for n in created]}), 201

    @app.route("/api/notifications/<int:notif_id>/acknowledge", methods=["POST"])
    @login_required
    def api_acknowledge_notification(notif_id: int):
        """Mark a notification as Acknowledged in SQLite, scoped strictly to its owner."""
        user = _get_current_user()
        notif = db.session.get(Notification, notif_id)
        if not notif:
            return jsonify({"ok": False, "error": "Notification not found"}), 404

        if not _can_access_notification(user, notif):
            return jsonify({"ok": False, "error": "Access denied"}), 403

        notif.delivery_status = "Acknowledged"
        log_activity(
            action="NOTIFICATION_ACK",
            details=f"User {user.username} acknowledged notification #{notif.id}",
            user=user,
            commit=False,
        )
        db.session.commit()
        return jsonify({"ok": True, "notification": notif.to_dict()})

    # ------------------------------------------------------------------
    # Reminder Settings, Hardware Logs, Activity Logs, Backups
    # ------------------------------------------------------------------
    @app.route("/api/reminders", methods=["GET"])
    @role_required("admin")
    def api_get_reminders():
        setting = _get_default_settings()
        return jsonify({"ok": True, "settings": setting.to_dict()})

    @app.route("/api/reminders", methods=["PUT"])
    @role_required("admin")
    def api_update_reminders():
        admin_user = _get_current_user()
        data = request.get_json(silent=True) or {}
        setting = _get_default_settings()
        if "reminder_time" in data and data["reminder_time"]:
            setting.reminder_time = str(data["reminder_time"]).strip()
        if "cutoff_time" in data and data["cutoff_time"]:
            setting.cutoff_time = str(data["cutoff_time"]).strip()
        if "interval_minutes" in data:
            setting.interval_minutes = max(1, int(data["interval_minutes"]))
        if "auto_notify_absent" in data:
            setting.auto_notify_absent = bool(data["auto_notify_absent"])

        log_activity(
            action="UPDATE_REMINDERS",
            details=(
                f"Updated reminder settings: time={setting.reminder_time}, "
                f"cutoff={setting.cutoff_time}, interval={setting.interval_minutes}m"
            ),
            user=admin_user,
            commit=False,
        )
        db.session.commit()
        return jsonify({"ok": True, "settings": setting.to_dict()})

    @app.route("/api/hardware/logs", methods=["GET"])
    @role_required("admin")
    def api_hardware_logs():
        device_type = (request.args.get("device_type") or "").strip()
        q = HardwareLog.query
        if device_type:
            q = q.filter_by(device_type=device_type)
        logs = q.order_by(HardwareLog.timestamp.desc(), HardwareLog.id.desc()).limit(200).all()
        return jsonify({"ok": True, "logs": [entry.to_dict() for entry in logs]})

    @app.route("/api/hardware/esp32/heartbeat", methods=["POST"])
    @role_required("admin")
    def api_esp32_heartbeat():
        admin_user = _get_current_user()
        data = request.get_json(silent=True) or {}
        device_name = (data.get("device_name") or "Hostel-Gate-ESP32-01").strip()
        status = (data.get("status") or "Connected").strip()
        details = (data.get("details") or "ESP32 heartbeat verified and stored in Hardware_Logs.").strip()
        entry = log_hardware(
            device_type="ESP32",
            device_name=device_name,
            status=status,
            details=details,
            user_id=admin_user.id,
        )
        return jsonify({"ok": True, "log": entry.to_dict()}), 201

    @app.route("/api/hardware/esp32/signal", methods=["GET"])
    def api_esp32_signal():
        """Lightweight ESP32 polling endpoint returning only present/unknown/idle state."""
        if not _valid_esp32_key(app) and not current_user_id():
            return jsonify({"ok": False, "error": "Invalid ESP32 device key"}), 401
        sig = app.extensions.get("esp32_signal", {})
        updated_at = float(sig.get("updated_at", 0.0))
        age = time.monotonic() - updated_at if updated_at > 0 else 999.0
        state = sig.get("state", "idle") if age <= 4.0 else "idle"
        return jsonify(
            {
                "ok": True,
                "state": state,
                "seq": int(sig.get("seq", 0)),
                "age_seconds": round(age, 2),
            }
        )

    @app.route("/api/hardware/esp32/motion", methods=["POST"])
    def api_esp32_motion():
        """Accept HC-SR501 PIR motion alerts from ESP32 and record in Hardware_Logs."""
        if not _valid_esp32_key(app) and current_user_role() != "admin":
            return jsonify({"ok": False, "error": "Invalid ESP32 device key"}), 401
        data = request.get_json(silent=True) or {}
        device_name = (data.get("device_name") or "Hostel-Gate-ESP32-01").strip()
        sig = app.extensions.setdefault(
            "esp32_signal", {"state": "idle", "seq": 0, "updated_at": 0.0, "last_motion_log": 0.0}
        )
        now_m = time.monotonic()
        logged = False
        if now_m - float(sig.get("last_motion_log", 0.0)) >= 10.0:
            sig["last_motion_log"] = now_m
            log_hardware(
                device_type="ESP32",
                device_name=device_name,
                status="Motion_Detected",
                details="HC-SR501 PIR sensor detected motion in front of hostel camera.",
            )
            logged = True
        return jsonify({"ok": True, "logged": logged})

    @app.route("/api/activity/logs", methods=["GET"])
    @role_required("admin")
    def api_activity_logs():
        logs = ActivityLog.query.order_by(ActivityLog.timestamp.desc(), ActivityLog.id.desc()).limit(200).all()
        return jsonify({"ok": True, "logs": [entry.to_dict() for entry in logs]})

    @app.route("/api/demo/timeline", methods=["GET"])
    @role_required("admin")
    def api_demo_timeline():
        """Return live DB-backed stage progress and chronological event timeline for judge demo."""
        today = local_now().date()
        settings = _get_default_settings()
        students_count = Student.query.filter_by(is_active=True).count()
        mentors_count = Mentor.query.count()
        faces_count = (
            db.session.query(FaceRegistration.student_id)
            .filter_by(is_active=True)
            .distinct()
            .count()
        )
        today_att_count = Attendance.query.filter_by(attendance_date=today).count()
        total_att_count = Attendance.query.count()
        latest_att = (
            Attendance.query.order_by(Attendance.recorded_at.desc(), Attendance.id.desc()).first()
        )
        esp_count = HardwareLog.query.filter_by(device_type="ESP32").count()
        latest_esp = (
            HardwareLog.query.filter_by(device_type="ESP32")
            .order_by(HardwareLog.timestamp.desc(), HardwareLog.id.desc())
            .first()
        )
        demo_notifs_count = Notification.query.filter_by(is_demo=True).count()
        total_notifs_count = Notification.query.count()
        ack_notifs_count = Notification.query.filter_by(delivery_status="Acknowledged").count()

        backup_dir = app.config["BACKUP_DIR"]
        backups_count = (
            len([f for f in os.listdir(backup_dir) if f.endswith(".db")])
            if os.path.isdir(backup_dir)
            else 0
        )

        stages = [
            {
                "step": 1,
                "title": "SQLite Database Active",
                "detail": f"9 tables live • {students_count} students, {mentors_count} mentors",
                "done": True,
            },
            {
                "step": 2,
                "title": "Always-On Camera Authorized",
                "detail": (
                    "Auto-resume active (2s face scan)"
                    if settings.camera_auto_resume and not settings.camera_maintenance_stopped
                    else ("Paused for maintenance" if settings.camera_maintenance_stopped else "Awaiting operator permission")
                ),
                "done": bool(settings.camera_auto_resume and not settings.camera_maintenance_stopped),
            },
            {
                "step": 3,
                "title": "Students & Mentors Enrolled",
                "detail": f"{students_count} student(s) & {mentors_count} mentor(s) stored",
                "done": students_count >= 1 and mentors_count >= 1,
            },
            {
                "step": 4,
                "title": "Encrypted Face Registered",
                "detail": f"{faces_count} student face(s) encrypted with Fernet",
                "done": faces_count >= 1,
            },
            {
                "step": 5,
                "title": "Automatic Face Attendance",
                "detail": (
                    f"{today_att_count} marked today ({total_att_count} total) • Latest: {latest_att.student.student_id}"
                    if latest_att and latest_att.student
                    else "Waiting for registered student in front of camera"
                ),
                "done": today_att_count >= 1,
            },
            {
                "step": 6,
                "title": "ESP32 & PIR Hardware Sync",
                "detail": (
                    f"{esp_count} event(s) • Latest: {latest_esp.status}"
                    if latest_esp
                    else "No ESP32 events logged yet"
                ),
                "done": esp_count >= 1,
            },
            {
                "step": 7,
                "title": "Notification Demo & Pop-Out",
                "detail": (
                    f"{demo_notifs_count} demo alert(s) • {ack_notifs_count}/{total_notifs_count} acknowledged"
                ),
                "done": demo_notifs_count >= 1 or total_notifs_count >= 1,
            },
            {
                "step": 8,
                "title": "Database Backup Verified",
                "detail": f"{backups_count} SQLite backup file(s) in backups/",
                "done": backups_count >= 1,
            },
        ]

        events = []
        for a in ActivityLog.query.order_by(ActivityLog.timestamp.desc(), ActivityLog.id.desc()).limit(25).all():
            cat = "SYSTEM"
            badge = "warn"
            if "ATTENDANCE" in a.action:
                cat, badge = "ATTENDANCE", "ok"
            elif "FACE" in a.action:
                cat, badge = "FACE", "ok"
            elif "STUDENT" in a.action or "MENTOR" in a.action:
                cat, badge = "ENROLLMENT", "ok"
            elif "CAMERA" in a.action:
                cat, badge = "CAMERA", "warn" if "STOP" in a.action else "ok"
            elif "FAST_FORWARD" in a.action:
                cat, badge = "CURFEW SIM", "warn" if "21:00" in (a.details or "") or "9:00 PM" in (a.details or "") else "ok"
            elif "NOTIFICATION" in a.action:
                cat, badge = "NOTIFICATION", "ok"
            elif "BACKUP" in a.action:
                cat, badge = "BACKUP", "ok"
            elif "LOGIN" in a.action or "LOGOUT" in a.action:
                cat, badge = "AUTH", "err" if "FAILED" in a.action else "ok"

            events.append(
                {
                    "id": f"act-{a.id}",
                    "category": cat,
                    "title": a.action.replace("_", " ").title(),
                    "description": a.details or "",
                    "actor": a.username or "system",
                    "status": "Recorded",
                    "badge": badge,
                    "timestamp": a.timestamp.isoformat() if a.timestamp else "",
                }
            )

        for n in (
            Notification.query.filter(Notification.recipient_role.in_(["admin", "broadcast"]))
            .order_by(Notification.timestamp.desc(), Notification.id.desc())
            .limit(20)
            .all()
        ):
            events.append(
                {
                    "id": f"notif-{n.id}",
                    "category": "NOTIFICATION",
                    "title": f"{'Demo ' if n.is_demo else ''}Alert → {n.recipient}",
                    "description": n.message,
                    "actor": n.channel,
                    "status": n.delivery_status,
                    "badge": "ok" if n.delivery_status == "Acknowledged" else "warn",
                    "timestamp": n.timestamp.isoformat() if n.timestamp else "",
                }
            )

        for h in HardwareLog.query.order_by(HardwareLog.timestamp.desc(), HardwareLog.id.desc()).limit(15).all():
            events.append(
                {
                    "id": f"hw-{h.id}",
                    "category": h.device_type.upper(),
                    "title": f"{h.device_type}: {h.status}",
                    "description": h.details or h.device_name,
                    "actor": h.device_name,
                    "status": h.status,
                    "badge": "err" if h.status in ("Error", "Disconnected") else "ok",
                    "timestamp": h.timestamp.isoformat() if h.timestamp else "",
                }
            )

        events.sort(key=lambda item: item["timestamp"], reverse=True)
        return jsonify({"ok": True, "stages": stages, "events": events[:45]})

    CURFEW_SLOTS = [
        ("20:30", "8:30 PM", "Check-In Window Opens", 30, "Open curfew window; scan DB attendance & dispatch initial role-isolated alerts."),
        ("20:35", "8:35 PM", "5-Min Check #1", 25, "5-min follow-up check; notify unverified students & refresh Mentor tally."),
        ("20:40", "8:40 PM", "5-Min Check #2", 20, "10-min mark check; track new camera check-ins & warn absent residents."),
        ("20:45", "8:45 PM", "Midpoint Escalation", 15, "Midpoint escalation; alert Mentors on pending students (15m to cutoff)."),
        ("20:50", "8:50 PM", "Urgent Reminder", 10, "Urgent 10-min pre-cutoff reminder sent to remaining absent students."),
        ("20:55", "8:55 PM", "Final 5-Min Warning", 5, "Final 5-min countdown warning across Admin, Mentor, and Student tabs."),
        ("21:00", "9:00 PM", "9:00 PM Absent Reminder", 0, "Send 9:00 PM absent reminder to unverified students, Mentors & Admin."),
    ]

    def _serialize_curfew_sim(sim_state: dict) -> dict:
        idx = int(sim_state.get("step_index", -1))
        done_set = set(sim_state.get("completed_steps", []))
        slot_runs = sim_state.get("slot_runs", {})
        slots = []
        for i, (t24, lbl, phase, mins_left, sched_desc) in enumerate(CURFEW_SLOTS):
            slots.append(
                {
                    "index": i,
                    "time_24h": t24,
                    "label": lbl,
                    "phase": phase,
                    "mins_left": mins_left,
                    "scheduled_detail": sched_desc,
                    "done": i in done_set,
                    "active": i == idx,
                    "run": slot_runs.get(i),
                }
            )
        cur = CURFEW_SLOTS[idx] if 0 <= idx < len(CURFEW_SLOTS) else None
        return {
            "step_index": idx,
            "current_time_24h": cur[0] if cur else "20:25",
            "current_label": cur[1] if cur else "Ready (8:30 PM Start)",
            "status_title": cur[2] if cur else "Press Fast-Forward +5 Min or Auto-Play 2s/Step to simulate 8:30 PM → 9:00 PM",
            "mins_left": cur[3] if cur else 30,
            "is_complete": idx >= len(CURFEW_SLOTS) - 1,
            "slots": slots,
        }

    @app.route("/api/demo/fast-forward", methods=["GET", "POST"])
    @role_required("admin")
    def api_demo_fast_forward():
        """Fast-forward simulated hostel curfew workflow in 5-minute steps from 8:30 PM to 9:00 PM."""
        admin_user = _get_current_user()
        sim_state = app.extensions.setdefault(
            "curfew_sim", {"step_index": -1, "completed_steps": [], "slot_runs": {}}
        )

        if request.method == "GET":
            return jsonify({"ok": True, "sim": _serialize_curfew_sim(sim_state)})

        data = request.get_json(silent=True) or {}
        action = (data.get("action") or "step").strip().lower()

        if action == "reset":
            sim_state["step_index"] = -1
            sim_state["completed_steps"] = []
            sim_state["slot_runs"] = {}
            return jsonify({"ok": True, "action": "reset", "sim": _serialize_curfew_sim(sim_state), "notifications": []})

        if action == "jump" and data.get("step_index") is not None:
            next_idx = max(0, min(len(CURFEW_SLOTS) - 1, int(data["step_index"])))
        else:
            cur_idx = int(sim_state.get("step_index", -1))
            next_idx = min(len(CURFEW_SLOTS) - 1, cur_idx + 1)

        sim_state["step_index"] = next_idx
        if next_idx not in sim_state["completed_steps"]:
            sim_state["completed_steps"].append(next_idx)

        t24, label, phase, mins_left, _sched_desc = CURFEW_SLOTS[next_idx]
        today = local_now().date()
        active_students = Student.query.filter_by(is_active=True).order_by(Student.student_id.asc()).all()
        present_ids = {
            r.student_id
            for r in Attendance.query.filter_by(attendance_date=today, status="Present").all()
        }
        present_students = [s for s in active_students if s.id in present_ids]
        absent_students = [s for s in active_students if s.id not in present_ids]

        created = []
        is_cutoff = next_idx == len(CURFEW_SLOTS) - 1

        # 1) Admin-only notification
        admin_msg = (
            f"[{label} • {phase}] Present: {len(present_students)}/{len(active_students)}, Absent: {len(absent_students)}. "
            + (
                f"Sent 9:00 PM absent reminder for {len(absent_students)} student(s) to Mentors & Students."
                if is_cutoff
                else f"{mins_left} min(s) remaining before 9:00 PM absent reminder."
            )
        )
        a_notif = Notification(
            recipient_user_id=admin_user.id,
            recipient=f"{admin_user.full_name or admin_user.username} (Admin)",
            recipient_role="admin",
            channel="curfew_fast_forward",
            message=admin_msg,
            timestamp=local_now(),
            delivery_status="Delivered",
            is_demo=True,
        )
        db.session.add(a_notif)
        created.append(a_notif)

        # 2) Mentor-only notification per Mentor (scoped strictly to their assigned students)
        for mnt in Mentor.query.all():
            mnt_students = [s for s in active_students if s.mentor_id == mnt.id]
            mnt_absent = [s for s in mnt_students if s.id not in present_ids]
            mnt_present_cnt = len(mnt_students) - len(mnt_absent)
            if mnt_absent:
                absent_names = ", ".join(f"{s.name} ({s.student_id})" for s in mnt_absent)
                m_msg = (
                    f"[{label} • {phase}] "
                    + (
                        f"Mentor Absent Reminder (9:00 PM): {len(mnt_absent)} assigned student(s) still absent ({absent_names})."
                        if is_cutoff
                        else f"Mentor Alert: {len(mnt_absent)} assigned absent ({absent_names}). {mins_left}m left to 9:00 PM."
                    )
                )
            else:
                m_msg = (
                    f"[{label} • {phase}] Mentor Status: 0 absent — all {mnt_present_cnt} assigned student(s) marked Present!"
                )
            m_notif = Notification(
                recipient_user_id=mnt.user_id,
                recipient=f"{mnt.name} ({mnt.mentor_code})",
                recipient_role="mentor",
                channel="curfew_fast_forward",
                message=m_msg,
                timestamp=local_now(),
                delivery_status="Delivered",
                is_demo=True,
            )
            db.session.add(m_notif)
            created.append(m_notif)

        # 3) Student-only notification per active Student
        for stu in active_students:
            if stu.id not in present_ids:
                s_msg = (
                    f"[{label} • {phase}] "
                    + (
                        f"9:00 PM Absent Reminder: {stu.name} ({stu.student_id}), you are still marked Absent as of 9:00 PM. Please scan at the hostel gate camera or contact your Mentor."
                        if is_cutoff
                        else f"Curfew Reminder: {stu.name} ({stu.student_id}), {mins_left}m left before 9:00 PM! Walk past camera to mark Present."
                    )
                )
            else:
                s_msg = (
                    f"[{label} • {phase}] Verified Present: {stu.name} ({stu.student_id}) "
                    + (
                        "checked in before 9:00 PM (no absent reminder required)."
                        if is_cutoff
                        else f"checked in ({mins_left}m left in window)."
                    )
                )
            s_notif = Notification(
                recipient_user_id=stu.user_id,
                student_id=stu.id,
                recipient=f"{stu.name} ({stu.student_id})",
                recipient_role="student",
                channel="curfew_fast_forward",
                message=s_msg,
                timestamp=local_now(),
                delivery_status="Delivered",
                is_demo=True,
            )
            db.session.add(s_notif)
            created.append(s_notif)

        db.session.flush()
        log_activity(
            action="FAST_FORWARD_DEMO",
            details=f"[{label} ({t24})] {phase} — Present: {len(present_students)}, Absent: {len(absent_students)}",
            user=admin_user,
            commit=False,
        )
        db.session.commit()
        _publish_realtime_event("notify", target_roles={"admin", "mentor", "student"}, app_obj=app)

        sim_state.setdefault("slot_runs", {})[next_idx] = {
            "executed_at": local_now().strftime("%H:%M:%S"),
            "present_count": len(present_students),
            "absent_count": len(absent_students),
            "alerts_dispatched": len(created),
            "summary": admin_msg,
        }

        return jsonify(
            {
                "ok": True,
                "action": action,
                "sim": _serialize_curfew_sim(sim_state),
                "present_count": len(present_students),
                "absent_count": len(absent_students),
                "notifications": [n.to_dict() for n in created],
            }
        ), 201

    @app.route("/api/database/backup", methods=["POST"])
    @role_required("admin")
    def api_database_backup():
        admin_user = _get_current_user()
        backup_path = create_sqlite_backup(app, tag="manual")
        filename = os.path.basename(backup_path)
        size_bytes = os.path.getsize(backup_path)
        log_activity(
            action="DB_BACKUP",
            details=f"Created SQLite database backup: {filename} ({size_bytes} bytes)",
            user=admin_user,
        )
        return jsonify(
            {
                "ok": True,
                "filename": filename,
                "size_bytes": size_bytes,
                "created_at": local_now().isoformat(),
            }
        )

    @app.route("/api/database/backups", methods=["GET"])
    @role_required("admin")
    def api_list_backups():
        backup_dir = app.config["BACKUP_DIR"]
        os.makedirs(backup_dir, exist_ok=True)
        files = []
        for fname in sorted(os.listdir(backup_dir), reverse=True):
            if fname.endswith(".db"):
                fpath = os.path.join(backup_dir, fname)
                files.append(
                    {
                        "filename": fname,
                        "size_bytes": os.path.getsize(fpath),
                        "modified_at": datetime.fromtimestamp(os.path.getmtime(fpath)).isoformat(),
                    }
                )
        return jsonify({"ok": True, "backups": files})


def current_threshold(app: Flask) -> float:
    return float(app.config.get("FACE_MATCH_THRESHOLD", 0.78))


if __name__ == "__main__":
    application = create_app()
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "5000"))
    print(f"Hostel Attendance Flask Server starting on http://127.0.0.1:{port}")
    try:
        lan_ip = socket.gethostbyname(socket.gethostname())
        print(f"ESP32 LAN URL: http://{lan_ip}:{port}")
    except Exception:
        pass
    application.run(host=host, port=port, debug=False, threaded=True)
