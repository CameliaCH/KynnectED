"""Private pairing rooms, lesson records, recordings, and chat."""

from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sqlite3
import subprocess
import time
from urllib.parse import urlsplit
from uuid import uuid4
try:
    from zoneinfo import ZoneInfo
except ImportError:
    from backports.zoneinfo import ZoneInfo

from flask import Blueprint, abort, current_app, flash, g, jsonify, redirect, render_template, request, send_file, url_for
from werkzeug.routing import BaseConverter

from account_store import read_accounts, mentor_is_approved
from push_notifications import PUSH_SCHEMA, enqueue_message

learning = Blueprint("learning", __name__)


# Group rooms reuse the pairing tables: a group's lessons, messages and recordings store
# -group_id in mentee_id, so scheduling, chat, recordings and reviews work for groups
# unchanged. Room URLs show that key as "g<id>", e.g. /pairings/2/g7.
def room_key_url(mentee_id):
    return f'g{-mentee_id}' if mentee_id < 0 else str(mentee_id)


class RoomKeyConverter(BaseConverter):
    regex = r'g?\d+'

    def to_python(self, value):
        return -int(value[1:]) if value.startswith('g') else int(value)

    def to_url(self, value):
        return room_key_url(int(value))


# Registered before any route below so the "room" converter exists when rules are added.
learning.record_once(lambda state: state.app.url_map.converters.setdefault('room', RoomKeyConverter))


@learning.app_template_filter('learning_hours')
def format_learning_hours(hours):
    """Keep short, saved recordings visible instead of rounding them to zero."""
    if 0 < hours < 0.0001:
        return '<0.0001'
    return f'{hours:.4f}' if 0 < hours < 0.01 else f'{hours:.2f}'


def recording_duration_label(seconds):
    seconds = seconds or 0
    return f'{seconds:.1f} sec' if seconds < 60 else f'{seconds / 60:.1f} min'


def recordings_locked(lesson):
    # Recordings saved before batch uploads were introduced are already final.
    return bool(lesson['recordings_locked_at'] is not None or (
        lesson['recorded_at'] is not None and lesson['recording_batch_size'] is None))

