# Strayline
AI first responder for injured strays in India: photo → urgency + safe steps → WhatsApp alert to local rescuers.

## How it works
1. **A passerby** uploads a photo of an injured street animal, with an optional note, city, landmark and GPS location. No account needed.
2. `triage.py` sends the photo to Claude, which fills in a fixed triage form: animal, visible issues, urgency (`critical` / `urgent` / `stable` / `unclear`), dos and don'ts, and a short summary for rescuers.
3. The result page shows the urgency and safe first steps, plus one-tap **Send** buttons for the rescue groups and vets in that city. Each opens WhatsApp with the alert already written; the passerby just presses send. (For critical cases, vets are listed first.)
4. **Rescue groups and vet clinics** sign in with Google to see cases in their city, take a case ("Help on the way" is then shown to the reporter), and mark it rescued or closed.
5. **The admin** signs in with Google to see every case and add or remove rescue groups and vets. Only people the admin adds can sign in.

Also: dark mode (follows the phone's setting, with a 🌙/☀️ switch), a limit of 5 reports per person per day (`REPORTS_PER_DAY`), and photos are cleaned before saving: shrunk, turned the right way up, and stripped of hidden data such as GPS location and phone model.

| Who | Signs in? | Can do |
|---|---|---|
| Passerby | No | Report an animal, alert rescuers on WhatsApp |
| Rescue group / vet | Google, once added by admin | See their city's cases, take cases, update status, see reporter's phone |
| Admin (`ADMIN_EMAILS`) | Google | Everything above for all cities, add/remove partners |

## Setup
```bash
python -m venv venv
source venv/bin/activate          # Windows: venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env              # then fill in the values
```

### Google sign-in setup
1. Go to https://console.cloud.google.com/ and create a project (e.g. "Strayline").
2. **APIs & Services → OAuth consent screen**: choose *External*, fill in the app name and your email. While the app is in *Testing* mode, add every partner's Gmail under **Test users** (or click *Publish app*; the basic email/profile scopes don't need Google review).
3. **APIs & Services → Credentials → Create credentials → OAuth client ID** → *Web application*. Under **Authorized redirect URIs** add:
   - `http://127.0.0.1:5000/auth/callback`
   - `http://localhost:5000/auth/callback`
   - later, your real site: `https://your-domain/auth/callback`
4. Copy the client ID and secret into `.env` as `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET`.
5. Put your own Gmail in `ADMIN_EMAILS`.

## Run
```bash
flask --app app run --debug
```
Open http://127.0.0.1:5000 (use the same host you added as a redirect URI). Click **Partner sign in → Admin sign in**, then add your rescue groups and vets from the admin dashboard.

Upgrading from the first version? Your existing `rescue_lens.db` is upgraded automatically on start. Old rescuers have no sign-in email, so remove and re-add them from the admin dashboard.

## Put it online for free (Render + Neon)
Render's free plan runs the app, but it wipes its disk on every restart, so the
database lives on Neon's free Postgres instead (photos are stored in the database too).

1. **Database:** sign up at https://neon.tech, create a project, and copy its connection string (`postgresql://...`).
2. **App:** sign up at https://render.com with GitHub → **New → Web Service** → pick this repo.
   - Build command: `pip install -r requirements.txt`
   - Start command: `gunicorn app:app` (settings are in `gunicorn.conf.py`)
   - Instance type: **Free**
3. In Render → **Environment**, add the same values as your `.env`, plus:
   - `DATABASE_URL` = the Neon connection string
   - `BEHIND_PROXY` = `1`
   - `SECRET_KEY` = a new long random string (don't reuse your local one)
4. In Google Cloud → Credentials, add `https://<your-app>.onrender.com/auth/callback` as a redirect URI.
5. Open `https://<your-app>.onrender.com`. Every push to `main` redeploys automatically.

**Catch:** free Render apps go to sleep after 15 minutes without visitors, and the next visit takes about a minute to wake up. That's bad for an emergency app. A free uptime monitor (e.g. UptimeRobot) that pings the site every 10 minutes keeps it awake; one app running all month fits in Render's free hours. Free plans and limits change, so check the current terms on each site.

## Tests
```bash
pip install pytest
python -m pytest test_app.py      # web app, with Claude and Google faked (no keys needed)
python test_triage.py             # real Claude calls on every photo in test_photos/
```

## Files
- `app.py` – pages and case actions
- `auth.py` – Google sign-in, roles (admin / rescue group / vet), CSRF protection
- `models.py` – database tables (SQLite via Flask-SQLAlchemy)
- `triage.py` – the Claude call, using tool use to get a fixed JSON schema
- `templates/`, `static/style.css` – mobile-first pages
