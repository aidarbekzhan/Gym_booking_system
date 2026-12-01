"""
Hybrid Database Engine for Gym Booking System.
- Locally (Python with _sqlite3): Uses relational SQLite (gym.db) with atomic transactions and .db backups.
- On Vercel Serverless (where _sqlite3 C-extension is omitted): Automatically switches to a
  pure-Python thread-safe JSON storage engine in /tmp with snapshot backups.
Both engines enforce identical business rules:
  - Week 4 FR-03: no overbooking (booked_count <= capacity)
  - Week 6: snapshot backups
  - Week 7: SES-### session codes
  - BR-04: a member may hold at most MAX_ACTIVE_BOOKINGS active (CONFIRMED) bookings at once
           (BOOSTED_ACTIVE_BOOKINGS with the Extra Booking Slot reward, from EXTRA_SLOT_XP)
  - BR-05: a booking can be cancelled only within CANCEL_WINDOW_HOURS after it was made
"""

import os
import re
import json
import random
import tempfile
import threading
from contextlib import suppress
from datetime import datetime, timedelta, timezone

from werkzeug.security import generate_password_hash, check_password_hash

try:
    import sqlite3
    HAS_SQLITE = True
except ImportError:
    sqlite3 = None
    HAS_SQLITE = False

_STORE_LOCK = threading.Lock()


def _load_dotenv():
    """Reads KEY=VALUE lines from the project's .env file (local development only).
    Real environment variables (e.g. set in Vercel) always take priority."""
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
    if not os.path.exists(path):
        return
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                value = value.strip().strip('"').strip("'")
                os.environ.setdefault(key.strip(), value)
    except OSError:
        pass


_load_dotenv()

# ---- Application timezone ----
# Kazakhstan uses UTC+5 all year (no daylight saving). Vercel servers run in UTC, so
# "now" is always taken in this fixed zone: booking times, the 24h windows and
# quiet hours are then correct no matter where the server runs.
try:
    APP_UTC_OFFSET_HOURS = float(os.environ.get("APP_UTC_OFFSET", "5"))
except ValueError:
    APP_UTC_OFFSET_HOURS = 5.0
APP_TZ = timezone(timedelta(hours=APP_UTC_OFFSET_HOURS))


def _now():
    """Current local time of the gym (naive datetime in APP_TZ)."""
    return datetime.now(APP_TZ).replace(tzinfo=None)

# ---- Business rules ----
MAX_ACTIVE_BOOKINGS = 2
BOOSTED_ACTIVE_BOOKINGS = 3   # Extra Booking Slot reward; also the hard ceiling of the Postgres trigger
SESSION_LENGTH_MINUTES = 60   # a class is over 60 min after its start: its booking stops counting for BR-04
CANCEL_WINDOW_HOURS = 24
STREAK_WINDOW_HOURS = 24      # Gamification: book again within 24h or the streak resets
FREEZE_RECHARGE_DAYS = 7      # Streak Freeze reward: ready again 7 days after it saved a streak

# ---- Admin account ----
# The admin is created automatically. Its password comes from the ADMIN_PASSWORD
# environment variable; only a purely local SQLite setup falls back to a default.
ADMIN_EMAIL = os.environ.get("ADMIN_EMAIL", "admin@gym.kz").strip().lower()
ADMIN_NAME = "Administrator"
LOCAL_DEFAULT_ADMIN_PASSWORD = "admin1234"
_ADMIN_SYNCED = False


def _admin_password():
    pw = os.environ.get("ADMIN_PASSWORD", "").strip()
    if pw:
        return pw
    if USE_SQLITE and not USE_POSTGRES:
        return LOCAL_DEFAULT_ADMIN_PASSWORD
    return None   # public deployment without ADMIN_PASSWORD: no admin is created

TS_FMT = "%Y-%m-%d %H:%M:%S"
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# Demo account for presentations (seeded automatically, password is public on purpose)
DEMO_USER = {
    "full_name": "Aidar Bekzhan",
    "email": "demo@gym.kz",
    "phone": "+7 701 555 1234",
    "password": "demo1234",
}


def _now_str():
    return _now().strftime(TS_FMT)


def _detect_storage_paths():
    """Safely determines writable directory for database and backups."""
    is_serverless = bool(
        os.environ.get("VERCEL")
        or os.environ.get("VERCEL_ENV")
        or os.environ.get("AWS_LAMBDA_FUNCTION_NAME")
        or os.environ.get("LAMBDA_TASK_ROOT")
    )

    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    if not is_serverless:
        try:
            backups_dir = os.path.join(project_root, "backups")
            os.makedirs(backups_dir, exist_ok=True)
            probe = os.path.join(backups_dir, ".write_probe")
            with open(probe, "w", encoding="utf-8") as f:
                f.write("ok")
            os.remove(probe)
            return (
                os.path.join(project_root, "gym.db"),
                os.path.join(project_root, "gym_store.json"),
                backups_dir,
                False,
            )
        except OSError:
            pass

    tmp_root = tempfile.gettempdir()
    tmp_backups = os.path.join(tmp_root, "gym_backups")
    try:
        os.makedirs(tmp_backups, exist_ok=True)
    except OSError:
        pass

    return (
        os.path.join(tmp_root, "gym.db"),
        os.path.join(tmp_root, "gym_store.json"),
        tmp_backups,
        True,
    )


DB_PATH, JSON_DB_PATH, BACKUP_DIR, IS_SERVERLESS = _detect_storage_paths()

# Use SQLite only if _sqlite3 is available AND we are not forced to serverless JSON
USE_SQLITE = HAS_SQLITE and not IS_SERVERLESS


def get_storage_engine_name():
    """Returns active database engine description for diagnostics."""
    if USE_SQLITE:
        return "SQLite (gym.db)"
    return "Serverless Store (/tmp/gym_store.json)"


def _build_seed_data():
    """Builds the 16 default training sessions (No Yoga) and sample booking."""
    today_str = _now().strftime("%Y-%m-%d")
    tomorrow_str = (_now() + timedelta(days=1)).strftime("%Y-%m-%d")
    now_timestamp = _now_str()

    raw_sessions = [
        # --- TODAY: MORNING SLOTS (08:30 - 11:30) ---
        ("SES-101", "CrossFit Morning Blast", "Daniyar Bolat", today_str, "08:30", 12, 4, "CrossFit"),
        ("SES-102", "Strength: Upper Body Focus", "Timur Aliyev", today_str, "09:30", 10, 3, "Strength"),
        ("SES-103", "Boxing Fundamentals & Bagwork", "Alexey Smirnov", today_str, "10:30", 10, 2, "Boxing"),
        ("SES-104", "Pilates Core & Flexibility", "Aruzhan Sadykova", today_str, "11:30", 15, 5, "Pilates"),

        # --- TODAY: AFTERNOON SLOTS (13:00 - 17:00) ---
        ("SES-105", "HIIT Cardio Extreme", "Daniyar Bolat", today_str, "13:00", 16, 6, "HIIT Cardio"),
        ("SES-106", "Boxing Sparring & Technique", "Alexey Smirnov", today_str, "15:00", 8, 8, "Boxing"),  # FULL 8/8 for TC-01!
        ("SES-107", "CrossFit Conditioning Pro", "Daniyar Bolat", today_str, "16:30", 12, 5, "CrossFit"),

        # --- TODAY: EVENING SLOTS (18:00 - 20:30) ---
        ("SES-108", "Strength & Heavy Hypertrophy", "Timur Aliyev", today_str, "18:00", 10, 4, "Strength"),
        ("SES-109", "Evening Boxing Fight Club", "Alexey Smirnov", today_str, "19:00", 12, 7, "Boxing"),
        ("SES-110", "Pilates Spine Recovery", "Aruzhan Sadykova", today_str, "19:30", 15, 6, "Pilates"),
        ("SES-111", "Night Owl CrossFit", "Daniyar Bolat", today_str, "20:30", 10, 1, "CrossFit"),

        # --- TOMORROW: SLOTS ---
        ("SES-112", "Morning HIIT Cardio", "Aruzhan Sadykova", tomorrow_str, "09:00", 16, 2, "HIIT Cardio"),
        ("SES-113", "Strength: Deadlift & Squat", "Timur Aliyev", tomorrow_str, "11:00", 8, 1, "Strength"),
        ("SES-114", "Boxing Tactical Drill", "Alexey Smirnov", tomorrow_str, "16:00", 10, 3, "Boxing"),
        ("SES-115", "CrossFit Team Challenge", "Daniyar Bolat", tomorrow_str, "18:30", 14, 4, "CrossFit"),
        ("SES-116", "Pilates Balance & Posture", "Aruzhan Sadykova", tomorrow_str, "20:00", 15, 3, "Pilates"),

        # --- 1-on-1 slot (capacity 1): fills after one booking, shows the waitlist; 14:00 = quiet hours ---
        ("SES-117", "Personal Training 1-on-1", "Timur Aliyev", tomorrow_str, "14:00", 1, 0, "Strength"),
    ]

    return raw_sessions, now_timestamp


def validate_session_code(code: str) -> bool:
    """Validates SessionID format according to Week 7 Data Dictionary: SES-###."""
    if not code:
        return False
    return bool(re.match(r"^SES-\d{3}$", code.strip().upper()))


def _parse_ts(value):
    try:
        return datetime.strptime(value, TS_FMT)
    except (TypeError, ValueError):
        return None


def _memo(fn):
    """Runs fn once, on first use. XP needs an extra query, so it is computed only
    when a rule actually depends on it (3rd booking slot, streak freeze)."""
    box = []

    def get():
        if not box:
            box.append(fn())
        return box[0]
    return get


def _freeze_ready_at(freeze_used_at):
    """When the Streak Freeze is ready again (None = never used, so it is ready)."""
    used = _parse_ts(freeze_used_at)
    return used + timedelta(days=FREEZE_RECHARGE_DAYS) if used else None


