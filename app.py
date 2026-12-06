"""
app.py - the Rescue Lens web app.

Flow:
    1. A passerby uploads a photo of an injured street animal (+ optional
       note and location).
    2. triage.py asks Claude for an urgency level and safe first steps.
    3. The result page shows what to do right now, plus one-tap WhatsApp
       buttons that send the report to local rescuers.

Run it (with venv active):
    flask --app app run --debug
"""

import os
import uuid
from datetime import datetime, timezone
from urllib.parse import quote

from dotenv import load_dotenv
from flask import Flask, abort, flash, redirect, render_template, request, url_for
from flask_sqlalchemy import SQLAlchemy
from PIL import Image, UnidentifiedImageError

import triage as triage_module

load_dotenv()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOAD_FOLDER = os.path.join(BASE_DIR, "static", "uploads")
ALLOWED_EXTENSIONS = {"jpg", "jpeg", "png", "webp"}

URGENCY_ORDER = ["critical", "urgent", "stable", "unclear"]
URGENCY_LABELS = {
    "critical": "CRITICAL - act now",
    "urgent": "URGENT - needs help within hours",
    "stable": "STABLE - still worth reporting",
    "unclear": "UNCLEAR - could not judge from photo",
}
STATUSES = ["new", "alerted", "rescued", "closed"]


# ---------------------------------------------------------------------------
# 1. App + database setup
# ---------------------------------------------------------------------------
db = SQLAlchemy()


def create_app(config=None):
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=os.environ.get("SECRET_KEY", "dev-only-change-me"),
        SQLALCHEMY_DATABASE_URI=os.environ.get(
            "DATABASE_URL", "sqlite:///" + os.path.join(BASE_DIR, "rescue_lens.db")
        ),
        MAX_CONTENT_LENGTH=10 * 1024 * 1024,  # 10 MB upload limit
        UPLOAD_FOLDER=UPLOAD_FOLDER,
    )
    if config:
        app.config.update(config)

    os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)
    db.init_app(app)
    with app.app_context():
        db.create_all()

    register_routes(app)
    return app


# ---------------------------------------------------------------------------
# 2. Database tables
# ---------------------------------------------------------------------------
def utc_now():
    return datetime.now(timezone.utc)


class Rescuer(db.Model):
    """A local rescuer / NGO who can receive WhatsApp alerts."""

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    phone = db.Column(db.String(20), nullable=False)  # digits only, with country code
    city = db.Column(db.String(80), nullable=False)
    area = db.Column(db.String(120), default="")
    animals = db.Column(db.String(120), default="")  # e.g. "dogs, cats"
    created_at = db.Column(db.DateTime(timezone=True), default=utc_now)


class Report(db.Model):
    """One photo submitted by a passerby, with Claude's triage."""

    id = db.Column(db.Integer, primary_key=True)
    photo = db.Column(db.String(200), nullable=False)  # file name in uploads/
    note = db.Column(db.Text, default="")
    city = db.Column(db.String(80), default="")
    location_text = db.Column(db.String(300), default="")
    latitude = db.Column(db.Float)
    longitude = db.Column(db.Float)
    reporter_phone = db.Column(db.String(20), default="")

    animal = db.Column(db.String(80), default="unknown")
    is_animal = db.Column(db.Boolean, default=True)
    urgency = db.Column(db.String(20), default="unclear")
    confidence = db.Column(db.String(20), default="low")
    triage = db.Column(db.JSON, default=dict)  # the full report from Claude

    status = db.Column(db.String(20), default="new")
    created_at = db.Column(db.DateTime(timezone=True), default=utc_now)

    def maps_link(self):
        if self.latitude is not None and self.longitude is not None:
            return f"https://maps.google.com/?q={self.latitude},{self.longitude}"
        if self.location_text:
            return "https://maps.google.com/?q=" + quote(self.location_text)
        return ""


# ---------------------------------------------------------------------------
# 3. Small helpers
# ---------------------------------------------------------------------------
def clean_phone(raw):
    """Keep digits only. Add India's 91 code to plain 10-digit numbers."""
    digits = "".join(ch for ch in (raw or "") if ch.isdigit())
    if len(digits) == 10:
        digits = "91" + digits
    return digits


def parse_float(raw, low, high):
    """Turn form text into a float within [low, high], or None."""
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if low <= value <= high else None


