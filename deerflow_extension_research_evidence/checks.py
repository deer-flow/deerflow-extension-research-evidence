"""Deterministic checks over a confirmed report and this admission's ephemeral evidence."""

import hashlib
import hmac
import json
import re
import unicodedata
from dataclasses import asdict, dataclass, replace

from .arithmetic import Outcome, compute, unit, value
from .bindings import candidates, eligible, locate
from .claims import MAX_CLAIMS, UNITS, YEAR, draft, norm, parse, scope_for

RULES = "claims-v4"
UNSAFE_INPUTS = {"period_conflict", "ambiguous_inputs", "unit_conflict", "unsupported_formula"}
INSTRUCTION = f"""For calculations include the exact report sentence in a Markdown table with columns
Claim ID and text | Type | Scope | Source, locator and exact passage | Relation | Calculation | Excerpt check and evidence gap.
Use "C1 · sentence", type calculation, scope "subject; metric; baseline period; current period; unit" using exact labels.
Identify files as S1, S2 etc. in upload order. Use supports, contradicts, qualifies or context.
For each change state the signed percent change or absolute difference, precision and explicit baseline and current inputs.
Assign roles with "from <baseline> to <current>" or explicit period labels. Use plain numbers and simple units only.
Limit the report to {MAX_CLAIMS} numerical or table-linked sentences and {MAX_CLAIMS} candidate rows.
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
    if draft_gap in UNSAFE_INPUTS:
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
            and draft_gap not in UNSAFE_INPUTS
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


def _contains(text, label):
    def needs_boundary(char):
        return char.isdecimal() or unicodedata.name(char, "").startswith("LATIN ")

    left = r"(?<!\w)" if needs_boundary(label[0]) else ""
    right = r"(?!\w)" if needs_boundary(label[-1]) else ""
    return re.search(left + re.escape(label) + right, text)


MONTHS = "january february march april may june july august september october november december".split()
DATES = re.compile(
    rf"(?<![a-z0-9.])(?:(?P<month>{'|'.join(MONTHS)})\s+(?:(?P<day>\d{{1,2}}),?\s+)?)?"
    rf"(?P<year>{YEAR})(?:[-/年](?P<m>\d{{1,2}})(?:[-/月](?P<d>\d{{1,2}})日?|月)?|年)?"
    rf"(?![a-z0-9]|[.,]\d|\s*(?:[%％]|{UNITS})(?![a-z]))",
    re.I,
)


def _date(match):
    month = MONTHS.index(match["month"]) + 1 if match["month"] else match["m"]
    day = match["day"] or match["d"]
    return int(match["year"]), int(month) if month else None, int(day) if day else None


def _period_gap(text, scope):
    labels = (scope.before, scope.after)
    if any(p not in labels for p in re.findall(r"第[0-9]+周|\bweek [0-9]+\b", text)):
        return "period_conflict"
    # A bare year can identify a dated period. A more precise date must agree at every stated level.
    dates = [_date(m) if (m := DATES.fullmatch(label)) else None for label in labels]
    previous = last_role = None
    for match in DATES.finditer(text):
        if re.search(r"\d{1,2}[/.-]\d{1,2}[/.-]$", text[: match.start()]):
            return "scope_unconfirmed"
        stated = _date(match)
        roles = [
            i
            for i, date in enumerate(dates)
            if date and all(part is None or part == actual for part, actual in zip(stated, date))
        ]
        if not roles:
            return "period_conflict"
        if len(roles) != 1:
            return "scope_unconfirmed"
        role = roles[0]
        if previous and re.fullmatch(r"\s*(?:to|through|→|至|到|[-–—])\s*", text[previous : match.start()]):
            if role != 1 or last_role != 0:
                return "period_conflict"
        previous, last_role = match.end(), role
    return ""


def _scope_gap(text, scope):
    if not scope:
        return "scope_unconfirmed"
    text = norm(text)
    # Never reinterpret a named group or a different population using a table hint.
    named = re.findall(r"[\u7532乙丙丁]组|\bteam [a-z]\b", text)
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
        if _contains(text, label) and label != scope.metric:
            return "metric_conflict"
    if not _contains(text, scope.subject) or not _contains(text, scope.metric):
        return "scope_unconfirmed"
    return _period_gap(text, scope)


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


def _row_pairs(row, evidence, scope, sources, fragments):
    allowed, line, _, _ = locate(row, sources, fragments.values())
    if allowed == set():
        return [], "locator_conflict"
    pairs, gap = candidates(evidence, scope, allowed)
    if line and pairs:
        pairs = [
            p for p in pairs if line in {fragments[f.fragment].source_span["line"] for f in (p.baseline, p.current)}
        ]
        if not pairs:
            return [], "locator_conflict"
    return pairs, gap


def _counter_conflict(occ, links, evidence, scope, sources, fragments, support):
    conflict = False
    for row, link in zip(occ.rows, links):
        if row.relation != "contradicts":
            continue
        pairs, _ = _row_pairs(row, evidence, scope, sources, fragments)
        if len(pairs) != 1:
            continue
        for role in ("baseline", "current"):
            a, b = (value(getattr(pair, role).token) for pair in (support, pairs[0]))
            if a is not None and b is not None and a != b:
                link.setdefault("conflicting_inputs", []).append(role)
                conflict = True
    return conflict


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
        if row.relation != "supports":
            continue
        supplied = True
        pairs, gap = _row_pairs(row, evidence, scope, sources, fragments)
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
            if draft_gap in UNSAFE_INPUTS or draft_gap == "table_body_conflict":
                gap = draft_gap
            if statement.operation == "none" and not gap:
                gap = "unsupported_formula"
            result = compare(statement, inputs, pairs[0] if len(pairs) == 1 else None, gap, draft_gap)
            if (
                not gap
                and len(pairs) == 1
                and _counter_conflict(occ, links, evidence, scope, sources, fragments, pairs[0])
            ):
                result = replace(result, findings=(*result.findings, "counterevidence_conflict"))
            if (
                live is not None
                and len(live) < 32
                and not gap
                and len(pairs) == 1
                and result.source.computed is not None
            ):
                # Only a subscribed foreground caller may see this one-shot projection.
                # Never include it in the result passed to the ledger.
                pair = pairs[0]
                live.append(
                    dict(
                        occurrence=occ.span,
                        unit=pair.label,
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
