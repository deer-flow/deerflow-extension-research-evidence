"""A deliberately bounded Markdown subset. Offsets refer to the original report."""

import re
from dataclasses import dataclass

from .arithmetic import DIFFERENCE, NUMBER, PERCENT, Inputs, Statement, unit, value

MAX_CLAIMS = 128
MAX_LINE = 4096
HEADERS = (
    ("claim id and text", "claim", "论点编号和文本", "论点", "论点 id 和文本"),
    ("type", "类型"),
    ("scope", "范围", "口径"),
    ("source, locator and exact passage", "source", "来源", "来源、位置与原文"),
    ("relation", "关系"),
    ("calculation", "计算"),
    ("excerpt check and evidence gap", "gap", "缺口", "摘录核对与证据缺口"),
)
RELATIONS = {"支持": "supports", "反驳": "contradicts", "限定": "qualifies", "背景": "context"}
KINDS = {"观察": "observation", "计算": "calculation", "推断": "inference", "推论": "inference"}
UNITS = r"(?:minutes?|seconds?|people|kilograms?|kg|min|ms|USD|分钟|小时|秒|公斤|千克|元|美元|人|次|件)"
QUANTITY = re.compile(rf"(?<![A-Za-z\d.,+\-−])({NUMBER})\s*({UNITS})(?![A-Za-z])", re.I)
RATE = re.compile(rf"(?<![A-Za-z\d.,+\-−])({NUMBER})\s*[%％]")
YEAR = r"[12][0-9]{3}"
FIELD_END = r"\s*(?=$|[;；，]|,(?![0-9]))"
QUALIFIER = re.compile(r"\s*(?:[/／*×÷+−]|-(?!>)|\bper\b|每)", re.I)
FIELD_VALUE = re.compile(rf"\s*({NUMBER})\s*({UNITS})?{FIELD_END}", re.I)
DIRECTION = re.compile(
    r"(?<![a-z])(下降|降低|减少|下跌|缩短|降幅|decreas(?:ed|e)|down|fell|reduced|reduction|decline|drop(?:ped)?"
    r"|增加|增长|上升|提高|增幅|increas(?:ed|e)|up|rose|grew|growth)\s*(?:了|为|by|of)?\s*"
    r"(?:approximately|about|约)?\s*$",
    re.I,
)
UP = {"增加", "增长", "上升", "提高", "increased", "increase", "up", "rose", "grew", "增幅", "growth"}


def norm(text):
    return " ".join(text.casefold().strip().split())


@dataclass(frozen=True)
class Scope:
    subject: str
    metric: str
    before: str
    after: str
    unit: str
    population: str = ""


@dataclass(frozen=True)
class Row:
    key: str
    claim: str
    kind: str
    scope: str
    locator: str
    relation: str
    calculation: str
    calculation_start: int
    span: tuple[int, int]


@dataclass(frozen=True)
class Occurrence:
    text: str
    span: tuple[int, int]
    rows: tuple[Row, ...]
    gap: str = ""


def _cells(line):
    if not line.startswith("|") or not line.endswith("|"):
        return []
    return [s.strip().replace(r"\|", "|") for s in re.split(r"(?<!\\)\|", line[1:-1])]


def _header(cells):
    return len(cells) == 7 and all(re.split(r"\s*[:(（：]", norm(c))[0] in names for c, names in zip(cells, HEADERS))


def _row(cells, span, text):
    if len(cells) != 7:
        return None
    m = re.fullmatch(r"([A-Za-z0-9_-]{1,48})\s*(?:[·:：]|\s)\s*(.+)", cells[0])
    if not m:
        return None
    kind = norm(cells[1])
    relation = norm(cells[4])
    # Keep absolute token positions for an input found only in the calculation cell.
    bounds = list(re.finditer(r"(?<!\\)\|", text))
    col = bounds[5].end()
    col += len(text[col:]) - len(text[col:].lstrip())
    return Row(
        m[1],
        m[2],
        KINDS.get(kind, kind),
        cells[2],
        cells[3],
        RELATIONS.get(relation, relation),
        text[col : bounds[6].start()].rstrip(),
        span[0] + col,
        span,
    )


def _key(text):
    return text.strip().rstrip(".。!！?？").strip()


