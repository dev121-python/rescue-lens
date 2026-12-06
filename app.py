"""
app.py - the Strayline web app.

Flow:
    1. A passerby uploads a photo of an injured street animal (+ optional
       note and location). No sign-in needed.
    2. triage.py asks Claude for an urgency level and safe first steps.
    3. The result page shows what to do right now, plus one-tap WhatsApp
       buttons that send the report to local rescue groups and vets.
    4. Rescue groups and vets sign in with Google to see and take cases
       in their city. The admin adds them from the admin dashboard.

Run it (with venv active):
    flask --app app run --debug
"""

import hashlib
import hmac
import io
import os
import secrets
from datetime import timedelta
from urllib.parse import quote

from dotenv import load_dotenv
from flask import (
    Flask,
    abort,
    current_app,
    flash,
    g,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)
from PIL import Image, ImageOps, UnidentifiedImageError
from werkzeug.middleware.proxy_fix import ProxyFix

import triage as triage_module
from auth import admin_emails, init_auth, role_required
from models import (
    PARTNER_KINDS,
    STATUSES,
    URGENCY_ORDER,
    CaseEvent,
    Report,
    ReportAttempt,
    Rescuer,
    db,
    utc_now,
    sort_cases,
    upgrade_sqlite_schema,
)

load_dotenv()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOAD_FOLDER = os.path.join(BASE_DIR, "static", "uploads")
MAX_PHOTO_SIDE = 1600  # pixels; bigger photos are shrunk before saving

URGENCY_LABELS = {
    "critical": ("Critical", "Act now - life-threatening"),
    "urgent": ("Urgent", "Needs a rescuer or vet within hours"),
    "stable": ("Stable", "Not an emergency, still worth reporting"),
    "unclear": ("Unclear", "Couldn't judge from this photo"),
}
STATUS_LABELS = {
    "new": "New",
    "alerted": "Rescuers alerted",
    "accepted": "Help on the way",
    "rescued": "Rescued",
    "closed": "Closed",
}
STAFF_ROLES = ("admin", "rescue_group", "vet")
PARTNER_ROLES = tuple(PARTNER_KINDS)


# ---------------------------------------------------------------------------
# 1. App setup
# ---------------------------------------------------------------------------
def database_url():
    url = os.environ.get("DATABASE_URL") or "sqlite:///" + os.path.join(BASE_DIR, "rescue_lens.db")  # old name kept so existing data loads
    # Hosts like Render/Neon give "postgres://..."; SQLAlchemy wants this form.
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


def create_app(config=None):
    app = Flask(__name__)
    behind_proxy = os.environ.get("BEHIND_PROXY") == "1"
    app.config.update(
        # Change the app's name in one place (e.g. APP_NAME=Piddu in .env).
        APP_NAME=os.environ.get("APP_NAME", "Strayline"),
        # How many reports one IP address may send in 24 hours.
        REPORTS_PER_DAY=int(os.environ.get("REPORTS_PER_DAY", "5")),
        # Signs the login cookie. If it's missing we use a random one, so
        # nobody can forge a login - but everyone is signed out on restart.
        SECRET_KEY=os.environ.get("SECRET_KEY") or secrets.token_hex(32),
        SQLALCHEMY_DATABASE_URI=database_url(),
        SQLALCHEMY_ENGINE_OPTIONS={"pool_pre_ping": True},  # survive DB sleeping
        MAX_CONTENT_LENGTH=10 * 1024 * 1024,  # 10 MB upload limit
        UPLOAD_FOLDER=UPLOAD_FOLDER,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=behind_proxy,  # online = HTTPS only
        PREFERRED_URL_SCHEME="https" if behind_proxy else "http",
    )
    if config:
        app.config.update(config)

    if behind_proxy:
        # Online hosts sit behind a proxy: trust it for the real visitor IP
        # and for https. Don't turn this on locally, or IPs can be faked.
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

    db.init_app(app)
    with app.app_context():
        db.create_all()
        upgrade_sqlite_schema()
        # Close start-up connections so each server worker opens its own
        # (Postgres only: closing an in-memory SQLite database would empty it).
        if db.engine.dialect.name != "sqlite":
            db.engine.dispose()

    init_auth(app)
    register_routes(app)
    return app


# ---------------------------------------------------------------------------
# 2. Small helpers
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


