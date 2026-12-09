"""List the volumes of a concatenated handover image on the command line.

    python3 -m app.cli IMAGE.tar
    python3 -m app.cli IMAGE.tar --extract START END OUT.tar

The listing prints each confirmed volume's byte range and state, the bad
header offset when a boundary cannot be determined, and every candidate
range found after it.  --extract copies the original bytes of one range.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import tarvol  # noqa: E402

CHUNK = 1 << 20


def list_image(path):
    size = os.path.getsize(path)
    with open(path, "rb", buffering=0) as f:
        scan = tarvol.scan_image(f, size)
    print("image: %s (%d bytes)" % (path, size))
    for v in scan.volumes:
        state = "intact" if v.intact else "DEFECTIVE"
        print("volume #%d  [%d, %d)  %d bytes  %d entries  %s"
              % (v.index, v.start, v.end, v.end - v.start,
                 v.entry_count, state))
        for p in v.problems:
            r = p.report()
            print("    %s member=%r offset=%s %s"
                  % (r["code"], r["member"], r["offset"], r["message"]))
    if scan.bad is not None:
        r = scan.bad.report()
        ctx = ""
        if scan.bad_context:
            ctx = " (volume started at %d, %d entries read before it)" % (
                scan.bad_context["volume_start"],
                scan.bad_context["entries_before"])
        print("bad header at %d: %s %s%s"
              % (r["offset"], r["code"], r["message"], ctx))
        for i, c in enumerate(scan.candidates):
            print("candidate #%d  [%d, %d)  %d bytes  %d entries"
                  % (i, c.start, c.end, c.end - c.start, c.entry_count))
        if not scan.candidates:
            print("no candidates pass validation after the bad header")
        if scan.search_truncated:
            print("candidate search ran out of its work budget; "
                  "the list may be incomplete")
    return 1 if scan.bad is not None else 0


def extract_range(path, start, end, out_path):
    size = os.path.getsize(path)
    if not (0 <= start < end <= size):
        sys.stderr.write("range [%d, %d) is outside the image (%d bytes)\n"
                         % (start, end, size))
        return 2
    with open(path, "rb", buffering=0) as src, \
            open(out_path, "wb", buffering=0) as out:
        src.seek(start)
        left = end - start
        while left > 0:
            data = src.read(min(CHUNK, left))
            if not data:
                break
            out.write(data)
            left -= len(data)
    print("wrote %s (%d bytes)" % (out_path, end - start))
    return 0


def main(argv):
    if len(argv) == 2 and os.path.exists(argv[1]):
        return list_image(argv[1])
    if len(argv) == 6 and argv[2] == "--extract":
        return extract_range(argv[1], int(argv[3]), int(argv[4]), argv[5])
    sys.stderr.write(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
