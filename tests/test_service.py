"""HTTP-level tests: upload an image, list volumes, download ranges, memory.

Run with:  python3 -m unittest discover -s tests -v
"""

import hashlib
import http.client
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from app import samplevol, tarvol  # noqa: E402

BLOCK = 512


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _vmhwm(pid):
    try:
        with open("/proc/%d/status" % pid) as f:
            for line in f:
                if line.startswith("VmHWM:"):
                    return int(line.split()[1])
    except OSError:
        return None
    return None


class Server:
    def __init__(self, tmp_root):
        self.port = _free_port()
        self.tmp_root = tmp_root
        env = dict(os.environ, PORT=str(self.port),
                   TMP_DIR=os.path.join(tmp_root, "work"),
                   MAX_UPLOAD_BYTES=str(1024 * 1024 * 1024))
        os.makedirs(env["TMP_DIR"], exist_ok=True)
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "app.server"], cwd=ROOT, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                c = http.client.HTTPConnection("127.0.0.1", self.port,
                                              timeout=1)
                c.request("GET", "/healthz")
                if c.getresponse().read() == b"ok":
                    return
            except OSError:
                time.sleep(0.1)
        raise RuntimeError("server did not start")

    def request(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        c.request(method, path, body=body, headers=headers or {})
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, dict(r.getheaders()), data

    def upload(self, path):
        boundary = "----testboundary123"
        with open(path, "rb") as f:
            payload = f.read()
        head = ("--%s\r\nContent-Disposition: form-data; name=\"image\"; "
                "filename=\"%s\"\r\nContent-Type: application/x-tar\r\n\r\n"
                % (boundary, os.path.basename(path))).encode()
        tail = ("\r\n--%s--\r\n" % boundary).encode()
        body = head + payload + tail
        return self.request("POST", "/api/scan", body=body, headers={
            "Content-Type": "multipart/form-data; boundary=" + boundary,
            "Content-Length": str(len(body)),
        })

    def download(self, path):
        if not path.startswith("/"):
            path = "/" + path
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=120)
        c.request("GET", path)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, dict(r.getheaders()), data

    def close(self):
        self.proc.terminate()
        try:
            self.proc.wait(5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        if self.proc.stdout:
            self.proc.stdout.close()


def make_volume(entries, tail_blocks=2):
    """One volume: (name, data, typeflag, linkname) entries plus the
    two-block zero marker (tail_blocks zero blocks, default exactly two)."""
    out = io.BytesIO()
    for name, data, typ, link in entries:
        size = len(data) if typ in (b"0", b"\0") else 0
        out.write(samplevol.header(name, size, typ, link))
        if data:
            out.write(data)
            pad = (-len(data)) % BLOCK
            if pad:
                out.write(b"\0" * pad)
    out.write(b"\0" * BLOCK * tail_blocks)
    return out.getvalue()


def corrupt_header(block, flip=0xFF):
    """A 512-byte header block whose checksum no longer matches."""
    bad = bytearray(block)
    bad[0] ^= flip
    return bytes(bad)


def members_of(raw):
    with tarfile.open(fileobj=io.BytesIO(raw)) as t:
        out = []
        for m in t.getmembers():
            data = t.extractfile(m).read() if m.isreg() else None
            out.append((m.name, m.type, data))
        return out


class TestListing(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="split-test-")
        cls.server = Server(cls.tmp)

    @classmethod
    def tearDownClass(cls):
        cls.server.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _scan(self, raw, name="image.tar"):
        p = os.path.join(self.tmp, name)
        with open(p, "wb") as f:
            f.write(raw)
        status, _, body = self.server.upload(p)
        return status, json.loads(body)

    def test_ui_page_loads(self):
        status, headers, body = self.server.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["Content-Type"])
        self.assertIn("分卷台".encode("utf-8"), body)

    def test_scan_lists_volumes_with_exact_offsets(self):
        v0 = make_volume([("m/index.txt", b"idx\n", b"0", ""),
                          ("m/notes.txt", b"n" * 600, b"0", "")])
        v1 = make_volume([("p-01.tif", b"", b"1", "p-02.tif"),
                          ("p-02.tif", b"", b"1", "p-03.tif"),
                          ("p-03.tif", b"P" * 4096, b"0", "")])
        v2 = make_volume([("tail.bin", b"T" * 100, b"0", "")])
        pad1 = b"\0" * 6 * BLOCK          # extra zero blocks between volumes
        pad2 = b"\0" * 4 * BLOCK          # trailing padding at end of image
        image = v0 + pad1 + v1 + v2 + pad2

        status, info = self._scan(image, "offsets.tar")
        self.assertEqual(status, 200)
        self.assertTrue(info["ok"])
        self.assertIsNone(info["bad_header"])
        self.assertEqual(info["candidates"], [])
        self.assertEqual(info["padding_bytes"], len(pad1) + len(pad2))

        starts = [0,
                  len(v0) + len(pad1),
                  len(v0) + len(pad1) + len(v1)]
        self.assertEqual(len(info["volumes"]), 3)
        for i, vol in enumerate(info["volumes"]):
            self.assertEqual(vol["index"], i)
            self.assertEqual(vol["start"], starts[i])
            self.assertTrue(vol["intact"], vol["problems"])
            self.assertIn("download_url", vol)
        self.assertEqual(info["volumes"][0]["end"], len(v0))
        self.assertEqual(info["volumes"][1]["end"], starts[1] + len(v1))
        self.assertEqual(info["volumes"][2]["end"], starts[2] + len(v2))
        self.assertEqual(info["volumes"][0]["entries"], 2)
        self.assertEqual(info["volumes"][1]["entries"], 3)

        # Every intact volume downloads as exactly its original byte range.
        for i, vol in enumerate(info["volumes"]):
            status, headers, raw = self.server.download(vol["download_url"])
            self.assertEqual(status, 200)
            self.assertEqual(headers["Content-Type"], "application/x-tar")
            self.assertEqual(len(raw), vol["bytes"])
            self.assertEqual(raw, image[vol["start"]:vol["end"]])

        # The downloaded volume keeps hard links as hard links (original
        # bytes, not rewritten), and the bodies are intact.
        got = members_of(image[starts[1]:starts[1] + len(v1)])
        self.assertEqual([g[0] for g in got],
                         ["p-01.tif", "p-02.tif", "p-03.tif"])
        self.assertEqual(got[0][1], b"1")
        self.assertEqual(got[1][1], b"1")
        self.assertEqual(got[2][2], b"P" * 4096)

    def test_embedded_tar_is_not_split(self):
        inner = samplevol.inner_tar_bytes()
        v = make_volume([("bundle/inner.tar", inner, b"0", ""),
                         ("bundle/inner-copy.tar", b"", b"1",
                          "bundle/inner.tar")])
        status, info = self._scan(v, "embedded.tar")
        self.assertEqual(status, 200)
        # One confirmed volume; the inner TAR stays an ordinary payload.
        self.assertEqual(len(info["volumes"]), 1)
        self.assertEqual(info["volumes"][0]["entries"], 2)
        self.assertTrue(info["volumes"][0]["intact"])
        self.assertIsNone(info["bad_header"])
        self.assertEqual(info["candidates"], [])

        vol = info["volumes"][0]
        status, _, raw = self.server.download(vol["download_url"])
        self.assertEqual(raw, v)
        got = members_of(raw)
        self.assertEqual([g[0] for g in got],
                         ["bundle/inner.tar", "bundle/inner-copy.tar"])
        self.assertEqual(got[0][2], inner)
        self.assertEqual(got[1][1], b"1")

    def test_hard_links_resolve_within_one_volume_only(self):
        # volA links to a name that only exists in volB: dangling for volA.
        va = make_volume([("a-link.bin", b"", b"1", "shared.bin")])
        vb = make_volume([("shared.bin", b"shared-data", b"0", "")])
        image = va + vb
        status, info = self._scan(image, "scope.tar")
        self.assertEqual(status, 200)
        self.assertEqual(len(info["volumes"]), 2)
        va_info, vb_info = info["volumes"]
        self.assertFalse(va_info["intact"])
        self.assertEqual(va_info["problems"][0]["code"], "dangling")
        self.assertNotIn("download_url", va_info)
        self.assertTrue(vb_info["intact"])
        self.assertIn("download_url", vb_info)

        # A defective volume offers no range; guessing its token 404s.
        status, _, _ = self.server.download(
            "api/download/%s/v0" % info["image_id"])
        self.assertEqual(status, 404)
        status, _, raw = self.server.download(vb_info["download_url"])
        self.assertEqual(status, 200)
        self.assertEqual(raw, vb)

    def test_single_zero_block_terminator_is_a_defect(self):
        vs = make_volume([("s.txt", b"x", b"0", "")], tail_blocks=1)
        vn = make_volume([("n.txt", b"y", b"0", "")])
        image = vs + vn
        status, info = self._scan(image, "terminator.tar")
        self.assertEqual(status, 200)
        self.assertEqual(len(info["volumes"]), 2)
        self.assertFalse(info["volumes"][0]["intact"])
        self.assertEqual(info["volumes"][0]["problems"][0]["code"],
                         "terminator")
        self.assertEqual(info["volumes"][0]["end"], len(vs))
        self.assertTrue(info["volumes"][1]["intact"])
        self.assertEqual(info["volumes"][1]["start"], len(vs))

    def test_empty_image_is_rejected(self):
        status, info = self._scan(b"", "empty.tar")
        self.assertEqual(status, 422)
        self.assertEqual(info["error"]["code"], "empty")

    def test_sample_image_scans_clean(self):
        path = os.path.join(self.tmp, "sample-image.tar")
        size = samplevol.build_sample(path, body_bytes=1024 * 1024)
        status, _, body = self.server.upload(path)
        self.assertEqual(status, 200)
        info = json.loads(body)
        self.assertTrue(info["ok"])
        self.assertEqual(len(info["volumes"]), 3)
        self.assertIsNone(info["bad_header"])
        self.assertEqual(info["padding_bytes"], 6 * BLOCK)
        for vol in info["volumes"]:
            self.assertTrue(vol["intact"], vol["problems"])
        self.assertEqual(info["volumes"][1]["entries"], 4)
        self.assertEqual(info["volumes"][2]["entries"], 2)
        with open(path, "rb") as f:
            image = f.read()
        self.assertEqual(len(image), size)
        for vol in info["volumes"]:
            status, _, raw = self.server.download(vol["download_url"])
            self.assertEqual(status, 200)
            self.assertEqual(raw, image[vol["start"]:vol["end"]])