def clean_photo(file_storage):
    """Check the upload is a real image and return a cleaned JPEG (bytes).

    Re-saving the pixels drops everything hidden in the file (EXIF data such
    as the exact GPS spot, phone model and time). Returns None if the file
    is not a usable image.
    """
    if not file_storage or not file_storage.filename:
        return None
    try:
        # Only common photo formats (the JPEG reader also handles MPO phone photos).
        img = Image.open(file_storage.stream, formats=["JPEG", "PNG", "WEBP"])
        img.load()
    except (UnidentifiedImageError, OSError, SyntaxError, Image.DecompressionBombError):
        return None

    img = ImageOps.exif_transpose(img)  # keep phone photos the right way up
    img = img.convert("RGB")
    img.thumbnail((MAX_PHOTO_SIDE, MAX_PHOTO_SIDE))

    buffer = io.BytesIO()
    img.save(buffer, format="JPEG", quality=85)  # no exif= passed, so none saved
    return buffer.getvalue()


def ip_hash(app):
    """A scrambled version of the visitor's IP, so we can count reports
    without storing anyone's real IP address."""
    ip = (request.remote_addr or "unknown").encode()
    return hmac.new(app.config["SECRET_KEY"].encode(), ip, hashlib.sha256).hexdigest()


def reports_left(app, hashed_ip):
    """How many more reports this IP may send now, and when the oldest
    report in the last 24 hours expires."""
    since = utc_now() - timedelta(days=1)
    recent = (
        ReportAttempt.query.filter(
            ReportAttempt.ip_hash == hashed_ip, ReportAttempt.created_at >= since
        )
        .order_by(ReportAttempt.created_at)
        .all()
    )
    left = app.config["REPORTS_PER_DAY"] - len(recent)
    retry_at = recent[0].created_at + timedelta(days=1) if recent else None
    return left, retry_at


def hours_until(moment):
    if moment is None:
        return 0
    if moment.tzinfo is None:  # SQLite forgets the timezone
        moment = moment.replace(tzinfo=utc_now().tzinfo)
    seconds = (moment - utc_now()).total_seconds()
    return max(1, round(seconds / 3600))


