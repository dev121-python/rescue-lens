"""
test_app.py - tests for the web app. Claude is faked, so no API key needed.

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
from app import Report, Rescuer, clean_phone, create_app, db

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
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module.triage_module, "triage", lambda path, note="": dict(FAKE_TRIAGE))
    flask_app = create_app({
        "TESTING": True,
        "SQLALCHEMY_DATABASE_URI": "sqlite://",
        "UPLOAD_FOLDER": str(tmp_path),
    })
    with flask_app.test_client() as test_client:
        with flask_app.app_context():
            yield test_client
            db.drop_all()


def photo_file(name="dog.jpg"):
    buffer = io.BytesIO()
    Image.new("RGB", (20, 20), "brown").save(buffer, format="JPEG")
    buffer.seek(0)
    return (buffer, name)


def test_clean_phone():
    assert clean_phone("98765 43210") == "919876543210"
    assert clean_phone("+91-98765-43210") == "919876543210"
    assert clean_phone("") == ""


def test_home_page(client):
    response = client.get("/")
    assert response.status_code == 200
    assert b"Found an injured animal?" in response.data


def test_report_flow_with_local_rescuer(client):
    client.post("/rescuers", data={"name": "Paws Chennai", "phone": "9876543210", "city": "Chennai"}, follow_redirects=True)
    client.post("/rescuers", data={"name": "Delhi Helpers", "phone": "9123456780", "city": "Delhi"}, follow_redirects=True)

    response = client.post("/report", data={
        "photo": photo_file(),
        "note": "hit by bike",
        "city": "chennai",
        "location_text": "Near Gate 2",
        "latitude": "13.08",
        "longitude": "80.27",
    }, content_type="multipart/form-data", follow_redirects=True)

    assert response.status_code == 200
    page = response.get_data(as_text=True)
    assert "URGENT" in page
    assert "limping on front left leg" in page
    assert "Paws Chennai" in page
    assert "Delhi Helpers" not in page  # only local rescuers shown
    assert "https://wa.me/919876543210?text=" in page

    report = Report.query.one()
    assert report.urgency == "urgent"
    assert report.maps_link() == "https://maps.google.com/?q=13.08,80.27"


def test_falls_back_to_all_rescuers(client):
    client.post("/rescuers", data={"name": "Delhi Helpers", "phone": "9123456780", "city": "Delhi"}, follow_redirects=True)
    response = client.post("/report", data={"photo": photo_file(), "city": "Pune"},
                           content_type="multipart/form-data", follow_redirects=True)
    assert "Delhi Helpers" in response.get_data(as_text=True)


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


def test_status_update_and_cases_list(client):
    client.post("/report", data={"photo": photo_file()}, content_type="multipart/form-data")
    report = Report.query.one()
    client.post(f"/report/{report.id}/status", data={"status": "rescued"})
    assert db.session.get(Report, report.id).status == "rescued"
    assert client.get("/reports").status_code == 200


def test_rescuer_validation_and_delete(client):
    client.post("/rescuers", data={"name": "", "phone": "1", "city": ""})
    assert Rescuer.query.count() == 0
    client.post("/rescuers", data={"name": "O'Brien Trust", "phone": "9876543210", "city": "Goa"})
    rescuer = Rescuer.query.one()
    assert "O\\u0027Brien" in client.get("/rescuers").get_data(as_text=True)
    client.post(f"/rescuers/{rescuer.id}/delete")
    assert Rescuer.query.count() == 0
