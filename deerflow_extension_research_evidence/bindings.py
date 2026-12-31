"""Map roles before comparing values. There is no path, quote or numeric search API."""

import re
from collections import defaultdict
from dataclasses import dataclass

from .arithmetic import NUMBER, Inputs, unit
from .claims import UNITS, norm
from .sources import POLICY


@dataclass(frozen=True)
class Fact:
    fragment: str
    context: tuple[str, ...]
    token: str
    start: int  # code points relative to the selected fragment
    end: int


@dataclass(frozen=True)
class Pair:
    baseline: Fact
    current: Fact
    label: str

    def inputs(self):
        return Inputs(self.baseline.token, self.current.token, self.label, self.label)

    @property
    def identity(self):
        return tuple((f.fragment, f.start, f.end) for f in (self.baseline, self.current))


def _strong(fragment):
    return (
        fragment.read_basis == "full_visible"
        and not fragment.missing_roles
        and any(
            basis == "full_visible" and (fragment.role == "separator" or end - start == len(fragment.quote))
            for _, start, end, basis, _ in fragment.visible_spans
        )
    )


def _table(evidence, f, scope, issues):
    item, refs = evidence.resolve(access_ref=f.access_ref, revision_id=f.revision_id, target=f.fragment_id)
    roles = {ref.role: ref for ref in refs}
    if (
        item != f
        or f.missing_roles
        or set(roles) != {"metric", "unit", "row", "header", "separator"}
        or len(refs) != 5
        or any(r.table_id != f.table_id for r in refs)
    ):
        issues.add("missing_context")
        return
    if f.column != roles["header"].column or f.source_span["line"] != roles["row"].source_span["line"]:
        issues.add("missing_context")
        return
    if norm(roles["row"].quote) != scope.subject or norm(roles["metric"].quote) != scope.metric:
        return
    if scope.population:
        issues.add("population_unconfirmed")
        return
    if unit(roles["unit"].quote) != scope.unit:
        issues.add("unit_conflict")
        return
    if not _strong(f) or not all(_strong(ref) for ref in refs):
        issues.add("weak_revision")
        return
    group = ("table", f.table_id, roles["row"].fragment_id)
    return group, norm(roles["header"].quote), Fact(f.fragment_id, f.context_refs, f.quote, 0, len(f.quote))


def _prose(f, scope):
    """Two explicit prose grammars. Never infer a missing subject from a nearby paragraph."""
    if scope.population:
        return
    text = f.quote
    subject, metric = map(re.escape, (scope.subject, scope.metric))
    for period in (scope.before, scope.after):
        p = re.escape(period)
        match = re.fullmatch(
            rf"(?:{subject}\s*{metric}\s*{p}|{subject}\s*{p}\s*{metric})\s*(?:为|是|was|=|：|:)\s*({NUMBER})\s*({UNITS})[。.]?",
            text,
            re.I,
        )
        if match and unit(match[2]) == scope.unit:
            yield ("prose",), period, Fact(f.fragment_id, (), match[1], *match.span(1))
    if (scope.before, scope.after) not in {("before", "after"), ("week before", "following week")}:
        return
    match = re.fullmatch(
        rf"For {subject}, the {metric} was ({NUMBER}) ({UNITS}) in the week before [^.;]{{1,100}} was introduced and ({NUMBER}) ({UNITS}) in the following week[.]",
        text,
        re.I,
    )
    if match and unit(match[2]) == unit(match[4]) == scope.unit:
        for index, period in ((1, scope.before), (3, scope.after)):
            yield ("sentence", f.fragment_id), period, Fact(f.fragment_id, (), match[index], *match.span(index))


def _vertical(lines, scope):
    # Geography, header, delimiter and both complete rows must be selected.
    population = {
        "us": "the 50 states and the district of columbia",
        "united states": "the 50 states and the district of columbia",
    }.get(scope.subject, scope.subject)
    if scope.population and scope.population != population:
        return
    for line, header in lines.items():
        columns = re.fullmatch(r"\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|", header.quote)
        if not columns or unit(columns[2]) != scope.unit:
            continue
        caption = lines.get(line - 2)
        sep = lines.get(line + 1)
        if (
            not caption
            or norm(caption.quote) != f"geography: {population}. measure: {scope.metric} on {norm(columns[1])}."
        ):
            continue
        if not sep or not re.fullmatch(r"\|\s*:?-{3,}:?\s*\|\s*:?-{3,}:?\s*\|", sep.quote):
            continue
        for n in range(line + 2, line + 2 + len(lines)):
            f = lines.get(n)
            if not f:
                break
            m = re.fullmatch(rf"\|\s*([^|]+?)\s*\|\s*({NUMBER})\s*\|", f.quote)
            if not m:
                break
            yield (
                ("dates", line),
                norm(m[1]),
                Fact(f.fragment_id, (caption.fragment_id, header.fragment_id, sep.fragment_id), m[2], *m.span(2)),
            )