def alert_message(report, report_url):
    """The WhatsApp text a passerby sends to a rescuer."""
    data = report.triage or {}
    lines = [
        f"🚨 {current_app.config['APP_NAME']} alert - {report.urgency.upper()}",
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
    """Partners in the report's city first; if none, everyone. Vets last
    unless the case is critical, when a vet is most needed."""
    query = Rescuer.query
    local = False
    if report.city:
        in_city = query.filter(db.func.lower(Rescuer.city) == report.city.lower()).all()
        if in_city:
            found, local = in_city, True
        else:
            found = query.all()
    else:
        found = query.all()
    vet_first = report.urgency == "critical"
    found.sort(key=lambda r: ((r.kind == "vet") != vet_first, r.city.lower(), r.name.lower()))
    return found, local


def cases_for_partner(rescuer):
    """Reports a rescue group / vet can see: their city, no city given,
    or ones they have taken."""
    city = (rescuer.city or "").lower()
    return Report.query.filter(
        db.or_(
            db.func.lower(Report.city) == city,
            Report.city == "",
            Report.city.is_(None),
            Report.claimed_by_id == rescuer.id,
        )
    ).all()


def can_manage(report):
    """Can the signed-in user change this report's status?"""
    user = g.user
    if not user:
        return False
    if user["role"] == "admin":
        return True
    rescuer = user["rescuer"]
    return rescuer is not None and report in cases_for_partner(rescuer)


def record(report, action, from_status=None, rescuer=None):
    """Add one line to the case's history (saved with the next commit)."""
    user = g.get("user")
    if rescuer is None:
        # The partner who acted, or else (e.g. the admin acted) whoever has the case.
        rescuer = (user["rescuer"] if user else None) or report.claimed_by
    db.session.add(
        CaseEvent(
            report=report,
            action=action,
            from_status=from_status,
            to_status=report.status,
            rescuer_id=rescuer.id if rescuer else None,
            rescuer_name=rescuer.name if rescuer else "",
            actor_email=user["email"] if user else "",
            actor_role=user["role"] if user else "public",
        )
    )


def get_report(public_id):
    return Report.query.filter_by(public_id=public_id).first() or abort(404)


def case_stats(reports):
    open_cases = [r for r in reports if r.is_open]
    return {
        "open": len(open_cases),
        "critical": sum(r.urgency == "critical" for r in open_cases),
        "unclaimed": sum(r.claimed_by_id is None for r in open_cases),
        "rescued": sum(r.status == "rescued" for r in reports),
    }


# ---------------------------------------------------------------------------
# 3. Pages
# ---------------------------------------------------------------------------
def register_routes(app):
    @app.context_processor
    def template_globals():
        return {
            "URGENCY_LABELS": URGENCY_LABELS,
            "STATUSES": STATUSES,
            "STATUS_LABELS": STATUS_LABELS,
            "PARTNER_KINDS": PARTNER_KINDS,
            "app_name": app.config["APP_NAME"],
        }

    @app.errorhandler(413)
    def too_large(_error):
        flash("That photo is too big. Please use one under 10 MB.", "error")
        return redirect(url_for("index"))

    @app.errorhandler(400)
    @app.errorhandler(403)
    @app.errorhandler(404)
    def error_page(error):
        return render_template("error.html", error=error), error.code

    # ---- Public: report an animal ---------------------------------------
    @app.get("/")
    def index():
        cities = [
            row[0]
            for row in db.session.query(Rescuer.city).distinct().order_by(Rescuer.city)
        ]
        return render_template("index.html", cities=cities)

    @app.post("/report")
    def create_report():
        # Daily limit per IP (signed-in partners and admins are exempt).
        hashed_ip = ip_hash(app)
        if not g.user:
            left, retry_at = reports_left(app, hashed_ip)
            if left <= 0:
                return render_template(
                    "limit.html",
                    hours=hours_until(retry_at),
                    rescuers=Rescuer.query.order_by(Rescuer.city, Rescuer.name).all(),
                ), 429

        photo_bytes = clean_photo(request.files.get("photo"))
        if not photo_bytes:
            flash("Please choose a photo (JPG, PNG or WEBP).", "error")
            return redirect(url_for("index"))

        note = request.form.get("note", "").strip()[:1000]

        # Count the attempt before calling Claude: a failed call still costs.
        db.session.add(ReportAttempt(ip_hash=hashed_ip))
        db.session.commit()

        try:
            result = triage_module.triage(io.BytesIO(photo_bytes), note)
        except Exception as error:  # API down, missing key, etc.
            app.logger.exception("Triage failed")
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
            photo_data=photo_bytes,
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
            status="new",
        )
        db.session.add(report)
        record(report, "reported")
        db.session.commit()
        return redirect(url_for("show_report", public_id=report.public_id))

    @app.get("/r/<public_id>")
    def show_report(public_id):
        report = get_report(public_id)
        report_url = url_for("show_report", public_id=report.public_id, _external=True)
        message = alert_message(report, report_url)
        rescuers, local = rescuers_for(report)
        contacts = [(r, whatsapp_link(r.phone, message)) for r in rescuers]
        user = g.user
        return render_template(
            "report.html",
            report=report,
            data=report.triage or {},
            contacts=contacts,
            local=local,
            share_link=whatsapp_link("", message),
            message=message,
            is_staff=bool(user),
            can_manage=can_manage(report),
            my_rescuer=user["rescuer"] if user else None,
        )

    @app.get("/photo/<public_id>.jpg")
    def report_photo(public_id):
        report = get_report(public_id)
        if report.photo_data:
            response = send_file(io.BytesIO(report.photo_data), mimetype="image/jpeg")
            response.cache_control.public = True
            response.cache_control.max_age = 86400
            return response
        # Reports from before photos were kept in the database.
        if report.photo:
            path = os.path.join(app.config["UPLOAD_FOLDER"], os.path.basename(report.photo))
            if os.path.exists(path):
                return send_file(path)
        abort(404)

    @app.post("/r/<public_id>/alerted")
    def mark_alerted(public_id):
        """Called when the passerby taps a WhatsApp Send button."""
        report = get_report(public_id)
        if report.status == "new":
            report.status = "alerted"
            record(report, "alerted", from_status="new")
            db.session.commit()
        return ("", 204)

    # ---- Staff actions on a case -----------------------------------------
    @app.post("/r/<public_id>/status")
    @role_required(*STAFF_ROLES)
    def update_status(public_id):
        report = get_report(public_id)
        if not can_manage(report):
            abort(403)
        status = request.form.get("status")
        if status in STATUSES and status != report.status:
            old = report.status
            report.status = status
            record(report, "status_changed", from_status=old)
            db.session.commit()
            flash(f"Status changed to “{STATUS_LABELS[status]}”.", "ok")
        return redirect(request.referrer or url_for("show_report", public_id=public_id))

    @app.post("/r/<public_id>/claim")
    @role_required(*PARTNER_ROLES)
    def claim_case(public_id):
        report = get_report(public_id)
        rescuer = g.user["rescuer"]
        if not can_manage(report):
            abort(403)
        if report.claimed_by_id and report.claimed_by_id != rescuer.id:
            flash(f"{report.claimed_by.name} has already taken this case.", "error")
        else:
            old = report.status
            report.claimed_by_id = rescuer.id
            if report.status in ("new", "alerted"):
                report.status = "accepted"
            record(report, "claimed", from_status=old, rescuer=rescuer)
            db.session.commit()
            flash("You've taken this case. The reporter can see help is on the way.", "ok")
        return redirect(request.referrer or url_for("show_report", public_id=public_id))

    @app.post("/r/<public_id>/release")
    @role_required(*STAFF_ROLES)
    def release_case(public_id):
        report = get_report(public_id)
        mine = g.user["rescuer"] and report.claimed_by_id == g.user["rescuer"].id
        if not (mine or g.user["role"] == "admin"):
            abort(403)
        old, claimer = report.status, report.claimed_by
        report.claimed_by_id = None
        if report.status == "accepted":
            report.status = "alerted"
        record(report, "released", from_status=old, rescuer=claimer)
        db.session.commit()
        flash("Case released so another group can take it.", "ok")
        return redirect(request.referrer or url_for("show_report", public_id=public_id))

    # ---- Dashboards --------------------------------------------------------
    @app.get("/home")
    def home_for_role():
        if not g.user:
            return redirect(url_for("index"))
        if g.user["role"] == "admin":
            return redirect(url_for("admin_dashboard"))
        return redirect(url_for("partner_dashboard"))

    @app.get("/dashboard")
    @role_required(*PARTNER_ROLES)
    def partner_dashboard():
        rescuer = g.user["rescuer"]
        reports = sort_cases(cases_for_partner(rescuer))
        show = request.args.get("show", "open")
        if show == "mine":
            shown = [r for r in reports if r.claimed_by_id == rescuer.id]
        elif show == "all":
            shown = reports
        else:
            show = "open"
            shown = [r for r in reports if r.is_open]
        return render_template(
            "dashboard.html",
            rescuer=rescuer,
            reports=shown,
            show=show,
            stats=case_stats(reports),
        )

    @app.get("/admin")
    @role_required("admin")
    def admin_dashboard():
        reports = sort_cases(Report.query.all())
        show = request.args.get("show", "open")
        shown = reports if show == "all" else [r for r in reports if r.is_open]
        partners = Rescuer.query.order_by(Rescuer.city, Rescuer.name).all()
        return render_template(
            "admin.html",
            reports=shown,
            show="all" if show == "all" else "open",
            stats=case_stats(reports),
            partners=partners,
            admin_count=len(admin_emails()),
        )

    @app.post("/admin/partners")
    @role_required("admin")
    def add_partner():
        form = request.form
        name = form.get("name", "").strip()[:120]
        kind = form.get("kind", "rescue_group")
        email = form.get("email", "").strip().lower()[:200]
        phone = clean_phone(form.get("phone"))
        city = form.get("city", "").strip()[:80]

        error = None
        if not name or not city:
            error = "Name and city are required."
        elif kind not in PARTNER_KINDS:
            error = "Choose rescue group or vet clinic."
        elif not 10 <= len(phone) <= 15:
            error = "Enter a valid WhatsApp number."
        elif "@" not in email:
            error = "Enter the Google (Gmail) address they will sign in with."
        elif email in admin_emails():
            error = "That email is already an admin."
        elif Rescuer.query.filter(db.func.lower(Rescuer.email) == email).first():
            error = "Another partner already uses that email."

        if error:
            flash(error, "error")
        else:
            db.session.add(
                Rescuer(
                    name=name,
                    kind=kind,
                    email=email,
                    phone=phone,
                    city=city,
                    area=form.get("area", "").strip()[:120],
                    animals=form.get("animals", "").strip()[:120],
                )
            )
            db.session.commit()
            flash(f"Added {name}. They can now sign in with {email}.", "ok")
        return redirect(url_for("admin_dashboard") + "#partners")

    @app.post("/admin/partners/<int:rescuer_id>/delete")
    @role_required("admin")
    def delete_partner(rescuer_id):
        rescuer = db.session.get(Rescuer, rescuer_id) or abort(404)
        # Hand their open cases back so someone else can take them.
        for report in Report.query.filter_by(claimed_by_id=rescuer.id):
            old = report.status
            report.claimed_by_id = None
            if report.status == "accepted":
                report.status = "alerted"
            record(report, "auto_released", from_status=old, rescuer=rescuer)
        db.session.delete(rescuer)
        db.session.commit()
        flash(f"Removed {rescuer.name}. They can no longer sign in.", "ok")
        return redirect(url_for("admin_dashboard") + "#partners")


app = create_app()

if __name__ == "__main__":
    app.run(debug=True)
