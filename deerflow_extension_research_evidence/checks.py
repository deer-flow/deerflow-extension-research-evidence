"""Deterministic checks over a confirmed report and this admission's ephemeral evidence."""

import hashlib
import hmac
import json
import re
from dataclasses import asdict, dataclass, replace

from .arithmetic import Outcome, compute, unit, value
from .bindings import candidates, eligible, locate
from .claims import draft, norm, parse, scope_for

RULES = "claims-v2"
INSTRUCTION = """For calculations include the exact report sentence in a Markdown table with columns
Claim ID and text | Type | Scope | Source, locator and exact passage | Relation | Calculation | Excerpt check and evidence gap.
Use "C1 · sentence", type calculation, scope "subject; metric; baseline period; current period; unit" using exact labels.
Identify files as S1, S2 etc. in upload order. Use supports, contradicts, qualifies or context.
For each change state the signed percent change or absolute difference, precision and explicit baseline and current inputs.
Do not invent missing inputs or passages."""


def fingerprint(secret, *parts):
    data = json.dumps(parts, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return hmac.new(secret, data, hashlib.sha256).hexdigest()


@dataclass(frozen=True)
class Result:
    comparisons: dict
    draft: Outcome
    source: Outcome
    findings: tuple


def compare(statement, inputs, pair, gap="", draft_gap=""):
    """Two independent calculations. In particular, never solve for an absent operand."""
    reported = compute(statement, inputs)
    if draft_gap in ("period_conflict", "ambiguous_inputs", "unit_conflict"):
        reported = Outcome("not_checkable", draft_gap)
    original = pair.inputs() if pair else None
    source = compute(statement, original) if pair and not gap else Outcome("not_checkable", gap or "missing_operand")
    findings = []
    comparisons = {}
    for role in ("baseline", "current"):
        supplied = value(getattr(inputs, role))
        actual = value(getattr(original, role)) if original else None
        status = "not_checkable"
        if (
            supplied is not None
            and actual is not None
            and not gap
            and draft_gap not in ("period_conflict", "ambiguous_inputs", "unit_conflict")
            and unit(getattr(inputs, role + "_unit")) == unit(original.baseline_unit)
        ):
            status = "match" if supplied == actual else "mismatch"
            if status == "mismatch":
                findings.append(role + "_miscopied")
        comparisons[role] = status
    if reported.status == "mismatch":
        findings.append("calculation_error")
    if source.status == "mismatch":
        findings.append("source_disagrees")
    return Result(comparisons, reported, source, tuple(findings))


def _position(fact, fragments):
    f = fragments[fact.fragment]
    span = f.source_span
    start = span["start_byte"] + len(f.quote[: fact.start].encode())
    return dict(
        target=f.fragment_id,
        context=fact.context,
        line=span["line"],
        columns=[span["start_column"] + fact.start, span["start_column"] + fact.end],
        bytes=[start, start + len(fact.token.encode())],
        visible=[
            (msg, left + fact.start, left + fact.end)
            for msg, left, _, basis, _ in f.visible_spans
            if basis == "full_visible"
        ],
    )


def _scope_gap(text, scope):
    if not scope:
        return "scope_unconfirmed"
    # Never reinterpret a named group or a different population using a table hint.
    named = re.findall(r"[\u7532乙丙丁]组|\bteam [a-z]\b", norm(text))
    if named and any(s != scope.subject for s in named):
        return "subject_conflict"
    for label in (
        "平均响应时间",
        "平均构建耗时",
        "响应时间中位数",
        "中位响应时间",
        "median build duration",
        "median response time",
        "mean build duration",
        "resident population",
        "apportionment population",
    ):
        if label in norm(text) and label != scope.metric:
            return "metric_conflict"
    if scope.subject not in norm(text) or scope.metric not in norm(text):
        return "scope_unconfirmed"
    periods = re.findall(r"第[0-9]+周|\bweek [0-9]+\b", norm(text))
    if periods and any(p not in (scope.before, scope.after) for p in periods):
        return "period_conflict"
    return ""


def _links(occ, sources, fragments):
    links = []
    for row in occ.rows:
        allowed, line, quote, matched = locate(row, sources, fragments.values())
        selected = [
            f
            for f in fragments.values()
            if (allowed is None or f.access_ref[-1] in allowed) and (not line or f.source_span["line"] == line)
        ]
        targets = []
        for f in selected:
            if f.role not in ("value", "text") or f.missing_roles or f.read_basis != "full_visible":
                continue
            if matched == f.fragment_id or (
                quote == "not_checked" and line and len({s.access_ref[-1] for s in selected}) == 1
            ):
                targets.append(f.fragment_id)
        links.append(
            dict(
                row=row.span,
                relation=row.relation
                if row.relation in ("supports", "contradicts", "qualifies", "context")
                else "unknown",
                quote_check=quote,
                targets=targets,
            )
        )
    return links


def _match(occ, evidence, scope, sources, fragments):
    if occ.gap:
        return [], occ.gap
    conflict = _scope_gap(occ.text, scope)
    if conflict:
        return [], conflict
    choices = {}
    supplied = False
    gaps = []
    for row in occ.rows:
        if row.relation not in ("supports", "contradicts"):
            continue
        supplied = True
        allowed, line, _, _ = locate(row, sources, fragments.values())
        if not allowed and allowed is not None:
            return [], "locator_conflict"
        pairs, gap = candidates(evidence, scope, allowed)
        if line and pairs:
            pairs = [
                p for p in pairs if line in {fragments[f.fragment].source_span["line"] for f in (p.baseline, p.current)}
            ]
            if not pairs:
                return [], "locator_conflict"
        if not pairs:
            gaps.append(gap)
        for pair in pairs:
            choices[pair.identity] = pair
    if not supplied:
        return [], "missing_evidence"
    if gaps:
        return [], gaps[0]
    return list(choices.values()), "ambiguous_source" if len(choices) > 1 else ""


def evaluate(report, evidence, scope_key, sources, secret, live=None):
    eligible(evidence, scope_key, sources)
    fragments = {f.fragment_id: f for f in evidence.fragments}
    occurrences, issues = parse(report.text)
    records = []
    report_key = fingerprint(secret, scope_key, report.digest, report.checkpoint, report.message, report.seq)
    dependency = fingerprint(secret, RULES, report_key, sources, evidence.gaps, [asdict(f) for f in evidence.fragments])
    for occ in occurrences:
        row = occ.rows[0] if occ.rows else None
        scope = scope_for(row.scope) if row else None
        # A conflicting table cannot supply missing inputs or change the draft.
        body = replace(occ, rows=()) if occ.gap else occ
        statement, inputs, offsets, draft_gap = draft(body, None if occ.gap else scope)
        links = _links(occ, sources, fragments)
        claim = fingerprint(secret, report_key, occ.text, [asdict(r) for r in occ.rows])
        record = dict(
            occurrence=occ.span,
            claim_revision=claim,
            links=links,
            inputs=offsets,
            check_revision=fingerprint(secret, dependency, claim, occ.span),
            semantic_review="unreviewed",
        )
        if occ.gap == "orphan_row":
            # Its span belongs to a table row. It is not an assertion in the report.
            record.update(
                inputs={},
                source_match="missing",
                operand_comparison={},
                draft_arithmetic="not_applicable",
                source_arithmetic="not_applicable",
                findings=[],
                gaps=[occ.gap],
            )
        elif row and row.kind != "calculation" and not occ.gap and statement.operation == "none":
            matched = all(link["targets"] for link in links)
            record.update(
                source_match="located" if matched else "missing",
                operand_comparison={},
                draft_arithmetic="not_applicable",
                source_arithmetic="not_applicable",
                findings=[],
                gaps=[] if matched else ["missing_evidence"],
            )
        else:
            pairs, gap = _match(occ, evidence, scope, sources, fragments)
            if draft_gap in ("period_conflict", "unit_conflict", "ambiguous_inputs", "table_body_conflict"):
                gap = draft_gap
            if statement.operation == "none" and not gap:
                gap = "unsupported_formula"
            result = compare(statement, inputs, pairs[0] if len(pairs) == 1 else None, gap, draft_gap)
            if (
                live is not None
                and len(live) < 32
                and not gap
                and len(pairs) == 1
                and result.source.computed is not None
            ):
                # Only a waiting foreground caller may see this one-shot projection.
                # Never include it in the result passed to the ledger.
                pair = pairs[0]
                live.append(
                    dict(
                        occurrence=occ.span,
                        operation=statement.operation,
                        inputs=[fact.token for fact in (pair.baseline, pair.current)],
                        lines=[fragments[fact.fragment].source_span["line"] for fact in (pair.baseline, pair.current)],
                        draft=result.draft.computed,
                        source=result.source.computed,
                        findings=list(result.findings),
                    )
                )
            reasons = {g for g in (occ.gap, gap, draft_gap, result.draft.reason, result.source.reason) if g}
            if any(link["quote_check"] == "quote_mismatch" for link in links):
                reasons.add("quote_mismatch")
            record.update(
                operation=statement.operation,
                precision=statement.precision,
                source_match="ambiguous" if gap == "ambiguous_source" else "insufficient" if gap else "matched",
                operand_comparison=result.comparisons,
                draft_arithmetic=result.draft.status,
                source_arithmetic=result.source.status,
                findings=result.findings,
                gaps=sorted(reasons),
                bindings=[
                    dict(baseline=_position(p.baseline, fragments), current=_position(p.current, fragments))
                    for p in pairs
                ],
            )
        issues.update(record["gaps"])
        records.append(record)
    if not records:
        issues.add("empty_report")
    # Never persist the report prose, quoted passages, operands or computed numbers.
    if len(json.dumps(records)) > 1024 * 1024:
        raise OverflowError
    return dict(report_revision=report_key, dependency=dependency, records=records, gaps=sorted(issues))