def _sentences(prose):
    for start, text, table in prose:
        # Mask inline examples and link destinations without shifting positions.
        masked = re.sub(r"`[^`]*`|(?<=\])\([^()]*\)", lambda m: " " * len(m[0]), text)
        regions = [(m.start(), m.end()) for m in re.finditer(r"(?<!\\)\|[^|]*?(?=\|)", masked)] if table else []
        if not regions:
            edges = [0] + [m.end() for m in re.finditer(r"[。！？!?]|[.](?=\s|$)", masked)]
            regions = zip(edges, edges[1:] + [len(masked)])
        for left, right in regions:
            raw = masked[left:right]
            phrase = re.sub(r"^(?:\||[-*+] |\d+[.)] )", "", raw).strip()
            if phrase:
                pos = start + left + raw.index(phrase)
                yield phrase, (pos, pos + len(phrase))


def parse(markdown):
    """Return mapped assertions, unlinked numerical statements and table-only claims."""
    offset = 0
    fence = None
    prose = []
    rows = []
    issues = set()
    in_table = False
    delimiter = False
    lines = markdown.splitlines(keepends=True)
    if len(lines) > 4096:
        raise OverflowError
    for line in lines:
        start = offset + len(line) - len(line.lstrip())
        offset += len(line)
        text = line.strip()
        if len(text) > MAX_LINE or len(rows) > MAX_CLAIMS:
            raise OverflowError
        if fence:
            if re.fullmatch(re.escape(fence[0]) + "{" + str(len(fence)) + ",}", text):
                fence = None
            continue
        opening = re.match(r"(`{3,}|~{3,})", text)
        if opening:
            fence = opening[1]
            in_table = False
            continue
        if not text or text.startswith("#") or line.startswith(("    ", "\t")):
            in_table = False
            continue
        cells = _cells(text)
        if _header(cells):
            in_table = delimiter = True
            continue
        if in_table and cells:
            if delimiter:
                delimiter = False
                if len(cells) != 7 or not all(re.fullmatch(r":?-{3,}:?", s) for s in cells):
                    in_table = False
                    issues.add("invalid_table")
                continue
            item = _row(cells, (start, start + len(text)), text)
            if item:
                rows.append(item)
            else:
                issues.add("invalid_table")
            continue
        in_table = False
        if cells and all(re.fullmatch(r":?-{3,}:?", s) for s in cells):
            continue
        prose.append((start, text, bool(cells)))
    if len(rows) > MAX_CLAIMS:
        raise OverflowError
    if not rows:
        issues.add("missing_table")
    groups = {}
    variants = {}
    for r in rows:
        groups.setdefault(_key(r.claim), []).append(r)
        variants.setdefault(r.key, set()).add((_key(r.claim), r.kind, r.scope, r.calculation))
    result = []
    used = set()
    for text, span in _sentences(prose):
        matches = groups.get(_key(text), [])
        if not matches and not re.search(r"\d", text):
            continue
        if len(result) >= MAX_CLAIMS:
            raise OverflowError
        if not matches:
            result.append(Occurrence(text, span, (), "unmapped_occurrence"))
            continue
        used.add(_key(text))
        gap = ""
        if len({r.key for r in matches}) != 1:
            gap = "ambiguous_claim"
        elif len(variants[matches[0].key]) != 1:
            gap = "claim_conflict"
        elif any(r.relation not in RELATIONS.values() or r.kind not in KINDS.values() for r in matches):
            gap = "invalid_table"
        result.append(Occurrence(text, span, tuple(matches), gap))
    for key, group in groups.items():
        if key not in used:
            result.append(Occurrence(group[0].claim, group[0].span, tuple(group), "orphan_row"))
    if sum(max(1, len(o.rows)) for o in result) > MAX_CLAIMS * 2:
        raise OverflowError
    return result, issues


def scope_for(text):
    separator = r"[;；]" if re.search(r"[;；]", text) else r"[，,]"
    parts = [norm(s) for s in re.split(separator, text)]
    if any("=" in p for p in parts):
        named = {}
        for part in parts:
            key, eq, label = part.partition("=")
            if not eq or key.strip() in named:
                return None
            named[key.strip()] = label.strip()
        keys = ("subject", "metric", "baseline", "current", "unit")
        if set(named) - set(keys) - {"population"}:
            return None
        parts = [named.get(key, "") for key in keys]
        if "population" in named:
            parts.append(named["population"])
    if len(parts) == 4:
        periods = re.split(r"\s*(?:至|→|\bto\b)\s*", parts[2])
        parts = parts[:2] + periods + parts[3:]
    if len(parts) not in (5, 6) or not all(parts) or parts[2] == parts[3]:
        return None
    subject, metric, before, after, label, *population = parts
    return Scope(subject, metric, before, after, unit(label), *population)


