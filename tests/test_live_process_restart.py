"""Live OS-process restart test verifying real HTTP Flask server + SQLite persistence across process kills."""
import http.cookiejar
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid

from tests.test_system_e2e import _encode_face_png


def _wait_health(base_url: str, timeout: float = 15.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{base_url}/api/health", timeout=2) as resp:
                if resp.status == 200:
                    return
        except Exception:
            time.sleep(0.25)
    raise RuntimeError(f"Server did not become healthy at {base_url}")


def _make_opener():
    jar = http.cookiejar.CookieJar()
    return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))


def _req_json(opener, method: str, url: str, payload=None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with opener.open(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


def _post_multipart(opener, url: str, fields: dict, file_field: str, filename: str, file_bytes: bytes):
    boundary = f"----HostelTest{uuid.uuid4().hex}"
    parts = []
    for k, v in fields.items():
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode("utf-8")
        )
    parts.append(
        (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{file_field}\"; "
            f"filename=\"{filename}\"\r\nContent-Type: image/png\r\n\r\n"
        ).encode("utf-8")
        + file_bytes
        + f"\r\n--{boundary}--\r\n".encode("utf-8")
    )
    body = b"".join(parts)
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with opener.open(req, timeout=10) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def _start_server(db_path: str, backup_dir: str, port: int):
    env = os.environ.copy()
    env["HOSTEL_DB_PATH"] = db_path
    env["HOSTEL_BACKUP_DIR"] = backup_dir
    env["PORT"] = str(port)
    return subprocess.Popen(
        [sys.executable, "app.py"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def test_real_flask_process_restart_persistence(tmp_path):
    db_path = str(tmp_path / "live_hostel.db")
    backup_dir = str(tmp_path / "backups")
    port = 5057
    base = f"http://127.0.0.1:{port}"

    # Process #1: Register student, authorize camera, verify login & dashboard HTML
    proc1 = _start_server(db_path, backup_dir, port)
    try:
        _wait_health(base)
        opener = _make_opener()
        with opener.open(f"{base}/login", timeout=5) as resp:
            assert resp.status == 200
            assert b"Hostel Attendance System" in resp.read()

        code, body = _req_json(opener, "POST", f"{base}/api/auth/login", {"username": "admin", "password": "admin123"})
        assert code == 200 and body["ok"]

        with opener.open(f"{base}/dashboard", timeout=5) as resp:
            html = resp.read().decode("utf-8")
            assert "Live Camera Monitoring" in html
            assert "camera.js" in html

        code, stu = _req_json(
            opener,
            "POST",
            f"{base}/api/students",
            {"student_id": "STU-LIVE1", "name": "Rohan Verma", "department": "Mechanical", "mentor_id": 1, "username": "rohan", "password": "pw"},
        )
        assert code == 201 and stu["student"]["student_id"] == "STU-LIVE1"

        code, _ = _req_json(opener, "POST", f"{base}/api/camera/authorize", {"authorized": True})
        assert code == 200
    finally:
        proc1.terminate()
        proc1.wait(timeout=5)

    # Process #2: Confirm student persists, register face, recognize via camera, mark attendance
    proc2 = _start_server(db_path, backup_dir, port)
    try:
        _wait_health(base)
        opener = _make_opener()
        code, _ = _req_json(opener, "POST", f"{base}/api/auth/login", {"username": "admin", "password": "admin123"})
        assert code == 200

        code, stu_list = _req_json(opener, "GET", f"{base}/api/students")
        assert code == 200
        assert any(s["student_id"] == "STU-LIVE1" for s in stu_list["students"])

        face_bytes = _encode_face_png(variant=0, brightness=0, dx=0)
        code, reg = _post_multipart(
            opener, f"{base}/api/faces/register", {"student_id": "STU-LIVE1"}, "image", "rohan.png", face_bytes
        )
        assert code == 201 and reg["ok"]

        live_bytes = _encode_face_png(variant=0, brightness=-15, dx=4)
        code, rec = _post_multipart(opener, f"{base}/api/camera/analyze", {}, "frame", "cam.png", live_bytes)
        assert code == 200 and rec["primary"]["student_id"] == "STU-LIVE1"
        assert rec["primary"]["attendance_marked"] is True

        # Run notification demo (student-only + admin-only) & test maintenance camera stop/start + hardware event
        code, demo = _req_json(
            opener,
            "POST",
            f"{base}/api/notifications/demo",
            {"mode": "selected_student", "student_id": "STU-LIVE1", "message": "Live server restart check"},
        )
        assert code == 201 and demo["count"] == 1
        assert demo["notifications"][0]["recipient_role"] == "student"

        code, demo_admin = _req_json(
            opener,
            "POST",
            f"{base}/api/notifications/demo",
            {"mode": "admin_only", "message": "Admin live restart verify"},
        )
        assert code == 201 and demo_admin["count"] == 1
        assert demo_admin["notifications"][0]["recipient_role"] == "admin"

        code, stop_res = _req_json(opener, "POST", f"{base}/api/camera/control", {"action": "stop"})
        assert code == 200 and stop_res["settings"]["camera_maintenance_stopped"] is True
        code, start_res = _req_json(opener, "POST", f"{base}/api/camera/control", {"action": "start"})
        assert code == 200 and start_res["settings"]["camera_maintenance_stopped"] is False
    finally:
        proc2.terminate()
        proc2.wait(timeout=5)

    # Process #3: Confirm attendance history & role-isolated notifications remain permanently stored after restart
    proc3 = _start_server(db_path, backup_dir, port)
    try:
        _wait_health(base)
        opener = _make_opener()
        code, _ = _req_json(opener, "POST", f"{base}/api/auth/login", {"username": "admin", "password": "admin123"})
        assert code == 200

        code, att = _req_json(opener, "GET", f"{base}/api/attendance?student_id=STU-LIVE1")
        assert code == 200 and len(att["records"]) == 1

        # Admin sees Admin-only notification and NOT Student-only notification
        code, notifs = _req_json(opener, "GET", f"{base}/api/notifications")
        assert code == 200
        assert any("Admin live restart verify" in n["message"] for n in notifs["notifications"])
        assert not any("Live server restart check" in n["message"] for n in notifs["notifications"])

        # Student sees Student-only notification and NOT Admin-only notification
        stu_opener = _make_opener()
        code, _ = _req_json(stu_opener, "POST", f"{base}/api/auth/login", {"username": "rohan", "password": "pw"})
        assert code == 200
        code, stu_notifs = _req_json(stu_opener, "GET", f"{base}/api/notifications")
        assert code == 200
        assert any("Live server restart check" in n["message"] for n in stu_notifs["notifications"])
        assert not any("Admin live restart verify" in n["message"] for n in stu_notifs["notifications"])
    finally:
        proc3.terminate()
        proc3.wait(timeout=5)
