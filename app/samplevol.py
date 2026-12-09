"""Sample handover-image generator.

Builds an image the way the scanning station does: several uncompressed
USTAR volumes stitched together, each 512-byte aligned, each ending with
exactly two 512-byte zero blocks.  The sample exercises every rule of the
splitter:

  volume 0   two small manifest files
  (six extra zero blocks of padding — they stay in the image, in no volume)
  volume 1   four page names sharing one big body through hard links
             (forward links and a two-hop chain, resolved inside the volume)
  volume 2   a regular file whose payload is itself a complete TAR, plus a
             hard link to it — the scanner must not split the inner TAR

    python3 -m app.samplevol [OUT.tar] [BODY_BYTES]
"""

import os
import sys

BLOCK = 512

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def header(name, size, typeflag=b"0", linkname=b"", mode=0o644, mtime=0):
    """One ustar header block.  ``name`` may be str or bytes."""
    if isinstance(name, str):
        name = name.encode()
    if isinstance(linkname, str):
        linkname = linkname.encode()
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
        b"station".ljust(32, b"\0"),
        b"station".ljust(32, b"\0"),
        b"0000000\0",
        b"0000000\0",
        prefix.ljust(155, b"\0"),
        b"\0" * 12,
    ]
    buf = b"".join(parts)
    assert len(buf) == BLOCK, len(buf)
    chk = sum(buf[:148]) + sum(buf[156:]) + 8 * 0x20
    return buf[:148] + ("%06o\0 " % chk).encode() + buf[156:]


def write_member(f, name, data):
    """Write one regular-file member (header + padded payload)."""
    f.write(header(name, len(data)))
    f.write(data)
    pad = (-len(data)) % BLOCK
    if pad:
        f.write(b"\0" * pad)


def write_link(f, name, target):
    f.write(header(name, 0, b"1", target))


def write_terminator(f):
    f.write(b"\0" * 2 * BLOCK)


def inner_tar_bytes():
    """A small complete TAR, used as an ordinary file payload in volume 2."""
    a = b"inner page A: the quick brown fox\n" * 4
    b = b"inner page B: jumps over the lazy dog\n" * 3
    out = bytearray()
    out += header(b"inner/page-a.txt", len(a))
    out += a
    out += b"\0" * ((-len(a)) % BLOCK)
    out += header(b"inner/page-b.txt", len(b))
    out += b
    out += b"\0" * ((-len(b)) % BLOCK)
    out += b"\0" * 2 * BLOCK
    return bytes(out)


def build_sample(path, body_bytes=8 * 1024 * 1024, chunk=1 << 20):
    """Write the three-volume sample image; returns the image size."""
    with open(path, "wb") as f:
        # ---- volume 0: handover manifest
        write_member(f, b"manifest/index.txt",
                     b"handover 2026-12-09: volumes 0..2\n")
        write_member(f, b"manifest/notes.txt",
                     b"volume 1 carries the page bodies; volume 2 a bundle\n")
        write_terminator(f)

        # ---- padding between volumes: extra zero blocks stay in the image
        f.write(b"\0" * 6 * BLOCK)

        # ---- volume 1: four page names, one shared body
        write_link(f, b"page-01.tif", b"page-02.tif")   # forward, two hops
        write_link(f, b"page-02.tif", b"page-04.tif")
        write_link(f, b"page-03.tif", b"page-04.tif")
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
        write_terminator(f)

        # ---- volume 2: an embedded TAR as an ordinary payload
        inner = inner_tar_bytes()
        write_member(f, b"bundle/inner.tar", inner)
        write_link(f, b"bundle/inner-copy.tar", b"bundle/inner.tar")
        write_terminator(f)
    return os.path.getsize(path)


if __name__ == "__main__":
    out = sys.argv[1] if len(sys.argv) > 1 else "sample/handover-image.tar"
    body = int(sys.argv[2]) if len(sys.argv) > 2 else 8 * 1024 * 1024
    size = build_sample(out, body)
    print(out, size)
