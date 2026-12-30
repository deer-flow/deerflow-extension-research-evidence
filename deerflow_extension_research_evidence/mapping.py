"""Finalize an authorized capture. No historical excerpt or cross-study lookup API."""

import hashlib
import json
from dataclasses import asdict, dataclass

from .sources import POLICY

SCHEMA = """
CREATE TABLE IF NOT EXISTS study_sources(
    study TEXT REFERENCES studies(id) ON DELETE CASCADE, source_id TEXT,
    kind TEXT NOT NULL, revision TEXT NOT NULL, size INTEGER NOT NULL, path TEXT NOT NULL,
    PRIMARY KEY(study,source_id), UNIQUE(study,path)
);
CREATE TABLE IF NOT EXISTS study_targets(
    study TEXT, source_id TEXT, target TEXT, role TEXT, span TEXT, table_id INTEGER, column_id INTEGER,
    context_refs TEXT, PRIMARY KEY(study,target),
    FOREIGN KEY(study,source_id) REFERENCES study_sources ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS source_reads(
    study TEXT, message TEXT, source_id TEXT, call_id TEXT, bounds TEXT, marked INTEGER,
    basis TEXT, transform_digest TEXT, reason TEXT, PRIMARY KEY(study,message),
    FOREIGN KEY(study,message) REFERENCES observations ON DELETE CASCADE,
    FOREIGN KEY(study,source_id) REFERENCES study_sources ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS source_fragments(
    study TEXT, target TEXT, quote TEXT, digest TEXT, PRIMARY KEY(study,target),
    FOREIGN KEY(study,target) REFERENCES study_targets ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS visible_spans(
    study TEXT, target TEXT, message TEXT, start INTEGER, end INTEGER,
    PRIMARY KEY(study,target,message),
    FOREIGN KEY(study,target) REFERENCES source_fragments ON DELETE CASCADE,
    FOREIGN KEY(study,message) REFERENCES source_reads ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS target_gaps(
    study TEXT, target TEXT, reason TEXT, PRIMARY KEY(study,target,reason),
    FOREIGN KEY(study,target) REFERENCES study_targets ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS coverage(
    study TEXT, target TEXT, context_complete INTEGER, revision_supported INTEGER,
    PRIMARY KEY(study,target),
    FOREIGN KEY(study,target) REFERENCES source_fragments ON DELETE CASCADE
);
"""


def register(db, study, batch):
    for source in batch.sources:
        db.execute(
            "INSERT INTO study_sources VALUES (?,?,?,?,?,?)",
            (study, source.id, source.kind, source.digest, len(source.raw), source.path),
        )
        for t in source.targets:
            db.execute(
                "INSERT INTO study_targets VALUES (?,?,?,?,?,?,?,?)",
                (study, source.id, t.id, t.role, json.dumps(asdict(t.span)), t.table, t.column, json.dumps(t.refs)),
            )


@dataclass(frozen=True)
class Evidence:
    """In-process handoff only, with source and visible spans kept distinct."""

    access_ref: tuple
    revision_id: str
    source_kind: str
    fragment_id: str
    role: str
    quote: str
    source_span: dict
    visible_spans: tuple
    table_id: int | None
    column: int | None
    context_refs: tuple
    missing_roles: tuple
    read_basis: str
    policy_version: str = POLICY


@dataclass(frozen=True)
class StudyEvidence:
    """Short-lived B3 input, returned only from successful finalization."""

    fragments: tuple[Evidence, ...]
    gaps: tuple[tuple[str, str], ...]

    def resolve(self, *, access_ref, revision_id, target):
        matches = {
            f.fragment_id: f for f in self.fragments if f.access_ref == access_ref and f.revision_id == revision_id
        }
        item = matches.get(target)
        if item is None:
            return None
        return item, tuple(matches[ref] for ref in item.context_refs if ref in matches)


