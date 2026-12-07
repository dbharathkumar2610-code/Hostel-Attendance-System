"""Application configuration for Hostel Attendance System."""
import os
import secrets

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
INSTANCE_DIR = os.environ.get("HOSTEL_DATA_DIR") or os.path.join(BASE_DIR, "instance")
BACKUP_DIR = os.environ.get("HOSTEL_BACKUP_DIR") or os.path.join(BASE_DIR, "backups")

os.makedirs(INSTANCE_DIR, exist_ok=True)
os.makedirs(BACKUP_DIR, exist_ok=True)


def _load_or_create_key(filename: str, generator) -> str:
    """Persist a generated key in instance/ so restarts keep sessions and encrypted data valid."""
    path = os.path.join(INSTANCE_DIR, filename)
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as fh:
            value = fh.read().strip()
            if value:
                return value
    value = generator()
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(value)
    return value


class Config:
    """Default Flask and SQLAlchemy configuration."""

    SECRET_KEY = os.environ.get("SECRET_KEY") or _load_or_create_key(
        ".flask_secret.key", lambda: secrets.token_hex(32)
    )
    FACE_ENCRYPTION_KEY = os.environ.get("FACE_ENCRYPTION_KEY") or _load_or_create_key(
        ".face_secret.key",
        lambda: __import__("cryptography.fernet", fromlist=["Fernet"]).Fernet.generate_key().decode("ascii"),
    )
    DB_PATH = os.environ.get("HOSTEL_DB_PATH") or os.path.join(
        INSTANCE_DIR, "hostel_attendance.db"
    )
    SQLALCHEMY_DATABASE_URI = f"sqlite:///{DB_PATH}"
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ENGINE_OPTIONS = {
        "connect_args": {"check_same_thread": False, "timeout": 15}
    }
    BACKUP_DIR = os.environ.get("HOSTEL_BACKUP_DIR") or BACKUP_DIR
    MAX_CONTENT_LENGTH = 16 * 1024 * 1024  # 16 MB
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    SEND_FILE_MAX_AGE_DEFAULT = 0
    TEMPLATES_AUTO_RELOAD = True
    FACE_MATCH_THRESHOLD = float(os.environ.get("FACE_MATCH_THRESHOLD", "0.50"))
    ESP32_DEVICE_KEY = os.environ.get("ESP32_DEVICE_KEY", "HOSTEL-ESP32-KEY-2026")