class TestBadHeader(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="split-bad-")
        cls.server = Server(cls.tmp)

    @classmethod
    def tearDownClass(cls):
        cls.server.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _scan(self, raw, name="image.tar"):
        p = os.path.join(self.tmp, name)
        with open(p, "wb") as f:
            f.write(raw)
        status, _, body = self.server.upload(p)
        return status, json.loads(body)

    def test_bad_header_marks_offset_and_lists_candidates(self):
        va = make_volume([("a/one.txt", b"A" * 100, b"0", "")])
        # volB's second header is corrupted; its boundary is lost.
        good_b = make_volume([("b/one.txt", b"1" * 100, b"0", ""),
                              ("b/two.txt", b"2" * 100, b"0", "")])
        bad_b = good_b[:1024] + corrupt_header(good_b[1024:1536]) \
            + good_b[1536:]
        vc = make_volume([("c/one.txt", b"C" * 100, b"0", "")])
        image = va + bad_b + vc

        status, info = self._scan(image, "bad.tar")
        self.assertEqual(status, 200)
        self.assertTrue(info["ok"])
        # Only volA is confirmed; the walk stopped at the bad header.
        self.assertEqual(len(info["volumes"]), 1)
        self.assertEqual(info["volumes"][0]["start"], 0)
        self.assertEqual(info["volumes"][0]["end"], len(va))

        bad = info["bad_header"]
        self.assertIsNotNone(bad)
        self.assertEqual(bad["code"], "checksum")
        self.assertEqual(bad["offset"], len(va) + 1024)
        self.assertEqual(bad["volume_start"], len(va))
        self.assertEqual(bad["entries_before"], 1)

        # volC, sitting after the corrupted volume and ending in a
        # double-zero block, passes validation on its own: one candidate.
        self.assertEqual(len(info["candidates"]), 1)
        cand = info["candidates"][0]
        self.assertEqual(cand["start"], len(va) + len(bad_b))
        self.assertEqual(cand["end"], len(va) + len(bad_b) + len(vc))
        self.assertFalse(cand["overlap"])

        # The candidate downloads as exactly its original bytes.
        status, headers, raw = self.server.download(cand["download_url"])
        self.assertEqual(status, 200)
        self.assertEqual(raw, vc)
        got = members_of(raw)
        self.assertEqual(got, [("c/one.txt", b"0", b"C" * 100)])

    def test_overlapping_candidates_download_exact_ranges(self):
        # A bad header, then a valid volume T1 whose payload is itself a
        # complete valid volume T2: both are candidates, and they overlap.
        bad = corrupt_header(samplevol.header(b"bad/hdr.bin", 0))
        t2 = make_volume([("inner/x.txt", b"inner-data!" * 10, b"0", "")])
        t1 = make_volume([("outer/bundle.bin", t2, b"0", "")])
        image = bad + t1

        status, info = self._scan(image, "overlap.tar")
        self.assertEqual(status, 200)
        self.assertEqual(info["volumes"], [])
        self.assertEqual(info["bad_header"]["offset"], 0)
        self.assertEqual(len(info["candidates"]), 2)

        outer, inner = info["candidates"]
        self.assertEqual(outer["start"], BLOCK)
        self.assertEqual(outer["end"], BLOCK + len(t1))
        self.assertEqual(inner["start"], 2 * BLOCK)
        self.assertEqual(inner["end"], 2 * BLOCK + len(t2))
        self.assertTrue(outer["overlap"])
        self.assertTrue(inner["overlap"])
        # inner's range sits strictly inside outer's range.
        self.assertLess(outer["start"], inner["start"])
        self.assertLess(inner["end"], outer["end"])

        # Whichever range the librarian picks, exactly those original
        # bytes come back.
        status, _, raw = self.server.download(outer["download_url"])
        self.assertEqual(status, 200)
        self.assertEqual(raw, t1)
        status, _, raw = self.server.download(inner["download_url"])
        self.assertEqual(status, 200)
        self.assertEqual(raw, t2)
        got = members_of(raw)
        self.assertEqual(got, [("inner/x.txt", b"0", b"inner-data!" * 10)])

    def test_no_candidates_when_nothing_valid_follows(self):
        va = make_volume([("a.txt", b"a", b"0", "")])
        bad = corrupt_header(samplevol.header(b"bad.bin", 0))
        junk = b"\xAA" * 4 * BLOCK
        image = va + bad + junk
        status, info = self._scan(image, "nocand.tar")
        self.assertEqual(status, 200)
        self.assertEqual(len(info["volumes"]), 1)
        self.assertEqual(info["bad_header"]["offset"], len(va))
        self.assertEqual(info["candidates"], [])

    def test_trailing_partial_block_is_reported(self):
        va = make_volume([("a.txt", b"a", b"0", "")])
        image = va + b"\x01" * 100
        status, info = self._scan(image, "partial.tar")
        self.assertEqual(status, 200)
        self.assertEqual(info["bad_header"]["code"], "trailing")
        self.assertEqual(info["bad_header"]["offset"], len(va))


