"""End-to-end tests covering all 9 SQLite tables, always-on camera recognition, RBAC, and restart persistence."""
import os
import sqlite3
import tempfile

import cv2
import numpy as np
import pytest

from app import create_app
from models import (
    ActivityLog,
    Attendance,
    FaceRegistration,
    HardwareLog,
    Notification,
    Student,
    User,
    db,
)


def _encode_face_png(variant: int = 0, brightness: int = 0, dx: int = 0) -> bytes:
    """Generate distinct frontal portraits reliably detectable by YuNet and separated by SFace."""
    img = np.full((360, 360, 3), 225 + brightness, dtype=np.uint8)
    cx, cy = 180 + dx, 175
    if variant == 0:
        skin = (165, 185, 215)
        hair_col = (25, 22, 22)
        fw, fh = 84, 110
        eye_dx, eye_y = 33, cy - 22
        mouth_w = 24
    else:
        skin = (115, 135, 175)
        hair_col = (85, 65, 45)
        fw, fh = 96, 100
        eye_dx, eye_y = 40, cy - 14
        mouth_w = 36

    cv2.rectangle(img, (cx - 35, cy + 88), (cx + 35, 360), skin, -1)
    cv2.ellipse(img, (cx, cy), (fw, fh), 0, 0, 360, skin, -1)
    cv2.ellipse(img, (cx, cy - 82), (fw + 4, 52), 0, 180, 360, hair_col, -1)

    for side in (-1, 1):
        cv2.ellipse(img, (cx + side * eye_dx, eye_y), (22, 13), 0, 0, 360, (110, 125, 155), -1)
        cv2.ellipse(img, (cx + side * eye_dx, eye_y), (14, 7), 0, 0, 360, (245, 245, 245), -1)
        cv2.circle(img, (cx + side * eye_dx, eye_y), 6, (20, 20, 25), -1)
        cv2.line(
            img,
            (cx + side * eye_dx - 18, eye_y - 16),
            (cx + side * eye_dx + 18, eye_y - 18 - variant * 7),
            hair_col,
            5 + variant * 5,
        )

    cv2.line(img, (cx, eye_y + 4), (cx, cy + 20), (200, 215, 235), 5)
    cv2.ellipse(img, (cx, cy + 22), (14 + variant * 6, 7), 0, 0, 180, (95, 105, 135), 3)
    cv2.circle(img, (cx - 7, cy + 21), 3, (65, 70, 90), -1)
    cv2.circle(img, (cx + 7, cy + 21), 3, (65, 70, 90), -1)
    cv2.ellipse(img, (cx, cy + 54), (mouth_w, 9 + variant * 5), 0, 0, 180, (85, 75, 155), -1)

    if variant == 1:
        for side in (-1, 1):
            cv2.rectangle(
                img,
                (cx + side * eye_dx - 21, eye_y - 13),
                (cx + side * eye_dx + 21, eye_y + 13),
                (15, 15, 15),
                4,
            )
        cv2.line(img, (cx - 16, eye_y), (cx + 16, eye_y), (15, 15, 15), 4)
        cv2.ellipse(img, (cx, cy + 38), (28, 7), 0, 180, 360, hair_col, -1)

    img = np.clip(img.astype(np.int16) + brightness, 0, 255).astype(np.uint8)
    ok, buf = cv2.imencode(".png", img)
    assert ok
    return buf.tobytes()


def _login(client, username: str, password: str):
    return client.post("/api/auth/login", json={"username": username, "password": password})


@pytest.fixture()
def temp_env(tmp_path):
    yield {
        "DB_PATH": str(tmp_path / "test_hostel.db"),
        "BACKUP_DIR": str(tmp_path / "backups"),
        "TESTING": True,
    }
    try:
        db.session.remove()
        db.engine.dispose()
    except Exception:
        pass


def test_all_nine_tables_and_password_hashing(temp_env):
    app = create_app(temp_env)
    with sqlite3.connect(temp_env["DB_PATH"]) as conn:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
    expected = {
        "users",
        "students",
        "mentors",
        "face_registrations",
        "attendance",
        "notifications",
        "reminder_settings",
        "hardware_logs",
        "activity_logs",
    }
    assert expected.issubset(tables)

    with app.app_context():
        admin = User.query.filter_by(username="admin").first()
        assert admin is not None
        assert admin.password_hash != "admin123"
        assert admin.password_hash.startswith("pbkdf2:sha256:")