def _streak_state(user, xp_of=None):
    """Gamification: returns (current_streak, best_streak, expires_at_str, frozen) for a user row.
    One flame per booking; if no new booking within STREAK_WINDOW_HOURS the streak is lost.
    Streak Freeze reward: when the window passes, a ready freeze keeps the streak alive for one
    more window (frozen=True). xp_of() is called only in that case, to check the member's XP."""
    best = user.get("best_streak") or 0
    streak = user.get("streak") or 0
    last = _parse_ts(user.get("last_booking_at"))
    if not last or streak <= 0:
        return 0, best, None, False
    expires = last + timedelta(hours=STREAK_WINDOW_HOURS)
    now = _now()
    if now <= expires:
        return streak, best, expires.strftime(TS_FMT), False
    frozen_until = expires + timedelta(hours=STREAK_WINDOW_HOURS)
    ready_at = _freeze_ready_at(user.get("freeze_used_at"))
    if (now <= frozen_until and (ready_at is None or ready_at <= expires)
            and xp_of is not None and xp_of() >= STREAK_FREEZE_XP):
        return streak, best, frozen_until.strftime(TS_FMT), True
    return 0, best, None, False


def _streak_after_booking(user, xp_of=None):
    """New (streak, best_streak, freeze_used) after the member makes a booking.
    freeze_used=True when the booking came in the extra window given by the Streak Freeze:
    the caller then stores freeze_used_at = now, which starts the recharge."""
    current, best, _, frozen = _streak_state(user, xp_of)
    new_streak = current + 1
    return new_streak, max(best, new_streak), frozen


def _streak_after_cancel(user):
    """A cancelled booking takes its flame back (prevents book/cancel farming).
    No freeze check needed: a booking can only be cancelled within 24h after it was made,
    so the streak window is still open whenever a cancellation is possible."""
    current, _, _, _ = _streak_state(user)
    return max(0, current - 1)


def _xp_loader(u):
    """Lazy XP lookup for a stored user via the active engine's get_user_bookings.
    Only for code that holds no store lock or open transaction."""
    return _memo(lambda: compute_progress(get_user_bookings(u["id"]), u.get("best_streak") or 0,
                                          is_admin=u.get("role") == "admin")["xp"])


def _public_user(u, xp_of=None):
    """Strips password hash before returning a user to the API layer.
    Pass xp_of (see _xp_loader) so the streak takes the Streak Freeze reward into account."""
    if not u:
        return None
    streak, best, expires, frozen = _streak_state(u, xp_of)
    return {
        "id": u["id"],
        "full_name": u["full_name"],
        "email": u["email"],
        "phone": u["phone"],
        "created_at": u["created_at"],
        "role": u.get("role") or "member",
        "streak": streak,
        "best_streak": best,
        "streak_expires_at": expires,
        # seconds instead of a clock time: the browser may be in another timezone than the server
        "streak_seconds_left": int((_parse_ts(expires) - _now()).total_seconds()) if expires else 0,
        "streak_window_hours": STREAK_WINDOW_HOURS,
        "streak_frozen": frozen,                       # a Streak Freeze is keeping the streak alive now
        "freeze_used_at": u.get("freeze_used_at"),
    }


# =========================================================================
# GAMIFICATION: LEVELS, XP AND BADGES
# Calculated from the booking history (no extra tables), so it works the same on
# SQLite, the serverless store and Supabase. Cancelled bookings give nothing,
# which makes book/cancel farming useless.
# =========================================================================

XP_PER_BOOKING = 20       # every active (not cancelled) booking
XP_PER_ATTENDANCE = 30    # bonus when the member actually came (checked in at reception)
XP_PER_BADGE = 50         # bonus for every unlocked badge

# Every level also unlocks its own profile frame (drawn by the frontend from the level key)
LEVELS = [
    {"key": "rookie", "name": "Rookie", "icon": "🌱", "min_xp": 0},
    {"key": "regular", "name": "Regular", "icon": "💪", "min_xp": 100},
    {"key": "athlete", "name": "Athlete", "icon": "🏆", "min_xp": 300},
    {"key": "legend", "name": "Legend", "icon": "👑", "min_xp": 1000},
]

# Rewards: perks that switch on automatically when the member's XP reaches min_xp
STREAK_FREEZE_XP = 500
EXTRA_SLOT_XP = 1000
REWARDS = [
    {"key": "streak_freeze", "name": "Streak Freeze", "icon": "❄️", "min_xp": STREAK_FREEZE_XP,
     "description": f"Miss a day without losing your streak. Recharges {FREEZE_RECHARGE_DAYS} days after use."},
    {"key": "extra_slot", "name": "Extra Booking Slot", "icon": "🎟️", "min_xp": EXTRA_SLOT_XP,
     "description": f"Hold {BOOSTED_ACTIVE_BOOKINGS} active bookings at once instead of {MAX_ACTIVE_BOOKINGS}."},
    {"key": "legend", "name": "Legend Status", "icon": "👑", "min_xp": LEVELS[-1]["min_xp"],
     "description": "The Legend level: crown icon and a gold-green profile frame."},
]


def booking_limit_for_xp(xp):
    """BR-04 with the Extra Slot reward: 3 active bookings from EXTRA_SLOT_XP, otherwise 2."""
    return BOOSTED_ACTIVE_BOOKINGS if xp >= EXTRA_SLOT_XP else MAX_ACTIVE_BOOKINGS

# Quiet hours: the least busy part of the day. Sessions that START in this window
# give x2 XP (booking and attendance), nudging members away from the evening peak.
QUIET_HOURS_START = 12
QUIET_HOURS_END = 17
QUIET_XP_MULTIPLIER = 2

WORKOUT_CATEGORIES = ("CrossFit", "Boxing", "Strength", "Pilates", "HIIT Cardio")
MORNING_BEFORE_HOUR = 12
EARLY_BIRD_TARGET = 3
STREAK_BADGE_TARGET = 5


def _hour(time_str):
    try:
        return int(str(time_str).split(":")[0])
    except (TypeError, ValueError):
        return 99


def xp_multiplier(session_time):
    """x2 XP for sessions starting in quiet hours (12:00-16:59), x1 otherwise."""
    return QUIET_XP_MULTIPLIER if QUIET_HOURS_START <= _hour(session_time) < QUIET_HOURS_END else 1


def _badge(badge_id, name, icon, description, value, target):
    return {
        "id": badge_id,
        "name": name,
        "icon": icon,
        "description": description,
        "progress": min(value, target),
        "target": target,
        "unlocked": value >= target,
    }


def compute_progress(bookings, best_streak=0, freeze_used_at=None, is_admin=False):
    """Returns XP, current level, progress to the next level, badges and rewards.
    The admin always has at least the XP of the top level (max level, every reward)."""
    active = [b for b in bookings if b.get("status") != "CANCELLED"]
    attended = sum(1 for b in active if b.get("status") == "CHECKED_IN")
    categories = {b.get("category") for b in active} & set(WORKOUT_CATEGORIES)
    morning = sum(1 for b in active if _hour(b.get("session_time")) < MORNING_BEFORE_HOUR)

    badges = [
        _badge("first_workout", "First Workout", "🎯",
               "Book your first training session.", len(active), 1),
        _badge("on_fire", "On Fire", "🔥",
               f"Make {STREAK_BADGE_TARGET} bookings in a row (each within 24h of the last).",
               best_streak or 0, STREAK_BADGE_TARGET),
        _badge("explorer", "Explorer", "🧭",
               f"Try all {len(WORKOUT_CATEGORIES)} workout types.", len(categories), len(WORKOUT_CATEGORIES)),
        _badge("early_bird", "Early Bird", "🌅",
               f"Book {EARLY_BIRD_TARGET} morning sessions (before {MORNING_BEFORE_HOUR}:00).",
               morning, EARLY_BIRD_TARGET),
    ]
    unlocked = sum(1 for b in badges if b["unlocked"])
    xp = unlocked * XP_PER_BADGE
    quiet = 0
    for b in active:
        mult = xp_multiplier(b.get("session_time"))
        quiet += 1 if mult > 1 else 0
        xp += XP_PER_BOOKING * mult
        if b.get("status") == "CHECKED_IN":
            xp += XP_PER_ATTENDANCE * mult

    if is_admin:
        xp = max(xp, LEVELS[-1]["min_xp"])

    idx = max(i for i, lvl in enumerate(LEVELS) if xp >= lvl["min_xp"])
    level = LEVELS[idx]
    nxt = LEVELS[idx + 1] if idx + 1 < len(LEVELS) else None
    if nxt:
        span = nxt["min_xp"] - level["min_xp"]
        into = xp - level["min_xp"]
        percent = round(into * 100 / span)
    else:
        percent = 100

    rewards = [{**r, "unlocked": xp >= r["min_xp"], "xp_to_unlock": max(0, r["min_xp"] - xp)}
               for r in REWARDS]
    freeze_unlocked = xp >= STREAK_FREEZE_XP
    ready_at = _freeze_ready_at(freeze_used_at)

    return {
        "xp": xp,
        "level": {**level, "number": idx + 1},
        "next_level": dict(nxt) if nxt else None,
        "levels": [dict(lvl) for lvl in LEVELS],
        "xp_to_next": (nxt["min_xp"] - xp) if nxt else 0,
        "level_percent": percent,
        "badges": badges,
        "badges_unlocked": unlocked,
        "rewards": rewards,
        "rewards_unlocked": sum(1 for r in rewards if r["unlocked"]),
        "next_reward": next((r for r in rewards if not r["unlocked"]), None),
        "booking_limit": booking_limit_for_xp(xp),
        "freeze": {
            "unlocked": freeze_unlocked,
            "ready": freeze_unlocked and (ready_at is None or _now() >= ready_at),
            "used_at": freeze_used_at if ready_at else None,
            "ready_at": ready_at.strftime(TS_FMT) if ready_at else None,
            "recharge_days": FREEZE_RECHARGE_DAYS,
        },
        "stats": {"workouts": len(active), "attended": attended,
                  "types_tried": len(categories), "morning": morning, "quiet_hours": quiet},
        "rules": {"xp_per_booking": XP_PER_BOOKING, "xp_per_attendance": XP_PER_ATTENDANCE,
                  "xp_per_badge": XP_PER_BADGE, "quiet_hours_start": QUIET_HOURS_START,
                  "quiet_hours_end": QUIET_HOURS_END, "quiet_xp_multiplier": QUIET_XP_MULTIPLIER,
                  "base_booking_limit": MAX_ACTIVE_BOOKINGS, "boosted_booking_limit": BOOSTED_ACTIVE_BOOKINGS},
    }


def get_user_progress(user_id: int):
    """Uses the active engine's get_user_by_id / get_user_bookings (SQLite, JSON or Supabase)."""
    user = get_user_by_id(user_id)
    if not user:
        return None
    return compute_progress(get_user_bookings(user_id), user.get("best_streak", 0), user.get("freeze_used_at"),
                            is_admin=user.get("role") == "admin")