def finalize(db, row, cap, reasons):
    """Materialize each selected span once while retaining all independent observations."""
    study = row["id"]
    batch = cap.selection
    observed = {}
    source_gaps = {}
    for key in cap.conflicts:
        db.execute("INSERT INTO observations VALUES(?,?,NULL,'[]','conflict')", (study, key))
    for key, item in cap.pending.items():
        read = item.read
        result = read.result
        db.execute(
            "INSERT INTO observations VALUES(?,?,?,?,?)",
            (study, key, item.digest, json.dumps(item.transforms), result.reason or result.basis),
        )
        db.execute(
            "INSERT INTO source_reads VALUES(?,?,?,?,?,?,?,?,?)",
            (
                study,
                key,
                read.source_id,
                read.call,
                json.dumps(asdict(read.window)),
                read.marked,
                result.basis,
                item.transform_digest,
                result.reason,
            ),
        )
        gaps = source_gaps.setdefault(read.source_id, set())
        if result.reason:
            gaps.add(result.reason)
        if item.transforms:
            gaps.add("truncated")
        for target, quote, start, end in result.passages:
            observed.setdefault(target, []).append((key, quote, start, end, result.basis, item.transform_digest))

    def strong(key):
        return any(basis == "full_visible" for _, _, _, _, basis, _ in observed.get(key, ()))

    missing = set()
    evidence = []
    for source in batch.sources:
        stored = db.execute(
            "SELECT revision,path FROM study_sources WHERE study=? AND source_id=?", (study, source.id)
        ).fetchone()
        if not stored or tuple(stored) != (source.digest, source.path):
            raise ValueError("Unconfirmed source")
        roles = {t.id: t.role for t in source.targets}
        values = [t for t in source.targets if t.role == "value"]
        needed = {ref for value in values if value.id in observed for ref in value.refs}
        for target in source.targets:
            key = target.id
            if not target.primary and key not in needed:
                # Discard orphan headers, including headers of clipped operands.
                continue
            passages = observed.get(key, [])
            gaps = set()
            if not passages:
                if source.id in cap.quarantined:
                    gaps.add("revision_conflict")
                else:
                    gaps.update(source_gaps.get(source.id, {"no_eligible_read"}))
                    if target.role == "value":
                        peers = [v for v in values if v.span.line == target.span.line]
                        if len(peers) == 2:
                            gaps.add("missing_operand")
                    gaps.add("missing_selection" if target.primary else "missing_" + target.role)
            else:
                quote = passages[0][1]
                if any(value != quote for _, value, *_ in passages):
                    raise ValueError("Conflicting selection")
                # A delimiter only establishes structure. Never retain it as a quotation.
                db.execute(
                    "INSERT INTO source_fragments VALUES(?,?,?,?)",
                    (
                        study,
                        key,
                        quote if target.role != "separator" else None,
                        hashlib.sha256(quote.encode()).hexdigest(),
                    ),
                )
                visible = []
                for message, _, start, end, basis, digest in passages:
                    db.execute("INSERT INTO visible_spans VALUES(?,?,?,?,?)", (study, key, message, start, end))
                    visible.append((message, start, end, basis, digest))
                absent = set(target.missing)
                absent.update(roles[r] for r in target.refs if r not in observed)
                gaps.update("missing_" + role for role in absent)
                has_revision = strong(key) and all(strong(ref) for ref in target.refs if ref in observed)
                if target.primary:
                    db.execute("INSERT INTO coverage VALUES(?,?,?,?)", (study, key, not absent, has_revision))
                evidence.append(
                    Evidence(
                        (row["owner"], study, row["thread"], cap.incarnation, row["run"], row["task"], source.id),
                        source.digest,
                        source.kind,
                        key,
                        target.role,
                        quote if target.role != "separator" else "",
                        asdict(target.span),
                        tuple(visible),
                        target.table,
                        target.column,
                        target.refs,
                        tuple(sorted(absent)),
                        "full_visible" if has_revision else "window_correlated",
                    )
                )
            db.executemany("INSERT INTO target_gaps VALUES(?,?,?)", [(study, key, g) for g in gaps])
            missing.update(gaps)

    covered = set(batch.selected) & observed.keys()
    if len(covered) == len(batch.selected):
        reasons -= {
            "no_match",
            "truncated",
            "tool_error",
            "partial_result",
            "unknown_status",
            "external_pointer",
            "unsupported_transform",
            "read_revision_unproven",
            "ambiguous_location",
        }
    reasons.update(missing)
    if covered:
        status = "partial" if reasons else "complete"
    elif reasons & {"revision_conflict", "identity_conflict"}:
        status = "conflict"
    elif "over_budget" in reasons:
        status = "over_budget"
    elif "truncated" in reasons:
        status = "truncated"
    else:
        status = "incomplete"
    gaps = tuple(
        tuple(g)
        for g in db.execute("SELECT target,reason FROM target_gaps WHERE study=? ORDER BY target,reason", (study,))
    )
    return status, StudyEvidence(tuple(evidence), gaps)
