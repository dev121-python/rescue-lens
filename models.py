"""
models.py - the database tables for Strayline.
"""

import uuid
from datetime import datetime, timezone
from urllib.parse import quote

from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import inspect, text

db = SQLAlchemy()

URGENCY_ORDER = ["critical", "urgent", "stable", "unclear"]
STATUSES = ["new", "alerted", "accepted", "rescued", "closed"]
OPEN_STATUSES = ["new", "alerted", "accepted"]
PARTNER_KINDS = {"rescue_group": "Rescue group", "vet": "Vet clinic"}


def utc_now():
    return datetime.now(timezone.utc)


def new_public_id():
    return uuid.uuid4().hex


class Rescuer(db.Model):
    """A rescue group or vet clinic. Added by the admin only.

    `email` is the Google account they sign in with; `phone` is the
    WhatsApp number passersby send alerts to.
    """

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    kind = db.Column(db.String(20), default="rescue_group")  # see PARTNER_KINDS
    email = db.Column(db.String(200))
    phone = db.Column(db.String(20), nullable=False)  # digits only, with country code
    city = db.Column(db.String(80), nullable=False)
    area = db.Column(db.String(120), default="")
    animals = db.Column(db.String(120), default="")  # e.g. "dogs, cats"
    created_at = db.Column(db.DateTime(timezone=True), default=utc_now)

    @property
    def kind_label(self):
        return PARTNER_KINDS.get(self.kind, "Rescue group")


class Report(db.Model):
    """One photo submitted by a passerby, with Claude's triage."""

    id = db.Column(db.Integer, primary_key=True)
    # Random id used in links, so reports can't be guessed one by one.
    public_id = db.Column(db.String(32), unique=True, default=new_public_id)
    photo = db.Column(db.String(200), default="")  # old versions: file name in static/uploads/
    # The cleaned JPEG itself. Kept in the database so free hosts that wipe
    # their disk on restart don't lose photos. deferred = only loaded when asked.
    photo_data = db.deferred(db.Column(db.LargeBinary))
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
    claimed_by_id = db.Column(db.Integer, db.ForeignKey("rescuer.id"))
    claimed_by = db.relationship("Rescuer")
    created_at = db.Column(db.DateTime(timezone=True), default=utc_now)
    updated_at = db.Column(db.DateTime(timezone=True), default=utc_now, onupdate=utc_now)
    events = db.relationship(
        "CaseEvent", order_by="CaseEvent.created_at", cascade="all, delete-orphan",
        back_populates="report",
    )

    @property
    def is_open(self):
        return self.status in OPEN_STATUSES

    @property
    def summary(self):
        return (self.triage or {}).get("summary_for_rescuer", "")

    def maps_link(self):
        if self.latitude is not None and self.longitude is not None:
            return f"https://maps.google.com/?q={self.latitude},{self.longitude}"
        if self.location_text:
            return "https://maps.google.com/?q=" + quote(self.location_text)
        return ""


EVENT_LABELS = {
    "reported": "Reported",
    "alerted": "Rescuers alerted on WhatsApp",
    "claimed": "Case taken",
    "released": "Case released",
    "status_changed": "Status changed",
    "auto_released": "Released (partner removed)",
}


class CaseEvent(db.Model):
    """One thing that happened to a case. Never edited or deleted, so it
    becomes each partner's track record: response times, rescues, etc."""

    id = db.Column(db.Integer, primary_key=True)
    report_id = db.Column(db.Integer, db.ForeignKey("report.id"), index=True, nullable=False)
    report = db.relationship("Report", back_populates="events")
    action = db.Column(db.String(30), nullable=False)  # see EVENT_LABELS
    from_status = db.Column(db.String(20))
    to_status = db.Column(db.String(20))
    # The partner the event is about. Their id and name are copied (no link),
    # so the history survives even if the admin removes the partner later.
    rescuer_id = db.Column(db.Integer, index=True)
    rescuer_name = db.Column(db.String(120), default="")
    actor_email = db.Column(db.String(200), default="")  # who did it; empty = passerby
    actor_role = db.Column(db.String(20), default="public")
    note = db.Column(db.Text, default="")  # for case notes later
    created_at = db.Column(db.DateTime(timezone=True), default=utc_now, index=True)

    @property
    def label(self):
        return EVENT_LABELS.get(self.action, self.action)


class ReportAttempt(db.Model):
    """One report sent by a passerby, used for the daily limit.

    Stores a scrambled (hashed) IP, never the IP itself.
    """

    id = db.Column(db.Integer, primary_key=True)
    ip_hash = db.Column(db.String(64), index=True, nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), default=utc_now, index=True)


def sort_cases(reports):
    """Open cases first, then most urgent, then newest."""
    reports = sorted(reports, key=lambda r: r.created_at, reverse=True)
    return sorted(
        reports,
        key=lambda r: (
            not r.is_open,
            URGENCY_ORDER.index(r.urgency) if r.urgency in URGENCY_ORDER else 9,
        ),
    )


def upgrade_sqlite_schema():
    """Add any new columns to an older local SQLite database.

    db.create_all() makes missing tables but never changes existing ones,
    so a database made by an earlier version of the app would crash.
    """
    engine = db.engine
    if engine.dialect.name != "sqlite":
        return
    inspector = inspect(engine)
    with engine.begin() as conn:
        for table in db.metadata.sorted_tables:
            if not inspector.has_table(table.name):
                continue
            existing = {col["name"] for col in inspector.get_columns(table.name)}
            for column in table.columns:
                if column.name not in existing:
                    col_type = column.type.compile(dialect=engine.dialect)
                    conn.execute(
                        text(f'ALTER TABLE "{table.name}" ADD COLUMN "{column.name}" {col_type}')
                    )

        # Fill in values for rows created before these columns existed.
        for (report_id,) in conn.execute(text("SELECT id FROM report WHERE public_id IS NULL")):
            conn.execute(
                text("UPDATE report SET public_id = :p WHERE id = :i"),
                {"p": new_public_id(), "i": report_id},
            )
        conn.execute(text("UPDATE rescuer SET kind = 'rescue_group' WHERE kind IS NULL"))
        conn.execute(text("UPDATE report SET updated_at = created_at WHERE updated_at IS NULL"))