class TestMemoryPeak(unittest.TestCase):
    """Listing and fetching a 64 MiB-body image stays within +32 MiB RSS."""

    def test_peak_rss_growth_under_32_mib(self):
        tmp = tempfile.mkdtemp(prefix="split-mem-")
        server = None
        try:
            server = Server(tmp)
            sample = os.path.join(tmp, "big-image.tar")
            samplevol.build_sample(sample, body_bytes=64 * 1024 * 1024)
            time.sleep(0.8)  # let idle RSS settle
            idle = _vmhwm(server.proc.pid)

            done = {}

            def upload():
                done["upload"] = server.upload(sample)

            t = threading.Thread(target=upload)
            t.start()
            peaks = [idle or 0]
            while t.is_alive():
                h = _vmhwm(server.proc.pid)
                if h:
                    peaks.append(h)
                time.sleep(0.01)
            t.join()
            status, _, body = done["upload"]
            self.assertEqual(status, 200, body[:300])
            info = json.loads(body)
            self.assertTrue(info["ok"])
            self.assertEqual(len(info["volumes"]), 3)
            peaks.append(_vmhwm(server.proc.pid) or 0)

            # Fetch the volume carrying the 64 MiB body, then the others.
            for vol in sorted(info["volumes"], key=lambda v: -v["bytes"]):
                status, headers, raw = server.download(vol["download_url"])
                self.assertEqual(status, 200)
                self.assertEqual(len(raw), vol["bytes"])
            after_download = _vmhwm(server.proc.pid)

            peak = max(peaks)
            growth_scan = peak - idle
            growth_download = after_download - idle
            print("\n  idle VmHWM=%d KiB, peak during scan=%d KiB, "
                  "after downloads=%d KiB (growth %.1f / %.1f MiB)"
                  % (idle, peak, after_download,
                     growth_scan / 1024.0, growth_download / 1024.0))
            self.assertLess(growth_scan, 32 * 1024,
                            "scan peak RSS grew %.1f MiB"
                            % (growth_scan / 1024.0))
            self.assertLess(growth_download, 32 * 1024,
                            "download peak RSS grew %.1f MiB"
                            % (growth_download / 1024.0))
        finally:
            if server:
                server.close()
            shutil.rmtree(tmp, ignore_errors=True)


