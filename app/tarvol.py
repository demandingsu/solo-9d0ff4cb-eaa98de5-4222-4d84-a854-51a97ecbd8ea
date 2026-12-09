"""Scan a concatenated USTAR handover image into its volumes.

The scanning station joins several handover volumes into one image.  Every
volume is 512-byte aligned, holds only regular files and hard links, and
ends with two consecutive 512-byte zero blocks.  Extra zero blocks between
volumes are padding: they stay in the image and belong to no volume.

The scanner walks 512-byte headers and seeks over payloads, so a 64 MiB
body costs no heap.  A volume whose walk reaches its double-zero marker has
a confirmed boundary and is never re-split, even when a payload embeds a
complete TAR.  A header that fails checksum or format validation makes the
boundary undeterminable: the scanner records the bad header offset, then
probes later 512-aligned offsets for candidate volumes — ranges that parse
cleanly, end at a double-zero marker, and pass validation on their own.
Candidates may overlap; each is reported with its exact byte range.

Hard links are resolved against the entries of a single volume only.

Names are kept as bytes so odd-but-legal names round-trip exactly.
"""

from __future__ import annotations

import re

BLOCK = 512
ZERO = b"\0" * BLOCK

_FILE_TYPES = (b"0", b"\0")
_LINK_TYPE = b"1"

# Candidate search bounds: total block reads across all probes, and the
# number of candidates reported.  The budget keeps a pathological image
# (megabytes of header-looking blocks after a bad header) from scanning
# quadratically forever; real images finish far below it.
PROBE_BUDGET = 2_000_000
MAX_CANDIDATES = 128
MAX_PROBLEMS = 32
KEEP_NAMES = 8


def disp(value):
    """Bytes -> safe display string."""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return "" if value is None else str(value)