def _session_start(session_date, session_time):
    """Start of a class in gym local time (naive datetime), or None if the values are invalid."""
    try:
        return datetime.strptime(f"{session_date} {str(session_time)[:5]}", "%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        return None


def session_started(session_date, session_time):
    start = _session_start(session_date, session_time)
    return start is not None and _now() >= start


def session_ended(session_date, session_time):
    """A class is over SESSION_LENGTH_MINUTES after its start."""
    start = _session_start(session_date, session_time)
    return start is not None and _now() >= start + timedelta(minutes=SESSION_LENGTH_MINUTES)


def _active_cutoff():
    """BR-04 counts only bookings of classes that are not over yet, i.e. classes that
    start after this moment ('YYYY-MM-DD HH:MM', gym local time)."""
    return (_now() - timedelta(minutes=SESSION_LENGTH_MINUTES)).strftime("%Y-%m-%d %H:%M")


def _started_error(session):
    return (f"Session {session['session_code']} already started at {str(session['session_time'])[:5]} "
            f"on {session['session_date']}. Pick an upcoming class.")


# ---- Admin: resume / delete a session ----
# A finished class can be resumed for today: it gets a fresh run (same code, no bookings,
# empty waitlist). If the old run has bookings, it is kept as an *archived* row with the same
# code, so the members' history and XP stay intact; the code is unique only among live sessions.
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def _resume_checks(session, new_time=None):
    """Returns (error, date, time) for resuming a finished class today."""
    if not session:
        return "Training session not found.", None, None
    if not session_ended(session["session_date"], session["session_time"]):
        return (f"Session {session['session_code']} is not finished yet. "
                f"Only finished classes can be resumed."), None, None
    time_str = str(new_time or session["session_time"]).strip()[:5]
    if not TIME_RE.match(time_str):
        return "Invalid time. Use the HH:MM format.", None, None
    today = _now().strftime("%Y-%m-%d")
    if _session_start(today, time_str) <= _now():
        return f"{time_str} has already passed today. Pick a later time.", None, None
    return None, today, time_str


def _resume_message(code, time_str):
    return f"Session {code} resumed for today at {time_str}. Members can book it again."


def _delete_message(code, removed):
    msg = f"Session {code} deleted from the schedule."
    if removed:
        msg += f" Active bookings removed: {removed}."
    return msg


def _cancel_info(status: str, created_at: str, session_date=None, session_time=None):
    """BR-05: returns (deadline_str, can_cancel, reason) for a booking."""
    try:
        created = datetime.strptime(created_at, TS_FMT)
    except (TypeError, ValueError):
        created = _now()
    deadline = created + timedelta(hours=CANCEL_WINDOW_HOURS)
    deadline_str = deadline.strftime(TS_FMT)

    if status == "CANCELLED":
        return deadline_str, False, "Booking is already cancelled."
    if status == "CHECKED_IN":
        return deadline_str, False, "Member has already checked in."
    if session_date and session_started(session_date, session_time):
        return deadline_str, False, "The class has already started, so the booking can no longer be cancelled."
    if _now() > deadline:
        return deadline_str, False, (
            f"Cancellation window closed. Bookings can be cancelled only within "
            f"{CANCEL_WINDOW_HOURS} hours after booking (deadline was {deadline_str})."
        )
    return deadline_str, True, ""


def _validate_registration(full_name, email, phone, password):
    if len(full_name) < 2:
        return "Full name must be at least 2 characters."
    if not EMAIL_RE.match(email):
        return "Please provide a valid email address."
    if email == ADMIN_EMAIL:
        return "This email is reserved. Please use another one."
    if len(re.sub(r"\D", "", phone)) < 6:
        return "Please provide a valid phone number."
    if len(password) < 6:
        return "Password must be at least 6 characters."
    return None


def _new_booking_code(existing_codes):
    code = f"BK-{random.randint(10000, 99999)}"
    while code in existing_codes:
        code = f"BK-{random.randint(10000, 99999)}"
    return code


def _limit_error(active_count, limit=MAX_ACTIVE_BOOKINGS):
    msg = (
        f"Booking limit reached: you already have {active_count} active bookings. "
        f"You can hold at most {limit} active bookings at the same time. "
        f"Cancel one or wait until a booked class is over."
    )
    if limit < BOOSTED_ACTIVE_BOOKINGS:
        msg += f" Reach {EXTRA_SLOT_XP} XP to unlock the Extra Booking Slot reward."
    return msg


def _booking_limit(active_count, xp_of):
    """Booking limit of a member who holds active_count bookings. XP is only looked up
    when the member is already at the base limit (otherwise it cannot change the answer)."""
    if active_count < MAX_ACTIVE_BOOKINGS:
        return MAX_ACTIVE_BOOKINGS
    return booking_limit_for_xp(xp_of())


def _xp_from_rows(rows, best_streak, role=None):
    """XP from booking rows that have status, category and session_time."""
    return compute_progress(rows, best_streak or 0, is_admin=role == "admin")["xp"]


def _sqlite_user_xp(cur, user_id):
    """XP of a member, read with the cursor of the open transaction."""
    cur.execute("SELECT best_streak, role FROM users WHERE id = ?", (user_id,))
    u = cur.fetchone()
    cur.execute("""SELECT b.status, s.category, s.session_time
                   FROM bookings b JOIN sessions s ON s.id = b.session_id
                   WHERE b.user_id = ?""", (user_id,))
    return _xp_from_rows([dict(r) for r in cur.fetchall()], u["best_streak"] if u else 0, u["role"] if u else None)


def _json_user_xp(store, user_id):
    """XP of a member from the loaded serverless store (the caller holds _STORE_LOCK)."""
    u = next((x for x in store["users"] if x["id"] == user_id), {})
    sessions_by_id = {s["id"]: s for s in store["sessions"]}
    rows = []
    for b in store["bookings"]:
        if b.get("user_id") == user_id:
            s = sessions_by_id.get(b["session_id"], {})
            rows.append({"status": b["status"], "category": s.get("category", ""),
                         "session_time": s.get("session_time", "")})
    return _xp_from_rows(rows, u.get("best_streak"), u.get("role"))


# BR-04 counts CONFIRMED bookings of classes that are not over yet: once a class has
# ended, its booking frees the member's slot (the member does not have to cancel it).
_SQLITE_ACTIVE_COUNT = """
    SELECT COUNT(*) AS cnt FROM bookings b JOIN sessions s ON s.id = b.session_id
    WHERE b.user_id = ? AND b.status = 'CONFIRMED'
      AND (s.session_date || ' ' || substr(s.session_time, 1, 5)) > ?"""


def _sqlite_active_count(cur, user_id):
    cur.execute(_SQLITE_ACTIVE_COUNT, (user_id, _active_cutoff()))
    return cur.fetchone()["cnt"]


def _json_active_count(store, user_id):
    sessions_by_id = {s["id"]: s for s in store["sessions"]}
    count = 0
    for b in store["bookings"]:
        if b.get("user_id") == user_id and b["status"] == "CONFIRMED":
            s = sessions_by_id.get(b["session_id"], {})
            if not session_ended(s.get("session_date"), s.get("session_time")):
                count += 1
    return count


# =========================================================================
# ENGINE 1: SQLITE IMPLEMENTATION (LOCAL / PERSISTENT DISK)
# =========================================================================

def _sqlite_get_conn():
    needs_init = not os.path.exists(DB_PATH)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")

    if needs_init:
        _sqlite_init_schema(conn)
    else:
        cur = conn.cursor()
        cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='users'")
        if not cur.fetchone():
            _sqlite_init_schema(conn)
    return conn


def _sqlite_ensure_demo_user(cursor):
    cursor.execute("SELECT id FROM users WHERE email = ?", (DEMO_USER["email"],))
    row = cursor.fetchone()
    if row:
        return row["id"]
    cursor.execute("""
        INSERT INTO users (full_name, email, phone, password_hash, created_at)
        VALUES (?, ?, ?, ?, ?)
    """, (
        DEMO_USER["full_name"], DEMO_USER["email"], DEMO_USER["phone"],
        generate_password_hash(DEMO_USER["password"]), _now_str(),
    ))
    return cursor.lastrowid


def _sqlite_ensure_admin(cursor):
    """Creates the admin account, or (once per process) syncs its role and password."""
    global _ADMIN_SYNCED
    if _ADMIN_SYNCED:
        return
    pw = _admin_password()
    if not pw:
        return
    cursor.execute("SELECT id, password_hash, role FROM users WHERE email = ?", (ADMIN_EMAIL,))
    row = cursor.fetchone()
    if not row:
        cursor.execute("""
            INSERT INTO users (full_name, email, phone, password_hash, created_at, role)
            VALUES (?, ?, ?, ?, ?, 'admin')
        """, (ADMIN_NAME, ADMIN_EMAIL, "-", generate_password_hash(pw), _now_str()))
    else:
        if row["role"] != "admin":
            cursor.execute("UPDATE users SET role = 'admin' WHERE id = ?", (row["id"],))
        if not check_password_hash(row["password_hash"], pw):
            cursor.execute("UPDATE users SET password_hash = ? WHERE id = ?",
                           (generate_password_hash(pw), row["id"]))
    _ADMIN_SYNCED = True


_SQLITE_SESSIONS_DDL = """
    CREATE TABLE IF NOT EXISTS {name} (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_code TEXT NOT NULL,
        title TEXT NOT NULL,
        trainer TEXT NOT NULL,
        session_date TEXT NOT NULL,
        session_time TEXT NOT NULL,
        capacity INTEGER NOT NULL CHECK (capacity > 0),
        booked_count INTEGER NOT NULL DEFAULT 0 CHECK (booked_count >= 0 AND booked_count <= capacity),
        category TEXT NOT NULL DEFAULT 'Fitness',
        created_at TEXT NOT NULL,
        archived INTEGER NOT NULL DEFAULT 0
    );
"""
_SQLITE_SESSION_COPY_COLS = ("id, session_code, title, trainer, session_date, session_time, "
                             "capacity, booked_count, category, created_at")


def _sqlite_migrate_sessions(conn):
    """Session codes are unique only among live (not archived) sessions. Older databases had a
    plain UNIQUE column, which SQLite cannot drop, so the table is rebuilt once (ids are kept,
    bookings stay linked to their sessions)."""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(sessions)").fetchall()}
    if "archived" not in cols:
        conn.commit()
        conn.execute("PRAGMA foreign_keys = OFF;")
        try:
            conn.execute("BEGIN")
            conn.execute(_SQLITE_SESSIONS_DDL.format(name="sessions_new"))
            conn.execute(f"INSERT INTO sessions_new ({_SQLITE_SESSION_COPY_COLS}) "
                         f"SELECT {_SQLITE_SESSION_COPY_COLS} FROM sessions")
            conn.execute("DROP TABLE sessions")
            conn.execute("ALTER TABLE sessions_new RENAME TO sessions")
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS sessions_live_code ON sessions (session_code) WHERE archived = 0")


def _sqlite_init_schema(conn, force_reseed=False):
    cursor = conn.cursor()
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        full_name TEXT NOT NULL,
        email TEXT UNIQUE NOT NULL,
        phone TEXT NOT NULL,
        password_hash TEXT NOT NULL,
        created_at TEXT NOT NULL,
        role TEXT NOT NULL DEFAULT 'member' CHECK (role IN ('member', 'admin')),
        streak INTEGER NOT NULL DEFAULT 0,
        best_streak INTEGER NOT NULL DEFAULT 0,
        last_booking_at TEXT,
        freeze_used_at TEXT
    );
    """)
    cursor.execute(_SQLITE_SESSIONS_DDL.format(name="sessions"))
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS bookings (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        booking_code TEXT UNIQUE NOT NULL,
        session_id INTEGER NOT NULL,
        user_id INTEGER,
        member_name TEXT NOT NULL,
        member_phone TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'CONFIRMED',
        created_at TEXT NOT NULL,
        cancelled_at TEXT,
        source TEXT NOT NULL DEFAULT 'DIRECT',
        FOREIGN KEY (session_id) REFERENCES sessions (id) ON DELETE CASCADE,
        FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE SET NULL
    );
    """)
    # Waitlist: queue of members for a full session (first come, first served)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS waitlist (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE (session_id, user_id),
        FOREIGN KEY (session_id) REFERENCES sessions (id) ON DELETE CASCADE,
        FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
    );
    """)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS backup_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        filename TEXT NOT NULL,
        file_path TEXT NOT NULL,
        size_bytes INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        trigger_type TEXT NOT NULL DEFAULT 'MANUAL'
    );
    """)

    # Migration for databases created before accounts existed
    cols = {r["name"] for r in cursor.execute("PRAGMA table_info(bookings)").fetchall()}
    if "user_id" not in cols:
        cursor.execute("ALTER TABLE bookings ADD COLUMN user_id INTEGER REFERENCES users(id)")
    if "cancelled_at" not in cols:
        cursor.execute("ALTER TABLE bookings ADD COLUMN cancelled_at TEXT")
    if "source" not in cols:
        cursor.execute("ALTER TABLE bookings ADD COLUMN source TEXT NOT NULL DEFAULT 'DIRECT'")

    # Migration for databases created before roles / gamification existed
    user_cols = {r["name"] for r in cursor.execute("PRAGMA table_info(users)").fetchall()}
    if "role" not in user_cols:
        cursor.execute("ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'member'")
    if "streak" not in user_cols:
        cursor.execute("ALTER TABLE users ADD COLUMN streak INTEGER NOT NULL DEFAULT 0")
    if "best_streak" not in user_cols:
        cursor.execute("ALTER TABLE users ADD COLUMN best_streak INTEGER NOT NULL DEFAULT 0")
    if "last_booking_at" not in user_cols:
        cursor.execute("ALTER TABLE users ADD COLUMN last_booking_at TEXT")
    if "freeze_used_at" not in user_cols:      # Streak Freeze reward
        cursor.execute("ALTER TABLE users ADD COLUMN freeze_used_at TEXT")

    _sqlite_migrate_sessions(conn)             # archived runs (resume / delete)

    demo_id = _sqlite_ensure_demo_user(cursor)
    _sqlite_ensure_admin(cursor)
    conn.commit()

    cursor.execute("SELECT COUNT(*) as cnt FROM sessions")
    if cursor.fetchone()["cnt"] == 0 or force_reseed:
        if force_reseed:
            cursor.execute("DELETE FROM waitlist")
            cursor.execute("DELETE FROM bookings")
            cursor.execute("DELETE FROM sessions")

        seed_sessions, now_ts = _build_seed_data()
        for sess in seed_sessions:
            cursor.execute("""
                INSERT OR IGNORE INTO sessions
                (session_code, title, trainer, session_date, session_time, capacity, booked_count, category, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (*sess, now_ts))

        cursor.execute("SELECT id FROM sessions WHERE session_code = 'SES-101'")
        s101 = cursor.fetchone()
        if s101:
            cursor.execute("""
                INSERT OR IGNORE INTO bookings
                (booking_code, session_id, user_id, member_name, member_phone, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, ("BK-10101", s101["id"], demo_id, DEMO_USER["full_name"], DEMO_USER["phone"], "CONFIRMED", now_ts))
        conn.commit()

    # Attach the legacy seed booking to the demo account
    cursor.execute(
        "UPDATE bookings SET user_id = ? WHERE booking_code = 'BK-10101' AND user_id IS NULL",
        (demo_id,),
    )
    conn.commit()


# =========================================================================
# ENGINE 2: PURE-PYTHON SERVERLESS STORE (VERCEL / NO _sqlite3 REQUIRED)
# =========================================================================

_MEMORY_FALLBACK = None


USER_DEFAULTS = {"role": "member", "streak": 0, "best_streak": 0, "last_booking_at": None, "freeze_used_at": None}


def _json_demo_user_record(user_id=1):
    return {
        "id": user_id,
        "full_name": DEMO_USER["full_name"],
        "email": DEMO_USER["email"],
        "phone": DEMO_USER["phone"],
        "password_hash": generate_password_hash(DEMO_USER["password"]),
        "created_at": _now_str(),
        **USER_DEFAULTS,
    }


def _json_ensure_admin(store):
    """Creates the admin account, or (once per process) syncs its role and password."""
    global _ADMIN_SYNCED
    pw = _admin_password()
    if not pw:
        return False
    admin = next((u for u in store["users"] if u["email"] == ADMIN_EMAIL), None)
    if admin is None:
        store["users"].append({
            "id": max((u["id"] for u in store["users"]), default=0) + 1,
            "full_name": ADMIN_NAME,
            "email": ADMIN_EMAIL,
            "phone": "-",
            "password_hash": generate_password_hash(pw),
            "created_at": _now_str(),
            **USER_DEFAULTS,
            "role": "admin",
        })
        _ADMIN_SYNCED = True
        return True
    if _ADMIN_SYNCED:
        return False
    changed = False
    if admin.get("role") != "admin":
        admin["role"] = "admin"
        changed = True
    if not check_password_hash(admin["password_hash"], pw):
        admin["password_hash"] = generate_password_hash(pw)
        changed = True
    _ADMIN_SYNCED = True
    return changed


def _json_create_seed_store(users=None):
    seed_sessions, now_ts = _build_seed_data()
    sessions = []
    for idx, (code, title, trainer, sdate, stime, cap, booked, cat) in enumerate(seed_sessions, start=1):
        sessions.append({
            "id": idx,
            "session_code": code,
            "title": title,
            "trainer": trainer,
            "session_date": sdate,
            "session_time": stime,
            "capacity": cap,
            "booked_count": booked,
            "category": cat,
            "created_at": now_ts,
        })

    users = users if users else [_json_demo_user_record(1)]
    demo = next((u for u in users if u["email"] == DEMO_USER["email"]), None)
    if not demo:
        demo = _json_demo_user_record(max(u["id"] for u in users) + 1)
        users.append(demo)

    bookings = [
        {
            "id": 1,
            "booking_code": "BK-10101",
            "session_id": 1,
            "user_id": demo["id"],
            "member_name": DEMO_USER["full_name"],
            "member_phone": DEMO_USER["phone"],
            "status": "CONFIRMED",
            "created_at": now_ts,
            "cancelled_at": None,
            "source": "DIRECT",
        }
    ]
    return {"users": users, "sessions": sessions, "bookings": bookings, "waitlist": [], "backup_logs": []}


def _json_migrate(store):
    """Upgrades stores created before accounts existed."""
    changed = False
    if "users" not in store:
        store["users"] = []
        changed = True
    if not any(u["email"] == DEMO_USER["email"] for u in store["users"]):
        next_id = max((u["id"] for u in store["users"]), default=0) + 1
        store["users"].append(_json_demo_user_record(next_id))
        changed = True
    for u in store["users"]:
        for key, default in USER_DEFAULTS.items():
            if key not in u:
                u[key] = default
                changed = True
    if _json_ensure_admin(store):
        changed = True
    demo_id = next(u["id"] for u in store["users"] if u["email"] == DEMO_USER["email"])
    for b in store.get("bookings", []):
        if "user_id" not in b:
            b["user_id"] = demo_id if b["booking_code"] == "BK-10101" else None
            changed = True
        b.setdefault("cancelled_at", None)
        b.setdefault("source", "DIRECT")
    store.setdefault("backup_logs", [])
    if "waitlist" not in store:
        store["waitlist"] = []
        changed = True
    return changed


def _json_load_store():
    global _MEMORY_FALLBACK
    data = None
    if os.path.exists(JSON_DB_PATH):
        try:
            with open(JSON_DB_PATH, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict) and "sessions" in loaded:
                    data = loaded
        except Exception:
            pass

    if data is None and _MEMORY_FALLBACK is not None:
        data = _MEMORY_FALLBACK

    if data is None:
        data = _json_create_seed_store()
        _json_migrate(data)          # adds the admin account
        _json_save_store(data)
        return data

    if _json_migrate(data):
        _json_save_store(data)
    return data


def _json_save_store(store):
    global _MEMORY_FALLBACK
    _MEMORY_FALLBACK = store
    try:
        with open(JSON_DB_PATH, "w", encoding="utf-8") as f:
            json.dump(store, f, ensure_ascii=False, indent=2)
    except OSError:
        pass


# =========================================================================
# UNIFIED PUBLIC API
# =========================================================================

def init_db(force_reseed=False):
    if USE_SQLITE:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        _sqlite_init_schema(conn, force_reseed=force_reseed)
        conn.close()
    else:
        with _STORE_LOCK:
            if force_reseed:
                # Keep registered accounts, reset schedule and bookings
                existing_users = None
                if os.path.exists(JSON_DB_PATH) or _MEMORY_FALLBACK is not None:
                    existing_users = _json_load_store().get("users")
                _json_save_store(_json_create_seed_store(existing_users))
            else:
                _json_load_store()


# ---------------------------- Accounts ----------------------------------

def register_user(full_name: str, email: str, phone: str, password: str):
    full_name = (full_name or "").strip()
    email = (email or "").strip().lower()
    phone = (phone or "").strip()
    password = password or ""

    err = _validate_registration(full_name, email, phone, password)
    if err:
        return {"success": False, "error": err}

    pw_hash = generate_password_hash(password)
    now_ts = _now_str()

    if USE_SQLITE:
        conn = _sqlite_get_conn()
        try:
            cur = conn.cursor()
            cur.execute("""
                INSERT INTO users (full_name, email, phone, password_hash, created_at)
                VALUES (?, ?, ?, ?, ?)
            """, (full_name, email, phone, pw_hash, now_ts))
            conn.commit()
            user = {"id": cur.lastrowid, "full_name": full_name, "email": email,
                    "phone": phone, "created_at": now_ts, **USER_DEFAULTS}
            return {"success": True, "user": _public_user(user)}
        except sqlite3.IntegrityError:
            return {"success": False, "error": "An account with this email already exists."}
        finally:
            conn.close()

    with _STORE_LOCK:
        store = _json_load_store()
        if any(u["email"] == email for u in store["users"]):
            return {"success": False, "error": "An account with this email already exists."}
        user = {
            "id": max((u["id"] for u in store["users"]), default=0) + 1,
            "full_name": full_name,
            "email": email,
            "phone": phone,
            "password_hash": pw_hash,
            "created_at": now_ts,
            **USER_DEFAULTS,
        }
        store["users"].append(user)
        _json_save_store(store)
        return {"success": True, "user": _public_user(user)}


def _find_user(field: str, value):
    if USE_SQLITE:
        conn = _sqlite_get_conn()
        cur = conn.cursor()
        cur.execute(f"SELECT * FROM users WHERE {field} = ?", (value,))
        row = cur.fetchone()
        conn.close()
        return dict(row) if row else None

    with _STORE_LOCK:
        store = _json_load_store()
        u = next((u for u in store["users"] if u[field] == value), None)
        return dict(u) if u else None


def authenticate_user(email: str, password: str):
    email = (email or "").strip().lower()
    user = _find_user("email", email)
    if not user or not check_password_hash(user["password_hash"], password or ""):
        return {"success": False, "error": "Invalid email or password."}
    return {"success": True, "user": _public_user(user, _xp_loader(user))}


def get_user_by_id(user_id: int):
    user = _find_user("id", user_id)
    return _public_user(user, _xp_loader(user) if user else None)


# ---------------------------- Sessions ----------------------------------

def get_all_sessions():
    if USE_SQLITE:
        conn = _sqlite_get_conn()
        cur = conn.cursor()
        cur.execute("""
            SELECT id, session_code, title, trainer, session_date, session_time,
                   capacity, booked_count, (capacity - booked_count) AS free_places,
                   category, created_at,
                   (SELECT COUNT(*) FROM waitlist w WHERE w.session_id = sessions.id) AS waitlist_count
            FROM sessions
            WHERE archived = 0
            ORDER BY session_date ASC, session_time ASC
        """)
        rows = [dict(r) for r in cur.fetchall()]
        conn.close()
        return rows

    with _STORE_LOCK:
        store = _json_load_store()
        rows = []
        for s in store["sessions"]:
            if s.get("archived"):
                continue
            item = dict(s)
            item["free_places"] = s["capacity"] - s["booked_count"]
            item["waitlist_count"] = sum(1 for w in store["waitlist"] if w["session_id"] == s["id"])
            rows.append(item)
        rows.sort(key=lambda x: (x["session_date"], x["session_time"]))
        return rows


def get_session_by_id(session_id: int):
    if USE_SQLITE:
        conn = _sqlite_get_conn()
        cur = conn.cursor()
        cur.execute("""
            SELECT id, session_code, title, trainer, session_date, session_time,
                   capacity, booked_count, (capacity - booked_count) AS free_places, category
            FROM sessions WHERE id = ? AND archived = 0
        """, (session_id,))
        row = cur.fetchone()
        conn.close()
        return dict(row) if row else None

    with _STORE_LOCK:
        store = _json_load_store()
        for s in store["sessions"]:
            if s["id"] == session_id and not s.get("archived"):
                item = dict(s)
                item["free_places"] = s["capacity"] - s["booked_count"]
                return item
        return None


# ---------------------------- Bookings ----------------------------------

def _booking_result(booking_code, session, user, remaining_free, now_ts, streak=0, best_streak=0,
                    freeze_used=False):
    expires = _parse_ts(now_ts) + timedelta(hours=STREAK_WINDOW_HOURS) if _parse_ts(now_ts) else None
    return {
        "streak": streak,
        "best_streak": best_streak,
        "streak_expires_at": expires.strftime(TS_FMT) if expires else None,
        "streak_seconds_left": STREAK_WINDOW_HOURS * 3600 if expires else 0,
        "streak_frozen": False,
        "streak_freeze_used": freeze_used,     # this booking was saved by the Streak Freeze
        "success": True,
        "booking_code": booking_code,
        "session": {
            "session_code": session["session_code"],
            "title": session["title"],
            "trainer": session["trainer"],
            "date": session["session_date"],
            "time": session["session_time"],
            "remaining_free": remaining_free,
        },
        "member_name": user["full_name"],
        "member_phone": user["phone"],
        "created_at": now_ts,
        "cancel_deadline": _cancel_info("CONFIRMED", now_ts)[0],
    }


def create_booking(session_id: int, user_id: int):
    """FR-02/FR-03 + BR-04: books a session for a logged-in member."""
    user = _find_user("id", user_id)
    if not user:
        return {"success": False, "error": "Account not found. Please log in again."}

    if USE_SQLITE:
        conn = _sqlite_get_conn()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            cur = conn.cursor()
            cur.execute("""
                SELECT id, session_code, title, trainer, session_date, session_time, capacity, booked_count
                FROM sessions WHERE id = ? AND archived = 0
            """, (session_id,))
            session = cur.fetchone()

            if not session:
                conn.rollback()
                return {"success": False, "error": "Training session not found."}

            if session["booked_count"] >= session["capacity"]:
                conn.rollback()
                return {
                    "success": False,
                    "error": f"Session {session['session_code']} is fully booked ({session['capacity']}/{session['capacity']} places taken). Acceptance criteria FR-03 enforced.",
                }

            cur.execute("""
                SELECT id FROM bookings
                WHERE session_id = ? AND user_id = ? AND status != 'CANCELLED'
            """, (session_id, user_id))
            if cur.fetchone():
                conn.rollback()
                return {"success": False, "error": "You already have a booking for this session."}

            if session_started(session["session_date"], session["session_time"]):
                conn.rollback()
                return {"success": False, "error": _started_error(session)}

            # Gamification state, re-read inside the transaction; XP only if a reward rule needs it
            cur.execute("SELECT streak, best_streak, last_booking_at, freeze_used_at FROM users WHERE id = ?",
                        (user_id,))
            urow = dict(cur.fetchone())
            xp_of = _memo(lambda: _sqlite_user_xp(cur, user_id))
            active = _sqlite_active_count(cur, user_id)
            limit = _booking_limit(active, xp_of)
            if active >= limit:
                conn.rollback()
                return {"success": False, "error": _limit_error(active, limit)}

            # +1 flame (decided before the insert, so XP is the value before this booking)
            streak, best, freeze_used = _streak_after_booking(urow, xp_of)

            cur.execute("SELECT booking_code FROM bookings")
            booking_code = _new_booking_code({r["booking_code"] for r in cur.fetchall()})
            now_ts = _now_str()

            cur.execute("""
                INSERT INTO bookings (booking_code, session_id, user_id, member_name, member_phone, status, created_at)
                VALUES (?, ?, ?, ?, ?, 'CONFIRMED', ?)
            """, (booking_code, session_id, user_id, user["full_name"], user["phone"], now_ts))

            cur.execute("UPDATE sessions SET booked_count = booked_count + 1 WHERE id = ?", (session_id,))
            cur.execute("""UPDATE users SET streak = ?, best_streak = ?, last_booking_at = ?, freeze_used_at = ?
                           WHERE id = ?""",
                        (streak, best, now_ts, now_ts if freeze_used else urow["freeze_used_at"], user_id))
            cur.execute("DELETE FROM waitlist WHERE session_id = ? AND user_id = ?", (session_id, user_id))
            conn.commit()
            remaining = session["capacity"] - (session["booked_count"] + 1)
            return _booking_result(booking_code, session, user, remaining, now_ts, streak, best, freeze_used)
        except Exception as e:
            conn.rollback()
            return {"success": False, "error": f"Booking transaction failed: {str(e)}"}
        finally:
            conn.close()

    # Pure-Python Serverless Store
    with _STORE_LOCK:
        store = _json_load_store()
        session = next((s for s in store["sessions"] if s["id"] == session_id and not s.get("archived")), None)
        if not session:
            return {"success": False, "error": "Training session not found."}

        if session["booked_count"] >= session["capacity"]:
            return {
                "success": False,
                "error": f"Session {session['session_code']} is fully booked ({session['capacity']}/{session['capacity']} places taken). Acceptance criteria FR-03 enforced.",
            }

        if any(b["session_id"] == session_id and b.get("user_id") == user_id and b["status"] != "CANCELLED"
               for b in store["bookings"]):
            return {"success": False, "error": "You already have a booking for this session."}

        stored_user = next(u for u in store["users"] if u["id"] == user_id)
        if session_started(session["session_date"], session["session_time"]):
            return {"success": False, "error": _started_error(session)}
        xp_of = _memo(lambda: _json_user_xp(store, user_id))
        active = _json_active_count(store, user_id)
        limit = _booking_limit(active, xp_of)
        if active >= limit:
            return {"success": False, "error": _limit_error(active, limit)}

        # +1 flame (decided before the insert, so XP is the value before this booking)
        streak, best, freeze_used = _streak_after_booking(stored_user, xp_of)

        booking_code = _new_booking_code({b["booking_code"] for b in store["bookings"]})
        now_ts = _now_str()
        next_id = max((b["id"] for b in store["bookings"]), default=0) + 1

        store["bookings"].append({
            "id": next_id,
            "booking_code": booking_code,
            "session_id": session_id,
            "user_id": user_id,
            "member_name": user["full_name"],
            "member_phone": user["phone"],
            "status": "CONFIRMED",
            "created_at": now_ts,
            "cancelled_at": None,
            "source": "DIRECT",
        })
        session["booked_count"] += 1
        store["waitlist"] = [w for w in store["waitlist"]
                             if not (w["session_id"] == session_id and w["user_id"] == user_id)]

        stored_user.update({"streak": streak, "best_streak": best, "last_booking_at": now_ts})
        if freeze_used:
            stored_user["freeze_used_at"] = now_ts
        _json_save_store(store)
        return _booking_result(booking_code, session, user, session["capacity"] - session["booked_count"],
                               now_ts, streak, best, freeze_used)


def _decorate_user_booking(b):
    deadline, can_cancel, reason = _cancel_info(b["status"], b["created_at"], b.get("session_date"), b.get("session_time"))
    # The class is over: a CONFIRMED booking no longer counts toward the BR-04 limit
    b["session_over"] = session_ended(b.get("session_date"), b.get("session_time"))
    b["cancel_deadline"] = deadline
    b["can_cancel"] = can_cancel
    b["cancel_block_reason"] = reason
    return b


def get_user_bookings(user_id: int):
    """Profile: all bookings of one member with cancellation eligibility (BR-05)."""
    if USE_SQLITE:
        conn = _sqlite_get_conn()
        cur = conn.cursor()
        cur.execute("""
            SELECT b.id, b.booking_code, b.status, b.created_at, b.cancelled_at, b.source,
                   s.id AS session_id, s.session_code, s.title AS session_title, s.trainer,
                   s.category, s.session_date, s.session_time
            FROM bookings b
            JOIN sessions s ON b.session_id = s.id
            WHERE b.user_id = ?
            ORDER BY b.id DESC
        """, (user_id,))
        rows = [_decorate_user_booking(dict(r)) for r in cur.fetchall()]
        conn.close()
        return rows

    with _STORE_LOCK:
        store = _json_load_store()
        sessions_by_id = {s["id"]: s for s in store["sessions"]}
        rows = []
        for b in sorted(store["bookings"], key=lambda x: x["id"], reverse=True):
            if b.get("user_id") != user_id:
                continue
            s = sessions_by_id.get(b["session_id"], {})
            rows.append(_decorate_user_booking({
                "id": b["id"],
                "booking_code": b["booking_code"],
                "status": b["status"],
                "created_at": b["created_at"],
                "cancelled_at": b.get("cancelled_at"),
                "source": b.get("source", "DIRECT"),
                "session_id": b["session_id"],
                "session_code": s.get("session_code", ""),
                "session_title": s.get("title", ""),
                "trainer": s.get("trainer", ""),
                "category": s.get("category", ""),
                "session_date": s.get("session_date", ""),
                "session_time": s.get("session_time", ""),
            }))
        return rows


def cancel_booking(booking_code: str, user_id: int):
    """BR-05: owner may cancel a CONFIRMED booking within 24h after booking; frees the seat."""
    code = (booking_code or "").strip().upper()

    if USE_SQLITE:
        conn = _sqlite_get_conn()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            cur = conn.cursor()
            cur.execute("""
                SELECT b.id, b.session_id, b.user_id, b.status, b.created_at, s.session_code, s.title,
                       s.session_date, s.session_time
                FROM bookings b JOIN sessions s ON b.session_id = s.id
                WHERE b.booking_code = ?
            """, (code,))
            b = cur.fetchone()
            if not b:
                conn.rollback()
                return {"success": False, "error": f"Booking '{code}' not found."}
            if b["user_id"] != user_id:
                conn.rollback()
                return {"success": False, "error": "You can only cancel your own bookings."}
            _, can_cancel, reason = _cancel_info(b["status"], b["created_at"], b["session_date"], b["session_time"])
            if not can_cancel:
                conn.rollback()
                return {"success": False, "error": reason}

            cur.execute("UPDATE bookings SET status = 'CANCELLED', cancelled_at = ? WHERE id = ?",
                        (_now_str(), b["id"]))
            cur.execute("UPDATE sessions SET booked_count = booked_count - 1 WHERE id = ? AND booked_count > 0",
                        (b["session_id"],))
            # Gamification: the cancelled booking takes its flame back
            cur.execute("SELECT streak, best_streak, last_booking_at FROM users WHERE id = ?", (user_id,))
            cur.execute("UPDATE users SET streak = ? WHERE id = ?",
                        (_streak_after_cancel(dict(cur.fetchone())), user_id))
            # Waitlist: the freed spot goes to the first member in the queue
            promoted = _sqlite_promote_from_waitlist(cur, b["session_id"])
            conn.commit()
            return {"success": True, "promoted": bool(promoted),
                    "message": _cancel_message(code, b["session_code"], b["title"], promoted)}
        except Exception as e:
            conn.rollback()
            return {"success": False, "error": f"Cancellation failed: {str(e)}"}
        finally:
            conn.close()

    with _STORE_LOCK:
        store = _json_load_store()
        b = next((x for x in store["bookings"] if x["booking_code"] == code), None)
        if not b:
            return {"success": False, "error": f"Booking '{code}' not found."}
        if b.get("user_id") != user_id:
            return {"success": False, "error": "You can only cancel your own bookings."}
        session = next((s for s in store["sessions"] if s["id"] == b["session_id"]), None)
        _, can_cancel, reason = _cancel_info(b["status"], b["created_at"],
                                             session["session_date"] if session else None,
                                             session["session_time"] if session else None)
        if not can_cancel:
            return {"success": False, "error": reason}

        b["status"] = "CANCELLED"
        b["cancelled_at"] = _now_str()
        if session and session["booked_count"] > 0:
            session["booked_count"] -= 1
        stored_user = next((u for u in store["users"] if u["id"] == user_id), None)
        if stored_user:
            stored_user["streak"] = _streak_after_cancel(stored_user)
        promoted = _json_promote_from_waitlist(store, b["session_id"])
        _json_save_store(store)
        return {"success": True, "promoted": bool(promoted),
                "message": _cancel_message(code, session["session_code"] if session else "",
                                           session["title"] if session else "", promoted)}


# ---------------------------- Waitlist ----------------------------------
# A member can queue for a FULL session. When someone cancels, the freed spot is
# automatically turned into a booking for the first eligible member in the queue
# (first come, first served). Members at their booking limit keep their place but
# are skipped until they have a free slot.

def _cancel_message(code, session_code, title, promoted):
    base = f"Booking {code} for {session_code} ({title}) cancelled."
    if promoted:
        return base + " The spot went to the next member on the waitlist."
    return base + " The spot is free again."


def _waitlist_join_checks(session, already_booked, position_if_queued):
    if not session:
        return "Training session not found."
    if session["booked_count"] < session["capacity"]:
        return "This session still has free spots. Book it directly."
    if session_started(session["session_date"], session["session_time"]):
        return _started_error(session)
    if already_booked:
        return "You already have a booking for this session."
    if position_if_queued:
        return f"You are already on the waitlist for this session (#{position_if_queued})."
    return None


def _waitlist_join_result(session, position, queue_size, active_count, limit=MAX_ACTIVE_BOOKINGS):
    msg = f"You joined the waitlist for {session['session_code']} ({session['title']}). Your place: #{position}."
    if active_count >= limit:
        msg += (f" Note: you have {active_count} active bookings, so you will get the spot only "
                f"after you have fewer than {limit}.")
    return {"success": True, "message": msg, "position": position, "queue_size": queue_size}


def _sqlite_promote_from_waitlist(cur, session_id):
    """Inside an open transaction: gives a freed spot to the first eligible member in the queue."""
    cur.execute("SELECT id, capacity, booked_count FROM sessions WHERE id = ?", (session_id,))
    session = cur.fetchone()
    if not session or session["booked_count"] >= session["capacity"]:
        return None
    cur.execute("SELECT id, user_id FROM waitlist WHERE session_id = ? ORDER BY created_at, id", (session_id,))
    for entry in cur.fetchall():
        uid = entry["user_id"]
        cur.execute("""SELECT id, full_name, phone, streak, best_streak, last_booking_at, freeze_used_at
                       FROM users WHERE id = ?""", (uid,))
        user = cur.fetchone()
        cur.execute("SELECT 1 FROM bookings WHERE session_id = ? AND user_id = ? AND status != 'CANCELLED'",
                    (session_id, uid))
        if not user or cur.fetchone():
            cur.execute("DELETE FROM waitlist WHERE id = ?", (entry["id"],))
            continue
        user = dict(user)
        xp_of = _memo(lambda: _sqlite_user_xp(cur, uid))
        active = _sqlite_active_count(cur, uid)
        if active >= _booking_limit(active, xp_of):
            continue   # at the limit: keeps the place in the queue
        streak, best, freeze_used = _streak_after_booking(user, xp_of)
        cur.execute("SELECT booking_code FROM bookings")
        code = _new_booking_code({r["booking_code"] for r in cur.fetchall()})
        now_ts = _now_str()
        cur.execute("""
            INSERT INTO bookings (booking_code, session_id, user_id, member_name, member_phone, status, created_at, source)
            VALUES (?, ?, ?, ?, ?, 'CONFIRMED', ?, 'WAITLIST')
        """, (code, session_id, uid, user["full_name"], user["phone"], now_ts))
        cur.execute("UPDATE sessions SET booked_count = booked_count + 1 WHERE id = ?", (session_id,))
        cur.execute("UPDATE users SET streak = ?, best_streak = ?, last_booking_at = ?, freeze_used_at = ? WHERE id = ?",
                    (streak, best, now_ts, now_ts if freeze_used else user["freeze_used_at"], uid))
        cur.execute("DELETE FROM waitlist WHERE id = ?", (entry["id"],))
        return {"booking_code": code, "user_id": uid}
    return None


def _json_promote_from_waitlist(store, session_id):
    session = next((s for s in store["sessions"] if s["id"] == session_id), None)
    if not session or session["booked_count"] >= session["capacity"]:
        return None
    queue = sorted((w for w in store["waitlist"] if w["session_id"] == session_id),
                   key=lambda w: (w["created_at"], w["id"]))
    for entry in queue:
        uid = entry["user_id"]
        user = next((u for u in store["users"] if u["id"] == uid), None)
        booked = any(b["session_id"] == session_id and b.get("user_id") == uid and b["status"] != "CANCELLED"
                     for b in store["bookings"])
        if not user or booked:
            store["waitlist"].remove(entry)
            continue
        xp_of = _memo(lambda: _json_user_xp(store, uid))
        active = _json_active_count(store, uid)
        if active >= _booking_limit(active, xp_of):
            continue
        streak, best, freeze_used = _streak_after_booking(user, xp_of)
        code = _new_booking_code({b["booking_code"] for b in store["bookings"]})
        now_ts = _now_str()
        store["bookings"].append({
            "id": max((b["id"] for b in store["bookings"]), default=0) + 1,
            "booking_code": code,
            "session_id": session_id,
            "user_id": uid,
            "member_name": user["full_name"],
            "member_phone": user["phone"],
            "status": "CONFIRMED",
            "created_at": now_ts,
            "cancelled_at": None,
            "source": "WAITLIST",
        })
        session["booked_count"] += 1
        user.update({"streak": streak, "best_streak": best, "last_booking_at": now_ts})
        if freeze_used:
            user["freeze_used_at"] = now_ts
        store["waitlist"].remove(entry)
        return {"booking_code": code, "user_id": uid}
    return None


def join_waitlist(session_id: int, user_id: int):
    if USE_SQLITE:
        conn = _sqlite_get_conn()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            cur = conn.cursor()
            cur.execute("""SELECT id, session_code, title, capacity, booked_count, session_date, session_time
                           FROM sessions WHERE id = ? AND archived = 0""", (session_id,))
            session = cur.fetchone()
            cur.execute("SELECT 1 FROM bookings WHERE session_id = ? AND user_id = ? AND status != 'CANCELLED'",
                        (session_id, user_id))
            booked = cur.fetchone() is not None
            cur.execute("SELECT user_id FROM waitlist WHERE session_id = ? ORDER BY created_at, id", (session_id,))
            queue = [r["user_id"] for r in cur.fetchall()]
            mine = queue.index(user_id) + 1 if user_id in queue else 0
            err = _waitlist_join_checks(session, booked, mine)
            if err:
                conn.rollback()
                return {"success": False, "error": err}
            cur.execute("INSERT INTO waitlist (session_id, user_id, created_at) VALUES (?, ?, ?)",
                        (session_id, user_id, _now_str()))
            active = _sqlite_active_count(cur, user_id)
            limit = _booking_limit(active, lambda: _sqlite_user_xp(cur, user_id))
            conn.commit()
            return _waitlist_join_result(session, len(queue) + 1, len(queue) + 1, active, limit)
        except Exception as e:
            conn.rollback()
            return {"success": False, "error": f"Could not join the waitlist: {str(e)}"}
        finally:
            conn.close()

    with _STORE_LOCK:
        store = _json_load_store()
        session = next((s for s in store["sessions"] if s["id"] == session_id and not s.get("archived")), None)
        booked = any(b["session_id"] == session_id and b.get("user_id") == user_id and b["status"] != "CANCELLED"
                     for b in store["bookings"])
        queue = [w["user_id"] for w in sorted((w for w in store["waitlist"] if w["session_id"] == session_id),
                                              key=lambda w: (w["created_at"], w["id"]))]
        mine = queue.index(user_id) + 1 if user_id in queue else 0
        err = _waitlist_join_checks(session, booked, mine)
        if err:
            return {"success": False, "error": err}
        store["waitlist"].append({
            "id": max((w["id"] for w in store["waitlist"]), default=0) + 1,
            "session_id": session_id,
            "user_id": user_id,
            "created_at": _now_str(),
        })
        active = _json_active_count(store, user_id)
        limit = _booking_limit(active, lambda: _json_user_xp(store, user_id))
        _json_save_store(store)
        return _waitlist_join_result(session, len(queue) + 1, len(queue) + 1, active, limit)


def leave_waitlist(session_id: int, user_id: int):
    if USE_SQLITE:
        conn = _sqlite_get_conn()
        cur = conn.cursor()
        cur.execute("DELETE FROM waitlist WHERE session_id = ? AND user_id = ?", (session_id, user_id))
        removed = cur.rowcount
        conn.commit()
        conn.close()
    else:
        with _STORE_LOCK:
            store = _json_load_store()
            before = len(store["waitlist"])
            store["waitlist"] = [w for w in store["waitlist"]
                                 if not (w["session_id"] == session_id and w["user_id"] == user_id)]
            removed = before - len(store["waitlist"])
            _json_save_store(store)
    if not removed:
        return {"success": False, "error": "You are not on the waitlist for this session."}
    return {"success": True, "message": "You left the waitlist."}


def get_user_waitlist(user_id: int):
    """Waitlist entries of one member with their place in each queue."""
    if USE_SQLITE:
        conn = _sqlite_get_conn()
        cur = conn.cursor()
        cur.execute("""
            SELECT w.session_id, w.created_at AS joined_at,
                   s.session_code, s.title AS session_title, s.trainer, s.category,
                   s.session_date, s.session_time,
                   (SELECT COUNT(*) FROM waitlist w2 WHERE w2.session_id = w.session_id
                      AND (w2.created_at < w.created_at OR (w2.created_at = w.created_at AND w2.id <= w.id))) AS position,
                   (SELECT COUNT(*) FROM waitlist w3 WHERE w3.session_id = w.session_id) AS queue_size
            FROM waitlist w JOIN sessions s ON s.id = w.session_id
            WHERE w.user_id = ?
            ORDER BY s.session_date, s.session_time
        """, (user_id,))
        rows = [dict(r) for r in cur.fetchall()]
        conn.close()
        return rows

    with _STORE_LOCK:
        store = _json_load_store()
        sessions_by_id = {s["id"]: s for s in store["sessions"]}
        rows = []
        for w in store["waitlist"]:
            if w["user_id"] != user_id:
                continue
            queue = sorted((x for x in store["waitlist"] if x["session_id"] == w["session_id"]),
                           key=lambda x: (x["created_at"], x["id"]))
            s = sessions_by_id.get(w["session_id"], {})
            rows.append({
                "session_id": w["session_id"],
                "joined_at": w["created_at"],
                "session_code": s.get("session_code", ""),
                "session_title": s.get("title", ""),
                "trainer": s.get("trainer", ""),
                "category": s.get("category", ""),
                "session_date": s.get("session_date", ""),
                "session_time": s.get("session_time", ""),
                "position": [x["id"] for x in queue].index(w["id"]) + 1,
                "queue_size": len(queue),
            })
        rows.sort(key=lambda r: (r["session_date"], r["session_time"]))
        return rows


def get_all_bookings():
    if USE_SQLITE:
        conn = _sqlite_get_conn()
        cur = conn.cursor()
        cur.execute("""
            SELECT b.id, b.booking_code, b.member_name, b.member_phone, b.status, b.created_at,
                   s.session_code, s.title AS session_title, s.trainer, s.session_date, s.session_time
            FROM bookings b
            JOIN sessions s ON b.session_id = s.id
            ORDER BY b.id DESC
        """)
        rows = [dict(r) for r in cur.fetchall()]
        conn.close()
        return rows

    with _STORE_LOCK:
        store = _json_load_store()
        sessions_by_id = {s["id"]: s for s in store["sessions"]}
        rows = []
        for b in sorted(store["bookings"], key=lambda x: x["id"], reverse=True):
            s = sessions_by_id.get(b["session_id"], {})
            rows.append({
                "id": b["id"],
                "booking_code": b["booking_code"],
                "member_name": b["member_name"],
                "member_phone": b["member_phone"],
                "status": b["status"],
                "created_at": b["created_at"],
                "session_code": s.get("session_code", ""),
                "session_title": s.get("title", ""),
                "trainer": s.get("trainer", ""),
                "session_date": s.get("session_date", ""),
                "session_time": s.get("session_time", ""),
            })
        return rows


def checkin_booking(code: str):
    code = code.strip().upper()
    if USE_SQLITE:
        conn = _sqlite_get_conn()
        cur = conn.cursor()
        cur.execute("""
            SELECT b.id, b.booking_code, b.status, b.member_name, s.session_code, s.title
            FROM bookings b
            JOIN sessions s ON b.session_id = s.id
            WHERE b.booking_code = ?
        """, (code,))
        booking = cur.fetchone()

        if not booking:
            conn.close()
            return {"success": False, "error": f"Booking '{code}' not found."}
        if booking["status"] == "CHECKED_IN":
            conn.close()
            return {"success": False, "error": f"Member {booking['member_name']} is ALREADY checked in."}
        if booking["status"] == "CANCELLED":
            conn.close()
            return {"success": False, "error": f"Booking {code} was cancelled and is no longer valid."}

        cur.execute("UPDATE bookings SET status = 'CHECKED_IN' WHERE id = ?", (booking["id"],))
        conn.commit()
        conn.close()
        return {
            "success": True,
            "message": f"Successfully checked in {booking['member_name']} for {booking['session_code']} ({booking['title']}).",
            "booking_code": booking["booking_code"],
            "member_name": booking["member_name"],
        }

    with _STORE_LOCK:
        store = _json_load_store()
        booking = next((b for b in store["bookings"] if b["booking_code"] == code), None)
        if not booking:
            return {"success": False, "error": f"Booking '{code}' not found."}
        if booking["status"] == "CHECKED_IN":
            return {"success": False, "error": f"Member {booking['member_name']} is ALREADY checked in."}
        if booking["status"] == "CANCELLED":
            return {"success": False, "error": f"Booking {code} was cancelled and is no longer valid."}

        booking["status"] = "CHECKED_IN"
        _json_save_store(store)
        session = next((s for s in store["sessions"] if s["id"] == booking["session_id"]), {})
        return {
            "success": True,
            "message": f"Successfully checked in {booking['member_name']} for {session.get('session_code', '')} ({session.get('title', '')}).",
            "booking_code": booking["booking_code"],
            "member_name": booking["member_name"],
        }


def add_session(session_code: str, title: str, trainer: str, session_date: str, session_time: str, capacity: int, category: str = "Fitness"):
    session_code = session_code.strip().upper()
    if not validate_session_code(session_code):
        return {
            "success": False,
            "error": "Invalid Session Code format. Must be 'SES-###' (e.g. SES-117). Enforces Week 7 Data Governance rule.",
        }

    try:
        cap = int(capacity)
        if cap <= 0:
            return {"success": False, "error": "Capacity must be a positive integer."}
    except ValueError:
        return {"success": False, "error": "Capacity must be a number."}

    if USE_SQLITE:
        conn = _sqlite_get_conn()
        cur = conn.cursor()
        try:
            now_ts = _now_str()
            cur.execute("""
                INSERT INTO sessions
                (session_code, title, trainer, session_date, session_time, capacity, booked_count, category, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)
            """, (session_code, title.strip(), trainer.strip(), session_date, session_time, cap, category, now_ts))
            conn.commit()
            conn.close()
            return {"success": True, "message": f"Session {session_code} successfully created."}
        except sqlite3.IntegrityError:
            conn.close()
            return {"success": False, "error": f"Session with code {session_code} already exists (Uniqueness rule)."}

    with _STORE_LOCK:
        store = _json_load_store()
        if any(s["session_code"] == session_code and not s.get("archived") for s in store["sessions"]):
            return {"success": False, "error": f"Session with code {session_code} already exists (Uniqueness rule)."}

        next_id = max((s["id"] for s in store["sessions"]), default=0) + 1
        now_ts = _now_str()
        store["sessions"].append({
            "id": next_id,
            "session_code": session_code,
            "title": title.strip(),
            "trainer": trainer.strip(),
            "session_date": session_date,
            "session_time": session_time,
            "capacity": cap,
            "booked_count": 0,
            "category": category,
            "created_at": now_ts,
        })
        _json_save_store(store)
        return {"success": True, "message": f"Session {session_code} successfully created."}


def resume_session(session_id: int, session_time=None):
    """Admin: gives a finished class a fresh run today (bookings 0, waitlist empty).
    If the old run has bookings, it stays as an archived row so history and XP are kept."""
    if USE_SQLITE:
        conn = _sqlite_get_conn()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            cur = conn.cursor()
            cur.execute("SELECT * FROM sessions WHERE id = ? AND archived = 0", (session_id,))
            row = cur.fetchone()
            session = dict(row) if row else None
            err, today, time_str = _resume_checks(session, session_time)
            if err:
                conn.rollback()
                return {"success": False, "error": err}
            cur.execute("DELETE FROM waitlist WHERE session_id = ?", (session_id,))
            cur.execute("SELECT 1 FROM bookings WHERE session_id = ? LIMIT 1", (session_id,))
            if cur.fetchone():
                cur.execute("UPDATE sessions SET archived = 1 WHERE id = ?", (session_id,))
                cur.execute("""
                    INSERT INTO sessions
                    (session_code, title, trainer, session_date, session_time, capacity, booked_count, category, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)
                """, (session["session_code"], session["title"], session["trainer"], today, time_str,
                      session["capacity"], session["category"], _now_str()))
                new_id = cur.lastrowid
            else:
                cur.execute("UPDATE sessions SET session_date = ?, session_time = ?, booked_count = 0 WHERE id = ?",
                            (today, time_str, session_id))
                new_id = session_id
            conn.commit()
            return {"success": True, "message": _resume_message(session["session_code"], time_str),
                    "session_id": new_id}
        except Exception as e:
            conn.rollback()
            return {"success": False, "error": f"Could not resume the session: {str(e)}"}
        finally:
            conn.close()

    with _STORE_LOCK:
        store = _json_load_store()
        session = next((s for s in store["sessions"] if s["id"] == session_id and not s.get("archived")), None)
        err, today, time_str = _resume_checks(session, session_time)
        if err:
            return {"success": False, "error": err}
        store["waitlist"] = [w for w in store["waitlist"] if w["session_id"] != session_id]
        if any(b["session_id"] == session_id for b in store["bookings"]):
            session["archived"] = True
            new_id = max(s["id"] for s in store["sessions"]) + 1
            store["sessions"].append(dict(session, id=new_id, session_date=today, session_time=time_str,
                                          booked_count=0, archived=False, created_at=_now_str()))
        else:
            session.update(session_date=today, session_time=time_str, booked_count=0)
            new_id = session_id
        _json_save_store(store)
        return {"success": True, "message": _resume_message(session["session_code"], time_str), "session_id": new_id}


def delete_session(session_id: int):
    """Admin: removes a session from the schedule. Bookings of a class that has not ended yet
    (CONFIRMED, i.e. the class will not take place for them) and the waitlist are removed.
    Bookings that are history (attended / finished) are kept: the row is archived instead of deleted."""
    if USE_SQLITE:
        conn = _sqlite_get_conn()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            cur = conn.cursor()
            cur.execute("SELECT * FROM sessions WHERE id = ? AND archived = 0", (session_id,))
            session = cur.fetchone()
            if not session:
                conn.rollback()
                return {"success": False, "error": "Training session not found."}
            removed = 0
            if not session_ended(session["session_date"], session["session_time"]):
                cur.execute("DELETE FROM bookings WHERE session_id = ? AND status = 'CONFIRMED'", (session_id,))
                removed = cur.rowcount
            cur.execute("DELETE FROM waitlist WHERE session_id = ?", (session_id,))
            cur.execute("SELECT 1 FROM bookings WHERE session_id = ? LIMIT 1", (session_id,))
            if cur.fetchone():
                cur.execute("UPDATE sessions SET archived = 1, booked_count = ? WHERE id = ?",
                            (max(0, session["booked_count"] - removed), session_id))
            else:
                cur.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
            conn.commit()
            return {"success": True, "message": _delete_message(session["session_code"], removed)}
        except Exception as e:
            conn.rollback()
            return {"success": False, "error": f"Could not delete the session: {str(e)}"}
        finally:
            conn.close()

    with _STORE_LOCK:
        store = _json_load_store()
        session = next((s for s in store["sessions"] if s["id"] == session_id and not s.get("archived")), None)
        if not session:
            return {"success": False, "error": "Training session not found."}
        removed = 0
        if not session_ended(session["session_date"], session["session_time"]):
            keep = [b for b in store["bookings"]
                    if not (b["session_id"] == session_id and b["status"] == "CONFIRMED")]
            removed = len(store["bookings"]) - len(keep)
            store["bookings"] = keep
        store["waitlist"] = [w for w in store["waitlist"] if w["session_id"] != session_id]
        if any(b["session_id"] == session_id for b in store["bookings"]):
            session["archived"] = True
            session["booked_count"] = max(0, session["booked_count"] - removed)
        else:
            store["sessions"] = [s for s in store["sessions"] if s["id"] != session_id]
        _json_save_store(store)
        return {"success": True, "message": _delete_message(session["session_code"], removed)}


def _write_backup_file(destination, data):
    directory = os.path.dirname(destination)
    os.makedirs(directory, exist_ok=True)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=directory, prefix=".gym_backup_", delete=False) as snapshot:
            temporary_path = snapshot.name
            snapshot.write(data)
        os.replace(temporary_path, destination)
        temporary_path = None
    finally:
        if temporary_path is not None:
            with suppress(OSError):
                os.unlink(temporary_path)


