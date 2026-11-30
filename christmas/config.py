"""
Code-only constants for the Christmas package.

Anything an administrator should change lives in the database and is edited in
the Django admin panel. The values below are protocol constants and safety
limits.
"""

from __future__ import annotations

LOGGER_NAME = "christmas"

TOTAL_DAYS = 24
REWARD_THRESHOLDS = (1, 5, 10, 15, 20, 22, TOTAL_DAYS)

SETTINGS_POLL_INTERVAL = 30
MAX_POLL_INTERVAL = 300

MIN_DAY_LENGTH_SECONDS = 30
DEFAULT_DAY_LENGTH_SECONDS = 86400
MAX_DAY_LENGTH_SECONDS = 86400

MAX_BOOST = 50.0
MAX_REWARD_BONUS = 100
GRANT_BATCH_SIZE = 500

PANEL_LIFETIME = 600
PANEL_REFRESH_SECONDS = 30
PANEL_PAGE_SIZE = 5
PANEL_HISTORY_LIMIT = 12

DM_SEND_DELAY = 1.0
DM_MAX_RETRIES = 3
DM_RETRY_DELAY = 2.0

SCHEDULE_TIMEZONE = "Europe/Helsinki"
