"""Freelist volume builder and sample volume generator.

A sample volume: four page names share a single 64 MiB body through a chain
of hard links.  Plain ustar, no compression, ordinary writer output.
"""

import os
import sys

BLOCK = 512

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tarvol  # noqa: E402


def header(name, size, typeflag=b"0", linkname=b"", mode=0o644, mtime=0):
    prefix = b""
    base = name
    if len(name) > 100:
        cut = len(name) - 101
        while cut > 0 and not (name[cut:cut + 1] == b"/"
                               and len(name[cut + 1:]) <= 100):
            cut -= 1
        if cut <= 0:
            raise ValueError("name too long for ustar: %r" % name)
        prefix, base = name[:cut], name[cut + 1:]
    parts = [
        base.ljust(100, b"\0"),
        ("%07o\0" % (mode & 0o7777)).encode(),
        b"0000000\0",
        b"0000000\0",
        ("%011o\0" % size).encode(),
        ("%011o\0" % mtime).encode(),
        b"        ",
        typeflag,
        linkname.ljust(100, b"\0"),
        b"ustar\x0000",
        b"archive".ljust(32, b"\0"),
        b"archive".ljust(32, b"\0"),
        b"0000000\0",
        b"0000000\0",
        prefix.ljust(155, b"\0"),
        b"\0" * 12,
    ]
    buf = b"".join(parts)
    assert len(buf) == BLOCK, len(buf)
    chk = sum(buf[:148]) + sum(buf[156:]) + 8 * 0x20
    return buf[:148] + ("%06o\0 " % chk).encode() + buf[156:]


def build_sample(path, body_bytes=64 * 1024 * 1024, chunk=1 << 20):
    """Write a ustar volume where four page names share one 64 MiB body.

    Order intentionally exercises every link shape the converter must
    handle:

      page-01.tif   regular file, owns the body
      page-02.tif   hard link  -> page-03.tif  (forward link)
      page-03.tif   regular file, owns the body  ... no:
    """
    with open(path, "wb") as f:
        # page-01: a hard link that points forward, through another link,
        # to the body stored under page-04.
        f.write(header(b"page-01.tif", 0, b"1", b"page-02.tif"))
        # page-02: link to the regular member carrying the payload.
        f.write(header(b"page-02.tif", 0, b"1", b"page-04.tif"))
        # page-03: link to the same regular member.
        f.write(header(b"page-03.tif", 0, b"1", b"page-04.tif"))
        # page-04: the only regular file; the 64 MiB body lives here.
        f.write(header(b"page-04.tif", body_bytes))
        written = 0
        chunk_bytes = bytes(range(256)) * (chunk // 256)
        while written < body_bytes:
            n = min(chunk, body_bytes - written)
            f.write(chunk_bytes[:n])
            written += n
        pad = (-body_bytes) % BLOCK
        if pad:
            f.write(b"\0" * pad)
        f.write(b"\0" * 2 * BLOCK)
        total = f.tell()
        tail = (-total) % tarvol.RECORD
        if tail:
            f.write(b"\0" * tail)
    return os.path.getsize(path)


if __name__ == "__main__":
    out = sys.argv[1] if len(sys.argv) > 1 else "sample-shared-pages.tar"
    size = build_sample(out)
    print(out, size)
