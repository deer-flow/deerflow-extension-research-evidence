"""Pinned built-in read adapter and the legacy B1 synthetic fixture."""

import hashlib
from dataclasses import dataclass

FIXTURE = "quarter-v1"
# Place the second passage in the middle so the forced-budget test drops it.
LINES = (
    "# Demo quarter (synthetic)",
    "In Q1 the demo team handled 10 requests.",
    "-" * 1500,
    "In Q2 the demo team handled 8 requests.",
    "-" * 1500,
    "The demo dataset covers two quarters.",
)
PASSAGES = {"q1": 2, "q2": 4, "period": 6}
SOURCE = "\n".join(LINES).encode()
SOURCE_DIGEST = hashlib.sha256(SOURCE).hexdigest()
HEADER = "Source lines (for exact edits, copy the text after the first ' | '):"


def reader_args(request):
    tool = request.tool
    func = getattr(tool, "func", None)
    coro = getattr(tool, "coroutine", None)
    call = request.tool_call
    args = call.get("args")
    if not (
        call.get("name") == getattr(tool, "name", None) == "read_file"
        and getattr(func, "__module__", None) == "deerflow.sandbox.tools"
        and func.__name__ == "read_file_tool"
        and getattr(coro, "__module__", None) == "deerflow.sandbox.tools"
        and coro.__name__ == "_read_file_tool_async"
        and isinstance(args, dict)
        and args.keys() <= {"path", "description", "start_line", "end_line", "start_column"}
    ):
        return None
    return args


@dataclass(frozen=True)
class Selection:
    path: str
    selected: tuple[str, ...]

    def window(self, request):
        """Restrict the adapter to the pinned host's built-in reader and receipt."""
        args = reader_args(request)
        if not args or args.get("path") != self.path:
            return None
        start = args.get("start_line")
        end = args.get("end_line")
        column = args.get("start_column")
        start = 1 if start is None else start
        end = len(LINES) if end is None else end
        if (
            type(start) is int
            and type(end) is int
            and 1 <= start <= len(LINES)
            and start <= end
            and (column is None or type(column) is int and column == 1)
        ):
            return start, min(end, len(LINES))
        return None

    def excerpts(self, blocks, window, shortened):
        """Validate against the manifest but always slice text from the visible result."""
        start, end = window
        rows = [line for block in blocks for line in block.split("\n")]
        numbered = rows[:1] == [HEADER]
        if numbered:
            rows = rows[1:]
        expected = {n: (f"{n} | " if numbered else "") + LINES[n - 1] for n in range(start, end + 1)}
        # An unmodified read must reproduce the entire expected range exactly.
        if not shortened and rows != list(expected.values()):
            return ()
        found = []
        for key in self.selected:
            n = PASSAGES[key]
            if n in expected and rows.count(expected[n]) == 1:
                visible = rows[rows.index(expected[n])]
                found.append((key, visible.removeprefix(f"{n} | ") if numbered else visible))
        return tuple(found)