def test_mandatory_ten_step_persistence_and_camera_workflow(temp_env):
    """
    Executes the 10 compulsory Database Testing steps across genuine app restarts:
    1. Register a new student.
    2. Restart the application.
    3. Confirm that the student still exists.
    4. Register their face.
    5. Recognize their face through the camera.
    6. Confirm attendance is saved.
    7. Restart the application.
    8. Verify attendance history is still available.
    9. Run the notification demo.
    10. Verify all notifications are stored permanently.
    """
    # --- Boot #1 ---
    app1 = create_app(temp_env)
    client1 = app1.test_client()

    # Invalid login rejected
    bad_login = _login(client1, "admin", "wrongpass")
    assert bad_login.status_code == 401

    assert _login(client1, "admin", "admin123").status_code == 200

    # Step 1: Register a new student
    res_stu = client1.post(
        "/api/students",
        json={
            "student_id": "STU-2026",
            "name": "Diya Menon",
            "department": "Electronics",
            "room_number": "C-302",
            "mentor_id": 1,
            "username": "diya2026",
            "password": "diyaPassword!",
        },
    )
    assert res_stu.status_code == 201
    assert res_stu.get_json()["student"]["student_id"] == "STU-2026"

    # Duplicate student_id prevented
    dup_stu = client1.post(
        "/api/students",
        json={"student_id": "STU-2026", "name": "Clone", "department": "CSE"},
    )
    assert dup_stu.status_code == 409

    # Authorize always-on camera
    auth_res = client1.post("/api/camera/authorize", json={"authorized": True, "device_name": "Gate Cam"})
    assert auth_res.status_code == 200
    assert auth_res.get_json()["settings"]["camera_auto_resume"] is True

    # Dispose SQLAlchemy engine to simulate process shutdown
    with app1.app_context():
        db.session.remove()
        db.engine.dispose()

    # --- Boot #2 (Restart #1) ---
    app2 = create_app(temp_env)
    client2 = app2.test_client()
    assert _login(client2, "admin", "admin123").status_code == 200

    # Step 3: Confirm student still exists after restart, and camera auto-resume persisted
    list_res = client2.get("/api/students")
    assert list_res.status_code == 200
    ids = [s["student_id"] for s in list_res.get_json()["students"]]
    assert "STU-2026" in ids

    cam_status = client2.get("/api/camera/status").get_json()
    assert cam_status["camera_auto_resume"] is True

    # Step 4: Register their face (encrypted in Face_Registrations)
    face_reg_bytes = _encode_face_png(variant=0, brightness=0, dx=0)
    from io import BytesIO

    reg_res = client2.post(
        "/api/faces/register",
        data={"student_id": "STU-2026", "image": (BytesIO(face_reg_bytes), "diya.png")},
        content_type="multipart/form-data",
    )
    assert reg_res.status_code == 201
    assert reg_res.get_json()["face"]["protected"] is True

    # Registering the exact same face under another student must be rejected (409)
    dup_face_res = client2.post(
        "/api/faces/register",
        data={"student_id": "STU-1001", "image": (BytesIO(face_reg_bytes), "dup.png")},
        content_type="multipart/form-data",
    )
    assert dup_face_res.status_code == 409

    # Verify stored face encoding in SQLite is actually encrypted (not plaintext JSON)
    with app2.app_context():
        face_row = FaceRegistration.query.first()
        assert face_row is not None
        assert b"[" not in face_row.encrypted_encoding[:10]

    # Step 5a: Unknown face appears in front of camera -> MUST NOT mark attendance
    unknown_bytes = _encode_face_png(variant=1, brightness=0, dx=0)
    unk_res = client2.post(
        "/api/camera/analyze",
        data={"frame": (BytesIO(unknown_bytes), "unknown.png")},
        content_type="multipart/form-data",
    )
    assert unk_res.status_code == 200
    unk_json = unk_res.get_json()
    assert unk_json["face_detected"] is True
    assert unk_json["unknown_detected"] is True
    assert unk_json["status"] == "unknown_face"
    assert unk_json["primary"] is None

    # ESP32 hardware polling endpoint reports "unknown" with valid key and rejects missing key
    esp_client = app2.test_client()
    assert esp_client.get("/api/hardware/esp32/signal").status_code == 401
    sig_unk = esp_client.get(
        "/api/hardware/esp32/signal", headers={"X-ESP32-Key": app2.config["ESP32_DEVICE_KEY"]}
    )
    assert sig_unk.status_code == 200 and sig_unk.get_json()["state"] == "unknown"

    # Step 5b: Recognize registered student's face through camera (slightly shifted & dimmer)
    live_diya_bytes = _encode_face_png(variant=0, brightness=-20, dx=5)
    rec_res = client2.post(
        "/api/camera/analyze",
        data={"frame": (BytesIO(live_diya_bytes), "live.png")},
        content_type="multipart/form-data",
    )
    assert rec_res.status_code == 200
    rec_json = rec_res.get_json()
    assert rec_json["face_detected"] is True
    assert rec_json["unknown_detected"] is False
    assert rec_json["primary"]["student_id"] == "STU-2026"
    assert rec_json["primary"]["attendance_marked"] is True
    assert rec_json["primary"]["attendance_status"] == "Attendance Marked"

    # ESP32 hardware polling endpoint reports "present" and logs PIR motion
    sig_pres = esp_client.get(
        "/api/hardware/esp32/signal", headers={"X-ESP32-Key": app2.config["ESP32_DEVICE_KEY"]}
    )
    assert sig_pres.status_code == 200 and sig_pres.get_json()["state"] == "present"
    pir_res = esp_client.post(
        "/api/hardware/esp32/motion",
        json={"device_name": "Gate-ESP32"},
        headers={"X-ESP32-Key": app2.config["ESP32_DEVICE_KEY"]},
    )
    assert pir_res.status_code == 200 and pir_res.get_json()["logged"] is True

    # Step 5c: Same student appears again on same day -> Prevent duplicate attendance
    rec_again = client2.post(
        "/api/camera/analyze",
        data={"frame": (BytesIO(live_diya_bytes), "live2.png")},
        content_type="multipart/form-data",
    )
    assert rec_again.status_code == 200
    again_json = rec_again.get_json()
    assert again_json["primary"]["attendance_marked"] is False
    assert again_json["primary"]["attendance_status"] == "Already Marked Today"

    # Restarting camera monitoring + re-scanning fires a live_present Student pop-up event without duplicating DB attendance
    assert client2.post("/api/camera/control", json={"action": "start"}).status_code == 200
    rec_rescan = client2.post(
        "/api/camera/analyze",
        data={"frame": (BytesIO(live_diya_bytes), "live3.png")},
        content_type="multipart/form-data",
    )
    assert rec_rescan.status_code == 200
    assert rec_rescan.get_json()["primary"]["attendance_marked"] is False
    diya_cli2 = app2.test_client()
    assert _login(diya_cli2, "diya2026", "diyaPassword!").status_code == 200
    diya_live_res = diya_cli2.get("/api/notifications").get_json()
    assert diya_live_res["live_present"] is not None
    assert "You are Present!" in diya_live_res["live_present"]["message"]
    assert client2.get("/api/notifications").get_json().get("live_present") is None

    # Step 6: Confirm exactly 1 attendance record saved in DB
    with app2.app_context():
        diya = Student.query.filter_by(student_id="STU-2026").first()
        rows = Attendance.query.filter_by(student_id=diya.id).all()
        assert len(rows) == 1
        assert rows[0].status == "Present"

    with app2.app_context():
        db.session.remove()
        db.engine.dispose()

    # --- Boot #3 (Restart #2) ---
    app3 = create_app(temp_env)
    client3 = app3.test_client()
    assert _login(client3, "admin", "admin123").status_code == 200

    # Step 8: Verify attendance history is still available after restart
    att_res = client3.get("/api/attendance?student_id=STU-2026")
    assert att_res.status_code == 200
    att_records = att_res.get_json()["records"]
    assert len(att_records) == 1
    assert att_records[0]["student_id"] == "STU-2026"
    assert att_records[0]["status"] == "Present"

    # Step 9: Run the notification demo (for absent student STU-1001 + selected student STU-2026)
    demo_absent = client3.post(
        "/api/notifications/demo",
        json={"mode": "absent_students", "channel": "simulated_sms"},
    )
    assert demo_absent.status_code == 201
    assert demo_absent.get_json()["count"] >= 1

    demo_sel = client3.post(
        "/api/notifications/demo",
        json={
            "mode": "selected_student",
            "student_id": "STU-2026",
            "channel": "simulated_email",
            "message": "Curfew reminder test for Diya",
        },
    )
    assert demo_sel.status_code == 201

    with app3.app_context():
        db.session.remove()
        db.engine.dispose()

    # --- Boot #4 (Restart #3) ---
    app4 = create_app(temp_env)
    client4 = app4.test_client()
    assert _login(client4, "admin", "admin123").status_code == 200

    # Step 10: Verify role-isolated notifications persisted across restart:
    # Admin ONLY sees Admin/Broadcast notices (NOT Student personal reminder)
    admin_notif_res = client4.get("/api/notifications")
    assert admin_notif_res.status_code == 200
    admin_notifs = admin_notif_res.get_json()["notifications"]
    assert all(n["recipient_role"] in ("admin", "broadcast") for n in admin_notifs)
    assert any("Admin Attendance Summary" in n["message"] for n in admin_notifs)
    assert not any("Curfew reminder test for Diya" in n["message"] for n in admin_notifs)
    assert not any("You are Present!" in n["message"] for n in admin_notifs)

    # Diya (Student) ONLY sees Student/Broadcast notices including her personal reminder & camera check-in alert
    stu_diya_client = app4.test_client()
    assert _login(stu_diya_client, "diya2026", "diyaPassword!").status_code == 200
    diya_notifs = stu_diya_client.get("/api/notifications").get_json()["notifications"]
    assert all(n["recipient_role"] in ("student", "broadcast") for n in diya_notifs)
    assert any("Curfew reminder test for Diya" in n["message"] for n in diya_notifs)
    assert any("You are Present!" in n["message"] and n["channel"] == "camera_checkin" for n in diya_notifs)

    # Verify manual backup works
    bk_res = client4.post("/api/database/backup")
    assert bk_res.status_code == 200
    assert os.path.exists(os.path.join(temp_env["BACKUP_DIR"], bk_res.get_json()["filename"]))


