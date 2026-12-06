"""
auth.py - Google sign-in, roles, and CSRF protection.

Roles (decided on every request, so removing someone takes effect at once):
    admin         - email listed in ADMIN_EMAILS in .env
    rescue_group  - email belongs to a Rescuer the admin added, kind "rescue_group"
    vet           - email belongs to a Rescuer the admin added, kind "vet"
Passersby never need to sign in to report an animal.
"""

import os
import secrets
from functools import wraps

from authlib.integrations.flask_client import OAuth
from flask import abort, flash, g, redirect, render_template, request, session, url_for

from models import PARTNER_KINDS, Rescuer, db

oauth = OAuth()


def admin_emails():
    raw = os.environ.get("ADMIN_EMAILS", "")
    return {email.strip().lower() for email in raw.split(",") if email.strip()}


def find_role(email):
    """Return (role, rescuer) for an email, or (None, None) if not allowed."""
    email = (email or "").lower()
    if not email:
        return None, None
    if email in admin_emails():
        return "admin", None
    rescuer = Rescuer.query.filter(db.func.lower(Rescuer.email) == email).first()
    if rescuer:
        return rescuer.kind, rescuer
    return None, None


def google_configured(app):
    return bool(app.config.get("GOOGLE_CLIENT_ID") and app.config.get("GOOGLE_CLIENT_SECRET"))


def role_required(*roles):
    """Decorator: only signed-in users with one of these roles may open the page."""

    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if not g.user:
                flash("Please sign in first.", "error")
                return redirect(url_for("login", next=request.path))
            if g.user["role"] not in roles:
                abort(403)
            return view(*args, **kwargs)

        return wrapped

    return decorator


def csrf_token():
    if "_csrf" not in session:
        session["_csrf"] = secrets.token_urlsafe(32)
    return session["_csrf"]


def init_auth(app):
    app.config.setdefault("GOOGLE_CLIENT_ID", os.environ.get("GOOGLE_CLIENT_ID"))
    app.config.setdefault("GOOGLE_CLIENT_SECRET", os.environ.get("GOOGLE_CLIENT_SECRET"))
    app.config.setdefault("CSRF_ENABLED", True)

    oauth.init_app(app)
    oauth.register(
        name="google",
        server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
        client_kwargs={"scope": "openid email profile"},
    )

    @app.before_request
    def load_user():
        g.user = None
        email = session.get("email")
        if not email:
            return
        role, rescuer = find_role(email)
        if role is None:  # removed by the admin since signing in
            session.pop("email", None)
            return
        g.user = {
            "email": email,
            "name": session.get("name") or email,
            "picture": session.get("picture"),
            "role": role,
            "rescuer": rescuer,
        }

    @app.before_request
    def check_csrf():
        # Every form that changes something must carry the secret token,
        # so other websites can't submit forms on a signed-in user's behalf.
        if request.method == "POST" and app.config["CSRF_ENABLED"]:
            sent = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token")
            if not sent or not secrets.compare_digest(sent, session.get("_csrf", "")):
                abort(400, "Form expired. Please go back, reload the page and try again.")

    @app.context_processor
    def auth_globals():
        return {"csrf_token": csrf_token, "current_user": g.get("user")}

    @app.get("/login")
    def login():
        if g.user:
            return redirect(url_for("home_for_role"))
        return render_login(app)

    @app.get("/login/google")
    def login_google():
        if not google_configured(app):
            flash("Google sign-in is not set up yet (see README).", "error")
            return redirect(url_for("login"))
        session["login_as"] = request.args.get("as", "")
        session["next"] = safe_next(request.args.get("next"))
        redirect_uri = url_for("auth_callback", _external=True)
        return oauth.google.authorize_redirect(redirect_uri, prompt="select_account")

    @app.get("/auth/callback")
    def auth_callback():
        try:
            token = oauth.google.authorize_access_token()
        except Exception:
            app.logger.exception("Google sign-in failed")
            flash("Google sign-in failed. Please try again.", "error")
            return redirect(url_for("login"))

        info = token.get("userinfo") or {}
        email = (info.get("email") or "").lower()
        if not email or not info.get("email_verified"):
            flash("Your Google account email is not verified.", "error")
            return redirect(url_for("login"))

        role, _rescuer = find_role(email)
        if role is None:
            wanted = PARTNER_KINDS.get(session.get("login_as"), "partner")
            flash(
                f"{email} is not registered as a {wanted.lower()}. "
                f"Ask the {app.config['APP_NAME']} admin to add this Google account.",
                "error",
            )
            return redirect(url_for("login"))

        next_url = session.pop("next", None)
        login_as = session.pop("login_as", "")
        csrf = session.get("_csrf")
        session.clear()  # fresh session after sign-in
        session.update(email=email, name=info.get("name", ""), picture=info.get("picture", ""))
        if csrf:
            session["_csrf"] = csrf

        if login_as in PARTNER_KINDS and login_as != role and role != "admin":
            flash(f"Signed in as a {PARTNER_KINDS[role].lower()}.", "ok")
        return redirect(next_url or url_for("home_for_role"))

    @app.post("/logout")
    def logout():
        session.clear()
        flash("Signed out.", "ok")
        return redirect(url_for("index"))


def safe_next(url):
    """Only allow redirects back to our own pages."""
    if url and url.startswith("/") and not url.startswith("//"):
        return url
    return None


def render_login(app):
    return render_template(
        "login.html",
        google_ready=google_configured(app),
        next=safe_next(request.args.get("next")) or "",
    )
