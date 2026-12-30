"""Owner-scoped ephemeral byte buffers and sealed manifests for one lead run."""

import asyncio
import base64
import hashlib
import json
import re
import time
from dataclasses import asdict, dataclass, field
from uuid import uuid4

from deerflow_extension_api import AgentRunError

from .positions import MAX_TARGETS, STRIDE, Index, Window, targets
from .selection import reader_args

CHUNK = 128 * 1024
MAX_FILE = 2 * 1024 * 1024
CAPACITY = 64 * 1024 * 1024
MAX_BATCHES = 32
TTL = 300
POLICY = "controlled-v1"


def require(value, message="Invalid upload"):
    if not value:
        raise ValueError(message)


def identifier(value):
    require(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,96}", value), "Invalid identifier")
    return value


def _validate(spec):
    require(
        isinstance(spec, dict)
        and {"type", "size", "selections"} <= spec.keys() <= {"type", "size", "selections", "derived"}
    )
    require(spec["type"] in ("txt", "md") and type(spec["size"]) is int and 0 < spec["size"] <= MAX_FILE)
    require(type(spec.get("derived", False)) is bool and (not spec.get("derived") or spec["type"] == "md"))
    require(isinstance(spec["selections"], list) and 1 <= len(spec["selections"]) <= MAX_TARGETS)
    for sel in spec["selections"]:
        require(isinstance(sel, dict) and {"kind", "line"} <= sel.keys())
        if sel["kind"] == "table":
            require(
                sel.keys() <= {"kind", "line", "context"}
                and type(sel.get("context", True)) is bool
                and spec["type"] == "md"
            )
        else:
            require(
                sel["kind"] == "text"
                and (
                    sel.keys() <= {"kind", "line", "end_line"}
                    or sel.keys() == {"kind", "line", "start_column", "end_column"}
                )
            )
        for key in sel.keys() - {"kind", "context"}:
            require(type(sel[key]) is int and 1 <= sel[key] <= MAX_FILE + 1)


@dataclass
class Source:
    id: str
    alias: str
    spec: dict
    raw: bytearray = field(repr=False)
    written: int = 0
    digest: str = ""
    path: str = ""
    index: Index | None = field(default=None, repr=False)
    targets: tuple = ()

    @property
    def kind(self):
        return "derived_text" if self.spec.get("derived") else self.spec["type"]

    def seal(self):
        require(self.written == self.spec["size"])
        self.digest = hashlib.sha256(self.raw).hexdigest()
        self.index = Index(self.raw)
        self.targets = targets(self.index, self.id, self.spec["selections"], self.spec["type"] == "md")

    def manifest(self):
        return {
            "source_id": self.id,
            "sha256": self.digest,
            "size": self.spec["size"],
            "kind": self.kind,
            "targets": [asdict(t) for t in self.targets],
        }

    def bind(self, receipt):
        require(isinstance(receipt, dict) and set(receipt) == {"filename", "path", "size", "sha256"})
        name = receipt["filename"]
        require(isinstance(name, str) and re.fullmatch(r"artifact-[a-f0-9]{32}-" + re.escape(self.alias), name))
        require(
            receipt["path"] == "/mnt/user-data/uploads/" + name
            and type(receipt["size"]) is int
            and receipt["size"] == len(self.raw)
            and receipt["sha256"] == self.digest
        )
        self.path = receipt["path"]


@dataclass
class Batch:
    id: str
    owner: str
    request: str
    signature: str
    sources: tuple[Source, ...]
    reserved: int
    deadline: float
    state: str = "open"
    digest: str = ""

    @property
    def selected(self):
        return tuple(t.id for source in self.sources for t in source.targets if t.primary)

    def find(self, path):
        return next((s for s in self.sources if s.path and s.path == path), None)

    def window(self, request):
        args = reader_args(request)
        source = self.find(args.get("path")) if args else None
        if source and source.index:
            # The reader can still report a changed revision outside the original file.
            return source, Window.parse(args, source.index.lines)
        return None

    def seal(self):
        for source in self.sources:
            source.seal()
        require(sum(len(s.targets) for s in self.sources) <= MAX_TARGETS, "Too many selected passages")
        payload = json.dumps([POLICY, [s.manifest() for s in self.sources]], sort_keys=True).encode()
        self.digest = hashlib.sha256(payload).hexdigest()

    def clear(self):
        for source in self.sources:
            source.index = None
            source.raw = bytearray()
        self.state = "closed"

    def prompt(self):
        lines = []
        for source in self.sources:
            # Do not quote client values, filenames or previously hidden text in the prompt.
            numbers = sorted({t.span.line for t in source.targets})
            lines.append(f"{source.path} (lines {', '.join(map(str, numbers))})")
        return "Selected synthetic uploads. Read the original files and their headers:\n" + "\n".join(lines)