def eligible(evidence, scope_key, sources):
    """Check the entire handoff before interpreting even one fragment."""
    for f in evidence.fragments:
        if (
            f.access_ref[:-1] != scope_key
            or sources.get(f.access_ref[-1]) != f.revision_id
            or f.policy_version != POLICY
            or not f.visible_spans
        ):
            raise ValueError("Unbound evidence")
    if len({f.fragment_id for f in evidence.fragments}) != len(evidence.fragments):
        raise ValueError("Duplicate target")


def candidates(evidence, scope, allowed=None):
    """Group by revision, table and row. A tie is never resolved by value."""
    if not scope:
        return [], "scope_unconfirmed"
    issues = set()
    groups = defaultdict(lambda: defaultdict(list))
    lines = defaultdict(dict)
    for f in evidence.fragments:
        source = f.access_ref[-1]
        if allowed is not None and source not in allowed:
            continue
        origin = (source, f.revision_id)
        if f.role == "value":
            match = _table(evidence, f, scope, issues)
            if match:
                group, period, fact = match
                groups[origin, group][period].append(fact)
        elif f.role == "text":
            if not _strong(f):
                issues.add("missing_context" if f.missing_roles else "weak_revision")
                continue
            if f.source_span["start_column"] == 1:
                lines[origin][f.source_span["line"]] = f
            for group, period, fact in _prose(f, scope):
                groups[origin, group][period].append(fact)
    for origin, selected in lines.items():
        for group, period, fact in _vertical(selected, scope):
            groups[origin, group][period].append(fact)
    pairs = []
    for data in groups.values():
        before = data.get(scope.before, [])
        after = data.get(scope.after, [])
        if len(before) > 1 or len(after) > 1:
            return [], "ambiguous_source"
        if before and after:
            pairs.append(Pair(before[0], after[0], scope.unit))
        elif before or after:
            issues.add("missing_current" if before else "missing_baseline")
    if pairs:
        return pairs, "ambiguous_source" if len(pairs) > 1 else ""
    issues.update(reason for _, reason in evidence.gaps)
    for issue in (
        "revision_conflict",
        "read_revision_unproven",
        "missing_operand",
        "missing_context",
        "weak_revision",
        "population_unconfirmed",
        "unit_conflict",
        "missing_baseline",
        "missing_current",
        "truncated",
        "no_eligible_read",
    ):
        if issue in issues:
            return [], issue
    return [], "no_matching_source"


def locate(row, sources, fragments):
    """Source slots follow the server's admission order, never filename or draft value."""
    label = row.locator
    quote = re.search(r'[`“"]([^`”"]+)[`”"]', label)
    address = label[: quote.start()].strip() if quote else label
    slot = re.match(r"^S([0-9]+)(?![A-Za-z0-9])", address, re.I)
    if slot and (len(slot[1]) > 2 or slot[1][0] == "0" or int(slot[1]) > len(sources)):
        return set(), None, "locator_conflict", None
    selected = {list(sources)[int(slot[1]) - 1]} if slot else None
    line = re.search(r"(?:第\s*|\bline\s+)([0-9]{1,8})(?:\s*行|\b)", address, re.I)
    if line and int(line[1]) == 0:
        return set(), None, "locator_conflict", None
    hits = []
    if quote:
        for fragment in fragments:
            if selected is not None and fragment.access_ref[-1] not in selected:
                continue
            if line and fragment.source_span["line"] != int(line[1]):
                continue
            if fragment.role != "separator" and _strong(fragment) and fragment.quote == quote[1]:
                hits.append(fragment.fragment_id)
    status = "not_checked"
    if quote:
        status = "exact" if len(hits) == 1 else "ambiguous_quote" if hits else "quote_mismatch"
    return selected, int(line[1]) if line else None, status, hits[0] if len(hits) == 1 else None