def create_backup(trigger_type: str = "MANUAL"):
    """Week 6 Team Security Choice: Physical DB Snapshot Backup."""
    timestamp = _now().strftime("%Y%m%d_%H%M%S")
    now_str = _now_str()

    if USE_SQLITE:
        if not os.path.exists(DB_PATH):
            init_db()
        backup_filename = f"gym_backup_{timestamp}.db"
        backup_dest = os.path.join(BACKUP_DIR, backup_filename)
        try:
            src_conn = sqlite3.connect(DB_PATH)
            dst_conn = sqlite3.connect(backup_dest)
            src_conn.backup(dst_conn)
            dst_conn.close()
            src_conn.close()

            file_size = os.path.getsize(backup_dest)
            conn = _sqlite_get_conn()
            conn.execute("""
                INSERT INTO backup_logs (filename, file_path, size_bytes, created_at, trigger_type)
                VALUES (?, ?, ?, ?, ?)
            """, (backup_filename, backup_dest, file_size, now_str, trigger_type))
            conn.commit()
            conn.close()
            return {
                "success": True,
                "filename": backup_filename,
                "size_bytes": file_size,
                "created_at": now_str,
                "backup_dir": BACKUP_DIR,
            }
        except Exception as e:
            return {"success": False, "error": f"Backup failed: {str(e)}"}

    # Pure-Python Serverless Backup
    with _STORE_LOCK:
        store = _json_load_store()
        backup_filename = f"gym_backup_{timestamp}.json"
        backup_dest = os.path.join(BACKUP_DIR, backup_filename)
        snapshot_bytes = json.dumps(store, ensure_ascii=False, indent=2).encode("utf-8")
        try:
            _write_backup_file(backup_dest, snapshot_bytes)
        except OSError as e:
            return {"success": False, "error": f"Backup failed: {str(e)}"}

        next_id = max((b["id"] for b in store["backup_logs"]), default=0) + 1
        store["backup_logs"].append({
            "id": next_id,
            "filename": backup_filename,
            "file_path": backup_dest,
            "size_bytes": len(snapshot_bytes),
            "created_at": now_str,
            "trigger_type": trigger_type,
        })
        _json_save_store(store)
        return {
            "success": True,
            "filename": backup_filename,
            "size_bytes": len(snapshot_bytes),
            "created_at": now_str,
            "backup_dir": BACKUP_DIR,
        }


def get_backups():
    if USE_SQLITE:
        conn = _sqlite_get_conn()
        cur = conn.cursor()
        cur.execute("SELECT * FROM backup_logs ORDER BY id DESC")
        rows = [dict(r) for r in cur.fetchall()]
        conn.close()
        return rows

    with _STORE_LOCK:
        store = _json_load_store()
        return list(sorted(store["backup_logs"], key=lambda x: x["id"], reverse=True))


# =========================================================================
# ENGINE 3: SUPABASE / POSTGRESQL (when DATABASE_URL is set)
# Replaces the functions above with the versions from _pg.py.
# =========================================================================

DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
USE_POSTGRES = bool(DATABASE_URL)

if USE_POSTGRES:
    if __package__:
        from . import _pg as _pg_engine
    else:
        import _pg as _pg_engine
    _pg_engine.bind(globals(), DATABASE_URL)
