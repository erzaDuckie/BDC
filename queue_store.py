import argparse
import json
import os
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path


CLAIM_SECONDS = 120
PROCESS_SECONDS = 600
REACTIONS = {"success": "✅", "already": "✅", "failed": "❌", "not_req": "❌"}


def database_path():
    volume = os.environ.get("RAILWAY_VOLUME_MOUNT_PATH")
    if os.environ.get("RAILWAY_ENVIRONMENT_ID") and not volume:
        raise RuntimeError("Pasang Railway Volume pada /data sebelum deploy.")
    return Path(volume or os.environ.get("DATA_DIR", "data")) / "queue.sqlite3"


class Queue:
    def __init__(self, path, max_claims=1):
        if max_claims < 1:
            raise ValueError("MAX_CLAIM harus bilangan minimal 1.")
        self.path = Path(path)
        self.max_claims = max_claims
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS jobs (
                    id INTEGER PRIMARY KEY,
                    package TEXT NOT NULL DEFAULT 'medium',
                    nick TEXT NOT NULL,
                    nick_key TEXT NOT NULL,
                    high_choices TEXT,
                    state TEXT NOT NULL DEFAULT 'pending',
                    claim_token TEXT UNIQUE,
                    deadline INTEGER,
                    result TEXT,
                    detail TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS messages (
                    id TEXT PRIMARY KEY,
                    channel_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    job_id INTEGER NOT NULL REFERENCES jobs(id),
                    reaction_due INTEGER NOT NULL DEFAULT 0,
                    quota_reset INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS high_limits (
                    nick_key TEXT PRIMARY KEY, event TEXT NOT NULL, maximum INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS high_config (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS claim_resets (message_id TEXT PRIMARY KEY);
            """)
        with self.transaction() as db:
            columns = {column["name"] for column in db.execute("PRAGMA table_info(jobs)")}
            if "package" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN package TEXT NOT NULL DEFAULT 'medium'")
            if "start_owner" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN start_owner TEXT")
            if "high_choices" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN high_choices TEXT")
            columns = {column["name"] for column in db.execute("PRAGMA table_info(messages)")}
            if "quota_reset" not in columns:
                db.execute("ALTER TABLE messages ADD COLUMN quota_reset INTEGER NOT NULL DEFAULT 0")
            db.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS active_package_nickname ON jobs(package, nick_key)
                    WHERE state IN ('pending', 'reserved', 'processing', 'review')
            """)
            db.execute("DROP INDEX IF EXISTS active_nickname")
            db.execute("CREATE INDEX IF NOT EXISTS messages_by_user_job ON messages(user_id, job_id)")

    def connect(self):
        db = sqlite3.connect(self.path, timeout=2)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        return db

    @contextmanager
    def transaction(self):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def config(self, key):
        with closing(self.connect()) as db:
            row = db.execute("SELECT value FROM high_config WHERE key=?", (key,)).fetchone()
            return json.loads(row[0]) if row else None

    def clear_draft(self, expected):
        with self.transaction() as db:
            row = db.execute("SELECT value FROM high_config WHERE key='draft'").fetchone()
            if not row or json.loads(row[0]) != expected:
                return False
            db.execute("DELETE FROM high_config WHERE key='draft'")
            return True

    def save_race(self, race, fields):
        with self.transaction() as db:
            row = db.execute("SELECT value FROM high_config WHERE key='draft'").fetchone()
            draft = json.loads(row[0]) if row else {}
            draft[race] = fields
            db.execute("INSERT OR REPLACE INTO high_config VALUES ('draft', ?)", (json.dumps(draft),))

    def configure(self, key, value, expected=None):
        with self.transaction() as db:
            if expected is not None:
                draft = db.execute("SELECT value FROM high_config WHERE key='draft'").fetchone()
                if not draft or json.loads(draft[0]) != expected:
                    return False
                db.execute("DELETE FROM high_config WHERE key='draft'")
            if key == "active":
                self.expire(db, int(time.time()))
                if db.execute("SELECT 1 FROM jobs WHERE package='high' AND state='processing'").fetchone():
                    raise ValueError("Tunggu klaim HIGH yang sedang diproses selesai.")
                db.execute("""UPDATE jobs SET state='review', deadline=NULL, claim_token=NULL,
                    detail='Event berubah sebelum diproses' WHERE package='high' AND state IN ('pending','reserved')""")
            db.execute("INSERT OR REPLACE INTO high_config VALUES (?,?)", (key, json.dumps(value)))
            return True

    def latest_high(self, user):
        with closing(self.connect()) as db:
            return db.execute("""SELECT j.id, nick, state, result, detail FROM jobs j
                JOIN messages m ON m.job_id=j.id WHERE package='high' AND user_id=?
                ORDER BY j.id DESC LIMIT 1""", (str(user),)).fetchone()

    def unlock_high(self, nick):
        with self.transaction() as db:
            return db.execute("DELETE FROM high_limits WHERE nick_key=?", (nick.casefold(),)).rowcount

    def enqueue(self, package, nick, channel_id, message_id, user_id, *, from_history=False, high_choices=None):
        key = nick.casefold()
        choices_json = json.dumps(high_choices, sort_keys=True) if high_choices is not None else None
        with self.transaction() as db:
            if package == "high":
                active = db.execute("SELECT value FROM high_config WHERE key='active'").fetchone()
                if not active and db.execute("SELECT 1 FROM high_config WHERE key='draft'").fetchone():
                    return None, "event berubah"
                version = (high_choices or {}).get("event")
                if (json.loads(active[0])["version"] if active else None) != version:
                    return None, "event berubah"
            existing = db.execute("""
                SELECT job_id, state, reaction_due FROM messages JOIN jobs ON jobs.id = messages.job_id
                WHERE messages.id = ?
            """, (message_id,)).fetchone()
            if existing:
                if not from_history:
                    return
                if existing["state"] == "done" and existing["reaction_due"] == -1:
                    db.execute("UPDATE messages SET reaction_due = 0 WHERE id = ?", (message_id,))
                    return existing["job_id"], "reaksi dijadwalkan ulang"
                return existing["job_id"], "sudah tercatat"
            if package == "high" and version:
                limit = db.execute("SELECT maximum FROM high_limits WHERE nick_key=? AND event=?",
                                   (key, version)).fetchone()
                if limit:
                    return None, f"maksimum {limit[0]}/{limit[0]}"
            job = db.execute("""
                SELECT id, high_choices FROM jobs WHERE package = ? AND nick_key = ?
                    AND state IN ('pending', 'reserved', 'processing', 'review')
            """, (package, key)).fetchone()
            own_job = job and db.execute("SELECT 1 FROM messages WHERE user_id = ? AND job_id = ?",
                (user_id, job["id"])).fetchone()
            detail = None
            if package == "high" and job and job["high_choices"] != choices_json:
                status, detail = "pilihan berbeda", "Nickname sudah punya klaim HIGH aktif dengan pilihan berbeda"
            elif own_job or self.used_claim_slots(db, user_id) < self.max_claims:
                job_id = job["id"] if job else db.execute(
                    "INSERT INTO jobs (package, nick, nick_key, high_choices) VALUES (?, ?, ?, ?)",
                    (package, nick, key, choices_json)
                ).lastrowid
                status = "digabung" if job else "baru"
            else:
                status, detail = "ditolak karena kuota", "Batas klaim Discord tercapai"
            if detail:
                job_id = db.execute("""
                    INSERT INTO jobs (package, nick, nick_key, state, result, detail)
                    VALUES (?, ?, ?, 'done', 'failed', ?)
                """, (package, nick, key, detail)).lastrowid
            db.execute("""
                INSERT INTO messages (id, channel_id, user_id, job_id) VALUES (?, ?, ?, ?)
            """, (message_id, channel_id, user_id, job_id))
            return job_id, status

    def active_counts(self, package):
        with closing(self.connect()) as db:
            return dict(db.execute("""
                SELECT state, COUNT(*) FROM jobs
                WHERE package = ? AND state IN ('pending', 'reserved', 'processing', 'review')
                GROUP BY state
            """, (package,)).fetchall())

    @staticmethod
    def used_claim_slots(db, user_id):
        return db.execute("""
            SELECT COUNT(DISTINCT messages.job_id) FROM messages JOIN jobs ON jobs.id = messages.job_id
            WHERE messages.user_id = ? AND (
                jobs.state IN ('pending', 'reserved', 'processing', 'review')
                OR (jobs.state = 'done' AND jobs.result = 'success' AND messages.quota_reset = 0)
            )
        """, (user_id,)).fetchone()[0]

    def reset_claims(self, message_id, user_id=None):
        statement = """
            UPDATE messages SET quota_reset = 1
            WHERE quota_reset = 0 AND job_id IN (SELECT id FROM jobs WHERE state = 'done' AND result = 'success')
        """
        with self.transaction() as db:
            added = db.execute("INSERT OR IGNORE INTO claim_resets (message_id) VALUES (?)", (message_id,))
            if not added.rowcount:
                return None
            if user_id is not None:
                return db.execute(statement + " AND user_id = ?", (user_id,)).rowcount
            return db.execute(statement).rowcount

    @staticmethod
    def expire(db, now):
        db.execute("""
            UPDATE jobs SET state = 'pending', claim_token = NULL, deadline = NULL
            WHERE state = 'reserved' AND deadline <= ?
        """, (now,))
        db.execute("""
            UPDATE jobs SET state = 'review', detail = 'Laporan GameCP belum diterima', deadline = NULL
            WHERE state = 'processing' AND deadline <= ?
        """, (now,))

    def take(self, package, token):
        now = int(time.time())
        with self.transaction() as db:
            self.expire(db, now)
            job = db.execute("SELECT id, nick, state, package, high_choices FROM jobs WHERE claim_token = ?",
                (token,)).fetchone()
            if job and job["package"] != package:
                return None, 0
            if job is None:
                job = db.execute("""
                    UPDATE jobs SET state = 'reserved', claim_token = ?, deadline = ?
                    WHERE id = (SELECT id FROM jobs WHERE package = ? AND state = 'pending' ORDER BY id LIMIT 1)
                    RETURNING id, nick, state, package, high_choices
                """, (token, now + CLAIM_SECONDS, package)).fetchone()
            queued = db.execute("SELECT COUNT(*) FROM jobs WHERE package = ? AND state = 'pending'", (package,)).fetchone()[0]
            if not job:
                return None, queued
            payload = dict(job)
            stored_choices = payload.pop("high_choices")
            if stored_choices is not None:
                payload["choices"] = json.loads(stored_choices)
            return payload, queued

    def start(self, package, job_id, token, owner=None):
        now = int(time.time())
        with self.transaction() as db:
            self.expire(db, now)
            if package == "high" and db.execute("SELECT 1 FROM high_config WHERE key='draft'").fetchone() and not db.execute(
                    "SELECT 1 FROM high_config WHERE key='active'").fetchone():
                return False
            job = db.execute("""
                UPDATE jobs SET state = 'processing', deadline = ?, start_owner = ?
                WHERE package = ? AND id = ? AND claim_token = ? AND state = 'reserved'
                RETURNING id
            """, (now + PROCESS_SECONDS, owner, package, job_id, token)).fetchone()
            if job:
                return True
            # A lost HTTP response may be retried by the original worker only.
            # Never extend the processing deadline on a retry.
            return db.execute("""
                SELECT 1 FROM jobs WHERE package = ? AND id = ? AND claim_token = ?
                AND state = 'processing' AND start_owner IS ?
            """, (package, job_id, token, owner)).fetchone() is not None

    def release_unsubmitted(self, package, job_id, token, owner, detail):
        # Only the worker that started this job may attest that no submit took place.
        with self.transaction() as db:
            job = db.execute("""
                UPDATE jobs SET state='pending', claim_token=NULL, start_owner=NULL,
                    deadline=NULL, result=NULL, detail=?
                WHERE id=? AND package=? AND state='processing'
                    AND claim_token=? AND start_owner=? AND deadline>?
                RETURNING id
            """, (detail, job_id, package, token, owner, int(time.time()))).fetchone()
            return job is not None

    def finish(self, package, job_id, token, result, detail, claim_count=None):
        with self.transaction() as db:
            job = db.execute("""
                SELECT state, result, nick_key, high_choices FROM jobs WHERE package = ? AND id = ? AND claim_token = ?
            """, (package, job_id, token)).fetchone()
            if job is None:
                return False
            if job["state"] == "done":
                return job["result"] == result
            if job["state"] not in ("processing", "review"):
                return False
            if package == "high" and result in ("success", "already", "not_req") and isinstance(claim_count, dict):
                used, maximum = claim_count.get("used"), claim_count.get("maximum")
                event = json.loads(job["high_choices"] or "{}").get("event")
                if (event and type(used) is int and type(maximum) is int and 1 <= used == maximum <= 1000000):
                    db.execute("INSERT OR REPLACE INTO high_limits VALUES (?, ?, ?)",
                               (job["nick_key"], event, maximum))
                    detail = f"WARDEN MAX {used}/{maximum}"
            state = "review" if result == "review" else "done"
            db.execute("""
                UPDATE jobs SET state = ?, result = ?, detail = ?, deadline = NULL WHERE id = ?
            """, (state, result, detail, job_id))
            return True

    def due_reactions(self):
        now = int(time.time())
        with self.transaction() as db:
            self.expire(db, now)
            return db.execute("""
                SELECT messages.id, channel_id, job_id, package, result FROM messages JOIN jobs ON jobs.id = job_id
                WHERE messages.id NOT LIKE 'ui:%' AND state = 'done' AND reaction_due BETWEEN 0 AND ?
                ORDER BY reaction_due, messages.id LIMIT 25
            """, (now,)).fetchall()

    def mark_reaction(self, message_id, retry=False):
        with self.transaction() as db:
            db.execute("UPDATE messages SET reaction_due = ? WHERE id = ?", (
                int(time.time()) + 60 if retry else -1, message_id,
            ))

    def needs_review(self):
        with self.transaction() as db:
            self.expire(db, int(time.time()))
            return db.execute("SELECT id, package, nick, detail FROM jobs WHERE state = 'review' ORDER BY id").fetchall()

    def resolve(self, job_id, result):
        with self.transaction() as db:
            return db.execute("""
                UPDATE jobs SET state = 'done', result = ?, detail = 'Dikonfirmasi admin'
                WHERE id = ? AND state = 'review' RETURNING id
            """, (result, job_id)).fetchone() is not None


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Periksa hasil GameCP yang belum pasti.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("review")
    resolve = commands.add_parser("resolve")
    resolve.add_argument("job_id", type=int)
    resolve.add_argument("result", choices=("success", "failed"))
    args = parser.parse_args()
    queue = Queue(database_path())
    if args.command == "review":
        for row in queue.needs_review():
            print(row["id"], row["package"].upper(), row["nick"], row["detail"], sep="\t")
    elif not queue.resolve(args.job_id, args.result):
        parser.exit(1, "Request tidak ditemukan atau sudah diselesaikan.\n")
