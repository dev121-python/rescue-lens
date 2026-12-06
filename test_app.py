"""
test_app.py - tests for the web app. Claude and Google are faked, so no
API keys are needed.

Usage (with venv active):
    pip install pytest
    python -m pytest test_app.py
"""

import io
import os

os.environ.setdefault("DATABASE_URL", "sqlite://")  # in-memory, before app import

import pytest
from PIL import Image

import app as app_module
import auth
from app import clean_phone, create_app
from models import CaseEvent, Report, ReportAttempt, Rescuer, db

ADMIN = "admin@example.com"

FAKE_TRIAGE = {
    "is_animal": True,
    "animal": "dog",
    "visible_issues": ["limping on front left leg"],
    "urgency": "urgent",
    "confidence": "medium",
    "dos": ["Keep a safe distance"],
    "donts": ["Do not grab the dog"],
    "summary_for_rescuer": "Adult dog limping on front left leg. Urgent.",
}


@pytest.fixture
def flask_app(tmp_path, monkeypatch):
    monkeypatch.setenv("ADMIN_EMAILS", ADMIN)
    monkeypatch.setattr(app_module.triage_module, "triage", lambda path, note="": dict(FAKE_TRIAGE))
    flask_app = create_app({
        "TESTING": True,
        "SQLALCHEMY_DATABASE_URI": "sqlite://",
        "UPLOAD_FOLDER": str(tmp_path),
        "CSRF_ENABLED": False,
        "GOOGLE_CLIENT_ID": "test-id",
        "GOOGLE_CLIENT_SECRET": "test-secret",
    })
    with flask_app.app_context():
        yield flask_app
        db.drop_all()


@pytest.fixture
def client(flask_app):
    with flask_app.test_client() as test_client:
        yield test_client


def sign_in(client, email):
    with client.session_transaction() as session:
        session["email"] = email


def add_partner(name="Paws Chennai", email="paws@gmail.com", city="Chennai", kind="rescue_group",
                phone="919876543210"):
    rescuer = Rescuer(name=name, email=email, city=city, kind=kind, phone=phone)
    db.session.add(rescuer)
    db.session.commit()
    return rescuer


def photo_file(name="dog.jpg", exif=None, size=(20, 20)):
    buffer = io.BytesIO()
    Image.new("RGB", size, "brown").save(buffer, format="JPEG", exif=exif or b"")
    buffer.seek(0)
    return (buffer, name)


def submit_report(client, **fields):
    data = {"photo": photo_file(), **fields}
    client.post("/report", data=data, content_type="multipart/form-data")
    return Report.query.order_by(Report.id.desc()).first()


# ---- Helpers --------------------------------------------------------------
def test_clean_phone():
    assert clean_phone("98765 43210") == "919876543210"
    assert clean_phone("+91-98765-43210") == "919876543210"
    assert clean_phone("") == ""


# ---- Public reporting (no sign-in) ----------------------------------------
def test_home_page(client):
    response = client.get("/")
    assert response.status_code == 200
    assert b"Found an injured animal?" in response.data


def test_report_flow_shows_local_partners(client):
    add_partner()
    add_partner("Delhi Helpers", "delhi@gmail.com", "Delhi", phone="919123456780")

    response = client.post("/report", data={
        "photo": photo_file(), "note": "hit by bike", "city": "chennai",
        "location_text": "Near Gate 2", "latitude": "13.08", "longitude": "80.27",
        "reporter_phone": "9000000000",
    }, content_type="multipart/form-data", follow_redirects=True)

    page = response.get_data(as_text=True)
    assert response.status_code == 200
    assert "Urgent" in page
    assert "limping on front left leg" in page
    assert "Paws Chennai" in page
    assert "Delhi Helpers" not in page
    assert "https://wa.me/919876543210?text=" in page
    assert "Manage this case" not in page       # passerby can't manage
    assert "+919000000000</a>" not in page      # reporter phone hidden from public

    report = Report.query.one()
    assert len(report.public_id) == 32
    assert report.maps_link() == "https://maps.google.com/?q=13.08,80.27"


def test_falls_back_to_all_partners(client):
    add_partner("Delhi Helpers", "delhi@gmail.com", "Delhi")
    report = submit_report(client, city="Pune")
    assert "Delhi Helpers" in client.get(f"/r/{report.public_id}").get_data(as_text=True)


def test_vets_listed_first_for_critical(client, monkeypatch):
    add_partner("A Rescue", "a@gmail.com")
    add_partner("Z Vet", "z@gmail.com", kind="vet")
    monkeypatch.setattr(app_module.triage_module, "triage",
                        lambda path, note="": {**FAKE_TRIAGE, "urgency": "critical"})
    report = submit_report(client, city="Chennai")
    page = client.get(f"/r/{report.public_id}").get_data(as_text=True)
    assert page.index("Z Vet") < page.index("A Rescue")


