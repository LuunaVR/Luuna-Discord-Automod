import sqlite3

import pytest

from automod import db


def fresh():
    conn = db.connect(":memory:")
    db.migrate(conn)
    return conn


def tables(conn):
    return {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def test_fresh_database_is_migrated_to_latest():
    conn = fresh()
    assert db.current_version(conn) == db.LATEST_VERSION
    assert {"author_activity", "guild_scan", "scan_channels", "schema_migrations"} <= tables(conn)


def test_migrating_twice_is_a_no_op():
    conn = fresh()
    assert db.migrate(conn) == db.LATEST_VERSION
    assert conn.execute("SELECT COUNT(*) AS n FROM schema_migrations").fetchone()["n"] == len(db.MIGRATIONS)


def test_newer_database_that_is_not_backward_compatible_is_refused():
    conn = fresh()
    conn.execute("INSERT INTO schema_migrations (version, compatible_from) VALUES (?, ?)",
                 (db.LATEST_VERSION + 1, db.LATEST_VERSION + 1))
    with pytest.raises(db.MigrationError):
        db.migrate(conn)
    assert not db.schema_ok(conn)


def test_newer_but_compatible_database_runs_unchanged_so_a_rollback_loses_nothing():
    conn = fresh()
    conn.execute("INSERT INTO author_activity (guild_id, user_id, message_count) VALUES (1, 2, 3)")
    conn.execute("INSERT INTO schema_migrations (version, compatible_from) VALUES (?, ?)",
                 (db.LATEST_VERSION + 1, db.LATEST_VERSION))
    assert db.migrate(conn) == db.LATEST_VERSION + 1  # nothing is applied and nothing is undone
    assert db.schema_ok(conn)
    assert conn.execute("SELECT message_count FROM author_activity").fetchone()[0] == 3


def test_migrations_declare_compatibility_and_default_to_additive(monkeypatch):
    conn = fresh()
    assert db.min_compatible(conn) == db.LATEST_VERSION - 1  # the shipped migrations are additive
    breaking = (db.LATEST_VERSION + 1, "CREATE TABLE swapped (x INTEGER);", db.LATEST_VERSION + 1)
    monkeypatch.setattr(db, "MIGRATIONS", db.MIGRATIONS + (breaking,))
    monkeypatch.setattr(db, "LATEST_VERSION", breaking[0])
    db.migrate(conn)
    assert db.min_compatible(conn) == breaking[0]
    monkeypatch.undo()  # "roll back" to the older application
    assert not db.schema_ok(conn)
    with pytest.raises(db.MigrationError):
        db.migrate(conn)


def test_failed_migration_rolls_back_completely(monkeypatch):
    conn = fresh()
    bad = (db.LATEST_VERSION + 1, "CREATE TABLE half_done (x INTEGER); INSERT INTO missing_table VALUES (1);")
    monkeypatch.setattr(db, "MIGRATIONS", db.MIGRATIONS + (bad,))
    monkeypatch.setattr(db, "LATEST_VERSION", bad[0])
    with pytest.raises(db.MigrationError):
        db.migrate(conn)
    assert "half_done" not in tables(conn)
    assert db.current_version(conn) == bad[0] - 1
    assert not conn.in_transaction


def test_existing_database_is_backed_up_before_a_new_migration(monkeypatch, tmp_path):
    path = tmp_path / "live.db"
    conn = db.connect(path)
    db.migrate(conn)
    conn.execute("INSERT INTO author_activity (guild_id, user_id, message_count) VALUES (1, 2, 3)")
    newer = (db.LATEST_VERSION + 1, "CREATE TABLE extra (x INTEGER);")
    monkeypatch.setattr(db, "MIGRATIONS", db.MIGRATIONS + (newer,))
    monkeypatch.setattr(db, "LATEST_VERSION", newer[0])
    backup_path = tmp_path / "before-update.db"
    db.migrate(conn, backup_to=backup_path)
    copy = sqlite3.connect(backup_path)
    try:
        assert copy.execute("SELECT message_count FROM author_activity").fetchone()[0] == 3
        assert "extra" not in {r[0] for r in copy.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    finally:
        copy.close()
    assert "extra" in tables(conn)


def test_fresh_database_is_not_backed_up(tmp_path):
    conn = db.connect(tmp_path / "new.db")
    db.migrate(conn, backup_to=tmp_path / "unneeded.db")
    assert not (tmp_path / "unneeded.db").exists()


def test_connection_uses_safe_pragmas(tmp_path):
    conn = db.connect(tmp_path / "p.db")
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA trusted_schema").fetchone()[0] == 0


def test_check_constraints_reject_bad_rows():
    conn = fresh()
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO author_activity (guild_id, user_id, message_count) VALUES (1, 1, -1)")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO scan_channels (guild_id, channel_id, status, boundary_id, cutoff_id, high_water, updated_at) "
            "VALUES (1, 1, 'bogus', 1, 1, 1, 1)"
        )
