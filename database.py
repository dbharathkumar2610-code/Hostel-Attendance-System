"""Database initialization, seeding (only on fresh DB), logging, and SQLite backup utilities."""
import os
import sqlite3
from datetime import datetime
from typing import Optional

from flask import current_app, request

from models import (
    ActivityLog,
    HardwareLog,
    Mentor,
    ReminderSetting,
    Student,
    User,
    db,
)
from security import hash_password


def init_database(app) -> None:
    """Create tables if missing and seed initial accounts only when database is empty."""
    with app.app_context():
        db.create_all()
        _seed_initial_data()
        _ensure_startup_backup(app)


def _seed_initial_data() -> None:
    """Populate starter admin, mentor, student, and reminder settings if DB has no users yet."""
    if User.query.first() is not None:
        # Ensure default ReminderSetting exists even if users already exist
        if ReminderSetting.query.filter_by(setting_name="default").first() is None:
            db.session.add(ReminderSetting(setting_name="default"))
            db.session.commit()
        return

    admin = User(
        username="admin",
        email="admin@hostel.local",
        full_name="Hostel Chief Warden (Admin)",
        password_hash=hash_password("admin123"),
        role="admin",
    )
    mentor_user = User(
        username="mentor1",
        email="mentor1@hostel.local",
        full_name="Dr. Priya Nair",
        password_hash=hash_password("mentor123"),
        role="mentor",
    )
    student_user = User(
        username="student1",
        email="student1@hostel.local",
        full_name="Aarav Sharma",
        password_hash=hash_password("student123"),
        role="student",
    )
    db.session.add_all([admin, mentor_user, student_user])
    db.session.flush()

    mentor = Mentor(
        user_id=mentor_user.id,
        mentor_code="MNT-001",
        name="Dr. Priya Nair",
        department="Computer Science",
        phone="+91-98000-11001",
        email="mentor1@hostel.local",
    )
    db.session.add(mentor)
    db.session.flush()

    starter_student = Student(
        user_id=student_user.id,
        student_id="STU-1001",
        name="Aarav Sharma",
        department="Computer Science",
        room_number="B-204",
        phone="+91-98000-22001",
        mentor_id=mentor.id,
    )
    db.session.add(starter_student)

    setting = ReminderSetting(
        setting_name="default",
        reminder_time="21:00",
        cutoff_time="22:00",
        interval_minutes=15,
        auto_notify_absent=True,
        camera_auto_resume=False,
        camera_maintenance_stopped=False,
    )
    db.session.add(setting)

    db.session.add(
        HardwareLog(
            device_type="ESP32",
            device_name="Hostel-Gate-ESP32-01",
            status="Online",
            details="ESP32 gate controller initialized and ready for attendance relay.",
        )
    )
    db.session.add(
        ActivityLog(
            user_id=admin.id,
            username=admin.username,
            role=admin.role,
            action="SYSTEM_INIT",
            details="Database initialized with default admin, mentor, student, and settings.",
        )
    )
    db.session.commit()


def log_activity(
    action: str,
    details: str,
    user: Optional[User] = None,
    username: Optional[str] = None,
    role: Optional[str] = None,
    commit: bool = True,
) -> ActivityLog:
    """Record an audit entry in Activity_Logs."""
    ip_addr = None
    try:
        ip_addr = request.remote_addr
    except RuntimeError:
        ip_addr = None

    entry = ActivityLog(
        user_id=user.id if user else None,
        username=username or (user.username if user else None),
        role=role or (user.role if user else None),
        action=action,
        details=details,
        ip_address=ip_addr,
    )
    db.session.add(entry)
    if commit:
        db.session.commit()
    return entry


def log_hardware(
    device_type: str,
    device_name: str,
    status: str,
    details: str = "",
    user_id: Optional[int] = None,
    commit: bool = True,
) -> HardwareLog:
    """Record a camera or ESP32 hardware status event in Hardware_Logs."""
    entry = HardwareLog(
        device_type=device_type,
        device_name=device_name,
        status=status,
        details=details,
        logged_by_user_id=user_id,
    )
    db.session.add(entry)
    if commit:
        db.session.commit()
    return entry


def create_sqlite_backup(app=None, tag: str = "manual") -> str:
    """Create a consistent SQLite backup using sqlite3 backup API and return backup file path."""
    target_app = app or current_app
    db_path = target_app.config["DB_PATH"]
    backup_dir = target_app.config["BACKUP_DIR"]
    os.makedirs(backup_dir, exist_ok=True)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_filename = f"hostel_attendance_{tag}_{timestamp}.db"
    backup_path = os.path.join(backup_dir, backup_filename)

    if not os.path.exists(db_path):
        raise FileNotFoundError(f"Database file not found: {db_path}")

    src_conn = sqlite3.connect(db_path)
    dst_conn = sqlite3.connect(backup_path)
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()

    # Keep last 20 backups to avoid unbounded disk growth
    backups = sorted(
        [
            os.path.join(backup_dir, f)
            for f in os.listdir(backup_dir)
            if f.endswith(".db")
        ],
        key=os.path.getmtime,
    )
    for old_path in backups[:-20]:
        try:
            os.remove(old_path)
        except OSError:
            pass

    return backup_path


def _ensure_startup_backup(app) -> None:
    """Run an automatic backup on startup if DB exists and no backup was created today."""
    db_path = app.config["DB_PATH"]
    backup_dir = app.config["BACKUP_DIR"]
    if not os.path.exists(db_path):
        return
    os.makedirs(backup_dir, exist_ok=True)
    today_prefix = f"hostel_attendance_auto_{datetime.now().strftime('%Y%m%d')}"
    existing_today = [
        f for f in os.listdir(backup_dir) if f.startswith(today_prefix) and f.endswith(".db")
    ]
    if not existing_today:
        create_sqlite_backup(app, tag="auto")
