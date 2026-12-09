"""Convert a volume on the command line, for testing and batch use.

    python3 -m app.cli INPUT.tar OUTPUT.tar

Prints the byte count, page names and any problems found.  Rejections
exit nonzero and leave no output file.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import tarvol  # noqa: E402


def convert_file(in_path, out_path):
    """Return (result dict). Raises tarvol.TarError on rejected input."""
    size = os.path.getsize(in_path)
    with open(in_path, "rb") as f:
        sc = tarvol.scan(f, size)
        if not sc.clean:
            errors = list(sc.errors)
            errors.extend(tarvol.duplicate_errors(sc))
            raise Rejected(errors)
        order, sources, problems = tarvol.resolve(sc)
        if problems:
            raise Rejected(problems)
        lay = tarvol.layout(sc, order, sources)
        expected = tarvol.output_size(lay)
        with open(out_path, "wb") as out:
            written = tarvol.build(f, out, lay)
        if written != expected:
            raise tarvol.TarError(
                "internal", "output size differs from the promised size",
                detail={"expected": expected, "written": written})
    return {
        "pages": len(order),
        "names": [tarvol.disp(n) for n in order],
        "sources": {tarvol.disp(n): {
            "source": tarvol.disp(s[2]), "size": s[1], "hops": s[3],
            "offset": s[0]} for n, s in sources.items()},
        "output_bytes": written,
    }


class Rejected(Exception):
    def __init__(self, errors):
        super().__init__("; ".join(e.message for e in errors))
        self.errors = errors


def main(argv):
    if len(argv) != 3:
        sys.stderr.write(__doc__)
        return 2
    in_path, out_path = argv[1], argv[2]
    try:
        info = convert_file(in_path, out_path)
    except Rejected as exc:
        for e in exc.errors:
            r = e.report()
            print("REJECT %s member=%r offset=%s %s %s" % (
                r["code"], r["member"], r["offset"], r["message"],
                r["detail"] or ""))
        return 1
    except tarvol.TarError as exc:
        r = exc.report()
        print("REJECT %s member=%r offset=%s %s" % (
            r["code"], r["member"], r["offset"], r["message"]))
        return 1
    print("OK pages=%d bytes=%d" % (info["pages"], info["output_bytes"]))
    for n in info["names"]:
        s = info["sources"][n]
        print("  %-24s <- %s (%d bytes, %d hops, offset %d)" % (
            n, s["source"], s["size"], s["hops"], s["offset"]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
