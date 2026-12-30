"""B3 metadata. No endpoint can load upload passages or corrections from this index."""

import json
import time
from collections import Counter

from . import checks

SCHEMA = """
CREATE TABLE IF NOT EXISTS check_jobs(
 study TEXT PRIMARY KEY REFERENCES studies(id) ON DELETE CASCADE,
 rules TEXT NOT NULL, status TEXT NOT NULL, reason TEXT,
 checkpoint TEXT, message TEXT, seq INTEGER, report_digest TEXT, report_revision TEXT, dependency TEXT,
 summary TEXT
);
CREATE TABLE IF NOT EXISTS claim_checks(
 study TEXT REFERENCES check_jobs(study) ON DELETE CASCADE, revision TEXT, claim TEXT,
 start INTEGER NOT NULL, end INTEGER NOT NULL, details TEXT NOT NULL, PRIMARY KEY(study,revision)
);
"""


def start(db):
    db.execute("UPDATE check_jobs SET status='blocked',reason='restart_gap' WHERE status='pending'")


def request(db, study):
    db.execute("INSERT INTO check_jobs(study,rules,status) VALUES(?,?,'pending')", (study, checks.RULES))


def block(db, study, reason, *, failed=False):
    with db:
        db.execute(
            "UPDATE check_jobs SET status=?, reason=? WHERE study=? AND status='pending'",
            ("failed" if failed else "blocked", reason, study),
        )


def summary(db, study):
    job = db.execute("SELECT rules,status,summary,reason FROM check_jobs WHERE study=?", (study,)).fetchone()
    if not job:
        return {}
    if job["rules"] != checks.RULES:
        return {"check_status": "stale"}
    data = json.loads(job["summary"]) if job["summary"] else {}
    if job["reason"]:
        data["check_reasons"] = [job["reason"]]
    return {"check_status": job["status"], **data}


def _summary(result):
    records = result["records"]
    counts = {
        k: dict(Counter(r[k] for r in records))
        for k in ("source_match", "draft_arithmetic", "source_arithmetic", "semantic_review")
    }
    counts["operand_comparison"] = dict(Counter(v for r in records for v in r["operand_comparison"].values()))
    return dict(
        check_count=len(records),
        check_reasons=result["gaps"],
        checks=counts,
        findings=dict(Counter(code for r in records for code in r["findings"])),
    )


def commit(db, scope, sources, deadline, report, result):
    study = scope[1]
    with db:
        row = db.execute(
            """SELECT id FROM studies WHERE owner=? AND id=? AND thread=? AND incarnation=?
            AND run=? AND task=? AND cancelled=0 AND acknowledged=1 AND expires>? AND run_status='success'
            AND capture_status IN ('complete','partial','conflict','truncated','incomplete')""",
            (*scope, time.time()),
        ).fetchone()
        bound = dict(db.execute("SELECT source_id,revision FROM study_sources WHERE study=?", (study,)))
        if not row or bound != sources or time.monotonic() >= deadline:
            db.execute(
                "UPDATE check_jobs SET status='blocked', reason='binding_lost' WHERE study=? AND status='pending'",
                (study,),
            )
            return
        changed = db.execute(
            """UPDATE check_jobs SET status=?, checkpoint=?, message=?, seq=?, report_digest=?,
              report_revision=?, dependency=?,summary=? WHERE study=? AND status='pending' AND rules=?""",
            (
                "partial" if result["gaps"] else "completed",
                report.checkpoint,
                report.message,
                report.seq,
                report.digest,
                result["report_revision"],
                result["dependency"],
                json.dumps(_summary(result)),
                study,
                checks.RULES,
            ),
        )
        if not changed.rowcount:
            return
        for record in result["records"]:
            db.execute(
                "INSERT INTO claim_checks VALUES(?,?,?,?,?,?)",
                (study, record["check_revision"], record["claim_revision"], *record["occurrence"], json.dumps(record)),
            )

    return True
