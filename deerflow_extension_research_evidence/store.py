"""Private ledger. A single executor owns the connection and all transactions."""

import asyncio
import hashlib
import hmac
import json
import os
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

from deerflow_extension_api import AgentRunError

from . import ledger, mapping, review
from .selection import FIXTURE, PASSAGES, SOURCE_DIGEST
from .sources import Batch

MAX_ACTIVE = 16
RETENTION = 24 * 3600
PAGE_SIZE = 20
STUDIES = """
CREATE TABLE IF NOT EXISTS studies (
    id TEXT PRIMARY KEY, owner TEXT NOT NULL, request TEXT NOT NULL, fingerprint TEXT NOT NULL,
    execution_key TEXT NOT NULL UNIQUE, fixture TEXT, source_digest TEXT,
    selected TEXT NOT NULL, expires INTEGER NOT NULL,
    thread TEXT, path TEXT, incarnation TEXT, run TEXT, task TEXT,
    acknowledged INTEGER NOT NULL DEFAULT 0, cancelled INTEGER NOT NULL DEFAULT 0,
    run_status TEXT NOT NULL DEFAULT 'pending', capture_status TEXT NOT NULL DEFAULT 'pending',
    batch TEXT UNIQUE, manifest_digest TEXT,
    cleared_count INTEGER, import_started INTEGER NOT NULL DEFAULT 0,
    UNIQUE(owner, request), UNIQUE(thread, incarnation, run, task)
);
"""
SCHEMA = (
    STUDIES
    + """
CREATE TABLE IF NOT EXISTS observations (
    study TEXT REFERENCES studies(id) ON DELETE CASCADE,
    message TEXT NOT NULL, digest TEXT, transforms TEXT NOT NULL, status TEXT NOT NULL,
    PRIMARY KEY(study, message)
);
CREATE INDEX IF NOT EXISTS study_owner ON studies(owner);
CREATE TABLE IF NOT EXISTS fragments (
    study TEXT, message TEXT, ordinal INTEGER NOT NULL, selector TEXT NOT NULL,
    excerpt TEXT NOT NULL, digest TEXT NOT NULL,
    PRIMARY KEY(study, message, ordinal),
    FOREIGN KEY(study,message) REFERENCES observations(study,message) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS gaps (
    study TEXT REFERENCES studies(id) ON DELETE CASCADE, reason TEXT NOT NULL,
    PRIMARY KEY(study, reason)
);
"""
)


def unavailable():
    return AgentRunError(404, "Study unavailable")


