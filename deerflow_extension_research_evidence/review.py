"""A revocable public practice set. Never resolve an upload by ID, path or digest here."""

import time
from uuid import uuid4

from deerflow_extension_api import AgentRunError

from .arithmetic import PERCENT, Inputs, Statement
from .bindings import Fact, Pair
from .checks import RULES, compare
from .sources import identifier, require

SCHEMA = """
CREATE TABLE IF NOT EXISTS review_grants(
 id TEXT PRIMARY KEY, owner TEXT NOT NULL, expires INTEGER NOT NULL, rules TEXT NOT NULL,
 version INTEGER NOT NULL, selected TEXT
);
CREATE TABLE IF NOT EXISTS resolutions(
 grant_id TEXT REFERENCES review_grants(id) ON DELETE CASCADE, request TEXT, version INTEGER,
 actor TEXT, previous TEXT, selected TEXT, reason TEXT, changed INTEGER,
 PRIMARY KEY(grant_id, request), UNIQUE(grant_id,version)
);
"""


def _pair(source, current):
    return Pair(Fact(source + ".baseline", (), "10", 0, 2), Fact(source + ".current", (), current, 0, 1), "min")


# These two built-in public examples have no access to the study store.
PRACTICE = {"weekly-a": _pair("weekly-a", "8"), "weekly-b": _pair("weekly-b", "9")}


def preview(pair):
    result = compare(Statement(PERCENT, "40", -1), Inputs("10", "6", "min", "min"), pair)
    return {
        "baseline": pair.baseline.token,
        "current": pair.current.token,
        "draft": result.draft.computed,
        "source": result.source.computed,
        "findings": list(result.findings),
    }


def handle(db, owner, action, payload):
    """Single writer. Recheck the grant on preview, commit, retry and revoke."""
    now = int(time.time())
    with db:
        if action == "begin":
            require(payload == {"example": "weekly-v1"})
            db.execute("DELETE FROM review_grants WHERE owner=?", (owner,))
            grant = uuid4().hex
            db.execute("INSERT INTO review_grants VALUES(?,?,?,?,0,NULL)", (grant, owner, now + 3600, RULES))
        else:
            grant = identifier(payload.get("review_id"))
        row = db.execute(
            "SELECT * FROM review_grants WHERE id=? AND owner=? AND expires>? AND rules=?", (grant, owner, now, RULES)
        ).fetchone()
        if not row:
            raise AgentRunError(404, "Review unavailable")
        if action == "revoke":
            require(set(payload) == {"review_id"})
            db.execute("DELETE FROM review_grants WHERE id=? AND owner=?", (grant, owner))
            return {"revoked": True}
        if action == "resolve":
            require(set(payload) == {"review_id", "request_id", "version", "candidate", "reason"})
            request = identifier(payload["request_id"])
            selected = identifier(payload["candidate"])
            reason = payload["reason"]
            version = payload["version"]
            require(
                type(version) is int
                and 0 <= version < 100
                and selected in PRACTICE
                and reason in ("source_confirmed", "correct_selection")
            )
            old = db.execute(
                "SELECT version,selected,reason FROM resolutions WHERE grant_id=? AND request=?", (grant, request)
            ).fetchone()
            if old:
                if tuple(old) != (version + 1, selected, reason):
                    raise AgentRunError(409, "request_conflict")
            else:
                if row["version"] != version or row["selected"] == selected:
                    raise AgentRunError(409, "review_changed")
                db.execute(
                    "INSERT INTO resolutions VALUES(?,?,?,?,?,?,?,?)",
                    (grant, request, version + 1, owner, row["selected"], selected, reason, now),
                )
                db.execute("UPDATE review_grants SET selected=?,version=version+1 WHERE id=?", (selected, grant))
        elif action == "read":
            require(set(payload) == {"review_id"})
        history = [
            dict(r)
            for r in db.execute(
                "SELECT version,previous,selected,reason,changed FROM resolutions WHERE grant_id=? ORDER BY version",
                (grant,),
            )
        ]
        return {
            "review_id": grant,
            "version": len(history),
            "history": history,
            "expires_at": row["expires"],
            "candidates": {key: preview(pair) for key, pair in PRACTICE.items()},
            "selected": history[-1]["selected"] if history else None,
        }
