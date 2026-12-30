"""Version-local UTF-8 coordinates. No file or network access on the read path."""

import hashlib
import json
import re
from array import array
from dataclasses import dataclass
from functools import cached_property

from .selection import HEADER

MAX_TARGETS = 64
MAX_EXCERPT = 2048
MAX_SCAN = 128 * 1024
STRIDE = 128


@dataclass(frozen=True)
class Span:
    line: int
    start_column: int
    end_column: int
    start_byte: int
    end_byte: int


@dataclass(frozen=True)
class Target:
    id: str
    role: str
    span: Span
    table: int | None = None
    column: int | None = None
    refs: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()

    @property
    def primary(self):
        return self.role in ("text", "value")


class Index:
    """Keep a packed offset per 128 lines, including for millions of empty lines."""

    def __init__(self, raw):
        text = raw.decode("utf-8", errors="strict")
        if not text.removeprefix("\ufeff").strip() or "\x00" in text or "\r" in text.replace("\r\n", ""):
            raise ValueError("Expected nonempty UTF-8 with LF or CRLF")
        self.raw = raw
        self.offsets = array("I", [0])
        n = 0
        for n, match in enumerate(re.finditer(b"\n", raw), 1):
            if not n % STRIDE:
                self.offsets.append(match.end())
        self.lines = n + int(not raw.endswith(b"\n"))

    @cached_property
    def first_fence(self):
        offsets = (self.raw.find(b"```"), self.raw.find(b"~~~"))
        return min((pos for pos in offsets if pos >= 0), default=len(self.raw))

    def offset(self, line):
        if type(line) is not int or line < 1 or line > self.lines + 1:
            raise ValueError("Invalid source line")
        if line == self.lines + 1:
            return len(self.raw)
        block, skip = divmod(line - 1, STRIDE)
        pos = self.offsets[block]
        for _ in range(skip):
            pos = self.raw.index(b"\n", pos) + 1
        return pos

    def line(self, n):
        return self.raw[self.offset(n) : self.offset(n + 1)].rstrip(b"\r\n").decode()

    def span(self, n, a, b, text):
        if not 0 <= a < b <= len(text) or not text[a:b].strip():
            raise ValueError("Invalid or empty selection")
        start = self.offset(n) + len(text[:a].encode())
        size = len(text[a:b].encode())
        if size > MAX_EXCERPT:
            raise ValueError("Select a shorter passage")
        return Span(n, a + 1, b + 1, start, start + size)


def _cells(text):
    """Recognize an intentionally small pipe-table grammar. Preserve offsets."""
    if not text.startswith("|") or not text.endswith("|") or "\\" in text or "`" in text:
        return []
    if not 3 <= text.count("|") <= MAX_TARGETS + 1:
        return []
    cells = []
    for match in re.finditer(r"(?<=\|)[^|]+(?=\|)", text):
        part = match[0]
        if not part.strip():
            return []
        cells.append((match.start() + len(part) - len(part.lstrip()), match.start() + len(part.rstrip())))
    return cells if len(cells) == text.count("|") - 1 else []


def _table(index, n, row):
    cells = _cells(row)
    if not cells:
        return None
    # A local block with one header row and an immediately following delimiter.
    for sep in range(n - 1, max(1, n - 257), -1):
        line = index.line(sep)
        columns = _cells(line)
        if len(columns) != len(cells):
            return None
        if all(re.fullmatch(r":?-{3,}:?", line[a:b]) for a, b in columns):
            break
    else:
        return None
    header = index.line(sep - 1)
    headers = _cells(header)
    if len(headers) != len(cells) or len({header[a:b] for a, b in headers}) != len(headers):
        return None
    # Do not infer structure inside or after a possibly open code fence.
    if index.first_fence < index.offset(sep - 1):
        return None
    title_line = sep - 2
    if title_line and not index.line(title_line).strip():
        title_line -= 1
    title = index.line(title_line) if title_line else ""
    heading = (
        re.fullmatch(r"\ufeff?#{1,6}[ \t]+([^()（）]+?)(?:[ \t]*[（(]([^()（）]+)[）)])?", title.rstrip())
        if len(title) <= MAX_EXCERPT
        else None
    )
    return sep, cells, header, headers, title_line, title, heading


