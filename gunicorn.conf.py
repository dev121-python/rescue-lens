"""
gunicorn.conf.py - settings for running Strayline online.

gunicorn reads this file automatically, so the start command is just:
    gunicorn app:app
"""

import os

# Render (and most hosts) tell the app which port to use.
bind = f"0.0.0.0:{os.environ.get('PORT', '8000')}"

# 2 processes x 4 threads = 8 requests at once, small enough for a free
# 512 MB instance. Threads matter because a Claude call can take ~10-20 s.
workers = int(os.environ.get("WEB_CONCURRENCY", "2"))
threads = 4

# A slow Claude call (with one retry) must not be cut off.
timeout = 120

# Build the app once before starting workers, so the database tables are
# created a single time instead of by every worker at once.
preload_app = True

accesslog = "-"  # request log goes to Render's Logs tab