def _direction(prefix):
    word = DIRECTION.search(prefix)
    if not word:
        return 0
    return 1 if word[1].lower() in UP else -1


def _difference(text):
    for m in reversed(list(QUANTITY.finditer(text))):
        prefix = text[: m.start()]
        direction = _direction(prefix)
        if direction or re.search(r"(?:差额|差值|差异|difference)\s*[=：:]?\s*$", prefix, re.I):
            return m, direction
    return None, 0


def _statement(text):
    rates = list(RATE.finditer(text))
    if len(rates) > 1 or re.search(r"百分点|percentage points?|cagr|年均复合", text, re.I):
        return Statement("unsupported")
    if rates:
        result = rates[0]
        direction = _direction(text[: result.start()])
        suffix = re.match(r"\s*(reduction|decrease|decline|drop|increase|growth)\b", text[result.end() :], re.I)
        if suffix:
            sign = 1 if suffix[1].casefold() in UP else -1
            if direction and sign != direction:
                return Statement(PERCENT, result[1], issue="direction_conflict")
            direction = sign
        if not direction and not result[1].startswith(("+", "-", "−")):
            return Statement(PERCENT, result[1], issue="direction_unconfirmed")
        return Statement(PERCENT, result[1], direction)
    result, direction = _difference(text)
    return Statement(DIFFERENCE, result[1], direction) if result else None


def _ordered_quantities(text, matches, scope):
    """Return baseline, current in role order. Never use the source values to break a tie."""
    first, second = matches
    before = [norm(text[: first.start()]), norm(text[first.end() : second.start()])]
    after = [norm(text[first.end() : second.start()]), norm(text[second.end() :])]
    baseline_positions = set()
    for pos, prefix in enumerate(before):
        if scope:
            for role, label in enumerate((scope.before, scope.after)):
                period = re.escape(label)
                prior = re.search(rf"{period}\s*(?:的|为|是|[:：=]|was|is)?\s*$", prefix)
                following = re.match(rf"(?:in\s+)?{period}(?=$|[ ,，。])", after[pos])
                if prior or following:
                    baseline_positions.add(pos if role == 0 else 1 - pos)
                if prior:
                    prefix = prefix[: prior.start()].rstrip()
        else:
            # An unlinked weekly sentence can still be checked internally.
            prefix = re.sub(r"第[0-9]+周的$", "", prefix).rstrip()
        marker = re.search(
            r"(\bfrom\b|\bbaseline\b|\bto\b|\bcurrent\b|基准|本期|从|由|至|到|→|->)\s*(?:[:：=]|was|is|为)?$", prefix
        )
        if marker:
            baseline = marker[1] in {"from", "baseline", "基准", "从", "由"}
            baseline_positions.add(pos if baseline else 1 - pos)
    if not baseline_positions:
        return [], "ambiguous_inputs"
    if len(baseline_positions) != 1:
        return [], "period_conflict"
    return matches if 0 in baseline_positions else matches[::-1], ""


def _agree(body, cell):
    """Compare two renderings at shared precision. Never change the report's own precision."""
    if body.operation != cell.operation:
        return False
    # Absolute differences are magnitudes. Only two explicit directions can disagree.
    if body.operation == DIFFERENCE and body.direction * cell.direction < 0:
        return False
    scale = 10 ** min(body.precision, cell.precision)

    def rounded(s):
        number = value(s.claimed)
        if number is None:
            return None
        if "direction_unconfirmed" in (body.issue, cell.issue):
            number = abs(number)
        elif s.operation == PERCENT and s.direction:
            number = abs(number) * s.direction
        return round(number * scale)

    return rounded(body) == rounded(cell)