def targets(index, source_id, selections, markdown):
    """Only compute positions here. Quotes must come from a later visible read."""
    found = {}

    def add(role, span, table=None, column=None, refs=(), missing=()):
        key = (role, span, table, column)
        if key in found:
            if found[key].refs != refs:
                raise ValueError("Inconsistent selection")
            return found[key].id
        if len(found) >= MAX_TARGETS:
            raise ValueError("Too many selected passages")
        name = f"{source_id}.{len(found) + 1}"
        found[key] = Target(name, role, span, table, column, refs, missing)
        return name

    for spec in selections:
        n = spec["line"]
        text = index.line(n)
        if spec["kind"] == "table":
            table = _table(index, n, text) if markdown else None
            if not table:
                if not spec.get("context", True):
                    raise ValueError("Cannot separate row label from unstructured text")
                add("text", index.span(n, 0, len(text), text), missing=("structure",))
                continue
            sep, cells, header, headers, title_line, title, heading = table
            shared = []
            missing = []
            context = spec.get("context", True)
            if context:
                shared.append(add("row", index.span(n, *cells[0], text), sep, 1))
                rule = index.line(sep)
                shared.append(add("separator", index.span(sep, 0, len(rule), rule), sep))
            else:
                missing.extend(("row", "header", "separator"))
            for i, role in enumerate(("metric", "unit"), 1):
                if context and heading and heading[i]:
                    shared.append(add(role, index.span(title_line, *heading.span(i), title), sep))
                else:
                    missing.append(role)
            for j, cell in enumerate(cells[1:], 2):
                refs = list(shared)
                if context:
                    refs.append(add("header", index.span(sep - 1, *headers[j - 1], header), sep, j))
                add("value", index.span(n, *cell, text), sep, j, tuple(refs), tuple(missing))
            continue

        end = spec.get("end_line", n)
        if not n <= end <= min(index.lines, n + MAX_TARGETS - 1):
            raise ValueError("Invalid passage range")
        for k in range(n, end + 1):
            text = index.line(k)
            a = spec.get("start_column", 1) - 1
            b = spec.get("end_column", len(text) + 1) - 1
            if not text.strip() and n != end:
                continue
            span = index.span(k, a, b, text)
            # Avoid authorizing a substring of a numeric token as a complete value.
            for edge in (a, b):
                if 0 < edge < len(text) and re.fullmatch(r"[\d.,+\-−%％]{2}", text[edge - 1 : edge + 1]):
                    raise ValueError("Incomplete numeric selection")
            add("text", span)
    if not found:
        raise ValueError("Empty selection")
    return tuple(found.values())


@dataclass(frozen=True)
class Window:
    start: int
    end: int
    column: int
    ranged: bool

    @classmethod
    def parse(cls, args, lines):
        start, end, column = (args.get(k) for k in ("start_line", "end_line", "start_column"))
        if any(v is not None and (type(v) is not int or v < 1) for v in (start, end, column)):
            return None
        if column is not None and (start is None or end != start):
            return None
        if (start or 1) > min(end or lines, lines):
            return None
        return cls(start or 1, min(end or lines, lines), column or 1, start is not None or end is not None)


def projections(index, window, targets):
    """Yield exact possible host renderings with target offsets in code points."""
    start = index.offset(window.start)
    stop = index.offset(window.end + 1)
    if stop - start > MAX_SCAN:
        raise OverflowError
    original = index.raw[start:stop].decode()
    # Compute every selected offset in a single pass. Dense blank lines must
    # not allocate a per-line object graph in the synchronous observer.
    visible = {}
    cursor = start
    length = 0
    relevant = [
        t for t in targets if window.start <= t.span.line <= window.end and t.span.start_column >= window.column
    ]
    for target in sorted(relevant, key=lambda t: t.span.start_byte):
        span = target.span
        fragment = index.raw[cursor : span.start_byte].decode()
        cursor = span.start_byte
        length += len(fragment) - (fragment.count("\r") if window.ranged else 0)
        visible[target.id] = (length + 1 - window.column, span.end_column - span.start_column)
    if not window.ranged:
        yield original, visible
        return
    plain = original.replace("\r\n", "\n").removesuffix("\n")
    if window.column > 1 and window.column > len(plain):
        return
    yield plain[window.column - 1 :], visible
    if window.column != 1 or window.end - window.start >= 40:
        return
    prefix = HEADER + "\n"
    offsets = {}
    rows = []
    added = len(prefix)
    for n, line in enumerate(plain.split("\n"), window.start):
        label = f"{n} | "
        added += len(label)
        offsets[n] = added
        rows.append(label + line)
    numbered = {t.id: (visible[t.id][0] + offsets[t.span.line], visible[t.id][1]) for t in relevant}
    yield prefix + "\n".join(rows), numbered


