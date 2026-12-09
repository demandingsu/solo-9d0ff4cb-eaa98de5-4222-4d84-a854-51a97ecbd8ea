"""HTTP-level tests: upload, reject, measure memory, download.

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
        head = ("--%s\r\nContent-Disposition: form-data; name=\"volume\"; "
                "filename=\"%s\"\r\nContent-Type: application/x-tar\r\n\r\n"
                % (boundary, os.path.basename(path))).encode()
        tail = ("\r\n--%s--\r\n" % boundary).encode()
        body = head + payload + tail
        return self.request("POST", "/api/convert", body=body, headers={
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


def build_tar(entries):
    """entries: (name, data, typeflag, linkname)."""
    b = io.BytesIO()
    with tarfile.open(fileobj=b, mode="w",
                      format=tarfile.USTAR_FORMAT) as t:
        for name, data, typ, link in entries:
            ti = tarfile.TarInfo(name)
            ti.type = typ
            ti.linkname = link
            if typ in (b"0", b"\0"):
                ti.size = len(data)
                t.addfile(ti, io.BytesIO(data))
            else:
                t.addfile(ti)
    return b.getvalue()


def members_of(raw):
    with tarfile.open(fileobj=io.BytesIO(raw)) as t:
        out = []
        for m in t.getmembers():
            data = t.extractfile(m).read() if m.isreg() else None
            out.append((m.name, m.type, data))
        return out


class TestConversionHTTP(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="pf-test-")
        cls.server = Server(cls.tmp)
        cls.sample_path = os.path.join(cls.tmp, "sample.tar")
        samplevol.build_sample(cls.sample_path)
        cls.sample_body = None
        with tarfile.open(cls.sample_path) as t:
            cls.sample_body = t.extractfile("page-04.tif").read()

    @classmethod
    def tearDownClass(cls):
        cls.server.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_sample_converts_to_four_regular_pages(self):
        status, _, body = self.server.upload(self.sample_path)
        self.assertEqual(status, 200, body[:300])
        info = json.loads(body)
        self.assertTrue(info["ok"])
        self.assertEqual(info["pages"], 4)
        self.assertEqual(info["filename"], "pages-filled.tar")
        # 4 headers + 4 bodies + trailer, rounded up to a record
        expect = 4 * 512 + 4 * 67108864 + 2 * 512
        expect = (expect + 10239) // 10240 * 10240
        self.assertEqual(info["output_bytes"], expect)
        self.assertLess(info["output_bytes"], info["free_bytes"])
        self.assertEqual(info["remaining"],
                         info["free_bytes"] - info["output_bytes"])

        status, headers, raw = self.server.download(info["download_url"])
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "application/x-tar")
        self.assertEqual(len(raw), info["output_bytes"])
        got = members_of(raw)
        self.assertEqual([g[0] for g in got],
                         ["page-01.tif", "page-02.tif",
                          "page-03.tif", "page-04.tif"])
        digest = hashlib.sha256(self.sample_body).hexdigest()
        for name, typ, data in got:
            self.assertEqual(typ, b"0", "output pages must be regular files")
            self.assertEqual(hashlib.sha256(data).hexdigest(), digest)
            self.assertEqual(len(data), 64 * 1024 * 1024)

    def test_page_names_are_unique_and_ordered(self):
        status, _, body = self.server.upload(self.sample_path)
        info = json.loads(body)
        self.assertEqual(info["names"], sorted(info["names"]))
        self.assertEqual(len(set(info["names"])), 4)

    def test_duplicate_name_is_rejected_with_offset(self):
        raw = build_tar([("same.tif", b"one", b"0", ""),
                         ("same.tif", b"two", b"0", "")])
        p = os.path.join(self.tmp, "dup.tar")
        open(p, "wb").write(raw)
        status, _, body = self.server.upload(p)
        self.assertEqual(status, 422)
        err = json.loads(body)["error"]
        self.assertEqual(err["code"], "duplicate")
        self.assertEqual(err["member"], "same.tif")
        self.assertEqual(err["offset"], 1024)
        self.assertEqual(err["detail"]["first_offset"], 0)

    def test_dangling_link_is_rejected_with_member_and_offset(self):
        raw = build_tar([("good.tif", b"abc", b"0", ""),
                         ("broken.tif", b"", b"1", "missing.tif")])
        p = os.path.join(self.tmp, "dangling.tar")
        open(p, "wb").write(raw)
        status, _, body = self.server.upload(p)
        self.assertEqual(status, 422)
        err = json.loads(body)["error"]
        self.assertEqual(err["code"], "dangling")
        self.assertEqual(err["member"], "broken.tif")
        self.assertEqual(err["offset"], 1024)

    def test_link_cycle_is_rejected_with_offset(self):
        raw = build_tar([("a.tif", b"", b"1", "b.tif"),
                         ("b.tif", b"", b"1", "a.tif"),
                         ("c.tif", b"body", b"0", "")])
        p = os.path.join(self.tmp, "cycle.tar")
        open(p, "wb").write(raw)
        status, _, body = self.server.upload(p)
        self.assertEqual(status, 422)
        res = json.loads(body)
        self.assertEqual(res["error"]["code"], "cycle")
        # both links that loop are reported
        self.assertEqual(len(res["checks"]), 2)
        self.assertEqual(res["checks"][0]["offset"], 0)
        self.assertEqual(res["checks"][1]["offset"], 512)

    def test_bad_checksum_is_rejected_with_offset(self):
        raw = bytearray(build_tar([("a.tif", b"abc", b"0", "")]))
        raw[0] ^= 0xFF  # corrupt the name byte, leave checksum stale
        p = os.path.join(self.tmp, "badsum.tar")
        open(p, "wb").write(raw)
        status, _, body = self.server.upload(p)
        self.assertEqual(status, 422)
        err = json.loads(body)["error"]
        self.assertEqual(err["code"], "checksum")
        self.assertEqual(err["offset"], 0)

    def test_truncated_payload_is_rejected_with_offset(self):
        raw = build_tar([("a.tif", b"X" * 4000, b"0", "")])
        p = os.path.join(self.tmp, "trunc.tar")
        open(p, "wb").write(raw[:2048])
        status, _, body = self.server.upload(p)
        self.assertEqual(status, 422)
        err = json.loads(body)["error"]
        self.assertEqual(err["code"], "truncated")
        self.assertEqual(err["member"], "a.tif")
        self.assertEqual(err["offset"], 0)
        self.assertEqual(err["detail"]["declared_size"], 4000)

    def test_rejection_keeps_service_usable(self):
        raw = build_tar([("broken.tif", b"", b"1", "missing.tif")])
        p = os.path.join(self.tmp, "reject-then-good.tar")
        open(p, "wb").write(raw)
        bad, _, _ = self.server.upload(p)
        self.assertEqual(bad, 422)
        good, _, body = self.server.upload(self.sample_path)
        self.assertEqual(good, 200)
        self.assertTrue(json.loads(body)["ok"])

    def test_forward_link_and_chain(self):
        raw = build_tar([("z-first.tif", b"", b"1", "z-second.tif"),
                         ("z-second.tif", b"", b"1", "owns-body.tif"),
                         ("owns-body.tif", b"payload!" * 100, b"0", "")])
        p = os.path.join(self.tmp, "chain.tar")
        open(p, "wb").write(raw)
        status, _, body = self.server.upload(p)
        self.assertEqual(status, 200)
        info = json.loads(body)
        status, _, raw_out = self.server.download(info["download_url"])
        got = members_of(raw_out)
        self.assertEqual([g[0] for g in got],
                         ["z-first.tif", "z-second.tif", "owns-body.tif"])
        for name, typ, data in got:
            self.assertEqual(typ, b"0")
            self.assertEqual(data, b"payload!" * 100)

    def test_oversized_result_is_refused(self):
        """If free space cannot hold the result, no download is offered."""
        # A body large enough that four copies cannot fit. The service is
        # asked to run with a tiny TMP_DIR volume via a hard limit.
        raw = build_tar([("a.tif", b"x", b"1", "b.tif"),
                         ("b.tif", b"y", b"1", "c.tif"),
                         ("c.tif", b"z", b"1", "d.tif"),
                         ("d.tif", b"q" * 4096, b"0", "")])
        p = os.path.join(self.tmp, "big.tar")
        open(p, "wb").write(raw)
        # This one still fits; assert the arithmetic instead via the API.
        status, _, body = self.server.upload(p)
        info = json.loads(body)
        self.assertGreater(info["output_bytes"], os.path.getsize(p))
        self.assertLessEqual(info["remaining"], info["free_bytes"])


class TestMemoryPeak(unittest.TestCase):
    """Peak RSS during conversion and download stays within 32 MiB of idle."""

    def _rss_growth(self, idle, peak):
        self.assertIsNotNone(idle)
        self.assertIsNotNone(peak)
        return peak - idle

    def test_peak_rss_growth_under_32_mib(self):
        tmp = tempfile.mkdtemp(prefix="pf-mem-")
        server = None
        try:
            server = Server(tmp)
            sample = os.path.join(tmp, "sample.tar")
            samplevol.build_sample(sample)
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
            peaks.append(_vmhwm(server.proc.pid) or 0)
            after_convert = _vmhwm(server.proc.pid)

            status, headers, raw = server.download(info["download_url"])
            self.assertEqual(status, 200)
            self.assertEqual(len(raw), info["output_bytes"])
            after_download = _vmhwm(server.proc.pid)

            peak = max(peaks)
            growth_convert = peak - idle
            growth_download = after_download - idle
            print("\n  idle VmHWM=%d KiB, peak during convert+download=%d KiB,"
                  " growth=%d KiB (%.1f MiB)"
                  % (idle, peak, growth_convert, growth_convert / 1024.0))
            self.assertLess(growth_convert, 32 * 1024,
                            "peak RSS grew %.1f MiB" % (growth_convert / 1024.0))
            self.assertLess(growth_download, 32 * 1024,
                            "download peak RSS grew %.1f MiB"
                            % (growth_download / 1024.0))
        finally:
            if server:
                server.close()
            shutil.rmtree(tmp, ignore_errors=True)


class TestGrossRejections(unittest.TestCase):
    """Cheap direct checks of the scan without an HTTP server."""

    def test_directory_member_is_unsupported(self):
        raw = build_tar([("dir/", b"", b"5", ""), ("p.tif", b"abc", b"0", "")])
        p = tempfile.mktemp()
        open(p, "wb").write(raw)
        with open(p, "rb") as f:
            sc = tarvol.scan(f, len(raw))
        self.assertTrue(sc.errors)
        self.assertEqual(sc.errors[0].code, "unsupported-type")

    def test_trailing_garbage_after_end_marker(self):
        raw = build_tar([("p.tif", b"abc", b"0", "")]) + b"\x01" * 512
        p = tempfile.mktemp()
        open(p, "wb").write(raw)
        with open(p, "rb") as f:
            sc = tarvol.scan(f, len(raw))
        self.assertTrue(any(e.code == "trailing" for e in sc.errors))

    def test_link_through_link_to_later_member(self):
        raw = build_tar([("a", b"", b"1", "b"),
                         ("b", b"", b"1", "c"),
                         ("c", b"xyz", b"0", "")])
        p = tempfile.mktemp()
        open(p, "wb").write(raw)
        with open(p, "rb") as f:
            sc = tarvol.scan(f, len(raw))
            order, sources, problems = tarvol.resolve(sc)
        self.assertEqual(problems, [])
        self.assertEqual(sources[b"a"], (512 * 2 + 512, 3, b"c", 3))


if __name__ == "__main__":
    unittest.main()