MISSING_RECORDING_REASONS = {
    "forgot_to_record": "Forgot to record",
    "lesson_did_not_take_place": "Lesson did not take place",
    "recording_failed": "Recording failed due to a technical issue",
    "recording_lost": "Recording was lost or corrupted",
    "upload_problem": "Unable to upload due to an internet or upload issue",
    "other": "Other",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS lessons (
    id TEXT PRIMARY KEY,
    mentor_id INTEGER NOT NULL,
    mentee_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    scheduled_at INTEGER NOT NULL,
    planned_minutes INTEGER NOT NULL,
    zoom_url TEXT NOT NULL,
    created_by INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    cancelled_at INTEGER,
    recording_filename TEXT,
    recording_original TEXT,
    recording_mimetype TEXT,
    recording_seconds REAL,
    recorded_at INTEGER,
    recording_batch_size INTEGER,
    recordings_locked_at INTEGER,
    uploaded_by INTEGER,
    reviewed_at INTEGER,
    reviewed_by INTEGER,
    review_submitted_by INTEGER,
    reviewer_name TEXT,
    review_note TEXT
);
CREATE INDEX IF NOT EXISTS lessons_pair ON lessons(mentor_id, mentee_id, scheduled_at);
CREATE TABLE IF NOT EXISTS mentor_lesson_notes (
    lesson_id TEXT PRIMARY KEY REFERENCES lessons(id),
    note TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS missing_recording_reports (
    lesson_id TEXT PRIMARY KEY REFERENCES lessons(id),
    mentor_id INTEGER NOT NULL,
    reason TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    submitted_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS missing_recording_reports_mentor ON missing_recording_reports(mentor_id);
CREATE TABLE IF NOT EXISTS resource_materials (
    id TEXT PRIMARY KEY,
    folder TEXT NOT NULL,
    title TEXT NOT NULL,
    filename TEXT NOT NULL,
    original_filename TEXT NOT NULL,
    mimetype TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    uploaded_by INTEGER NOT NULL,
    uploaded_at INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'approved', 'rejected')),
    reviewed_by INTEGER,
    reviewed_at INTEGER,
    review_note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS resource_materials_folder ON resource_materials(folder, status, uploaded_at);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mentor_id INTEGER NOT NULL,
    mentee_id INTEGER NOT NULL,
    sender_id INTEGER NOT NULL,
    body TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_pair ON messages(mentor_id, mentee_id, id);
CREATE TABLE IF NOT EXISTS message_deletions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id INTEGER NOT NULL UNIQUE,
    mentor_id INTEGER NOT NULL,
    mentee_id INTEGER NOT NULL,
    deleted_by INTEGER NOT NULL,
    deleted_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS message_deletions_pair ON message_deletions(mentor_id, mentee_id, id);
CREATE TABLE IF NOT EXISTS recordings (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES lessons(id),
    mentor_id INTEGER NOT NULL,
    mentee_id INTEGER NOT NULL,
    r2_object_key TEXT NOT NULL UNIQUE,
    original_filename TEXT NOT NULL,
    content_type TEXT NOT NULL,
    file_size INTEGER NOT NULL,
    uploaded_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    review_status TEXT NOT NULL DEFAULT 'awaiting_review'
        CHECK(review_status IN ('awaiting_review', 'reviewed', 'flagged')),
    reviewed_by INTEGER,
    reviewed_at INTEGER,
    review_submitted_by INTEGER,
    reviewer_name TEXT,
    review_note TEXT NOT NULL DEFAULT '',
    safeguarding_flag INTEGER NOT NULL DEFAULT 0,
    flagged_at INTEGER,
    flagged_by INTEGER,
    safeguarding_note TEXT NOT NULL DEFAULT '',
    active INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS recordings_session ON recordings(session_id) WHERE active = 1;
CREATE TABLE IF NOT EXISTS recording_uploads (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES lessons(id),
    mentor_id INTEGER NOT NULL,
    r2_object_key TEXT NOT NULL UNIQUE,
    multipart_id TEXT NOT NULL,
    original_filename TEXT NOT NULL,
    content_type TEXT NOT NULL,
    file_size INTEGER NOT NULL,
    baseline TEXT NOT NULL,
    append_recording INTEGER NOT NULL DEFAULT 0,
    consent_at INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK(status IN ('pending', 'processing', 'completed', 'aborted')),
    processing_at INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS recording_uploads_active ON recording_uploads(session_id)
    WHERE status IN ('pending', 'processing');
CREATE TABLE IF NOT EXISTS learning_groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    mentor_id INTEGER NOT NULL,
    created_by INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    archived_at INTEGER
);
CREATE TABLE IF NOT EXISTS learning_group_members (
    group_id INTEGER NOT NULL REFERENCES learning_groups(id),
    mentee_id INTEGER NOT NULL,
    added_at INTEGER NOT NULL,
    removed_at INTEGER,
    PRIMARY KEY (group_id, mentee_id)
);
CREATE INDEX IF NOT EXISTS learning_group_members_mentee ON learning_group_members(mentee_id);
"""

LESSON_SELECT = """SELECT lessons.*, reports.reason AS missing_recording_reason,
    reports.note AS missing_recording_note, reports.submitted_at AS missing_recording_submitted_at
    FROM lessons LEFT JOIN missing_recording_reports AS reports ON reports.lesson_id = lessons.id"""


def get_db():
    if "learning_db" not in g:
        path = Path(current_app.config["LEARNING_DATABASE"])
        path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(path, timeout=20)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(SCHEMA + PUSH_SCHEMA)
        batch_columns = {'recording_batch_size': 'INTEGER', 'recordings_locked_at': 'INTEGER'}
        if not batch_columns.keys() <= {row['name'] for row in db.execute('PRAGMA table_info(lessons)')}:
            with db:
                db.execute('BEGIN IMMEDIATE')
                columns = {row['name'] for row in db.execute('PRAGMA table_info(lessons)')}
                for column, kind in batch_columns.items():
                    if column not in columns:
                        db.execute(f'ALTER TABLE lessons ADD COLUMN {column} {kind}')
        # Multiple active videos now belong to one lesson; old uploads still replace by default.
        if (db.execute("SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'recordings_active'").fetchone()
                or 'append_recording' not in {row['name'] for row in db.execute('PRAGMA table_info(recording_uploads)')}):
            with db:
                db.execute('BEGIN IMMEDIATE')
                db.execute('DROP INDEX IF EXISTS recordings_active')
                if 'append_recording' not in {row['name'] for row in db.execute('PRAGMA table_info(recording_uploads)')}:
                    db.execute('ALTER TABLE recording_uploads ADD COLUMN append_recording INTEGER NOT NULL DEFAULT 0')
        # Resources can be a web link (e.g. a Google Form quiz) instead of an uploaded file.
        if 'link_url' not in {row['name'] for row in db.execute('PRAGMA table_info(resource_materials)')}:
            with db:
                db.execute('BEGIN IMMEDIATE')
                if 'link_url' not in {row['name'] for row in db.execute('PRAGMA table_info(resource_materials)')}:
                    db.execute("ALTER TABLE resource_materials ADD COLUMN link_url TEXT NOT NULL DEFAULT ''")
        # Upgrade existing databases without changing saved reviews or lesson records.
        review_columns = {'review_submitted_by': 'INTEGER', 'reviewer_name': 'TEXT'}
        tables = ('lessons', 'recordings')
        if any(not review_columns.keys() <= {row['name'] for row in db.execute(f'PRAGMA table_info({table})')}
               for table in tables):
            with db:
                db.execute('BEGIN IMMEDIATE')
                for table in tables:
                    columns = {row['name'] for row in db.execute(f'PRAGMA table_info({table})')}
                    for column, kind in review_columns.items():
                        if column not in columns:
                            db.execute(f'ALTER TABLE {table} ADD COLUMN {column} {kind}')
        g.learning_db = db
    return g.learning_db


@learning.teardown_app_request
def close_db(error=None):
    db = g.pop("learning_db", None)
    if db is not None:
        db.close()


@learning.before_request
def require_login():
    if g.current_user is None:
        if request.endpoint == "learning.messages":
            return jsonify(error="Please log in again to use chat."), 401
        return redirect(url_for("login"))


@learning.after_request
def private_response(response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers['Referrer-Policy'] = 'no-referrer'
    return response


def users_by_id():
    return {user["id"]: user for user in read_accounts(current_app.config["USERS_FILE"])}


def active_pair(mentor, mentee):
    return bool(mentor_is_approved(mentor) and mentee and mentee.get("role") == "mentee"
                and str(mentee["id"]) in {str(id) for id in mentor.get("partners", [])}
                and str(mentor["id"]) in {str(id) for id in mentee.get("partners", [])})


def groups_by_id(users=None):
    """Every group with its current members, cached for the request."""
    if 'learning_groups' not in g:
        users = users_by_id() if users is None else users
        db = get_db()
        members = {}
        for row in db.execute('SELECT group_id, mentee_id FROM learning_group_members '
                              'WHERE removed_at IS NULL ORDER BY added_at, mentee_id'):
            user = users.get(row['mentee_id'])
            if user and user.get('role') == 'mentee':
                members.setdefault(row['group_id'], []).append(user)
        g.learning_groups = {}
        for row in db.execute('SELECT * FROM learning_groups ORDER BY name COLLATE NOCASE, id'):
            people = members.get(row['id'], [])
            g.learning_groups[row['id']] = {
                'id': -row['id'], 'group_id': row['id'], 'role': 'group', 'is_group': True,
                'name': [row['name']], 'username': '', 'mentor_id': row['mentor_id'],
                'mentor': users.get(row['mentor_id'], {'name': ['Former mentor'], 'username': ''}),
                'members': people, 'archived': row['archived_at'] is not None,
                'subjects': sorted({subject for person in people for subject in person.get('subjects', [])}),
            }
    return g.learning_groups


def forget_groups():
    g.pop('learning_groups', None)


def room_partner(mentee_id, users):
    """The mentee of a 1:1 pairing, or the group profile for a group room."""
    return groups_by_id(users).get(-mentee_id) if mentee_id < 0 else users.get(mentee_id)


def room_participants(mentor_id, mentee_id, users):
    if mentee_id >= 0:
        return {mentor_id, mentee_id}
    group = groups_by_id(users).get(-mentee_id)
    return {mentor_id} | {member['id'] for member in group['members']} if group else {mentor_id}


def room_is_active(mentor_id, mentee_id, users):
    mentor = users.get(mentor_id)
    if mentee_id >= 0:
        return active_pair(mentor, users.get(mentee_id))
    group = groups_by_id(users).get(-mentee_id)
    return bool(group and not group['archived'] and group['mentor_id'] == mentor_id
                and mentor and mentor.get('role') == 'mentor' and mentor_is_approved(mentor))


def user_groups(user_id, users=None):
    """Active groups this person mentors or currently belongs to."""
    users = users_by_id() if users is None else users
    return [group for group in groups_by_id(users).values()
            if room_is_active(group['mentor_id'], group['id'], users)
            and user_id in room_participants(group['mentor_id'], group['id'], users)]


def room_access(mentor_id, mentee_id, manage=False, chat=False):
    users = users_by_id()
    mentor, mentee = users.get(mentor_id), room_partner(mentee_id, users)
    if (not mentor or not mentee or mentor.get("role") != "mentor"
            or mentee.get("role") not in {"mentee", "group"}
            or (mentee.get("is_group") and mentee["mentor_id"] != mentor_id)):
        abort(404)
    coordinator = g.current_user.get("is_coordinator") is True
    participant = g.current_user["id"] in room_participants(mentor_id, mentee_id, users)
    active = room_is_active(mentor_id, mentee_id, users)
    if not coordinator and (not active or not participant):
        abort(403, description="This pairing room is only available to its linked participants and coordinators.")
    if (manage or chat) and not active:
        abort(403, description="This pairing is inactive. Ask a coordinator to link the accounts again.")
    if manage and coordinator and g.current_user['id'] != mentor_id:
        abort(403, description="Admins have read-only access to lesson management.")
    can_manage = active and (g.current_user["id"] == mentor_id or (
        not coordinator and current_app.config["MENTEES_MANAGE_LESSONS"] and participant))
    if manage and not can_manage:
        abort(403, description="Only the assigned mentor can manage this lesson.")
    if chat and not participant:
        abort(403, description="Coordinators can review this chat. Only the paired participants can send messages.")
    return {"mentor": mentor, "mentee": mentee, "active": active, "is_group": mentee_id < 0,
            "can_manage": can_manage, "can_chat": active and participant,
            "read_only": coordinator and not (active and participant)}


def lesson_access(lesson_id, manage=False):
    row = get_db().execute("SELECT * FROM lessons WHERE id = ?", (lesson_id,)).fetchone()
    if row is None:
        abort(404)
    return dict(row), room_access(row["mentor_id"], row["mentee_id"], manage=manage)


def local_datetime(timestamp):
    return datetime.fromtimestamp(timestamp, ZoneInfo(current_app.config["LESSON_TIMEZONE"]))


def admin_reviewers(users=None):
    users = users_by_id() if users is None else users
    return sorted((user for user in users.values() if user.get('is_coordinator') is True),
                  key=lambda user: (' '.join(user.get('name', [])).casefold(), user['username']))


def selected_reviewer():
    """An admin may attribute the final review to another current admin."""
    try:
        reviewer_id = int(request.form.get('reviewed_by', g.current_user['id']))
    except (ValueError, TypeError):
        abort(400, description='Choose an admin reviewer.')
    reviewer = users_by_id().get(reviewer_id)
    if not reviewer or reviewer.get('is_coordinator') is not True:
        abort(400, description='Choose an admin reviewer.')
    return reviewer_id, ' '.join(reviewer.get('name', [])) or reviewer['username']


def public_review(row, users=None):
    row = dict(row)
    reviewed_at = row.get('reviewed_at')
    name = row.get('reviewer_name')
    if reviewed_at and not name:
        users = users_by_id() if users is None else users
        reviewer = users.get(row.get('reviewed_by'), {})
        name = ' '.join(reviewer.get('name', [])) or reviewer.get('username', 'Former admin')
    return {'reviewed_at': reviewed_at, 'reviewed_by': row.get('reviewed_by'),
            'reviewer_name': name or '',
            'reviewed_label': local_datetime(reviewed_at).strftime('%d %b %Y · %H:%M') if reviewed_at else '',
            'review_note': (row.get('review_note') or '') if reviewed_at else ''}


def present_lesson(row, users=None, now=None):
    lesson = dict(row)
    users = users or users_by_id()
    lesson["mentor"] = users.get(lesson["mentor_id"], {"name": ["Former mentor"]})
    lesson["is_group"] = lesson["mentee_id"] < 0
    lesson["mentee"] = room_partner(lesson["mentee_id"], users) or {
        "name": ["Former group" if lesson["is_group"] else "Former mentee"], "members": []}
    lesson["active_pair"] = room_is_active(lesson["mentor_id"], lesson["mentee_id"], users)
    lesson["meeting_label"] = meeting_label(lesson["zoom_url"])
    lesson["start_label"] = local_datetime(lesson["scheduled_at"]).strftime("%a, %d %b %Y · %H:%M")
    lesson["datetime_input"] = local_datetime(lesson["scheduled_at"]).strftime("%Y-%m-%dT%H:%M")
    lesson["duration_label"] = recording_duration_label(lesson["recording_seconds"])
    now = time.time() if now is None else now
    lesson["finished"] = not lesson["cancelled_at"] and bool(
        lesson["recorded_at"] or lesson["scheduled_at"] + lesson["planned_minutes"] * 60 <= now)
    if lesson["cancelled_at"]:
        lesson["status"] = "Cancelled"
    elif lesson["recorded_at"]:
        lesson["status"] = "Attendance recorded"
    elif lesson["scheduled_at"] > now:
        lesson["status"] = "Upcoming"
    elif lesson["scheduled_at"] + lesson["planned_minutes"] * 60 > now:
        lesson["status"] = "In progress"
    else:
        lesson["status"] = "Awaiting upload"
    lesson['recordings_locked'] = recordings_locked(lesson)
    lesson["can_upload"] = not lesson["cancelled_at"] and not lesson['reviewed_at'] and not lesson['recordings_locked'] and lesson["scheduled_at"] <= now
    lesson["can_edit"] = not lesson["cancelled_at"] and not lesson["recorded_at"] and lesson["scheduled_at"] > now
    deadline = lesson["scheduled_at"] + lesson["planned_minutes"] * 60 + 7 * 24 * 3600
    lesson["upload_deadline_label"] = local_datetime(deadline).strftime("%d %b %Y · %H:%M")
    lesson["upload_overdue"] = not lesson["recorded_at"] and not lesson["cancelled_at"] and now > deadline
    lesson["missing_recording_label"] = MISSING_RECORDING_REASONS.get(lesson.get("missing_recording_reason"), "")
    from recordings import recordings_for_lesson, present_recording
    rows = recordings_for_lesson(lesson['id'])
    lesson['recordings_remaining'] = max(0, (lesson['recording_batch_size'] or 0) - len(rows))
    lesson['cloud_recordings'] = [present_recording(row, now=now, users=users) for row in rows]
    lesson['cloud_recording'] = lesson['cloud_recordings'][-1] if rows else None
    lesson['recording_available'] = bool(any(row['available'] for row in lesson['cloud_recordings']) or lesson['recording_filename'])
    lesson['can_upload'] = lesson['can_upload'] and not any(row['reviewed_at'] is not None for row in rows)
    lesson.update(public_review(lesson, users))
    return lesson

def recording_report_summaries():
    """One durable report per lesson, attributed to its mentor across all pairings."""
    summaries = {}
    rows = get_db().execute("""SELECT reports.*, lessons.title, lessons.scheduled_at, lessons.recorded_at
        FROM missing_recording_reports AS reports JOIN lessons ON lessons.id = reports.lesson_id
        ORDER BY reports.submitted_at DESC, reports.rowid DESC""")
    for row in rows:
        summary = summaries.setdefault(row["mentor_id"], {
            "count": 0, "flagged": False,
            "reason_counts": dict.fromkeys(MISSING_RECORDING_REASONS, 0), "reports": []})
        summary["count"] += 1
        summary["reason_counts"][row["reason"]] += 1
        summary["reports"].append({
            "lesson_id": row["lesson_id"], "title": row["title"],
            "lesson_date": local_datetime(row["scheduled_at"]).isoformat(),
            "reason": row["reason"], "reason_label": MISSING_RECORDING_REASONS[row["reason"]],
            "note": row["note"],
            "submitted_at": datetime.fromtimestamp(row["submitted_at"], timezone.utc).isoformat(),
            "recording_uploaded": bool(row["recorded_at"]),
        })
        summary["flagged"] = summary["count"] > 3
    return summaries


def activity_for_user(user_id, users=None):
    users = users or users_by_id()
    db = get_db()
    # Group students keep credit for group lessons scheduled before they left the group.
    clauses, params = ["lessons.mentor_id = ?", "lessons.mentee_id = ?"], [user_id, user_id]
    for row in db.execute('SELECT group_id, removed_at FROM learning_group_members WHERE mentee_id = ?', (user_id,)):
        clauses.append("(lessons.mentee_id = ? AND lessons.scheduled_at < ?)")
        params += [-row['group_id'], row['removed_at'] if row['removed_at'] is not None else 2**62]
    rows = db.execute(LESSON_SELECT + " WHERE " + " OR ".join(clauses) + " ORDER BY lessons.scheduled_at",
                      params).fetchall()
    completed = [row for row in rows if row["recorded_at"] and not row["cancelled_at"]]
    now = time.time()
    lessons = [present_lesson(row, users, now=now) for row in rows]
    for lesson in lessons:
        # Former group members keep their history but can no longer open the room.
        if lesson["is_group"] and user_id not in room_participants(lesson["mentor_id"], lesson["mentee_id"], users):
            lesson["active_pair"] = False
    upcoming = [lesson for lesson in lessons if not lesson["cancelled_at"] and not lesson["finished"]
                and lesson["active_pair"]]
    finished = [lesson for lesson in reversed(lessons) if lesson["finished"]]
    return {"hours": sum(row["recording_seconds"] or 0 for row in completed) / 3600,
            "completed": len(completed), "upcoming": upcoming, "finished": finished}


def room_summary(mentor_id, mentee_id):
    row = get_db().execute("""SELECT COUNT(*) AS completed, COALESCE(SUM(recording_seconds), 0) AS seconds
        FROM lessons WHERE mentor_id = ? AND mentee_id = ? AND recorded_at IS NOT NULL AND cancelled_at IS NULL""",
        (mentor_id, mentee_id)).fetchone()
    return {"completed": row["completed"], "hours": row["seconds"] / 3600,
            "duration_label": recording_duration_label(row["seconds"])}


@learning.get('/pairings/<int:mentor_id>/<room:mentee_id>')
def room(mentor_id, mentee_id, moderation=False):
    pair = room_access(mentor_id, mentee_id)
    users = users_by_id()
    now = time.time()
    lessons = [present_lesson(row, users, now=now) for row in get_db().execute(
        LESSON_SELECT + " WHERE lessons.mentor_id = ? AND lessons.mentee_id = ? ORDER BY lessons.scheduled_at DESC", (mentor_id, mentee_id))]
    # Keep private notes out of shared lesson data, including coordinator views.
    mentor_notes = {}
    if pair['active'] and g.current_user['id'] == mentor_id:
        mentor_notes = {row['lesson_id']: row['note'] for row in get_db().execute(
            """SELECT notes.lesson_id, notes.note FROM mentor_lesson_notes AS notes
               JOIN lessons ON lessons.id = notes.lesson_id
               WHERE lessons.mentor_id = ? AND lessons.mentee_id = ?""", (mentor_id, mentee_id))}
    recordings = [lesson for lesson in lessons if lesson["recorded_at"]]
    finished = [lesson for lesson in lessons if lesson["finished"]]
    pending = sorted([lesson for lesson in lessons if not lesson["finished"] and not lesson["cancelled_at"]],
                     key=lambda lesson: lesson["scheduled_at"])
    cancelled = [lesson for lesson in lessons if lesson["cancelled_at"]]
    return render_template("room.html", pair=pair, moderation=moderation, summary=room_summary(mentor_id, mentee_id),
                           recordings=recordings, pending=pending, finished=finished, cancelled=cancelled,
                           mentor_notes=mentor_notes,
                           missing_recording_reasons=MISSING_RECORDING_REASONS,
                           messages=message_rows(mentor_id, mentee_id), timezone=current_app.config["LESSON_TIMEZONE"],
                           max_upload_mb=current_app.config['MAX_RECORDING_BYTES'] // (1024 * 1024),
                           now_input=local_datetime(time.time()).strftime("%Y-%m-%dT%H:%M"))


@learning.get('/coordinator/pairings/<int:mentor_id>/<room:mentee_id>')
def coordinator_room(mentor_id, mentee_id):
    if g.current_user.get('is_coordinator') is not True:
        abort(403, description='This page is available to coordinators only.')
    return room(mentor_id, mentee_id, moderation=True)


def meeting_host(url):
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def meeting_label(url):
    """Older lessons keep their Zoom links; new lessons use Google Meet."""
    host = meeting_host(url)
    return "Zoom" if host in {"zoom.us", "zoom.com"} or host.endswith((".zoom.us", ".zoom.com")) else "Google Meet"


def parse_lesson_form(current_url=None):
    title = request.form.get("title", "").strip()
    if not title or len(title) > 120:
        abort(400, description="Enter a lesson title of up to 120 characters.")
    try:
        date = datetime.fromisoformat(request.form.get("scheduled_at", ""))
        if date.tzinfo is not None or not 2000 <= date.year <= 2100:
            raise ValueError()
        scheduled_at = int(date.replace(tzinfo=ZoneInfo(current_app.config["LESSON_TIMEZONE"])).timestamp())
        duration = int(request.form.get("planned_minutes", ""))
        if not 15 <= duration <= 240:
            raise ValueError()
    except (ValueError, OverflowError):
        abort(400, description="Choose a valid lesson date and a duration between 15 and 240 minutes.")
    # The column is still called zoom_url; lessons now use Google Meet links. An older
    # lesson's unchanged Zoom link stays valid so it can still be rescheduled.
    zoom_url = request.form.get("zoom_url", "").strip()
    if current_url is None or zoom_url != current_url:
        try:
            parsed = urlsplit(zoom_url)
            if (parsed.scheme != "https" or (parsed.hostname or "").lower() != "meet.google.com"
                    or parsed.path.strip("/") == "" or parsed.username or parsed.password
                    or parsed.port not in {None, 443} or len(zoom_url) > 2000 or any(c.isspace() for c in zoom_url)):
                raise ValueError()
        except ValueError:
            abort(400, description="Paste a valid Google Meet link, such as https://meet.google.com/abc-defg-hij.")
    return title, scheduled_at, duration, zoom_url


def reject_conflicts(db, mentor_id, mentee_id, start, minutes, exclude_id=""):
    users = users_by_id()
    people = room_participants(mentor_id, mentee_id, users)
    conflicts = db.execute("""SELECT * FROM lessons WHERE cancelled_at IS NULL AND id != ?
        AND scheduled_at < ? AND scheduled_at + planned_minutes * 60 > ?
        ORDER BY scheduled_at, id""", (exclude_id, start + minutes * 60, start))
    for row in conflicts:
        if not room_is_active(row['mentor_id'], row['mentee_id'], users):
            continue
        participants = room_participants(row['mentor_id'], row['mentee_id'], users)
        if not participants & people:
            continue
        students = participants & (people - {mentor_id})
        who = 'You' if g.current_user['id'] in participants else (
            ('A student in this group' if mentee_id < 0 else 'The mentee') if students else 'The mentor')
        start_label = local_datetime(row['scheduled_at']).strftime('%d %b %Y, %I:%M %p')
        end_label = local_datetime(row['scheduled_at'] + row['planned_minutes'] * 60).strftime('%d %b %Y, %I:%M %p')
        explanation = (' The scheduled time still counts even though its recording has been uploaded.'
                       if row['recorded_at'] else '')
        abort(409, description=f'{who} already {"have" if who == "You" else "has"} a lesson scheduled '
              f'from {start_label} to {end_label} ({current_app.config["LESSON_TIMEZONE"]}). '
              f'This check covers everyone in the lesson across all pairings and groups and uses the planned lesson duration.'
              f'{explanation} Choose a time that does not overlap.')


@learning.post('/pairings/<int:mentor_id>/<room:mentee_id>/lessons')
def create_lesson(mentor_id, mentee_id):
    room_access(mentor_id, mentee_id, manage=True)
    title, start, minutes, zoom_url = parse_lesson_form()
    db = get_db()
    with db:
        db.execute("BEGIN IMMEDIATE")
        reject_conflicts(db, mentor_id, mentee_id, start, minutes)
        db.execute("""INSERT INTO lessons(id, mentor_id, mentee_id, title, scheduled_at, planned_minutes,
                   zoom_url, created_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                   (uuid4().hex, mentor_id, mentee_id, title, start, minutes, zoom_url, g.current_user["id"], int(time.time())))
    flash("Lesson added. Everyone in this pairing can see it on their dashboard.", "success")
    return redirect(url_for("learning.room", mentor_id=mentor_id, mentee_id=mentee_id, _anchor="lessons"))


@learning.post('/lessons/<lesson_id>/edit')
def edit_lesson(lesson_id):
    lesson, _ = lesson_access(lesson_id, manage=True)
    values = parse_lesson_form(current_url=lesson["zoom_url"])
    db = get_db()
    with db:
        db.execute("BEGIN IMMEDIATE")
        fresh = db.execute("SELECT * FROM lessons WHERE id = ?", (lesson_id,)).fetchone()
        if fresh["recorded_at"] or fresh["cancelled_at"] or fresh["scheduled_at"] <= time.time():
            abort(409, description="Lessons cannot be edited once their scheduled start time has passed, or after recording or cancellation.")
        reject_conflicts(db, lesson["mentor_id"], lesson["mentee_id"], values[1], values[2], lesson_id)
        db.execute("UPDATE lessons SET title = ?, scheduled_at = ?, planned_minutes = ?, zoom_url = ? WHERE id = ?",
                   (*values, lesson_id))
    flash("Lesson updated for everyone in this pairing.", "success")
    return redirect(url_for("learning.room", mentor_id=lesson["mentor_id"], mentee_id=lesson["mentee_id"], _anchor="lessons"))


@learning.post('/lessons/<lesson_id>/notes')
def save_mentor_notes(lesson_id):
    lesson, _ = lesson_access(lesson_id, manage=True)
    # Mentees may manage schedules in some deployments, but never mentor notes.
    if g.current_user['id'] != lesson['mentor_id']:
        abort(403, description="Only this lesson's mentor can manage private notes.")
    note = request.form.get('note', '').strip()
    if len(note) > 5000:
        abort(400, description='Keep private mentor notes within 5,000 characters.')
    with get_db() as db:
        if note:
            db.execute('INSERT OR REPLACE INTO mentor_lesson_notes(lesson_id, note, updated_at) VALUES (?, ?, ?)',
                       (lesson_id, note, int(time.time())))
        else:
            db.execute('DELETE FROM mentor_lesson_notes WHERE lesson_id = ?', (lesson_id,))
    flash('Private mentor notes saved.' if note else 'Private mentor notes cleared.', 'success')
    return redirect(url_for('learning.room', mentor_id=lesson['mentor_id'], mentee_id=lesson['mentee_id'],
                            _anchor='mentor-notes-' + lesson_id))


@learning.post('/lessons/<lesson_id>/cancel')
def cancel_lesson(lesson_id):
    lesson, _ = lesson_access(lesson_id, manage=True)
    with get_db() as db:
        now = int(time.time())
        result = db.execute("""UPDATE lessons SET cancelled_at = ?
            WHERE id = ? AND recorded_at IS NULL AND cancelled_at IS NULL AND scheduled_at > ?""",
                            (now, lesson_id, now))
        if not result.rowcount:
            abort(409, description="Lessons cannot be cancelled once their scheduled start time has passed, or after recording or cancellation.")
    flash("Lesson cancelled for everyone in this pairing.", "success")
    return redirect(url_for("learning.room", mentor_id=lesson["mentor_id"], mentee_id=lesson["mentee_id"], _anchor="lessons"))

@learning.post('/lessons/<lesson_id>/missing-recording')
def report_missing_recording(lesson_id):
    lesson, _ = lesson_access(lesson_id, manage=True)
    if g.current_user["id"] != lesson["mentor_id"]:
        abort(403, description="Only this lesson's mentor can submit a missing-recording explanation.")
    reason = request.form.get("reason", "")
    note = request.form.get("note", "").strip()
    if reason not in MISSING_RECORDING_REASONS:
        abort(400, description="Choose a reason for the missing recording.")
    if len(note) > 1000 or (reason == "other" and not note):
        abort(400, description="For Other, provide an explanation. Keep explanations within 1,000 characters.")
    if reason != "other":
        note = ""
    db = get_db()
    with db:
        db.execute("BEGIN IMMEDIATE")
        fresh = db.execute("SELECT * FROM lessons WHERE id = ?", (lesson_id,)).fetchone()
        room_access(fresh["mentor_id"], fresh["mentee_id"], manage=True)
        now = int(time.time())
        if fresh["cancelled_at"] or fresh["recorded_at"] or fresh["scheduled_at"] + fresh["planned_minutes"] * 60 > now:
            abort(409, description="Explanations can only be submitted for finished lessons without a recording.")
        if db.execute("SELECT 1 FROM missing_recording_reports WHERE lesson_id = ?", (lesson_id,)).fetchone():
            abort(409, description="An explanation has already been saved for this lesson. It is counted once.")
        db.execute("INSERT INTO missing_recording_reports(lesson_id, mentor_id, reason, note, submitted_at) VALUES (?, ?, ?, ?, ?)",
                   (lesson_id, lesson["mentor_id"], reason, note, now))
    flash("Explanation saved for coordinator review. Attendance is only marked when a recording is uploaded.", "success")
    return redirect(url_for("learning.room", mentor_id=lesson["mentor_id"], mentee_id=lesson["mentee_id"], _anchor="lesson-" + lesson_id))


def probe_video(path, extension):
    with path.open("rb") as source:
        header = source.read(12)
    if (extension == ".mp4" and header[4:8] != b"ftyp") or (extension == ".webm" and header[:4] != b"\x1aE\xdf\xa3"):
        abort(400, description="This file is not a supported MP4 or WebM video.")
    try:
        process = subprocess.run([current_app.config["FFPROBE_BIN"], "-v", "error", "-protocol_whitelist", "file,pipe",
                                  "-show_entries", "stream=codec_type,codec_name:format=duration,format_name", "-of", "json", str(path)],
                                 capture_output=True, text=True, timeout=30, check=True)
        metadata = json.loads(process.stdout)
        duration = float(metadata["format"]["duration"])
        codecs = {stream.get("codec_name") for stream in metadata.get("streams", []) if stream.get("codec_type") == "video"}
        allowed = {"h264", "av1"} if extension == ".mp4" else {"vp8", "vp9", "av1"}
        if not codecs or not codecs.issubset(allowed) or not math.isfinite(duration) or duration <= 0:
            raise ValueError()
        return duration
    except FileNotFoundError:
        abort(503, description="Video uploads are temporarily unavailable: the server needs FFmpeg's ffprobe installed.")
    except (ValueError, KeyError, subprocess.SubprocessError):
        abort(400, description="We could not read this video. Upload an MP4 with H.264 video or a WebM recording.")


@learning.post('/lessons/<lesson_id>/recording')
def upload_recording(lesson_id):
    abort(410, description='Use Upload Session Recording to upload directly to private storage.')


@learning.get('/lessons/<lesson_id>/recording')
def recording(lesson_id):
    lesson, _ = lesson_access(lesson_id)
    from recordings import recordings_for_lesson, watch
    rows = recordings_for_lesson(lesson_id)
    available = [row for row in rows if row['safeguarding_flag'] or row['expires_at'] > time.time()]
    cloud_recording = (available or rows)[-1] if rows else None
    if cloud_recording and request.args.get('legacy') != '1':
        return watch(cloud_recording['id'])
    if not lesson["recording_filename"]:
        abort(404)
    path = Path(current_app.config["RECORDINGS_DIR"]) / lesson["recording_filename"]
    if not path.is_file():
        abort(404)
    return send_file(path, mimetype=lesson["recording_mimetype"], download_name=lesson["recording_original"],
                     conditional=True, as_attachment=request.args.get("download") == "1")


def message_rows(mentor_id, mentee_id, after=None, before=None):
    params = [mentor_id, mentee_id]
    query = "SELECT * FROM messages WHERE mentor_id = ? AND mentee_id = ?"
    if after is not None:
        query += " AND id > ?"
        params.append(after)
    if before is not None:
        query += " AND id < ?"
        params.append(before)
    query += " ORDER BY id " + ("ASC" if after is not None else "DESC") + " LIMIT 50"
    rows = list(get_db().execute(query, params))
    if after is None:
        rows.reverse()
    users = users_by_id()
    return [{"id": row["id"], "sender_id": row["sender_id"], "body": row["body"],
             "sender": " ".join(users.get(row["sender_id"], {}).get("name", [])) or "Former participant",
             "time": local_datetime(row["created_at"]).strftime("%d %b %Y, %H:%M")}
            for row in rows]


@learning.route('/pairings/<int:mentor_id>/<room:mentee_id>/messages', methods=['GET', 'POST'])
def messages(mentor_id, mentee_id):
    room_access(mentor_id, mentee_id, chat=request.method == "POST")
    if request.method == "POST":
        body = request.form.get("message", "").strip()
        if not body or len(body) > 2000:
            return jsonify(error="Write a message between 1 and 2,000 characters."), 400
        with get_db() as db:
            cursor = db.execute("INSERT INTO messages(mentor_id, mentee_id, sender_id, body, created_at) VALUES (?, ?, ?, ?, ?)",
                                (mentor_id, mentee_id, g.current_user["id"], body, int(time.time())))
            id = cursor.lastrowid
            recipients = room_participants(mentor_id, mentee_id, users_by_id()) - {g.current_user['id']}
            enqueue_message(db, id, mentor_id, mentee_id, recipients)
        return jsonify(messages=message_rows(mentor_id, mentee_id, after=id - 1))
    try:
        after = int(request.args["after"]) if "after" in request.args else None
        before = int(request.args["before"]) if "before" in request.args else None
        deletions_after = int(request.args.get('deletions_after', '0'))
        if any(value is not None and (value < 0 or value > 2**63 - 1) for value in [after, before, deletions_after]):
            raise ValueError()
    except ValueError:
        return jsonify(error="Invalid message cursor."), 400
    rows = message_rows(mentor_id, mentee_id, after=after, before=before)
    deletions = get_db().execute('SELECT id, message_id FROM message_deletions '
                                'WHERE mentor_id = ? AND mentee_id = ? AND id > ? ORDER BY id LIMIT 500',
                                (mentor_id, mentee_id, deletions_after)).fetchall()
    return jsonify(messages=rows, deleted_ids=[row['message_id'] for row in deletions],
                   deletion_cursor=deletions[-1]['id'] if deletions else deletions_after)


@learning.post('/coordinator/pairings/<int:mentor_id>/<room:mentee_id>/messages/<int:message_id>/delete')
def delete_message(mentor_id, mentee_id, message_id):
    if g.current_user.get('is_coordinator') is not True:
        abort(403, description='Only coordinators can delete messages.')
    room_access(mentor_id, mentee_id)
    with get_db() as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT id FROM messages WHERE id = ? AND mentor_id = ? AND mentee_id = ?',
                         (message_id, mentor_id, mentee_id)).fetchone()
        if row is None:
            return jsonify(error='This message no longer exists in this pairing.'), 404
        db.execute('INSERT INTO message_deletions(message_id, mentor_id, mentee_id, deleted_by, deleted_at) '
                   'VALUES (?, ?, ?, ?, ?)', (message_id, mentor_id, mentee_id, g.current_user['id'], int(time.time())))
        db.execute('DELETE FROM messages WHERE id = ?', (message_id,))
        db.execute('DELETE FROM push_outbox WHERE message_id = ?', (message_id,))
    return jsonify(messages=[], deleted_ids=[message_id])


def require_coordinator():
    if g.current_user.get('is_coordinator') is not True:
        abort(403, description='This page is available to coordinators only.')


def chosen_mentees(users):
    ids = request.form.getlist('mentee_ids', type=int)
    if any(users.get(id, {}).get('role') != 'mentee' for id in ids):
        abort(400, description='Choose existing mentee accounts.')
    return sorted(set(ids))


@learning.post('/coordinator/groups')
def create_group():
    require_coordinator()
    users = users_by_id()
    name = ' '.join(request.form.get('name', '').split())
    if not name or len(name) > 80:
        abort(400, description='Give the group a name of up to 80 characters.')
    mentor = users.get(request.form.get('mentor_id', type=int))
    if not mentor or mentor.get('role') != 'mentor':
        abort(400, description='Choose an existing mentor for the group.')
    if not mentor_is_approved(mentor):
        abort(409, description='Approve this mentor before giving them a group.')
    mentee_ids = chosen_mentees(users)
    if len(mentee_ids) < 2:
        abort(400, description='Choose at least two mentees. For one student, create a regular pairing instead.')
    now = int(time.time())
    with get_db() as db:
        group_id = db.execute('INSERT INTO learning_groups(name, mentor_id, created_by, created_at) VALUES (?, ?, ?, ?)',
                              (name, mentor['id'], g.current_user['id'], now)).lastrowid
        db.executemany('INSERT INTO learning_group_members(group_id, mentee_id, added_at) VALUES (?, ?, ?)',
                       [(group_id, mentee_id, now) for mentee_id in mentee_ids])
    flash(f'Group “{name}” created. The mentor and all {len(mentee_ids)} mentees can now open its room.', 'success')
    return redirect(url_for('pairings', _anchor='group-' + str(group_id)))


@learning.post('/coordinator/groups/<int:group_id>')
def update_group(group_id):
    require_coordinator()
    users = users_by_id()
    group = groups_by_id(users).get(group_id)
    if group is None:
        abort(404)
    action = request.form.get('action')
    now = int(time.time())
    with get_db() as db:
        if action == 'add_members':
            mentee_ids = chosen_mentees(users)
            if not mentee_ids:
                abort(400, description='Choose at least one mentee to add.')
            for mentee_id in mentee_ids:
                # Re-adding a former member restores their access to the same room.
                db.execute('INSERT OR IGNORE INTO learning_group_members(group_id, mentee_id, added_at) VALUES (?, ?, ?)',
                           (group_id, mentee_id, now))
                db.execute('UPDATE learning_group_members SET removed_at = NULL, added_at = ? '
                           'WHERE group_id = ? AND mentee_id = ? AND removed_at IS NOT NULL', (now, group_id, mentee_id))
            message = 'Mentees added to the group.'
        elif action == 'remove_member':
            db.execute('UPDATE learning_group_members SET removed_at = ? '
                       'WHERE group_id = ? AND mentee_id = ? AND removed_at IS NULL',
                       (now, group_id, request.form.get('mentee_id', type=int)))
            message = 'Mentee removed from the group. Their past group lessons still count towards their hours.'
        elif action == 'archive':
            db.execute('UPDATE learning_groups SET archived_at = ? WHERE id = ? AND archived_at IS NULL', (now, group_id))
            message = 'Group archived. Its history stays available to coordinators.'
        elif action == 'restore':
            if not mentor_is_approved(users.get(group['mentor_id'])):
                abort(409, description='This group’s mentor is no longer approved.')
            db.execute('UPDATE learning_groups SET archived_at = NULL WHERE id = ?', (group_id,))
            message = 'Group restored. Its members can open the room again.'
        else:
            abort(400, description='Choose a valid group action.')
    flash(message, 'success')
    return redirect(url_for('pairings', _anchor='group-' + str(group_id)))


@learning.get('/coordinator/lessons')
def monitor():
    if g.current_user.get("is_coordinator") is not True:
        abort(403, description="This page is available to coordinators only.")
    from recordings import coordinator_rows
    users = users_by_id()
    lessons = [present_lesson(row, users) for row in get_db().execute(LESSON_SELECT + " ORDER BY lessons.scheduled_at DESC")]
    people = [{"user": user, **activity_for_user(user["id"], users)} for user in users.values()
              if user.get("role") == "mentee" or mentor_is_approved(user)]
    cloud_rows = coordinator_rows()
    return render_template("lesson_monitor.html", lessons=lessons, people=people,
                           reviewers=admin_reviewers(users),
                           cloud_recordings=cloud_rows,
                           recording_reports=recording_report_summaries(), missing_recording_reasons=MISSING_RECORDING_REASONS,
                           pending_reviews=sum(bool(row['active'] and not row['reviewed_at']) for row in cloud_rows)
                           + sum(bool(row['recorded_at'] and not row['cloud_recording'] and not row['reviewed_at']) for row in lessons),
                           timezone=current_app.config["LESSON_TIMEZONE"])


@learning.post('/lessons/<lesson_id>/review')
def review_recording(lesson_id):
    if g.current_user.get("is_coordinator") is not True:
        abort(403, description="Only coordinators can review recordings.")
    lesson, _ = lesson_access(lesson_id)
    from recordings import recording_for_lesson
    note = request.form.get("review_note", "").strip()
    if len(note) > 2000:
        abort(400, description="Keep review notes within 2,000 characters.")
    reviewer_id, reviewer_name = selected_reviewer()
    with get_db() as db:
        db.execute('BEGIN IMMEDIATE')
        fresh, _ = lesson_access(lesson_id)
        if fresh['reviewed_at'] is not None:
            abort(409, description='This review is final and cannot be edited.')
        if recording_for_lesson(lesson_id):
            abort(409, description='Use the current recording review form. Reload this page.')
        result = db.execute("""UPDATE lessons SET reviewed_at = ?, reviewed_by = ?, review_note = ?,
            review_submitted_by = ?, reviewer_name = ?
            WHERE id = ? AND recording_filename = ? AND reviewed_at IS NULL""",
            (int(time.time()), reviewer_id, note, g.current_user['id'], reviewer_name,
             lesson_id, request.form.get("recording_version")))
        if not result.rowcount:
            abort(409, description="The recording has changed or is missing. Reload it before saving a review.")
    flash("Review finalised. The reviewer and comments are visible to the mentor and student.", "success")
    return redirect(url_for('learning.monitor', _anchor='lesson-review-' + lesson_id))