class TestDirectScan(unittest.TestCase):
    """Cheap checks of the scanner without an HTTP server."""

    def _scan_bytes(self, raw):
        with io.BytesIO(raw) as f:
            return tarvol.scan_image(f, len(raw))

    def test_zero_run_between_volumes_belongs_to_no_volume(self):
        va = make_volume([("a.txt", b"a", b"0", "")])
        vb = make_volume([("b.txt", b"b", b"0", "")])
        image = va + b"\0" * 9 * BLOCK + vb
        sc = self._scan_bytes(image)
        self.assertIsNone(sc.bad)
        self.assertEqual(len(sc.volumes), 2)
        self.assertEqual(sc.volumes[1].start, len(va) + 9 * BLOCK)
        self.assertEqual(sc.padding_bytes, 9 * BLOCK)

    def test_link_chain_inside_one_volume_is_intact(self):
        v = make_volume([("x", b"", b"1", "y"),
                         ("y", b"", b"1", "z"),
                         ("z", b"body", b"0", "")])
        sc = self._scan_bytes(v)
        self.assertEqual(len(sc.volumes), 1)
        self.assertTrue(sc.volumes[0].intact)

    def test_link_cycle_marks_volume_defective(self):
        v = make_volume([("a", b"", b"1", "b"),
                         ("b", b"", b"1", "a")])
        sc = self._scan_bytes(v)
        self.assertEqual(len(sc.volumes), 1)
        self.assertFalse(sc.volumes[0].intact)
        self.assertEqual(sc.volumes[0].problems[0].code, "cycle")

    def test_duplicate_name_marks_volume_defective(self):
        v = make_volume([("same", b"one", b"0", ""),
                         ("same", b"two", b"0", "")])
        sc = self._scan_bytes(v)
        self.assertFalse(sc.volumes[0].intact)
        self.assertEqual(sc.volumes[0].problems[0].code, "duplicate")
        self.assertEqual(sc.volumes[0].problems[0].offset, 1024)

    def test_unsupported_type_marks_volume_defective(self):
        v = make_volume([("dir/", b"", b"5", ""),
                         ("p.txt", b"p", b"0", "")])
        sc = self._scan_bytes(v)
        self.assertFalse(sc.volumes[0].intact)
        self.assertEqual(sc.volumes[0].problems[0].code, "unsupported-type")

    def test_truncated_payload_loses_boundary(self):
        v = make_volume([("big.bin", b"B" * 4000, b"0", "")])
        raw = v[:2048]  # cut inside the payload
        sc = self._scan_bytes(raw)
        self.assertEqual(sc.volumes, [])
        self.assertIsNotNone(sc.bad)
        self.assertEqual(sc.bad.code, "truncated")
        self.assertEqual(sc.bad.offset, 0)


if __name__ == "__main__":
    unittest.main()