@dataclass(frozen=True)
class Match:
    basis: str
    # (target, quote, visible start, visible end), relative to the single text block
    passages: tuple = ()
    reason: str | None = None


FALLBACK = re.compile(
    r"\n\n\[\.\.\. (\d{1,9}) chars omitted from read_file output\. Persistent storage unavailable\. "
    r"Consider narrowing the query or using more specific parameters\.\]\n\n"
)
RAW = "\n\nRaw sample (head + tail, clipped to head_chars / tail_chars):\n"


def _pieces(visible, original, kind):
    """Map only the pinned host's actual raw windows. Ignore synthesized synopsis text."""
    if not kind:
        return [(0, len(original), 0)] if original == visible else []
    if kind == "truncated":
        markers = list(FALLBACK.finditer(visible))
        if len(markers) != 1:
            return []
        marker = markers[0]
        a, b = marker.span()
        if len(original) != a + int(marker[1]) + len(visible) - b:
            return []
        offset = 0
    else:
        if not visible.startswith("[Full read_file output saved to ") or visible.count(RAW) != 1:
            return []
        offset = visible.index(RAW) + len(RAW)
        end = visible.find("\n\nAccess:\n- Use read_file on ", offset)
        if end < 0:
            return []
        sample = visible[offset:end]
        if original == sample:
            return [(0, len(original), offset)]
        if sample.count("\n...\n") != 1:
            return []
        a = sample.index("\n...\n")
        b = a + 5
        visible = sample
    tail = len(original) - (len(visible) - b)
    if a >= tail or not original.startswith(visible[:a]) or not original.endswith(visible[b:]):
        return []
    return [(0, a, offset), (tail, len(original), offset + b)]


def match_read(source, window, blocks, trail, mark):
    """Match against the sealed input. No original bytes can supply an excerpt."""
    if mark is not None:
        if not isinstance(mark, dict) or not isinstance(mark.get("path"), str) or not isinstance(mark.get("hash"), str):
            return Match("read_revision_unproven", reason="read_revision_unproven")
        if mark["path"] != source.path or mark["hash"] != source.digest:
            return Match("revision_conflict", reason="revision_conflict")
    if len(blocks) != 1 or not blocks[0].strip():
        return Match("unavailable", reason="no_eligible_read")
    visible = blocks[0]
    kind = None
    if trail:
        tr = trail[0]
        kind = tr.get("kind")
        if (
            len(trail) != 1
            or tr.get("version") != "1"
            or tr.get("by") != "ToolOutputBudgetMiddleware"
            or kind not in ("truncated", "externalized")
        ):
            return Match("unavailable", reason="unsupported_transform")
        if kind == "externalized" and RAW not in visible:
            return Match("unavailable", reason="external_pointer")
    strong = not window.ranged and not trail
    if not strong and not mark:
        return Match("read_revision_unproven", reason="read_revision_unproven")
    if strong and hashlib.sha256(visible.encode()).hexdigest() != source.digest:
        return Match("revision_conflict", reason="revision_conflict")
    matches = []
    for expected, offsets in projections(source.index, window, source.targets):
        # This is the fingerprint of the rendered tool result, not the file version.
        if trail and hashlib.sha256(json.dumps(expected).encode()).hexdigest() != tr.get("source_sha256"):
            continue
        pieces = _pieces(visible, expected, kind)
        if not pieces:
            continue
        observed = []
        for key, (pos, length) in offsets.items():
            for start, end, at in pieces:
                if start <= pos and pos + length <= end:
                    i = at + pos - start
                    observed.append((key, visible[i : i + length], i, i + length))
        matches.append(tuple(observed))
    if not matches:
        if trail:
            return Match("unavailable", reason="ambiguous_location")
        return Match("revision_conflict", reason="revision_conflict")
    if len(matches) > 1:
        return Match("unavailable", reason="ambiguous_location")
    return Match("full_visible" if strong else "window_correlated", matches[0])