def save_photo(file_storage, folder):
    """Check the upload is a real image and save it under a random name.

    Returns the saved file name, or None if the file is not a usable image.
    """
    if not file_storage or not file_storage.filename:
        return None
    ext = file_storage.filename.rsplit(".", 1)[-1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        return None

    # Make sure it really is an image (not just named .jpg).
    try:
        Image.open(file_storage.stream).verify()
    except (UnidentifiedImageError, OSError, SyntaxError):
        return None
    file_storage.stream.seek(0)

    name = f"{uuid.uuid4().hex}.{ext}"
    file_storage.save(os.path.join(folder, name))
    return name


def alert_message(report, report_url):
    """The WhatsApp text sent to a rescuer."""
    data = report.triage or {}
    lines = [
        f"🚨 Rescue Lens alert - {report.urgency.upper()}",
        f"Animal: {report.animal}",
        data.get("summary_for_rescuer", ""),
    ]
    issues = data.get("visible_issues") or []
    if issues:
        lines.append("Visible: " + "; ".join(issues))
    if report.note:
        lines.append(f"Reporter's note: {report.note}")
    if report.location_text:
        lines.append(f"Location: {report.location_text}")
    if report.maps_link():
        lines.append(f"Map: {report.maps_link()}")
    if report.reporter_phone:
        lines.append(f"Reporter contact: +{report.reporter_phone}")
    lines.append(f"Photo & details: {report_url}")
    return "\n".join(line for line in lines if line)


def whatsapp_link(phone, text):
    """A click-to-chat link. No phone = user picks the chat themselves."""
    base = f"https://wa.me/{phone}" if phone else "https://wa.me/"
    return f"{base}?text={quote(text)}"


def rescuers_for(report):
    """Rescuers in the report's city first; if none, everyone."""
    if report.city:
        local = (
            Rescuer.query.filter(db.func.lower(Rescuer.city) == report.city.lower())
            .order_by(Rescuer.name)
            .all()
        )
        if local:
            return local, True
    return Rescuer.query.order_by(Rescuer.city, Rescuer.name).all(), False


# ---------------------------------------------------------------------------
# 4. Pages
# ---------------------------------------------------------------------------
def register_routes(app):
    @app.context_processor
    def template_globals():
        return {"URGENCY_LABELS": URGENCY_LABELS, "STATUSES": STATUSES}

    @app.errorhandler(413)
    def too_large(_error):
        flash("That photo is too big. Please use one under 10 MB.", "error")
        return redirect(url_for("index"))

    @app.get("/")
    def index():
        cities = [
            row[0]
            for row in db.session.query(Rescuer.city).distinct().order_by(Rescuer.city)
        ]
        return render_template("index.html", cities=cities)

    @app.post("/report")
    def create_report():
        photo_name = save_photo(request.files.get("photo"), app.config["UPLOAD_FOLDER"])
        if not photo_name:
            flash("Please choose a photo (JPG, PNG or WEBP).", "error")
            return redirect(url_for("index"))

        note = request.form.get("note", "").strip()[:1000]
        photo_path = os.path.join(app.config["UPLOAD_FOLDER"], photo_name)

        try:
            result = triage_module.triage(photo_path, note)
        except Exception as error:  # API down, missing key, etc.
            app.logger.exception("Triage failed")
            os.remove(photo_path)
            flash(
                "Sorry, we could not analyse the photo right now. "
                "Please call a local rescue group directly, and try again. "
                f"({type(error).__name__})",
                "error",
            )
            return redirect(url_for("index"))

        urgency = result.get("urgency", "unclear")
        if urgency not in URGENCY_ORDER:
            urgency = "unclear"

        report = Report(
            photo=photo_name,
            note=note,
            city=request.form.get("city", "").strip()[:80],
            location_text=request.form.get("location_text", "").strip()[:300],
            latitude=parse_float(request.form.get("latitude"), -90, 90),
            longitude=parse_float(request.form.get("longitude"), -180, 180),
            reporter_phone=clean_phone(request.form.get("reporter_phone")),
            animal=str(result.get("animal", "unknown"))[:80],
            is_animal=bool(result.get("is_animal", True)),
            urgency=urgency,
            confidence=result.get("confidence", "low"),
            triage=result,
        )
        db.session.add(report)
        db.session.commit()
        return redirect(url_for("show_report", report_id=report.id))

    @app.get("/report/<int:report_id>")
    def show_report(report_id):
        report = db.session.get(Report, report_id) or abort(404)
        report_url = url_for("show_report", report_id=report.id, _external=True)
        message = alert_message(report, report_url)
        rescuers, local = rescuers_for(report)
        contacts = [(r, whatsapp_link(r.phone, message)) for r in rescuers]
        return render_template(
            "report.html",
            report=report,
            data=report.triage or {},
            contacts=contacts,
            local=local,
            share_link=whatsapp_link("", message),
            message=message,
        )

    @app.post("/report/<int:report_id>/status")
    def update_status(report_id):
        report = db.session.get(Report, report_id) or abort(404)
        status = request.form.get("status")
        if status in STATUSES:
            report.status = status
            db.session.commit()
        return redirect(request.referrer or url_for("show_report", report_id=report.id))

    @app.get("/reports")
    def list_reports():
        reports = Report.query.order_by(Report.created_at.desc()).limit(200).all()
        # Open cases first, most urgent first, newest first.
        reports.sort(
            key=lambda r: (
                r.status in ("rescued", "closed"),
                URGENCY_ORDER.index(r.urgency) if r.urgency in URGENCY_ORDER else 9,
            )
        )
        return render_template("reports.html", reports=reports)

    @app.route("/rescuers", methods=["GET", "POST"])
    def rescuers():
        if request.method == "POST":
            name = request.form.get("name", "").strip()[:120]
            phone = clean_phone(request.form.get("phone"))
            city = request.form.get("city", "").strip()[:80]
            if not name or not city or not 10 <= len(phone) <= 15:
                flash("Name, city and a valid phone number are required.", "error")
            else:
                db.session.add(
                    Rescuer(
                        name=name,
                        phone=phone,
                        city=city,
                        area=request.form.get("area", "").strip()[:120],
                        animals=request.form.get("animals", "").strip()[:120],
                    )
                )
                db.session.commit()
                flash(f"Added {name}.", "ok")
            return redirect(url_for("rescuers"))

        everyone = Rescuer.query.order_by(Rescuer.city, Rescuer.name).all()
        return render_template("rescuers.html", rescuers=everyone)

    @app.post("/rescuers/<int:rescuer_id>/delete")
    def delete_rescuer(rescuer_id):
        rescuer = db.session.get(Rescuer, rescuer_id) or abort(404)
        db.session.delete(rescuer)
        db.session.commit()
        flash(f"Removed {rescuer.name}.", "ok")
        return redirect(url_for("rescuers"))


app = create_app()

if __name__ == "__main__":
    app.run(debug=True)
