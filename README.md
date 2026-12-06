# rescue-lens
AI first responder for injured strays in India: photo → urgency + safe steps → WhatsApp alert to local rescuers.

## How it works
1. A passerby uploads a photo of an injured street animal, with an optional note, city, landmark and GPS location.
2. `triage.py` sends the photo to Claude, which fills in a fixed triage form: animal, visible issues, urgency (`critical` / `urgent` / `stable` / `unclear`), dos and don'ts, and a short summary for rescuers.
3. The result page shows the urgency and safe first steps, plus one-tap **WhatsApp** buttons (`wa.me` click-to-chat links) that send a ready-made alert to rescuers in that city, with the map link and a link back to the report.
4. Rescuers and volunteers can track cases on the **Cases** page and mark them `alerted` / `rescued` / `closed`.

## Setup
```bash
python -m venv venv
source venv/bin/activate          # Windows: venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env              # then add your ANTHROPIC_API_KEY
```

## Run
```bash
flask --app app run --debug
```
Open http://127.0.0.1:5000, add a rescuer or two on the **Rescuers** page, then report an animal.

To open it on your phone (same Wi-Fi), run `flask --app app run --host 0.0.0.0` and visit your computer's IP. GPS location only works over HTTPS or on localhost.

## Tests
```bash
pip install pytest
python -m pytest test_app.py      # web app, with Claude faked (no API key needed)
python test_triage.py             # real Claude calls on every photo in test_photos/
```

## Files
- `app.py` – Flask app: upload, report page, cases, rescuers (SQLite via Flask-SQLAlchemy)
- `triage.py` – the Claude call, using tool use to get a fixed JSON schema
- `templates/`, `static/style.css` – mobile-first pages
