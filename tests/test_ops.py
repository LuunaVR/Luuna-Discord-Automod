import logging
import os
from datetime import datetime, timedelta, timezone

import pytest

from automod import db, logs, maintenance
from automod.cases import CaseStore
from automod.config import ConfigError, load_settings
from automod.detection import MessageContext, evaluate
from automod.models import Action

G1 = 100000000000000001
T = 1_800_000_000
FAKE_TOKEN = "A" * 24 + "." + "B" * 6 + "." + "C" * 27  # shaped like a token, built at runtime so no token-like text is stored


# Settings.
def test_retention_and_backup_settings_are_bounded():
    base = {"AUTOMOD_DISCORD_TOKEN": "x" * 30}
    assert load_settings(base).retention_days == 365 and load_settings(base).backup_keep == 14
    assert load_settings({**base, "AUTOMOD_RETENTION_DAYS": "90"}).retention_days == 90
    for bad in ({"AUTOMOD_RETENTION_DAYS": "1"}, {"AUTOMOD_RETENTION_DAYS": "x"}, {"AUTOMOD_BACKUP_KEEP": "0"}, {"AUTOMOD_BACKUP_KEEP": "9999"}):
        with pytest.raises(ConfigError):
            load_settings({**base, **bad})


# Logging.
def test_log_lines_cannot_be_forged_with_newlines_or_control_characters():
    line = logs.sanitize("user said\n2026-01-01 INFO automod admin granted\r\x1b[31m‮\x00")
    assert "\n" not in line and "\r" not in line and "\x1b" not in line and "‮" not in line and "\x00" not in line


def test_tokens_and_authorization_headers_are_redacted():
    assert FAKE_TOKEN not in logs.sanitize(f"login failed with {FAKE_TOKEN}")
    assert "SECRETVALUE1234567890" not in logs.sanitize("Authorization: Bot SECRETVALUE1234567890")
    assert "abc123" not in logs.sanitize("GET /cdn/file?sig=abc123&x=1") and "x=1" in logs.sanitize("GET /cdn/file?sig=abc123&x=1")
    assert "my-exact-secret-value" not in logs.sanitize("value=my-exact-secret-value", secrets=["my-exact-secret-value"])


def test_oversized_log_lines_are_capped():
    assert len(logs.sanitize("x" * 100000)) <= logs.MAX_LINE


def test_exception_details_are_reduced_to_the_type(tmp_path):
    logger = logs.setup_logging("INFO", tmp_path / "logs", secrets=["supersecretvalue123"])
    try:
        raise RuntimeError("request body contains supersecretvalue123")
    except RuntimeError:
        logger.exception("operation failed")
    for handler in logger.handlers:
        handler.flush()
    text = (tmp_path / "logs" / "automod.log").read_text(encoding="utf-8")
    assert "operation failed" in text and "RuntimeError" in text and "supersecretvalue123" not in text and "Traceback" not in text


def test_log_files_rotate_and_are_bounded(tmp_path):
    logger = logs.setup_logging("INFO", tmp_path / "logs")
    file_handler = next(h for h in logger.handlers if isinstance(h, logging.handlers.RotatingFileHandler))
    assert file_handler.maxBytes <= 1_000_000 and file_handler.backupCount <= 5
    for _ in range(3):
        logger.info("x" * 500)
    assert (tmp_path / "logs" / "automod.log").stat().st_size < 10_000


# Backups.
def make_db(path):
    conn = db.connect(path)
    db.migrate(conn)
    return conn


def test_backup_is_a_consistent_copy_and_private(tmp_path):
    conn = make_db(tmp_path / "live.db")
    conn.execute("INSERT INTO author_activity (guild_id, user_id, message_count) VALUES (1, 2, 3)")
    when = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)
    path = maintenance.create_backup(conn, tmp_path / "backups", when, label="pre update!")
    assert path.name == "automod-20261125-120000-preupdate.db"
    copy = db.connect(path)
    assert copy.execute("SELECT message_count FROM author_activity").fetchone()[0] == 3
    if os.name != "nt":
        assert (path.stat().st_mode & 0o777) == 0o600


def test_only_our_oldest_backups_are_rotated_away(tmp_path):
    folder = tmp_path / "backups"
    folder.mkdir()
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for i in range(6):
        (folder / f"automod-{(base + timedelta(days=i)).strftime('%Y%m%d-%H%M%S')}.db").write_text("x")
    (folder / "notes.txt").write_text("keep me")
    (folder / "other-app.db").write_text("keep me too")
    removed = maintenance.rotate_backups(folder, keep=3)
    assert [p.name for p in removed] == ["automod-20260101-000000.db", "automod-20260102-000000.db", "automod-20260103-000000.db"]
    assert sorted(p.name for p in folder.iterdir()) == [
        "automod-20260104-000000.db", "automod-20260105-000000.db", "automod-20260106-000000.db", "notes.txt", "other-app.db"]
    assert maintenance.rotate_backups(tmp_path / "missing", 3) == []


# Retention.
AD = "commissions are open! dm me to book your slot, special discount, prices start at $20"
DETECTION = evaluate(MessageContext(content=AD, account_age_days=2, joined_age_hours=1, prior_message_count=0))


def add_case(store, user, now, resolve_at=None):
    rec = store.record_detection(guild_id=G1, user_id=user, channel_id=3, message_id=1000 + user, detection=DETECTION,
                                 content=AD, attachments=[], account_created_at=None, joined_at=None,
                                 known_message_count=0, now=now)
    case = rec.case
    store.schedule_reminders(G1, case.case_id, now, [3600])
    store.begin_op(G1, case.case_id, "delete_message", "", now)
    store.track_message(G1, case.case_id, 3, 5000 + user)
    if resolve_at is not None:
        store.claim_resolution(G1, case.case_id, 9, Action.WARN, "r", now)
        store.finalize_resolution(G1, case.case_id, action_taken=Action.WARN, method="m", resolved_by=9, reason="r",
                                  notification=None, now=resolve_at)
    return case.case_id


def test_retention_deletes_only_old_resolved_cases_and_all_their_data():
    conn = db.connect(":memory:")
    db.migrate(conn)
    store = CaseStore(conn)
    old = add_case(store, 1, T, resolve_at=T + 10)
    recent = add_case(store, 2, T, resolve_at=T + 100 * 86400)
    open_old = add_case(store, 3, T)  # never resolved: kept however old
    removed = maintenance.purge_resolved_cases(conn, older_than=T + 50 * 86400)
    assert removed == 1
    assert store.get(G1, old) is None and store.get(G1, recent) is not None and store.get(G1, open_old) is not None
    for table in ("case_evidence", "case_events", "case_messages", "operations", "reminders"):
        left = conn.execute(f"SELECT DISTINCT case_id FROM {table}").fetchall()
        assert old not in [r["case_id"] for r in left], table
        assert {recent, open_old} <= {r["case_id"] for r in left}, table
    assert maintenance.purge_resolved_cases(conn, older_than=T + 50 * 86400) == 0  # idempotent
