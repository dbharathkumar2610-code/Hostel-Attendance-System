"""SQLAlchemy models for all 9 compulsory Hostel Attendance tables."""
from datetime import datetime, timezone

from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import event
from sqlalchemy.engine import Engine

db = SQLAlchemy()


def utc_now() -> datetime:
    """Return naive UTC datetime for consistent SQLite storage."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def local_now() -> datetime:
    """Return local wall-clock datetime for attendance dates and timestamps."""
    return datetime.now()


@event.listens_for(Engine, "connect")
def _set_sqlite_pragma(dbapi_connection, _connection_record):
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.close()


class User(db.Model):
    """1. Users - Login credentials, roles and account details."""

    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False, index=True)
    email = db.Column(db.String(120), unique=True, nullable=True)
    full_name = db.Column(db.String(120), nullable=False)
    password_hash = db.Column(db.String(256), nullable=False)
    role = db.Column(db.String(20), nullable=False, index=True)  # admin | mentor | student
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)
    last_login_at = db.Column(db.DateTime, nullable=True)

    mentor_profile = db.relationship(
        "Mentor", back_populates="user", uselist=False, cascade="all, delete-orphan"
    )
    student_profile = db.relationship(
        "Student", back_populates="user", uselist=False
    )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "username": self.username,
            "email": self.email,
            "full_name": self.full_name,
            "role": self.role,
            "is_active": self.is_active,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "last_login_at": self.last_login_at.isoformat() if self.last_login_at else None,
        }


class Mentor(db.Model):
    """3. Mentors - Mentor details and assigned students."""

    __tablename__ = "mentors"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    mentor_code = db.Column(db.String(32), unique=True, nullable=False, index=True)
    name = db.Column(db.String(120), nullable=False)
    department = db.Column(db.String(100), nullable=False)
    phone = db.Column(db.String(32), nullable=True)
    email = db.Column(db.String(120), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)

    user = db.relationship("User", back_populates="mentor_profile")
    students = db.relationship("Student", back_populates="mentor")

    def to_dict(self, include_students: bool = False) -> dict:
        data = {
            "id": self.id,
            "user_id": self.user_id,
            "mentor_code": self.mentor_code,
            "name": self.name,
            "department": self.department,
            "phone": self.phone,
            "email": self.email,
            "student_count": len(self.students),
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }
        if include_students:
            data["students"] = [s.to_dict() for s in self.students]
        return data


class Student(db.Model):
    """2. Students - Student ID, name, department and mentor assignment."""

    __tablename__ = "students"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), unique=True, nullable=True
    )
    student_id = db.Column(db.String(32), unique=True, nullable=False, index=True)
    name = db.Column(db.String(120), nullable=False)
    department = db.Column(db.String(100), nullable=False)
    room_number = db.Column(db.String(32), nullable=True)
    phone = db.Column(db.String(32), nullable=True)
    mentor_id = db.Column(
        db.Integer, db.ForeignKey("mentors.id", ondelete="SET NULL"), nullable=True, index=True
    )
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)

    user = db.relationship("User", back_populates="student_profile")
    mentor = db.relationship("Mentor", back_populates="students")
    face_registrations = db.relationship(
        "FaceRegistration", back_populates="student", cascade="all, delete-orphan"
    )
    attendance_records = db.relationship(
        "Attendance", back_populates="student", cascade="all, delete-orphan"
    )
    notifications = db.relationship("Notification", back_populates="student")

    def to_dict(self) -> dict:
        active_faces = [f for f in self.face_registrations if f.is_active]
        return {
            "id": self.id,
            "user_id": self.user_id,
            "username": self.user.username if self.user else None,
            "student_id": self.student_id,
            "name": self.name,
            "department": self.department,
            "room_number": self.room_number,
            "phone": self.phone,
            "mentor_id": self.mentor_id,
            "mentor_name": self.mentor.name if self.mentor else None,
            "mentor_code": self.mentor.mentor_code if self.mentor else None,
            "face_registered": len(active_faces) > 0,
            "face_count": len(active_faces),
            "is_active": self.is_active,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class FaceRegistration(db.Model):
    """4. Face_Registrations - Registered face identifiers and protected face data."""

    __tablename__ = "face_registrations"

    id = db.Column(db.Integer, primary_key=True)
    student_id = db.Column(
        db.Integer, db.ForeignKey("students.id", ondelete="CASCADE"), nullable=False, index=True
    )
    face_identifier = db.Column(db.String(64), unique=True, nullable=False)
    encrypted_encoding = db.Column(db.LargeBinary, nullable=False)
    encrypted_image = db.Column(db.LargeBinary, nullable=True)
    quality_score = db.Column(db.Float, nullable=True)
    registered_by_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)

    student = db.relationship("Student", back_populates="face_registrations")
    registered_by = db.relationship("User", foreign_keys=[registered_by_user_id])

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "student_db_id": self.student_id,
            "student_id": self.student.student_id if self.student else None,
            "student_name": self.student.name if self.student else None,
            "face_identifier": self.face_identifier,
            "quality_score": round(self.quality_score, 3) if self.quality_score is not None else None,
            "protected": True,
            "is_active": self.is_active,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class Attendance(db.Model):
    """5. Attendance - Student ID, date, time and attendance status."""

    __tablename__ = "attendance"
    __table_args__ = (
        db.UniqueConstraint("student_id", "attendance_date", name="uq_attendance_student_date"),
    )

    id = db.Column(db.Integer, primary_key=True)
    student_id = db.Column(
        db.Integer, db.ForeignKey("students.id", ondelete="CASCADE"), nullable=False, index=True
    )
    attendance_date = db.Column(db.Date, nullable=False, index=True)
    attendance_time = db.Column(db.Time, nullable=False)
    recorded_at = db.Column(db.DateTime, nullable=False, default=local_now)
    status = db.Column(db.String(24), nullable=False, default="Present")
    recognition_confidence = db.Column(db.Float, nullable=True)
    source = db.Column(db.String(40), nullable=False, default="auto_camera")

    student = db.relationship("Student", back_populates="attendance_records")

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "student_db_id": self.student_id,
            "student_id": self.student.student_id if self.student else None,
            "student_name": self.student.name if self.student else None,
            "department": self.student.department if self.student else None,
            "mentor_name": self.student.mentor.name if self.student and self.student.mentor else None,
            "attendance_date": self.attendance_date.isoformat() if self.attendance_date else None,
            "attendance_time": self.attendance_time.strftime("%H:%M:%S") if self.attendance_time else None,
            "recorded_at": self.recorded_at.isoformat() if self.recorded_at else None,
            "status": self.status,
            "recognition_confidence": (
                round(self.recognition_confidence, 3)
                if self.recognition_confidence is not None
                else None
            ),
            "source": self.source,
        }


class Notification(db.Model):
    """6. Notifications - Recipient, message, timestamp and delivery status."""

    __tablename__ = "notifications"

    id = db.Column(db.Integer, primary_key=True)
    recipient_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    student_id = db.Column(
        db.Integer, db.ForeignKey("students.id", ondelete="SET NULL"), nullable=True, index=True
    )
    recipient = db.Column(db.String(160), nullable=False)
    recipient_role = db.Column(db.String(32), nullable=True)
    channel = db.Column(db.String(32), nullable=False, default="simulated_sms")
    message = db.Column(db.Text, nullable=False)
    timestamp = db.Column(db.DateTime, nullable=False, default=local_now, index=True)
    delivery_status = db.Column(db.String(32), nullable=False, default="Delivered")
    is_demo = db.Column(db.Boolean, nullable=False, default=False)

    recipient_user = db.relationship("User", foreign_keys=[recipient_user_id])
    student = db.relationship("Student", back_populates="notifications")

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "recipient_user_id": self.recipient_user_id,
            "student_db_id": self.student_id,
            "student_id": self.student.student_id if self.student else None,
            "recipient": self.recipient,
            "recipient_role": self.recipient_role,
            "channel": self.channel,
            "message": self.message,
            "timestamp": self.timestamp.isoformat() if self.timestamp else None,
            "delivery_status": self.delivery_status,
            "is_demo": self.is_demo,
        }


class ReminderSetting(db.Model):
    """7. Reminder_Settings - Reminder times, notification intervals, and camera authorization state."""

    __tablename__ = "reminder_settings"

    id = db.Column(db.Integer, primary_key=True)
    setting_name = db.Column(db.String(80), unique=True, nullable=False, default="default")
    reminder_time = db.Column(db.String(10), nullable=False, default="21:00")
    cutoff_time = db.Column(db.String(10), nullable=False, default="22:00")
    interval_minutes = db.Column(db.Integer, nullable=False, default=15)
    auto_notify_absent = db.Column(db.Boolean, nullable=False, default=True)
    camera_auto_resume = db.Column(db.Boolean, nullable=False, default=False)
    camera_maintenance_stopped = db.Column(db.Boolean, nullable=False, default=False)
    camera_authorized_by_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    updated_at = db.Column(db.DateTime, nullable=False, default=utc_now, onupdate=utc_now)

    authorized_by = db.relationship("User", foreign_keys=[camera_authorized_by_user_id])

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "setting_name": self.setting_name,
            "reminder_time": self.reminder_time,
            "cutoff_time": self.cutoff_time,
            "interval_minutes": self.interval_minutes,
            "auto_notify_absent": self.auto_notify_absent,
            "camera_auto_resume": self.camera_auto_resume,
            "camera_maintenance_stopped": self.camera_maintenance_stopped,
            "camera_authorized_by_user_id": self.camera_authorized_by_user_id,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class HardwareLog(db.Model):
    """8. Hardware_Logs - Camera and ESP32 connection records."""

    __tablename__ = "hardware_logs"

    id = db.Column(db.Integer, primary_key=True)
    device_type = db.Column(db.String(32), nullable=False, index=True)  # Camera | ESP32
    device_name = db.Column(db.String(100), nullable=False)
    status = db.Column(db.String(40), nullable=False)
    details = db.Column(db.Text, nullable=True)
    logged_by_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    timestamp = db.Column(db.DateTime, nullable=False, default=local_now, index=True)

    logged_by = db.relationship("User", foreign_keys=[logged_by_user_id])

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "device_type": self.device_type,
            "device_name": self.device_name,
            "status": self.status,
            "details": self.details,
            "logged_by_user_id": self.logged_by_user_id,
            "timestamp": self.timestamp.isoformat() if self.timestamp else None,
        }


class ActivityLog(db.Model):
    """9. Activity_Logs - Login, logout and admin activities."""

    __tablename__ = "activity_logs"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    username = db.Column(db.String(80), nullable=True)
    role = db.Column(db.String(20), nullable=True)
    action = db.Column(db.String(80), nullable=False, index=True)
    details = db.Column(db.Text, nullable=True)
    ip_address = db.Column(db.String(45), nullable=True)
    timestamp = db.Column(db.DateTime, nullable=False, default=local_now, index=True)

    user = db.relationship("User", foreign_keys=[user_id])

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "user_id": self.user_id,
            "username": self.username,
            "role": self.role,
            "action": self.action,
            "details": self.details,
            "ip_address": self.ip_address,
            "timestamp": self.timestamp.isoformat() if self.timestamp else None,
        }
