# Hostel Attendance System (Always-On Camera & SQLite Backend)

A Python Flask + SQLAlchemy + SQLite hostel attendance monitoring application featuring continuous automatic face recognition and role-based dashboards for Admins, Mentors, and Students.

## Running the Application

```powershell
.venv\Scripts\python.exe app.py
```

Open `http://127.0.0.1:5000` in your browser (`http://127.0.0.1` / `http://localhost` enables browser `getUserMedia` camera access).

### Seeded Accounts

- **Admin**: `admin` / `admin123`
- **Mentor**: `mentor1` / `mentor123`
- **Student**: `student1` / `student123`

## Running Verification Tests

```powershell
.venv\Scripts\python.exe -m pytest -v
```