def test_old_numeric_ids_do_not_work(client):
    submit_report(client)
    assert client.get("/r/1").status_code == 404


def test_rejects_non_image(client):
    response = client.post("/report", data={"photo": (io.BytesIO(b"not an image"), "x.jpg")},
                           content_type="multipart/form-data", follow_redirects=True)
    assert b"Please choose a photo" in response.data
    assert Report.query.count() == 0


def test_triage_failure_shows_error(client, monkeypatch):
    def broken(path, note=""):
        raise RuntimeError("API down")
    monkeypatch.setattr(app_module.triage_module, "triage", broken)
    response = client.post("/report", data={"photo": photo_file()},
                           content_type="multipart/form-data", follow_redirects=True)
    assert b"could not analyse the photo" in response.data
    assert Report.query.count() == 0


def test_whatsapp_tap_marks_alerted(client):
    report = submit_report(client)
    assert client.post(f"/r/{report.public_id}/alerted").status_code == 204
    assert db.session.get(Report, report.id).status == "alerted"


def test_public_cannot_change_status(client):
    report = submit_report(client)
    response = client.post(f"/r/{report.public_id}/status", data={"status": "closed"})
    assert response.status_code == 302 and "/login" in response.location
    assert db.session.get(Report, report.id).status == "new"


def test_photo_is_stored_cleaned_and_served(client):
    exif = Image.Exif()
    exif[0x0110] = "Secret Phone Model"  # camera model tag
    exif[0x8825] = {2: (13.0, 5.0, 0.0)}  # GPS info
    report = submit_report(client, photo=photo_file(exif=exif.tobytes(), size=(3000, 2000)))

    stored = Image.open(io.BytesIO(report.photo_data))
    assert stored.format == "JPEG"
    assert max(stored.size) == 1600            # shrunk
    assert len(stored.getexif()) == 0           # no hidden data left
    assert b"Secret Phone Model" not in report.photo_data

    response = client.get(f"/photo/{report.public_id}.jpg")
    assert response.status_code == 200
    assert response.mimetype == "image/jpeg"
    assert client.get("/photo/nope.jpg").status_code == 404


def test_rejects_other_file_types(client):
    buffer = io.BytesIO()
    Image.new("RGB", (20, 20)).save(buffer, format="BMP")
    buffer.seek(0)
    response = client.post("/report", data={"photo": (buffer, "x.bmp")},
                           content_type="multipart/form-data", follow_redirects=True)
    assert b"Please choose a photo" in response.data


def test_daily_limit_per_ip(client, flask_app):
    add_partner()
    for _ in range(flask_app.config["REPORTS_PER_DAY"]):
        assert client.post("/report", data={"photo": photo_file()},
                           content_type="multipart/form-data").status_code == 302

    response = client.post("/report", data={"photo": photo_file()}, content_type="multipart/form-data")
    assert response.status_code == 429
    page = response.get_data(as_text=True)
    assert "You've sent 5 reports today" in page
    assert "about 24 hours" in page
    assert "Paws Chennai" in page               # emergency contacts still shown
    assert Report.query.count() == 5

    # A different visitor is not affected.
    other = client.post("/report", data={"photo": photo_file()}, content_type="multipart/form-data",
                        environ_base={"REMOTE_ADDR": "10.0.0.9"})
    assert other.status_code == 302


def test_old_attempts_expire(client, flask_app):
    from datetime import timedelta
    from models import utc_now
    with flask_app.test_request_context(environ_base={"REMOTE_ADDR": "127.0.0.1"}):
        hashed = app_module.ip_hash(flask_app)
    for _ in range(5):
        db.session.add(ReportAttempt(ip_hash=hashed, created_at=utc_now() - timedelta(hours=25)))
    db.session.commit()
    assert client.post("/report", data={"photo": photo_file()},
                       content_type="multipart/form-data").status_code == 302


def test_failed_triage_still_counts(client, monkeypatch):
    monkeypatch.setattr(app_module.triage_module, "triage",
                        lambda path, note="": (_ for _ in ()).throw(RuntimeError("down")))
    client.post("/report", data={"photo": photo_file()}, content_type="multipart/form-data")
    assert ReportAttempt.query.count() == 1


def test_ip_is_not_stored(client):
    client.post("/report", data={"photo": photo_file()}, content_type="multipart/form-data")
    attempt = ReportAttempt.query.one()
    assert "127.0.0.1" not in attempt.ip_hash and len(attempt.ip_hash) == 64


def test_staff_are_not_limited(client):
    sign_in(client, ADMIN)
    for _ in range(7):
        client.post("/report", data={"photo": photo_file()}, content_type="multipart/form-data")
    assert Report.query.count() == 7