def test_role_based_access_control_and_scoping(temp_env):
    app = create_app(temp_env)
    admin_client = app.test_client()
    mentor_client = app.test_client()
    student_client = app.test_client()

    assert _login(admin_client, "admin", "admin123").status_code == 200

    # Create a second mentor + unassigned student so mentor scoping is strictly tested
    m2 = admin_client.post(
        "/api/mentors",
        json={"mentor_code": "MNT-002", "name": "Prof. Rao", "department": "Civil"},
    )
    assert m2.status_code == 201
    m2_id = m2.get_json()["mentor"]["id"]

    s2 = admin_client.post(
        "/api/students",
        json={
            "student_id": "STU-9999",
            "name": "Other Student",
            "department": "Civil",
            "mentor_id": m2_id,
            "username": "otherstu",
            "password": "pw",
        },
    )
    assert s2.status_code == 201

    # Mentor1 logs in -> must see STU-1001, MUST NOT see STU-9999, MUST get 403 on admin endpoints
    assert _login(mentor_client, "mentor1", "mentor123").status_code == 200
    m_students = mentor_client.get("/api/students").get_json()["students"]
    m_ids = [s["student_id"] for s in m_students]
    assert "STU-1001" in m_ids
    assert "STU-9999" not in m_ids
    assert "today_status" in m_students[0]
    assert "latest_notification" in m_students[0]
    assert mentor_client.get("/api/faces").status_code == 403
    assert mentor_client.post("/api/camera/control", json={"action": "stop"}).status_code == 403

    # Mentor1 can notify own assigned student STU-1001, blocked (403) from STU-9999
    m_notify_ok = mentor_client.post(
        "/api/mentor/notify",
        json={"mode": "selected_student", "student_id": "STU-1001", "message": "Please return before 10 PM"},
    )
    assert m_notify_ok.status_code == 201
    notif_id = m_notify_ok.get_json()["notifications"][0]["id"]
    assert (
        mentor_client.post(
            "/api/mentor/notify",
            json={"mode": "selected_student", "student_id": "STU-9999", "message": "Blocked"},
        ).status_code
        == 403
    )

    m_dash = mentor_client.get("/dashboard").get_data(as_text=True)
    assert "Send Reminder to Assigned Student(s)" in m_dash
    assert "<th>Notification</th>" in m_dash

    # Student1 logs in -> must ONLY see STU-1001, MUST get 403 on face/camera/admin endpoints
    assert _login(student_client, "student1", "student123").status_code == 200
    s_students = student_client.get("/api/students").get_json()["students"]
    assert [s["student_id"] for s in s_students] == ["STU-1001"]
    assert s_students[0]["latest_notification"]["id"] == notif_id
    assert student_client.get("/api/faces").status_code == 403
    assert student_client.post("/api/students", json={"student_id": "X"}).status_code == 403
    assert student_client.post("/api/attendance/manual", json={"student_id": "STU-1001"}).status_code == 403

    # Student1 can acknowledge their own notification
    ack_res = student_client.post(f"/api/notifications/{notif_id}/acknowledge")
    assert ack_res.status_code == 200
    assert ack_res.get_json()["notification"]["delivery_status"] == "Acknowledged"

    s_sum = student_client.get("/api/dashboard/summary").get_json()
    assert "attendance_breakdown" in s_sum
    assert "present_days" in s_sum["attendance_breakdown"]

    s_dash = student_client.get("/dashboard").get_data(as_text=True)
    assert "My Hostel &amp; Mentor Profile" in s_dash
    assert "My Attendance Breakdown (Pie Chart)" in s_dash
    assert "studentPieCanvas" in s_dash
    assert "<th>Cutoff Status</th>" in s_dash
    assert "My Recent Notifications" in s_dash
    assert "desktopNotifBtn" in s_dash
    assert "toastStack" in s_dash
    assert "No manual scan button is required" in s_dash

    # Verify strict per-role notification isolation:
    # Admin msg ONLY to Admin, Mentor msg ONLY to Mentor, Student msg ONLY to Student
    d_admin = admin_client.post(
        "/api/notifications/demo",
        json={"mode": "admin_only", "message": "SECRET-ADMIN-MSG"},
    )
    assert d_admin.status_code == 201
    admin_msg_id = d_admin.get_json()["notifications"][0]["id"]

    m1_list = admin_client.get("/api/mentors").get_json()["mentors"]
    m1_rec = next(m for m in m1_list if m["mentor_code"] == "MNT-001")
    d_mentor = admin_client.post(
        "/api/notifications/demo",
        json={"mode": "selected_mentor", "mentor_id": m1_rec["id"], "message": "SECRET-MENTOR-MSG"},
    )
    assert d_mentor.status_code == 201
    mentor_msg_id = d_mentor.get_json()["notifications"][0]["id"]

    d_student = admin_client.post(
        "/api/notifications/demo",
        json={"mode": "selected_student", "student_id": "STU-1001", "message": "SECRET-STUDENT-MSG"},
    )
    assert d_student.status_code == 201
    student_msg_id = d_student.get_json()["notifications"][0]["id"]

    admin_feed = [n["message"] for n in admin_client.get("/api/notifications").get_json()["notifications"]]
    mentor_feed = [n["message"] for n in mentor_client.get("/api/notifications").get_json()["notifications"]]
    student_feed = [n["message"] for n in student_client.get("/api/notifications").get_json()["notifications"]]

    assert "SECRET-ADMIN-MSG" in admin_feed
    assert "SECRET-MENTOR-MSG" not in admin_feed
    assert "SECRET-STUDENT-MSG" not in admin_feed

    assert "SECRET-MENTOR-MSG" in mentor_feed
    assert "SECRET-ADMIN-MSG" not in mentor_feed
    assert "SECRET-STUDENT-MSG" not in mentor_feed
    assert "Please return before 10 PM" not in mentor_feed

    assert "SECRET-STUDENT-MSG" in student_feed
    assert "SECRET-ADMIN-MSG" not in student_feed
    assert "SECRET-MENTOR-MSG" not in student_feed

    # Cross-role acknowledge must be blocked with 403
    assert mentor_client.post(f"/api/notifications/{student_msg_id}/acknowledge").status_code == 403
    assert mentor_client.post(f"/api/notifications/{admin_msg_id}/acknowledge").status_code == 403
    assert student_client.post(f"/api/notifications/{mentor_msg_id}/acknowledge").status_code == 403
    assert student_client.post(f"/api/notifications/{admin_msg_id}/acknowledge").status_code == 403
    assert admin_client.post(f"/api/notifications/{student_msg_id}/acknowledge").status_code == 403
    assert admin_client.post(f"/api/notifications/{mentor_msg_id}/acknowledge").status_code == 403

    # Admin runs Notification Demo (broadcast) -> Admin, Student and Mentor all receive broadcast via since_id polling
    demo_bc = admin_client.post(
        "/api/notifications/demo",
        json={"mode": "custom", "message": "Pop-out broadcast test"},
    )
    assert demo_bc.status_code == 201
    bc_id = demo_bc.get_json()["notifications"][0]["id"]
    a_poll = admin_client.get(f"/api/notifications?since_id={notif_id}").get_json()["notifications"]
    s_poll = student_client.get(f"/api/notifications?since_id={notif_id}").get_json()["notifications"]
    m_poll = mentor_client.get(f"/api/notifications?since_id={notif_id}").get_json()["notifications"]
    assert any(n["id"] == bc_id for n in a_poll)
    assert any(n["id"] == bc_id for n in s_poll)
    assert any(n["id"] == bc_id for n in m_poll)

    a_dash = admin_client.get("/dashboard").get_data(as_text=True)
    assert "adminStudentsPieCanvas" in a_dash
    assert "adminFacesPieCanvas" in a_dash
    assert "tab-timeline" in a_dash
    assert "demoTimelineList" in a_dash

    tl_res = admin_client.get("/api/demo/timeline")
    assert tl_res.status_code == 200
    tl_json = tl_res.get_json()
    assert len(tl_json["stages"]) == 8
    assert len(tl_json["events"]) >= 1
    assert student_client.get("/api/demo/timeline").status_code == 403
    assert mentor_client.get("/api/demo/timeline").status_code == 403

    # Student self-service changeable options & Admin edit options
    upd_self = student_client.put(
        "/api/student/profile",
        json={
            "room_number": "D-404",
            "phone": "+91-9988776655",
            "email": "student1.updated@hostel.local",
        },
    )
    assert upd_self.status_code == 200
    assert upd_self.get_json()["student"]["room_number"] == "D-404"
    assert upd_self.get_json()["student"]["phone"] == "+91-9988776655"
    assert upd_self.get_json()["user_email"] == "student1.updated@hostel.local"
    assert mentor_client.put("/api/student/profile", json={"phone": "000"}).status_code == 403
    assert admin_client.put("/api/student/profile", json={"phone": "000"}).status_code == 403

    stu1_db_id = s_students[0]["id"]
    upd_admin = admin_client.put(
        f"/api/students/{stu1_db_id}",
        json={"room_number": "D-405", "department": "AI & DS"},
    )
    assert upd_admin.status_code == 200
    assert upd_admin.get_json()["student"]["room_number"] == "D-405"
    assert upd_admin.get_json()["student"]["department"] == "AI & DS"

    s_dash_updated = student_client.get("/dashboard").get_data(as_text=True)
    assert "studentProfileEditForm" in s_dash_updated
    a_dash_updated = admin_client.get("/dashboard").get_data(as_text=True)
    assert "editStudentPanel" in a_dash_updated

    # Verify multi-tab simultaneous session isolation within a single browser cookie jar
    single_browser = app.test_client()
    r_adm = _login(single_browser, "admin", "admin123")
    assert r_adm.status_code == 200
    tok_admin = r_adm.get_json()["tab_token"]

    # Logging in as mentor in Tab 2 overwrites cookie in same browser, then student in Tab 3 overwrites again
    r_mnt = _login(single_browser, "mentor1", "mentor123")
    assert r_mnt.status_code == 200
    tok_mentor = r_mnt.get_json()["tab_token"]

    r_stu = _login(single_browser, "student1", "student123")
    assert r_stu.status_code == 200
    tok_student = r_stu.get_json()["tab_token"]

    # Despite cookie holding Student, all 3 tabs stay authenticated independently via X-Tab-Token / ?tab_token=
    assert single_browser.get("/api/auth/me", headers={"X-Tab-Token": tok_admin}).get_json()["user"]["role"] == "admin"
    assert single_browser.get("/api/auth/me", headers={"X-Tab-Token": tok_mentor}).get_json()["user"]["role"] == "mentor"
    assert single_browser.get("/api/auth/me", headers={"X-Tab-Token": tok_student}).get_json()["user"]["role"] == "student"

    d_admin = single_browser.get(f"/dashboard?tab_token={tok_admin}").get_data(as_text=True)
    d_mentor = single_browser.get(f"/dashboard?tab_token={tok_mentor}").get_data(as_text=True)
    d_student = single_browser.get(f"/dashboard?tab_token={tok_student}").get_data(as_text=True)
    assert 'data-role="admin"' in d_admin
    assert 'data-role="mentor"' in d_mentor
    assert 'data-role="student"' in d_student
    # Opening /login while already signed in must still serve login page so new tabs can sign in
    assert single_browser.get("/login").status_code == 200
    # Signing out Tab 2 (Mentor) must not invalidate Tab 1 (Admin) or Tab 3 (Student)
    assert single_browser.post("/api/auth/logout", headers={"X-Tab-Token": tok_mentor}).status_code == 200
    assert single_browser.get("/api/auth/me", headers={"X-Tab-Token": tok_admin}).status_code == 200
    assert single_browser.get("/api/auth/me", headers={"X-Tab-Token": tok_student}).status_code == 200

    # Test 8:30 PM -> 9:00 PM (+5 min) Fast-Forward Curfew Demo across Admin, Mentor, Student
    assert mentor_client.post("/api/demo/fast-forward", json={"action": "step"}).status_code == 403
    assert student_client.post("/api/demo/fast-forward", json={"action": "step"}).status_code == 403

    ff_init = admin_client.get("/api/demo/fast-forward")
    assert ff_init.status_code == 200 and ff_init.get_json()["sim"]["step_index"] == -1
    assert len(ff_init.get_json()["sim"]["slots"]) == 7

    # Step through all 7 slots: 8:30, 8:35, 8:40, 8:45, 8:50, 8:55, 9:00
    expected_times = ["20:30", "20:35", "20:40", "20:45", "20:50", "20:55", "21:00"]
    last_ff_notifs = []
    for t24 in expected_times:
        step_res = admin_client.post("/api/demo/fast-forward", json={"action": "step"})
        assert step_res.status_code == 201
        sj = step_res.get_json()
        assert sj["sim"]["current_time_24h"] == t24
        last_ff_notifs = sj["notifications"]
    assert step_res.get_json()["sim"]["is_complete"] is True
    assert all(sl["done"] and sl["run"] is not None for sl in step_res.get_json()["sim"]["slots"])
    assert "ffRuntimeLine" in admin_client.get("/dashboard").get_data(as_text=True)

    # Confirm 9:00 PM Absent Reminder notifications exist and remain strictly role-isolated
    assert any(n["recipient_role"] == "admin" and "9:00 PM" in n["message"] and "Absent Reminder" in n["message"] for n in last_ff_notifs)
    assert any(n["recipient_role"] == "mentor" and "9:00 PM" in n["message"] and "Absent Reminder" in n["message"] for n in last_ff_notifs)
    assert any(n["recipient_role"] == "student" and "9:00 PM" in n["message"] and "Absent Reminder" in n["message"] for n in last_ff_notifs)

    adm_ff_feed = admin_client.get("/api/notifications").get_json()["notifications"]
    stu_ff_feed = student_client.get("/api/notifications").get_json()["notifications"]
    mnt_ff_feed = mentor_client.get("/api/notifications").get_json()["notifications"]
    assert all(n["recipient_role"] in ("admin", "broadcast") for n in adm_ff_feed)
    assert all(n["recipient_role"] in ("student", "broadcast") for n in stu_ff_feed)
    assert all(n["recipient_role"] in ("mentor", "broadcast") for n in mnt_ff_feed)

    # Reset works cleanly
    ff_reset = admin_client.post("/api/demo/fast-forward", json={"action": "reset"})
    assert ff_reset.status_code == 200 and ff_reset.get_json()["sim"]["step_index"] == -1

    # Verify clickable Registered Students Folder in Student tab (auto-includes newly created Kavin + pops Present alert)
    assert admin_client.get("/api/student/folders").status_code == 403
    assert mentor_client.get("/api/student/folders").status_code == 403
    assert admin_client.post("/api/student/switch", json={"student_id": "STU-1001"}).status_code == 403

    kavin_res = admin_client.post(
        "/api/students",
        json={"student_id": "STU-KAVIN", "name": "Kavin", "department": "ECE", "room_number": "B-201"},
    )
    assert kavin_res.status_code == 201
    kavin_db_id = kavin_res.get_json()["student"]["id"]

    folders_res = student_client.get("/api/student/folders")
    assert folders_res.status_code == 200
    folder_ids = [f["student_id"] for f in folders_res.get_json()["folders"]]
    assert "STU-KAVIN" in folder_ids
    assert "STU-1001" in folder_ids

    sw_res = student_client.post("/api/student/switch", json={"student_db_id": kavin_db_id})
    assert sw_res.status_code == 200
    kavin_tab_tok = sw_res.get_json()["tab_token"]
    kavin_dash = student_client.get(f"/dashboard?tab_token={kavin_tab_tok}").get_data(as_text=True)
    assert 'data-role="student"' in kavin_dash
    assert "studentFoldersCard" in kavin_dash

    # When Kavin marks attendance, Kavin's Student tab gets automatic "You are Present!" notification
    assert admin_client.post("/api/attendance/manual", json={"student_id": "STU-KAVIN", "status": "Present"}).status_code == 200
    kavin_notifs = student_client.get(
        "/api/notifications", headers={"X-Tab-Token": kavin_tab_tok}
    ).get_json()["notifications"]
    assert any("You are Present!" in n["message"] and "Kavin" in n["message"] for n in kavin_notifs)

    # Admin one-click Open Student Tab & classic /login demo pills
    open_stu = admin_client.post("/api/admin/open-student-tab", json={})
    assert open_stu.status_code == 200 and open_stu.get_json()["url"].startswith("/dashboard?tab_token=")
    assert student_client.post("/api/admin/open-student-tab", json={}).status_code == 403
    assert mentor_client.post("/api/admin/open-student-tab", json={}).status_code == 403

    login_html_pills = admin_client.get("/login").get_data(as_text=True)
    assert 'data-user="admin"' in login_html_pills
    assert 'data-user="mentor1"' in login_html_pills
    assert 'data-user="student1"' in login_html_pills

    # Even if student1 is deleted in Admin, clicking Student (student1/student123) signs cleanly into Student portal
    assert admin_client.delete(f"/api/students/{stu1_db_id}").status_code == 200
    re_cli = app.test_client()
    assert _login(re_cli, "student1", "wrongpass").status_code == 401
    assert _login(re_cli, "student1", "student123").status_code == 200
    sse_res = re_cli.get("/api/notifications/stream?once=1")
    assert sse_res.status_code == 200
    assert "text/event-stream" in sse_res.content_type
    assert b'"connected"' in sse_res.data

    # Verify Activity_Logs & Hardware_Logs recorded actions
    act_logs = admin_client.get("/api/activity/logs").get_json()["logs"]
    assert any(l["action"] == "LOGIN" for l in act_logs)
    assert any(l["action"] == "MENTOR_NOTIFY" for l in act_logs)
    assert any(l["action"] == "NOTIFICATION_ACK" for l in act_logs)
    assert any(l["action"] == "STUDENT_UPDATE_PROFILE" for l in act_logs)
    assert any(l["action"] == "UPDATE_STUDENT" for l in act_logs)
    assert any(l["action"] == "FAST_FORWARD_DEMO" for l in act_logs)
    assert any(l["action"] == "STUDENT_FOLDER_SWITCH" for l in act_logs)
    assert any(l["action"] == "ADMIN_OPEN_STUDENT_TAB" for l in act_logs)
    hw_logs = admin_client.get("/api/hardware/logs").get_json()["logs"]
    assert any(l["device_type"] == "ESP32" for l in hw_logs)