def draft(occurrence, scope):
    """Read only reported tokens. Never fill missing operands from evidence."""
    text = occurrence.text
    calculation = occurrence.rows[0].calculation if occurrence.rows else ""
    statement = _statement(text)
    reported = _statement(calculation)
    reason = ""
    if statement and reported and not _agree(statement, reported):
        reason = "table_body_conflict"
    if not statement:
        statement = reported or Statement("none")
    matches = list(QUANTITY.finditer(text))
    if statement.operation == DIFFERENCE:
        amount, _ = _difference(text)
        if amount:
            matches = [m for m in matches if m.start() != amount.start()]
    slots = [None, None]
    offsets = {}
    # If the unit is declared in the candidate scope, also accept explicit
    # baseline → current notation. Do not guess roles from two bare numbers.
    arrows = list(
        re.finditer(rf"(?<![A-Za-z\d.,+\-−])({NUMBER})\s*(?:→|->|\bto\b)\s*({NUMBER})(?![\d.%％])", text, re.I)
    )
    if scope and any(re.search(YEAR, label) for label in (scope.before, scope.after)):
        # A dated range such as "2010 to 2020" describes scope, not two reported values.
        arrows = [m for m in arrows if not (re.fullmatch(YEAR, m[1]) and re.fullmatch(YEAR, m[2]))]
    if not matches and len(arrows) == 1 and scope:
        pair = arrows[0]
        for i, key in enumerate(("baseline", "current"), 1):
            slots[i - 1] = (pair[i], scope.unit)
            offsets[key] = [occurrence.span[0] + pair.start(i), occurrence.span[0] + pair.end(i)]
    elif len(arrows) > 1:
        reason = "ambiguous_inputs"
    elif len(matches) == 2:
        ordered, gap = _ordered_quantities(text, matches, scope)
        reason = gap or reason
        for i, m in enumerate(ordered):
            slots[i] = (m[1], m[2])
            offsets[("baseline", "current")[i]] = [occurrence.span[0] + m.start(1), occurrence.span[0] + m.end(1)]
    elif len(matches) > 2:
        reason = "ambiguous_inputs"
    elif matches:
        reason = "missing_operand"
    if scope and len(matches) != 2:
        periods = (scope.before, scope.after)
        if all(p in norm(text) for p in periods) and norm(text).find(periods[0]) > norm(text).find(periods[1]):
            reason = "period_conflict"
    for i, key in enumerate(("baseline|基准|基期", "current|本期")):
        fields = list(re.finditer(rf"(?:^|[,，;；])\s*(?:{key})\s*[:=：]", calculation, re.I))
        if len(fields) > 1:
            reason = "ambiguous_inputs"
        if len(fields) == 1:
            field = FIELD_VALUE.match(calculation, fields[0].end())
            if not field:
                reason = "unit_conflict"
                continue
            pair = field[1], field[2] or (scope.unit if scope else "")
            if slots[i] and (value(slots[i][0]) != value(pair[0]) or unit(slots[i][1]) != unit(pair[1])):
                reason = "table_body_conflict"
            if not slots[i]:
                slots[i] = pair
                offsets[("baseline", "current")[i]] = [
                    occurrence.rows[0].calculation_start + pos for pos in field.span(1)
                ]
    first, second = (slot or (None, "") for slot in slots)
    for source, start in (
        (text, occurrence.span[0]),
        (calculation, occurrence.rows[0].calculation_start if occurrence.rows else 0),
    ):
        if statement.operation == PERCENT:
            result = RATE.search(source)
        elif statement.operation == DIFFERENCE:
            result, _ = _difference(source)
            if result and scope and unit(result[2]) != scope.unit:
                reason = "unit_conflict"
        else:
            result = None
        if result and "claimed" not in offsets:
            offsets["claimed"] = [start + pos for pos in result.span(1)]
    if scope and any(label and unit(label) != scope.unit for label in (first[1], second[1])):
        reason = "unit_conflict"
    if any(QUALIFIER.match(text, m.end()) for m in QUANTITY.finditer(text)):
        reason = "unit_conflict"
    if any(not re.match(FIELD_END, calculation[m.end() :]) for m in QUANTITY.finditer(calculation)):
        reason = "unit_conflict"
    if any(not re.match(FIELD_END, calculation[m.end() :]) for m in RATE.finditer(calculation)):
        reason = "unsupported_formula"
    return statement, Inputs(first[0], second[0], first[1], second[1]), offsets, reason
