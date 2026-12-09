"""Byte-exact USTAR parsing and rewriting with bounded memory.

Input volumes contain only regular files (type '0'/NUL) and hard links
(type '1').  Every page name becomes a regular file in the output; a page's
payload is the exact byte range that its link target occupies in the input.
Payloads are never held in memory and never staged: conversion seeks to the
source range and copies 1 MiB chunks, so a body shared by many pages is
rewritten with O(1) heap regardless of its size.

Names are kept as bytes so that odd-but-legal names round-trip exactly.
"""

from __future__ import annotations

import re

BLOCK = 512
RECORD = 10240  # padding granularity used at the end of the result

_FILE_TYPES = (b"0", b"\0")
_LINK_TYPE = b"1"


def disp(value):
    """Bytes -> safe display string."""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return "" if value is None else str(value)


class TarError(Exception):
    """A volume was rejected. code/member/offset drive UI and API output."""

    def __init__(self, code, message, member=None, offset=None, detail=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.member = member          # bytes or str
        self.offset = offset          # byte offset into the input volume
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

        out = {
            "code": self.code,
            "message": self.message,
            "member": clean(self.member),
            "offset": self.offset,
            "detail": clean(dict(self.detail)),
        }
        return out


class Entry:
    __slots__ = (
        "index", "name", "type", "size", "linkname", "header_offset",
        "data_offset", "mode", "uid", "gid", "mtime", "uname", "gname",
    )

    def __init__(self):
        self.index = -1
        self.name = b""
        self.type = b"0"
        self.size = 0
        self.linkname = b""
        self.header_offset = 0
        self.data_offset = 0
        self.mode = 0o644
        self.uid = 0
        self.gid = 0
        self.mtime = 0
        self.uname = b""
        self.gname = b""

    @property
    def is_file(self):
        return self.type in _FILE_TYPES

    @property
    def is_hardlink(self):
        return self.type == _LINK_TYPE


class Scan:
    """Header walk result; payloads were skipped via seek, not read."""

    def __init__(self, size):
        self.size = size
        self.entries = []      # all entries, in archive order
        self.pages = []        # regular files and hard links
        self.name_counts = {}
        self.duplicates = []   # dicts with name/first_offset/duplicate_offset
        self.errors = []       # TarError list from the header walk
        self.trailer = False   # saw a zero block terminating the archive

    @property
    def clean(self):
        return not self.errors and not self.duplicates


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
    """Parse one header block; returns Entry or None for a zero block."""
    if len(block) < BLOCK:
        raise TarError("truncated", "header block is truncated")
    if block.count(b"\0") == BLOCK:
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
    e.mode, _ = _nti(block[100:108])
    e.uid, _ = _nti(block[108:116])
    e.gid, _ = _nti(block[116:124])
    e.size, size_ok = _nti(block[124:136])
    e.mtime, _ = _nti(block[136:148])
    e.type = block[156:157]
    e.linkname = _nts(block[157:257])
    e.uname = _nts(block[265:297])
    e.gname = _nts(block[297:329])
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
    e.data_offset = None  # set by scan
    return e


def scan(file_obj, size, limit_pages=None, max_errors=64):
    """Walk all headers, validating checksums, names and truncation.

    Results are expandable: every page is resolved so problems are reported
    per member (name + byte offset) rather than stopping at the first.
    """
    sc = Scan(size)
    pos = 0
    index = 0
    while True:
        if pos >= size:
            sc.errors.append(TarError(
                "truncated",
                "archive ends without an end-of-archive record",
                offset=pos))
            break
        if pos + BLOCK > size:
            sc.errors.append(TarError(
                "truncated",
                "archive ends in the middle of a member header",
                offset=pos,
                detail={"needed": BLOCK, "available": size - pos}))
            break
        file_obj.seek(pos)
        block = file_obj.read(BLOCK)
        if len(block) != BLOCK:
            sc.errors.append(TarError(
                "truncated", "short read of header block", offset=pos))
            break
        if block.count(b"\0") == BLOCK:
            sc.trailer = True
            rest = size - pos
            cur = pos
            while cur < size:
                file_obj.seek(cur)
                chunk = file_obj.read(min(1 << 20, size - cur))
                if not chunk:
                    break
                if chunk.strip(b"\0"):
                    sc.errors.append(TarError(
                        "trailing",
                        "nonzero bytes after the end-of-archive record",
                        offset=pos))
                    break
                cur += len(chunk)
            break
        try:
            e = read_header(block)
        except TarError as err:
            err.offset = pos
            if err.member is None:
                err.member = _nts(block[0:100]) or None
            sc.errors.append(err)
            break
        if e is None:
            break
        e.index = index
        index += 1
        e.header_offset = pos
        e.data_offset = pos + BLOCK
        if e.is_file or e.is_hardlink:
            if not e.name:
                sc.errors.append(TarError(
                    "name", "member has an empty page name", offset=pos))
                break
            sc.pages.append(e)
            sc.name_counts.setdefault(e.name, []).append(e)
            if limit_pages is not None and len(sc.pages) > limit_pages:
                sc.errors.append(TarError(
                    "too-many-pages",
                    "volume has more pages than the service will convert",
                    offset=pos, detail={"limit": limit_pages}))
                break
        else:
            # A name-only member (directory, device, ...) is not a page, but
            # the volume contract is "only regular files and hard links".
            if len(sc.errors) < max_errors:
                sc.errors.append(TarError(
                    "unsupported-type",
                    "member is neither a regular file nor a hard link",
                    member=e.name or None, offset=pos,
                    detail={"type": bytes(e.type).decode("latin-1")}))
        if e.is_file and pos + BLOCK + e.size > size:
            sc.errors.append(TarError(
                "truncated",
                "regular file payload is cut off",
                member=e.name, offset=pos,
                detail={"data_offset": e.data_offset,
                        "declared_size": e.size,
                        "available": max(0, size - e.data_offset)}))
            break
        nxt = e.data_offset + e.size
        pos = (nxt + BLOCK - 1) // BLOCK * BLOCK

    for name, occ in sc.name_counts.items():
        if len(occ) > 1:
            sc.duplicates.append({
                "name": name,
                "first_offset": occ[0].header_offset,
                "duplicate_offset": occ[1].header_offset,
                "count": len(occ),
            })
    return sc


def duplicate_errors(sc):
    out = []
    for d in sc.duplicates:
        out.append(TarError(
            "duplicate",
            "page name occurs more than once",
            member=d["name"], offset=d["duplicate_offset"],
            detail={"first_offset": d["first_offset"], "count": d["count"]}))
    return out


def resolve(sc):
    """Resolve every page to a source byte range.

    Links may point at entries that come later in the archive and through
    any number of other links. Returns (order, sources, problems) where
    sources maps page name -> (offset, size, source_name, hops).
    """
    by_name = {}
    for e in sc.pages:
        by_name.setdefault(e.name, e)
    sources = {}
    problems = []
    for name, e in by_name.items():
        if e.is_file:
            sources[name] = (e.data_offset, e.size, name, 0)
    for name, e in by_name.items():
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
            chain.append(target.name)
            seen.add(target.name)
            if target.is_file:
                sources[e.name] = (
                    target.data_offset, target.size, target.name, len(chain))
                break
            cur = target
    order = [e.name for e in sc.pages]
    return order, sources, problems


def layout(sc, order, sources):
    """(name, entry, source-tuple) for each output page."""
    first = {}
    for e in sc.pages:
        first.setdefault(e.name, e)
    return [(n, first[n], sources[n]) for n in order]


def output_size(lay):
    total = 0
    for _, _, src in lay:
        total += BLOCK + ((src[1] + BLOCK - 1) // BLOCK * BLOCK)
    total += 2 * BLOCK
    return (total + RECORD - 1) // RECORD * RECORD


def _oct(n, digits):
    if n < 0 or n >= 8 ** (digits - 1):
        raise TarError("field-overflow",
                       "value does not fit a ustar numeric field",
                       detail={"value": n, "field": digits})
    return ("%0*o" % (digits - 1, n)).encode("ascii") + b"\0"


def _split_name(name):
    """Return (prefix, base) legal for a ustar header, splitting at the
    rightmost slash that keeps both fields within their length limits."""
    if len(name) <= 100:
        return b"", name
    for cut in range(len(name) - 1, 0, -1):
        if name[cut:cut + 1] != b"/":
            continue
        if cut <= 155 and len(name) - cut - 1 <= 100:
            return name[:cut], name[cut + 1:]
    raise TarError("name-too-long",
                   "page name does not fit in a ustar header",
                   member=name, detail={"length": len(name)})


def build_header(name, size, mode=0o644, mtime=0, uid=0, gid=0,
                 uname=b"", gname=b""):
    prefix, base = _split_name(name)
    if len(base) > 100 or len(prefix) > 155:
        raise TarError("name-too-long", "page name does not fit ustar")
    parts = [
        base.ljust(100, b"\0"),
        _oct(mode & 0o7777, 8),
        _oct(uid, 8),
        _oct(gid, 8),
        _oct(size, 12),
        _oct(mtime, 12),
        b"        ",
        b"0",
        b"\0" * 100,               # no link name: this page is a plain file
        b"ustar\x0000",
        uname[:32].ljust(32, b"\0"),
        gname[:32].ljust(32, b"\0"),
        _oct(0, 8),
        _oct(0, 8),
        prefix.ljust(155, b"\0"),
        b"\0" * 12,
    ]
    buf = b"".join(parts)
    if len(buf) != BLOCK:
        raise AssertionError("header assembly error")
    chk = sum(buf[:148]) + sum(buf[156:]) + 8 * 0x20
    return buf[:148] + ("%06o\0 " % chk).encode("ascii") + buf[156:]


def build(src, out, lay, chunk=1 << 20):
    """Stream the converted volume to out. Returns bytes written."""
    written = 0
    buf = bytearray(min(chunk, 1 << 20))
    view = memoryview(buf)
    for name, entry, src_range in lay:
        off, nbytes = src_range[0], src_range[1]
        out.write(build_header(
            name, nbytes,
            mode=entry.mode or 0o644,
            mtime=entry.mtime,
            uid=entry.uid,
            gid=entry.gid,
            uname=entry.uname,
            gname=entry.gname,
        ))
        written += BLOCK
        src.seek(off)
        left = nbytes
        while left:
            n = src.readinto(view[:left] if left < len(buf) else buf)
            if not n:
                raise TarError("truncated",
                               "source payload disappeared during conversion",
                               member=name, offset=off)
            out.write(view[:n])
            left -= n
            written += n
        pad = (-nbytes) % BLOCK
        if pad:
            out.write(b"\0" * pad)
            written += pad
    out.write(b"\0" * (2 * BLOCK))
    written += 2 * BLOCK
    tail = (-written) % RECORD
    if tail:
        out.write(b"\0" * tail)
        written += tail
    return written