class Uploads:
    """Mutations run on the service loop. Indexing runs off-loop while the batch is frozen."""

    def __init__(self):
        self.batches: dict[str, Batch] = {}
        self.indexing = set()

    def release(self, batch):
        if batch.state == "indexing":
            # The off-loop worker still owns the buffers. Its callback releases them.
            batch.state = "abandoned"
            return
        if self.batches.get(batch.id) is batch:
            del self.batches[batch.id]
            batch.clear()

    def expire(self):
        for batch in tuple(self.batches.values()):
            if batch.state in ("open", "sealed", "reserving") and time.monotonic() >= batch.deadline:
                self.release(batch)

    def lookup(self, owner, batch_id):
        self.expire()
        batch = self.batches.get(identifier(batch_id))
        if not batch or batch.owner != owner:
            raise AgentRunError(404, "Upload unavailable")
        return batch

    def begin(self, owner, payload):
        require(set(payload) == {"request_id", "opt_in", "files"} and payload["opt_in"] is True)
        request = identifier(payload["request_id"])
        files = payload["files"]
        require(isinstance(files, list) and 1 <= len(files) <= 4)
        for spec in files:
            _validate(spec)
        signature = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
        self.expire()
        for batch in self.batches.values():
            if batch.owner == owner and batch.state != "active":
                if batch.request == request and batch.signature == signature:
                    return self._view(batch)
                raise AgentRunError(409, "Upload already pending")
        # Reserve even the worst case (a line per byte) before allocating.
        reserved = sum(f["size"] + 4 * (f["size"] // STRIDE + 1) for f in files)
        if len(self.batches) >= MAX_BATCHES or sum(b.reserved for b in self.batches.values()) + reserved > CAPACITY:
            raise AgentRunError(429, "Upload capacity reached")
        sources = []
        for i, spec in enumerate(files, 1):
            sid = uuid4().hex
            sources.append(Source(sid, f"s{i:02}-{sid}.{spec['type']}", spec, bytearray(spec["size"])))
        batch = Batch(uuid4().hex, owner, request, signature, tuple(sources), reserved, time.monotonic() + TTL)
        self.batches[batch.id] = batch
        return self._view(batch)

    @staticmethod
    def _view(batch):
        return {
            "batch_id": batch.id,
            "source_ids": [s.id for s in batch.sources],
            "chunk_size": CHUNK,
            "expires_in": max(0, int(batch.deadline - time.monotonic())),
        }

    def append(self, owner, payload):
        require(set(payload) == {"batch_id", "source_id", "index", "data"})
        batch = self.lookup(owner, payload["batch_id"])
        require(batch.state == "open")
        source = next((s for s in batch.sources if s.id == payload["source_id"]), None)
        seq = payload["index"]
        require(source and type(seq) is int and 0 <= seq < MAX_FILE // CHUNK)
        data = payload["data"]
        require(isinstance(data, str) and 0 < len(data) <= 4 * ((CHUNK + 2) // 3))
        block = base64.b64decode(data, validate=True)
        start = seq * CHUNK
        require(start <= source.written and len(block) == min(CHUNK, len(source.raw) - start) and block)
        if start == source.written:
            source.raw[start : start + len(block)] = block
            source.written += len(block)
        elif source.raw[start : start + len(block)] != block:
            raise AgentRunError(409, "Chunk conflict")
        return {"next_index": (source.written + CHUNK - 1) // CHUNK}

    async def seal(self, owner, payload):
        require(set(payload) == {"batch_id"})
        batch = self.lookup(owner, payload["batch_id"])
        if batch.state == "open":
            batch.state = "indexing"

            async def build():
                try:
                    await asyncio.to_thread(batch.seal)
                    require(time.monotonic() < batch.deadline and batch.state == "indexing")
                    batch.state = "sealed"
                finally:
                    if batch.state != "sealed":
                        batch.state = "failed"
                        self.release(batch)

            job = asyncio.create_task(build())
            self.indexing.add(job)
            job.add_done_callback(self.indexing.discard)
            try:
                await asyncio.shield(job)
            except asyncio.CancelledError:
                self.release(batch)
                job.add_done_callback(lambda done: None if done.cancelled() else done.exception())
                raise
        require(batch.state == "sealed")
        return {"batch_id": batch.id, "manifest_digest": batch.digest, "sources": [s.manifest() for s in batch.sources]}

    def discard(self, owner, payload):
        require(set(payload) == {"batch_id"})
        batch = self.lookup(owner, payload["batch_id"])
        require(batch.state in ("open", "indexing", "sealed"))
        self.release(batch)
        return {"discarded": True}