def test_app_name_setting(flask_app, client):
    flask_app.config["APP_NAME"] = "Piddu"
    page = client.get("/").get_data(as_text=True)
    assert "Piddu" in page and "Strayline" not in page


def test_postgres_url_is_fixed(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgres://u:p@host/db")
    assert app_module.database_url() == "postgresql+psycopg://u:p@host/db"


# ---- Sign-in ----------------------------------------------------------------
def fake_google(monkeypatch, email, verified=True):
    token = {"userinfo": {"email": email, "email_verified": verified, "name": "Test User"}}
    monkeypatch.setattr(auth.oauth.google, "authorize_access_token", lambda: token)


def test_admin_google_sign_in(client, monkeypatch):
    fake_google(monkeypatch, ADMIN.upper())  # case shouldn't matter
    response = client.get("/auth/callback")
    assert response.location.endswith("/home")
    assert client.get("/admin").status_code == 200


def test_partner_google_sign_in(client, monkeypatch):
    add_partner()
    fake_google(monkeypatch, "paws@gmail.com")
    client.get("/auth/callback")
    assert client.get("/dashboard").status_code == 200
    assert client.get("/admin").status_code == 403


def test_unknown_google_account_refused(client, monkeypatch):
    fake_google(monkeypatch, "stranger@gmail.com")
    response = client.get("/auth/callback", follow_redirects=True)
    assert b"is not registered" in response.data
    assert client.get("/dashboard").status_code == 302


def test_unverified_email_refused(client, monkeypatch):
    fake_google(monkeypatch, ADMIN, verified=False)
    response = client.get("/auth/callback", follow_redirects=True)
    assert b"not verified" in response.data


def test_removed_partner_loses_access(client):
    rescuer = add_partner()
    sign_in(client, "paws@gmail.com")
    assert client.get("/dashboard").status_code == 200
    db.session.delete(rescuer)
    db.session.commit()
    assert client.get("/dashboard").status_code == 302


def test_logout(client):
    sign_in(client, ADMIN)
    client.post("/logout")
    assert client.get("/admin").status_code == 302


# ---- Partner dashboard & case actions ---------------------------------------
def test_partner_sees_only_their_city(client):
    add_partner()
    submit_report(client, city="Chennai")
    submit_report(client, city="Delhi", location_text="Connaught Place")
    sign_in(client, "paws@gmail.com")
    page = client.get("/dashboard").get_data(as_text=True)
    assert page.count('class="case ') == 1
    assert "Connaught Place" not in page


def test_partner_claims_and_updates_case(client):
    rescuer = add_partner()
    report = submit_report(client, city="Chennai", reporter_phone="9000000000")
    sign_in(client, "paws@gmail.com")

    page = client.get(f"/r/{report.public_id}").get_data(as_text=True)
    assert "Take this case" in page
    assert "+919000000000" in page  # staff can see the reporter's phone

    client.post(f"/r/{report.public_id}/claim")
    report = db.session.get(Report, report.id)
    assert report.claimed_by_id == rescuer.id and report.status == "accepted"

    client.post(f"/r/{report.public_id}/status", data={"status": "rescued"})
    assert db.session.get(Report, report.id).status == "rescued"


def test_partner_cannot_touch_other_city(client):
    add_partner()
    report = submit_report(client, city="Delhi")
    sign_in(client, "paws@gmail.com")
    assert client.post(f"/r/{report.public_id}/claim").status_code == 403
    assert client.post(f"/r/{report.public_id}/status", data={"status": "closed"}).status_code == 403


def test_cannot_claim_taken_case(client):
    add_partner()
    other = add_partner("Other", "other@gmail.com", phone="919111111111")
    report = submit_report(client, city="Chennai")
    report.claimed_by_id = other.id
    db.session.commit()
    sign_in(client, "paws@gmail.com")
    client.post(f"/r/{report.public_id}/claim")
    assert db.session.get(Report, report.id).claimed_by_id == other.id


# ---- Admin -------------------------------------------------------------------
def test_only_admin_can_add_partners(client):
    add_partner()
    sign_in(client, "paws@gmail.com")
    response = client.post("/admin/partners", data={
        "name": "X", "kind": "vet", "email": "x@gmail.com", "phone": "9876543210", "city": "Goa"})
    assert response.status_code == 403
    assert Rescuer.query.count() == 1


def test_admin_adds_and_removes_partner(client):
    sign_in(client, ADMIN)
    client.post("/admin/partners", data={
        "name": "O'Brien Vets", "kind": "vet", "email": "Vet@Gmail.com",
        "phone": "98765 43210", "city": "Goa"})
    vet = Rescuer.query.one()
    assert vet.kind == "vet" and vet.email == "vet@gmail.com" and vet.phone == "919876543210"
    assert "O\\u0027Brien" in client.get("/admin").get_data(as_text=True)

    report = submit_report(client, city="Goa")
    report.claimed_by_id, report.status = vet.id, "accepted"
    db.session.commit()

    client.post(f"/admin/partners/{vet.id}/delete")
    assert Rescuer.query.count() == 0
    report = db.session.get(Report, report.id)
    assert report.claimed_by_id is None and report.status == "alerted"


def test_admin_partner_validation(client):
    sign_in(client, ADMIN)
    bad = [
        {"name": "", "kind": "vet", "email": "a@gmail.com", "phone": "9876543210", "city": "Goa"},
        {"name": "A", "kind": "vet", "email": "not-an-email", "phone": "9876543210", "city": "Goa"},
        {"name": "A", "kind": "vet", "email": "a@gmail.com", "phone": "123", "city": "Goa"},
        {"name": "A", "kind": "boss", "email": "a@gmail.com", "phone": "9876543210", "city": "Goa"},
        {"name": "A", "kind": "vet", "email": ADMIN, "phone": "9876543210", "city": "Goa"},
    ]
    for form in bad:
        client.post("/admin/partners", data=form)
    assert Rescuer.query.count() == 0


# ---- Case history ------------------------------------------------------------
def actions(report):
    return [(e.action, e.from_status, e.to_status, e.rescuer_name, e.actor_role)
            for e in CaseEvent.query.filter_by(report_id=report.id).order_by(CaseEvent.id)]


def test_full_case_history(client):
    add_partner()
    report = submit_report(client, city="Chennai")
    client.post(f"/r/{report.public_id}/alerted")
    client.post(f"/r/{report.public_id}/alerted")          # second tap: no duplicate

    sign_in(client, "paws@gmail.com")
    client.post(f"/r/{report.public_id}/claim")
    client.post(f"/r/{report.public_id}/status", data={"status": "accepted"})  # no change: not logged
    client.post(f"/r/{report.public_id}/status", data={"status": "rescued"})

    assert actions(report) == [
        ("reported", None, "new", "", "public"),
        ("alerted", "new", "alerted", "", "public"),
        ("claimed", "alerted", "accepted", "Paws Chennai", "rescue_group"),
        ("status_changed", "accepted", "rescued", "Paws Chennai", "rescue_group"),
    ]
    event = CaseEvent.query.filter_by(action="claimed").one()
    assert event.actor_email == "paws@gmail.com" and event.created_at is not None


def test_admin_status_change_credits_the_claiming_partner(client):
    rescuer = add_partner()
    report = submit_report(client, city="Chennai")
    report.claimed_by_id, report.status = rescuer.id, "accepted"
    db.session.commit()
    sign_in(client, ADMIN)
    client.post(f"/r/{report.public_id}/status", data={"status": "rescued"})
    last = actions(report)[-1]
    assert last == ("status_changed", "accepted", "rescued", "Paws Chennai", "admin")


def test_history_survives_partner_removal(client):
    rescuer = add_partner()
    report = submit_report(client, city="Chennai")
    sign_in(client, "paws@gmail.com")
    client.post(f"/r/{report.public_id}/claim")
    client.post(f"/r/{report.public_id}/release")
    client.post(f"/r/{report.public_id}/claim")

    sign_in(client, ADMIN)
    client.post(f"/admin/partners/{rescuer.id}/delete")
    assert [a[0] for a in actions(report)] == ["reported", "claimed", "released", "claimed", "auto_released"]
    assert actions(report)[-1][3] == "Paws Chennai"  # name kept after removal


def test_history_shown_to_staff_only(client):
    add_partner()
    report = submit_report(client, city="Chennai")
    assert "Case history" not in client.get(f"/r/{report.public_id}").get_data(as_text=True)
    sign_in(client, "paws@gmail.com")
    page = client.get(f"/r/{report.public_id}").get_data(as_text=True)
    assert "Case history" in page and "Reported" in page


# ---- CSRF ----------------------------------------------------------------------
def test_csrf_blocks_forms_without_token(flask_app):
    flask_app.config["CSRF_ENABLED"] = True
    client = flask_app.test_client()
    sign_in(client, ADMIN)
    form = {"name": "A", "kind": "vet", "email": "a@gmail.com", "phone": "9876543210", "city": "Goa"}

    assert client.post("/admin/partners", data=form).status_code == 400

    client.get("/admin")  # page load creates the token
    with client.session_transaction() as session:
        token = session["_csrf"]
    client.post("/admin/partners", data={**form, "csrf_token": token})
    assert Rescuer.query.count() == 1