class TarError(Exception):
    """A scan problem.  code/member/offset drive UI and API output."""

    def __init__(self, code, message, member=None, offset=None, detail=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.member = member          # bytes or str
        self.offset = offset          # byte offset into the image
        self.detail = detail or {}

    def report(self):
        def clean(value):
            if isinstance(value, bytes):
                return disp(value)
            if isinstance(value, (list, tuple)):
                return [clean(v) for v in value]
            if isinstance(value, dict):
                return {str(k): clean(v) for k, v in value.items()}
            return value

        return {
            "code": self.code,
            "message": self.message,
            "member": clean(self.member),
            "offset": self.offset,
            "detail": clean(dict(self.detail)),
        }


class Entry:
    __slots__ = ("name", "type", "size", "linkname",
                 "header_offset", "data_offset")

    def __init__(self):
        self.name = b""
        self.type = b"0"
        self.size = 0
        self.linkname = b""
        self.header_offset = 0
        self.data_offset = 0

    @property
    def is_file(self):
        return self.type in _FILE_TYPES

    @property
    def is_hardlink(self):
        return self.type == _LINK_TYPE


class Walk:
    """Result of walking one volume from a start offset.

    ``end`` is the offset just past the volume (its double-zero marker
    included) when the boundary is confirmed, else None.  ``bad`` is the
    TarError that made the boundary undeterminable, else None.  ``problems``
    holds defects that do not hide the boundary (bad terminator shape,
    unsupported member types, ...).
    """

    __slots__ = ("entries", "end", "bad", "problems")

    def __init__(self, entries, end, bad, problems):
        self.entries = entries
        self.end = end
        self.bad = bad
        self.problems = problems


class Volume:
    """A confirmed volume: boundary known, validation verdict attached."""

    __slots__ = ("index", "start", "end", "entry_count", "names", "problems")

    def __init__(self, index, start, end, entry_count, names, problems):
        self.index = index
        self.start = start
        self.end = end
        self.entry_count = entry_count
        self.names = names            # first KEEP_NAMES member names
        self.problems = problems      # TarError list, capped

    @property
    def intact(self):
        return not self.problems


class Candidate:
    """A volume-shaped byte range found after a bad header."""

    __slots__ = ("start", "end", "entry_count", "names")

    def __init__(self, start, end, entry_count, names):
        self.start = start
        self.end = end
        self.entry_count = entry_count
        self.names = names


class ImageScan:
    __slots__ = ("size", "volumes", "bad", "bad_context", "candidates",
                 "search_truncated", "padding_bytes")

    def __init__(self, size, volumes, bad, bad_context, candidates,
                 search_truncated, padding_bytes):
        self.size = size
        self.volumes = volumes
        self.bad = bad                # TarError at the bad header, or None
        self.bad_context = bad_context  # dict or None
        self.candidates = candidates
        self.search_truncated = search_truncated
        self.padding_bytes = padding_bytes


def _nts(buf):
    return buf.split(b"\0", 1)[0]


def _nti(buf):
    """Parse a tar numeric field. Returns (value, well_formed)."""
    raw = buf.strip(b"\0 ")
    if not raw:
        return 0, True
    if raw[0:1] == b"\x80":  # GNU base-256 positive
        n = 0
        for b in raw[1:]:
            n = (n << 8) | b
        return n, True
    if raw[0:1] == b"\xff":
        return 0, True
    if re.fullmatch(rb"[0-7]+", raw):
        return int(raw, 8), True
    m = re.match(rb"[0-7]*", raw)
    if m and m.group(0):
        return int(m.group(0), 8), False
    return 0, False


def _checksums(block):
    unsigned = sum(block[:148]) + sum(block[156:]) + 8 * 0x20
    signed = sum(b - 256 if b > 127 else b for b in block[:148] + block[156:])
    signed += 8 * 0x20
    return unsigned, signed


def read_header(block):
    """Parse one header block; returns Entry, or None for a zero block.

    Any TarError raised here means the header cannot be trusted — the
    payload length is unknowable, so the volume boundary is lost.
    """
    if len(block) < BLOCK:
        raise TarError("truncated", "header block is truncated")
    if block == ZERO:
        return None
    raw_chk = block[148:156]
    stored, ok = _nti(raw_chk)
    if not ok:
        raise TarError("checksum", "header checksum field is malformed")
    if stored not in _checksums(block):
        raise TarError("checksum",
                       "header checksum does not match the header bytes",
                       detail={"stored": stored,
                               "computed_unsigned": _checksums(block)[0]})
    e = Entry()
    e.name = _nts(block[0:100])
    e.size, size_ok = _nti(block[124:136])
    e.type = block[156:157]
    e.linkname = _nts(block[157:257])
    prefix = _nts(block[345:500])
    magic = block[257:262]
    if magic != b"ustar":
        raise TarError("format",
                       "header is not POSIX ustar (bad magic)",
                       detail={"magic": bytes(block[257:265])})
    if prefix and not e.is_hardlink:
        e.name = prefix + b"/" + e.name
    if not size_ok:
        raise TarError("size", "size field is malformed", member=e.name)
    if e.is_hardlink:
        e.size = 0
    return e


class _Budget:
    __slots__ = ("left",)

    def __init__(self, n):
        self.left = n

    def take(self):
        self.left -= 1
        if self.left < 0:
            raise BudgetExhausted()


class BudgetExhausted(Exception):
    """The candidate probe spent its whole read budget."""


def walk_volume(f, size, start, budget=None, max_problems=MAX_PROBLEMS):
    """Walk one volume from ``start``; see Walk for the result contract.

    Payloads are skipped with seek, never read.  ``budget`` (a _Budget)
    bounds block reads when this walk is one of many candidate probes.
    """
    entries = []
    problems = []
    pos = start
    while True:
        if budget is not None:
            budget.take()
        if pos + BLOCK > size:
            return Walk(entries, None, TarError(
                "truncated",
                "image ends inside a volume: no end-of-volume marker",
                offset=pos, detail={"available": max(0, size - pos)}),
                problems)
        f.seek(pos)
        block = f.read(BLOCK)
        if len(block) != BLOCK:
            return Walk(entries, None, TarError(
                "truncated", "short read of header block", offset=pos),
                problems)
        if block == ZERO:
            # The end-of-volume marker is two consecutive zero blocks.
            if pos + 2 * BLOCK <= size:
                if budget is not None:
                    budget.take()
                f.seek(pos + BLOCK)
                if f.read(BLOCK) == ZERO:
                    return Walk(entries, pos + 2 * BLOCK, None, problems)
                if len(problems) < max_problems:
                    problems.append(TarError(
                        "terminator",
                        "a single zero block sits where the two-block "
                        "end-of-volume marker should be",
                        offset=pos))
                return Walk(entries, pos + BLOCK, None, problems)
            if len(problems) < max_problems:
                problems.append(TarError(
                    "truncated",
                    "image ends after a single zero block; "
                    "the marker needs two",
                    offset=pos))
            return Walk(entries, size, None, problems)
        try:
            e = read_header(block)
        except TarError as err:
            err.offset = pos
            if err.member is None:
                err.member = _nts(block[0:100]) or None
            return Walk(entries, None, err, problems)
        if e is None:  # zero block handled above; unreachable
            raise AssertionError("zero block slipped past the walk")
        e.header_offset = pos
        e.data_offset = pos + BLOCK
        entries.append(e)
        if len(problems) < max_problems:
            if not (e.is_file or e.is_hardlink):
                problems.append(TarError(
                    "unsupported-type",
                    "member is neither a regular file nor a hard link",
                    member=e.name or None, offset=pos,
                    detail={"type": bytes(e.type).decode("latin-1")}))
            elif not e.name:
                problems.append(TarError(
                    "name", "member has an empty name", offset=pos))
        if e.is_file and e.data_offset + e.size > size:
            return Walk(entries, None, TarError(
                "truncated",
                "regular file payload runs past the end of the image",
                member=e.name, offset=pos,
                detail={"data_offset": e.data_offset,
                        "declared_size": e.size,
                        "available": max(0, size - e.data_offset)}),
                problems)
        nxt = e.data_offset + e.size
        pos = (nxt + BLOCK - 1) // BLOCK * BLOCK


def validate_volume(entries, max_problems=MAX_PROBLEMS):
    """Check one volume's entries: duplicate names, and hard links that
    resolve to a regular file of the SAME volume (chains allowed)."""
    problems = []
    by_name = {}
    for e in entries:
        if not e.name:
            continue  # empty name already reported by the walk
        first = by_name.get(e.name)
        if first is not None:
            if len(problems) < max_problems:
                problems.append(TarError(
                    "duplicate",
                    "member name occurs more than once in this volume",
                    member=e.name, offset=e.header_offset,
                    detail={"first_offset": first.header_offset}))
        else:
            by_name[e.name] = e
    for e in entries:
        if len(problems) >= max_problems:
            break
        if not e.is_hardlink:
            continue
        chain = [e.name]
        seen = {e.name}
        cur = e
        while True:
            target = by_name.get(cur.linkname)
            if target is None:
                problems.append(TarError(
                    "dangling",
                    "hard link target does not exist in this volume",
                    member=e.name, offset=e.header_offset,
                    detail={"target": cur.linkname, "chain": chain}))
                break
            if target.name in seen:
                problems.append(TarError(
                    "cycle",
                    "hard link chain loops back to an earlier member",
                    member=e.name, offset=e.header_offset,
                    detail={"chain": chain + [target.name]}))
                break
            if target.is_file:
                break
            chain.append(target.name)
            seen.add(target.name)
            cur = target
    return problems


def _preview(entries):
    return [e.name for e in entries[:KEEP_NAMES]]


def find_candidates(f, size, bad_offset, max_candidates=MAX_CANDIDATES,
                    budget=PROBE_BUDGET):
    """Probe 512-aligned offsets after a bad header for volume-shaped
    ranges that parse cleanly, end at a double-zero marker, and validate
    on their own.  Returns (candidates, search_truncated)."""
    cands = []
    truncated = False
    bud = _Budget(budget)
    pos = bad_offset + BLOCK
    try:
        while pos + 2 * BLOCK <= size and len(cands) < max_candidates:
            bud.take()
            f.seek(pos)
            block = f.read(BLOCK)
            if block == ZERO:
                pos += BLOCK
                continue
            try:
                first = read_header(block)
            except TarError:
                pos += BLOCK
                continue
            if first is None or not (first.is_file or first.is_hardlink):
                pos += BLOCK
                continue
            walk = walk_volume(f, size, pos, budget=bud)
            if walk.bad is None and walk.end is not None \
                    and walk.entries and not walk.problems \
                    and not validate_volume(walk.entries):
                cands.append(Candidate(pos, walk.end, len(walk.entries),
                                       _preview(walk.entries)))
            pos += BLOCK
    except BudgetExhausted:
        truncated = True
    return cands, truncated


def scan_image(f, size):
    """Scan the whole image.  ``f`` must be a binary file object opened
    unbuffered (or at least seekable); only 512-byte blocks are read.

    Confirmed volumes keep their exact [start, end) ranges; zero padding
    between volumes belongs to no volume.  After a bad header the main
    walk stops and the rest of the image is reported as candidates.
    """
    volumes = []
    pos = 0
    bad = None
    bad_context = None
    padding = 0
    while pos < size:
        f.seek(pos)
        block = f.read(min(BLOCK, size - pos))
        if len(block) < BLOCK:
            if block.strip(b"\0"):
                bad = TarError(
                    "trailing",
                    "image ends with a partial block that is not padding",
                    offset=pos, detail={"available": len(block)})
            break
        if block == ZERO:
            padding += BLOCK
            pos += BLOCK
            continue
        walk = walk_volume(f, size, pos)
        if walk.bad is not None:
            bad = walk.bad
            if walk.entries:
                bad_context = {"volume_start": pos,
                               "entries_before": len(walk.entries)}
            break
        problems = walk.problems + validate_volume(walk.entries)
        volumes.append(Volume(len(volumes), pos, walk.end,
                              len(walk.entries), _preview(walk.entries),
                              problems[:MAX_PROBLEMS]))
        pos = walk.end
    candidates = []
    search_truncated = False
    if bad is not None:
        candidates, search_truncated = find_candidates(f, size, bad.offset)
    return ImageScan(size, volumes, bad, bad_context, candidates,
                     search_truncated, padding)