class Store:
    def __init__(self, directory: Path):
        self.directory = directory
        self.writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="evidence")

    async def call(self, method, *args):
        return await asyncio.get_running_loop().run_in_executor(self.writer, method, *args)

    def open(self):
        import fcntl

        root = self.directory
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if root.is_symlink() or root.stat().st_mode & 0o077:
            raise ValueError("Use a private storage_dir with mode 0700")
        # Never let a second worker recover another worker's live admissions.
        self.lock = (root / "worker.lock").open("a")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            key = root / "fingerprint.key"
            if not key.exists():
                with key.open("xb") as stream:
                    stream.write(os.urandom(32))
            key.chmod(0o600)
            self.secret = key.read_bytes()
            if len(self.secret) != 32:
                raise ValueError("Invalid study key")
            self.db = sqlite3.connect(root / "studies.sqlite3", timeout=2)
            (root / "studies.sqlite3").chmod(0o600)
            self.db.row_factory = sqlite3.Row
            self.db.execute("PRAGMA foreign_keys=ON")
            self.db.execute("PRAGMA secure_delete=ON")
            self._migrate()
            self.expire()
            with self.db:
                ledger.start(self.db)
                self.db.execute("""DELETE FROM study_sources WHERE study IN
                    (SELECT id FROM studies WHERE capture_status='pending')""")
                self.db.execute("""INSERT OR IGNORE INTO gaps SELECT id,'restart_gap'
                    FROM studies WHERE capture_status='pending'""")
                self.db.execute("""UPDATE studies SET capture_status='incomplete',
                    run_status=CASE WHEN acknowledged=0 THEN 'admission_unknown' ELSE run_status END
                    WHERE capture_status='pending'""")
        except Exception:
            self.close()
            raise

    def _migrate(self):
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version > 3:
            raise ValueError("Unsupported ledger version")
        existing = {row["name"] for row in self.db.execute("PRAGMA table_info(studies)")}
        # Replace the parent only. Child constraints must continue to point at studies.
        migrate = ""
        if existing and "batch" not in existing:
            migrate = (
                STUDIES.replace("studies (", "studies_v2 (")
                + """
                INSERT INTO studies_v2 SELECT *,NULL,NULL,NULL,0 FROM studies;
                DROP TABLE studies;
                ALTER TABLE studies_v2 RENAME TO studies;
            """
            )
        elif existing and "cleared_count" not in existing:
            # Early B2 pilot ledgers already have the upload tables.
            migrate = """
                ALTER TABLE studies ADD COLUMN cleared_count INTEGER;
                ALTER TABLE studies ADD COLUMN import_started INTEGER NOT NULL DEFAULT 0;
            """
        self.db.execute("PRAGMA foreign_keys=OFF")
        try:
            with self.db:
                self.db.executescript(
                    "BEGIN IMMEDIATE;"
                    + migrate
                    + SCHEMA
                    + mapping.SCHEMA
                    + ledger.SCHEMA
                    + review.SCHEMA
                    + "PRAGMA user_version=3;"
                )
                if self.db.execute("PRAGMA foreign_key_check").fetchone():
                    raise ValueError("Invalid ledger migration")
        finally:
            self.db.execute("PRAGMA foreign_keys=ON")

    def close(self):
        if hasattr(self, "db"):
            self.db.close()
        if hasattr(self, "lock"):
            self.lock.close()

    def expire(self):
        with self.db:
            self.db.execute("DELETE FROM studies WHERE expires<=?", (time.time(),))
            self.db.execute("DELETE FROM review_grants WHERE expires<=?", (time.time(),))

    def reap(self, active, lifetime):
        """Recover stale reservations even if the action's cleanup write failed."""
        cutoff = time.time() + RETENTION - lifetime
        stale = self.db.execute(
            "SELECT id FROM studies WHERE capture_status='pending' AND expires<=?", (cutoff,)
        ).fetchall()
        for (study,) in stale:
            if study not in active:
                self.finish(study, "unknown", "incomplete", {"admission_unknown"})
        # Capture committed but both the check and its failure write may have failed.
        pending = self.db.execute(
            """SELECT study FROM check_jobs JOIN studies ON id=study
               WHERE status='pending' AND capture_status!='pending'"""
        ).fetchall()
        for (study,) in pending:
            if study not in active:
                self.block_check(study, "check_failed", failed=True)

    def reserve(self, study, owner, request, question, selected, batch=None, digest=None, check=False):
        with self.db:
            old = self.db.execute("SELECT * FROM studies WHERE owner=? AND request=?", (owner, request)).fetchone()
            if batch:
                if old:
                    digest = old["manifest_digest"]
                payload = [batch, question, digest]
                if check:
                    payload.append("claim-checks")
            else:
                payload = [FIXTURE, question, selected]
            fingerprint = hmac.new(self.secret, json.dumps(payload, ensure_ascii=False).encode(), "sha256").hexdigest()
            if old:
                if (
                    old["batch"] != batch
                    or old["expires"] <= time.time()
                    or not hmac.compare_digest(old["fingerprint"], fingerprint)
                ):
                    raise AgentRunError(409, "request_conflict")
                return old["id"], None
            if batch and (not digest or self.db.execute("SELECT 1 FROM studies WHERE batch=?", (batch,)).fetchone()):
                raise unavailable()
            # Count pending admissions too, before creating threads or importing files.
            active = self.db.execute("SELECT count(*) FROM studies WHERE capture_status='pending'").fetchone()[0]
            if active >= MAX_ACTIVE:
                raise AgentRunError(429, "Study capacity reached")
            key = uuid4().hex
            self.db.execute(
                """INSERT INTO studies
                (id,owner,request,fingerprint,execution_key,fixture,source_digest,selected,expires,batch,manifest_digest)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    study,
                    owner,
                    request,
                    fingerprint,
                    key,
                    None if batch else FIXTURE,
                    None if batch else SOURCE_DIGEST,
                    json.dumps(selected),
                    int(time.time()) + RETENTION,
                    batch,
                    digest,
                ),
            )
            if check:
                ledger.request(self.db, study)
            return study, key

    def checked_view(self, owner, study, head):
        with self.db:
            # Never issue old check counts alongside a moved thread head.
            row = self.db.execute(
                """SELECT checkpoint,message,report_digest FROM check_jobs j
                JOIN studies s ON s.id=j.study WHERE s.owner=? AND j.study=? AND j.status IN ('completed','partial')""",
                (owner, study),
            ).fetchone()
            if row and tuple(row) != head:
                self.db.execute(
                    "UPDATE check_jobs SET status='stale',reason='report_changed',summary=NULL WHERE study=?", (study,)
                )
            return self.read(owner, study)

    def review(self, owner, action, payload):
        return review.handle(self.db, owner, action, payload)

    def block_check(self, study, reason, failed=False):
        ledger.block(self.db, study, reason, failed=failed)

    def save_check(self, *args):
        return ledger.commit(self.db, *args)

    def begin_import(self, study):
        """Persist the possibility of a host copy before each write, unless cancelled."""
        with self.db:
            return (
                self.db.execute(
                    """UPDATE studies SET import_started=1 WHERE id=? AND batch IS NOT NULL
                AND capture_status='pending' AND cancelled=0""",
                    (study,),
                ).rowcount
                == 1
            )

    def prepare(self, study, thread, path, batch=None):
        with self.db:
            ready = (
                self.db.execute(
                    """UPDATE studies SET thread=?,path=? WHERE id=? AND thread IS NULL
                AND capture_status='pending' AND cancelled=0""",
                    (thread, path, study),
                ).rowcount
                == 1
            )

            if ready and batch:
                mapping.register(self.db, study, batch)
            return ready

    def bind(self, study, thread, run, task=None):
        # The callback sets task, the action sets acknowledged. Either can arrive first.
        with self.db:
            return (
                self.db.execute(
                    """UPDATE studies SET run=?, task=COALESCE(task, ?),
                acknowledged=MAX(acknowledged, ?)
                WHERE id=? AND thread=? AND (run IS NULL OR run=?)
                AND (capture_status='pending' OR (cancelled=1 AND ? IS NULL))
                AND (task IS NULL OR ? IS NULL OR task=?)""",
                    (run, task, int(task is None), study, thread, run, task, task, task),
                ).rowcount
                == 1
            )

    def read(self, owner, study):
        row = self.db.execute(
            "SELECT * FROM studies WHERE owner=? AND id=? AND expires>?", (owner, study, time.time())
        ).fetchone()
        if row is None:
            raise unavailable()
        reasons = [r[0] for r in self.db.execute("SELECT reason FROM gaps WHERE study=? ORDER BY reason", (study,))]
        count = self.db.execute("SELECT COUNT(DISTINCT selector) FROM fragments WHERE study=?", (study,)).fetchone()[0]
        extra = {}
        if row["batch"]:
            if row["import_started"] and (
                row["capture_status"] == "cancelled" or (not row["acknowledged"] and row["capture_status"] != "pending")
            ):
                reasons.append("host_copy_may_remain")
            count, context, supported = self.db.execute(
                "SELECT COUNT(*),COALESCE(SUM(context_complete),0),COALESCE(SUM(revision_supported),0) "
                "FROM coverage WHERE study=?",
                (study,),
            ).fetchone()
            extra = {"context_count": context, "revision_count": supported, "replay_status": "access_unverifiable"}
        return {
            **extra,
            **ledger.summary(self.db, study),
            "study_id": study,
            "thread_id": row["thread"],
            "run_id": row["run"],
            "run_status": row["run_status"],
            "capture_status": row["capture_status"],
            "selected_count": row["cleared_count"]
            if row["cleared_count"] is not None
            else len(json.loads(row["selected"])),
            "covered_count": count,
            "reason_codes": reasons,
            "expires_at": row["expires"],
            "verification_status": "unverified",
        }

    def recent(self, owner, before):
        # Keep host identifiers, passages and coverage behind the run access check.
        rows = self.db.execute(
            """SELECT id AS study_id,capture_status,expires AS expires_at FROM studies
            WHERE owner=? AND expires>? AND
            (? IS NULL OR rowid < (SELECT rowid FROM studies WHERE owner=? AND id=?))
            ORDER BY rowid DESC LIMIT ?""",
            (owner, time.time(), before, owner, before, PAGE_SIZE + 1),
        ).fetchall()
        return {"items": [dict(row) for row in rows[:PAGE_SIZE]], "has_more": len(rows) > PAGE_SIZE}

    def _clear(self, owner, study, *, delete_only=False):
        """Erase excerpts and seal against late writers in one owner-scoped transaction."""
        with self.db:
            view = self.read(owner, study)
            if view["capture_status"] == "deleted":
                return view
            retained = view["capture_status"] != "pending" and "check_status" in view
            if delete_only and view["capture_status"] not in ("complete", "partial") and not retained:
                raise AgentRunError(409, "No completed capture to delete")
            status = "deleted" if delete_only else "cancelled"
            self.db.execute(
                "UPDATE studies SET cancelled=?,capture_status=? WHERE id=? AND owner=?",
                (int(not delete_only), status, study, owner),
            )
            self.db.execute("DELETE FROM check_jobs WHERE study=?", (study,))
            self.db.execute("DELETE FROM observations WHERE study=?", (study,))
            self.db.execute("DELETE FROM study_sources WHERE study=?", (study,))
            self.db.execute("DELETE FROM gaps WHERE study=?", (study,))
            self.db.execute(
                "UPDATE studies SET selected='[]',cleared_count=? WHERE id=? AND batch IS NOT NULL",
                (view["selected_count"], study),
            )
            self.db.execute("INSERT INTO gaps VALUES (?, ?)", (study, status))
            return self.read(owner, study)

    def cancel(self, owner, study):
        return self._clear(owner, study)

    def delete_excerpts(self, owner, study):
        return self._clear(owner, study, delete_only=True)

    def finish(self, study, run_status, status, reasons, capture=None):
        """Seal once. Only a reauthorized, stopped admission may supply a batch."""
        with self.db:
            row = self.db.execute(
                """SELECT * FROM studies WHERE id=? AND capture_status='pending'
                AND cancelled=0 AND expires>?""",
                (study, time.time()),
            ).fetchone()
            if row is None:
                return
            incarnation = None
            evidence = None
            if capture is not None and time.monotonic() >= capture.deadline:
                capture = None
                status = "over_budget"
                reasons = reasons | {"over_budget"}
            if capture is not None:
                info = capture.info
                if not (
                    capture.closed
                    and capture.incarnation
                    and row["acknowledged"]
                    and (row["thread"], row["run"], row["task"]) == (info.thread_id, info.run_id, info.task_id)
                    and (
                        (
                            isinstance(capture.selection, Batch)
                            and row["owner"] == capture.selection.owner
                            and row["batch"] == capture.selection.id
                            and row["manifest_digest"] == capture.selection.digest
                        )
                        or (
                            not row["batch"]
                            and not isinstance(capture.selection, Batch)
                            and row["path"] == capture.selection.path
                        )
                    )
                    and run_status == "success"
                    and tuple(json.loads(row["selected"])) == capture.selection.selected
                ):
                    raise ValueError("Unconfirmed binding")
                incarnation = capture.incarnation
                reasons = reasons | capture.reasons
                if row["batch"]:
                    status, evidence = mapping.finalize(self.db, row, capture, reasons)
                else:
                    covered = set()
                    for message in capture.conflicts:
                        self.db.execute("INSERT INTO observations VALUES(?,?,NULL,'[]','conflict')", (study, message))
                    for message, item in capture.pending.items():
                        outcome = "truncated" if item.transforms else "complete" if item.excerpts else "no_match"
                        self.db.execute(
                            "INSERT INTO observations VALUES(?,?,?,?,?)",
                            (study, message, item.digest, json.dumps(item.transforms), outcome),
                        )
                        for selector, text in item.excerpts:
                            covered.add(selector)
                            self.db.execute(
                                "INSERT INTO fragments VALUES(?,?,?,?,?,?)",
                                (
                                    study,
                                    message,
                                    PASSAGES[selector],
                                    selector,
                                    text,
                                    hashlib.sha256(text.encode()).hexdigest(),
                                ),
                            )
                    if covered == set(capture.selection.selected):
                        # Incidental reads cannot leave a selected passage missing. Keep
                        # integrity and collector failures such as conflicting identities.
                        reasons -= {"no_match", "truncated", "tool_error", "partial_result", "unknown_status"}
                        status = "partial" if reasons else "complete"
                    elif covered:
                        status = "partial"
                        reasons.add("missing_selection")
                    elif "identity_conflict" in reasons:
                        status = "conflict"
                    elif "over_budget" in reasons:
                        status = "over_budget"
                    elif "truncated" in reasons:
                        status = "truncated"
                    elif reasons & {"tool_error", "parse_error", "collector_error"}:
                        status = "failed"
                    else:
                        status = "no_match" if reasons <= {"no_match"} else "incomplete"
            if row["batch"] and capture is None:
                self.db.execute("DELETE FROM study_sources WHERE study=?", (study,))
            self.db.executemany("INSERT OR IGNORE INTO gaps VALUES (?,?)", [(study, r) for r in reasons])
            self.db.execute(
                "UPDATE studies SET run_status=?,capture_status=?,incarnation=? WHERE id=?",
                (run_status, status, incarnation, study),
            )
            if evidence is None:
                self.db.execute(
                    "UPDATE check_jobs SET status='blocked',reason='capture_unavailable' WHERE study=? AND status='pending'",
                    (study,),
                )
        return evidence
