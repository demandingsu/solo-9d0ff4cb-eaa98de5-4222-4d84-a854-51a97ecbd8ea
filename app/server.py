"""Small WSGI application: upload a volume, convert it, hand back the result.

Design notes
------------
* Standard library only; the app is a plain WSGI callable, so it runs under
  wsgiref or any other WSGI server.
* Uploads are streamed by a small multipart parser into an unlinked temp
  file.  A page payload is never held in memory: scan seeks over headers,
  conversion seeks and copies 1 MiB chunks.
* The service is a single process.  Peak RSS during conversion and download
  is bounded by one 1 MiB copy buffer plus socket buffers, independent of
  the 64 MiB body in the sample volume.
* A converted volume is only offered for download when it fits the free
  space measured at conversion time.  Rejections come back as a structured
  report naming the member and byte offset, and the upload is deleted; the
  UI stays usable for another volume.
"""

import json
import os
import secrets
import sys
import tempfile
import threading
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from app import multipart, tarvol  # noqa: E402

APP_TITLE = "拓片卷 · 阅图补齐"
MAX_UPLOAD = int(os.environ.get("MAX_UPLOAD_BYTES", str(512 * 1024 * 1024)))
MAX_PAGES = int(os.environ.get("MAX_PAGES", "65536"))
TMP_DIR = os.environ.get("TMP_DIR", "/tmp/ustar-fill")
JOB_TTL = int(os.environ.get("JOB_TTL_SECONDS", "1800"))
CHUNK = 1 << 20

def human_bytes(n):
    if n is None:
        return "—"
    n = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024 or unit == "TiB":
            return ("%d %s" if unit in ("B", "TiB") else "%.1f %s") % (n, unit)
        n /= 1024.0
    return "%.1f TiB" % n


def free_space(path):
    try:
        st = os.statvfs(path)
        return st.f_bavail * st.f_frsize
    except OSError:
        return 1 << 50


def _fsync_dir(path):
    try:
        fd = os.open(path, os.O_DIRECTORY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


class Job:
    __slots__ = ("id", "fd", "size", "pages", "free_bytes", "created",
                 "expires")

    def __init__(self, job_id, fd, size, pages, free_bytes, expires):
        self.id = job_id
        self.fd = fd
        self.size = size
        self.pages = pages
        self.free_bytes = free_bytes
        self.created = time.time()
        self.expires = expires

    def close(self):
        if self.fd >= 0:
            try:
                os.close(self.fd)
            finally:
                self.fd = -1


_jobs = {}
_jobs_lock = threading.Lock()


def _reap_jobs(now=None):
    now = now or time.time()
    with _jobs_lock:
        for jid in [k for k, j in _jobs.items() if j.expires <= now]:
            _jobs.pop(jid).close()


def store_job(job):
    _reap_jobs()
    with _jobs_lock:
        _jobs[job.id] = job


def take_job(job_id):
    with _jobs_lock:
        return _jobs.get(job_id)


def drop_job(job_id, job=None):
    """Close job.fd exactly once: only if it is still the registered job."""
    with _jobs_lock:
        if job is None:
            job = _jobs.pop(job_id, None)
        elif _jobs.get(job_id) is job:
            _jobs.pop(job_id, None)
        else:
            # A newer job replaced this id; leave the map alone, but the
            # caller's own descriptor still needs closing.
            pass
    if job is not None:
        job.close()


# ---------------------------------------------------------------- conversion

def inspect_upload(fd, size):
    """Scan headers and resolve links. Returns (scan, order, sources, errors)."""
    with os.fdopen(os.dup(fd), "rb", buffering=0) as f:
        sc = tarvol.scan(f, size, limit_pages=MAX_PAGES)
        if sc.errors or sc.duplicates:
            errors = list(sc.errors) + tarvol.duplicate_errors(sc)
            return sc, [], {}, errors
        order, sources, problems = tarvol.resolve(sc)
        return sc, order, sources, problems


# ------------------------------------------------------------------- plumbing

def _json_response(start_response, status, obj, headers=None):
    body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    hdrs = [
        ("Content-Type", "application/json; charset=utf-8"),
        ("Content-Length", str(len(body))),
        ("Cache-Control", "no-store"),
    ]
    if headers:
        hdrs.extend(headers)
    start_response(status, hdrs)
    return [body]


def _html_response(start_response, body, status="200 OK"):
    data = body.encode("utf-8")
    start_response(status, [
        ("Content-Type", "text/html; charset=utf-8"),
        ("Content-Length", str(len(data))),
        ("Cache-Control", "no-store"),
    ])
    return [data]


def _reject(start_response, status, report, checks=None, extra=None):
    payload = {"ok": False, "error": report}
    if checks:
        payload["checks"] = checks
    if extra:
        payload.update(extra)
    return _json_response(start_response, status, payload)


# ------------------------------------------------------------------------ UI

PAGE = """<!doctype html>
<html lang="zh-Hans">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
:root {{ color-scheme: light dark; font-family: system-ui, "Noto Sans CJK SC", "PingFang SC", sans-serif; }}
body {{ margin:0; background:#f6f5f2; color:#1c1b19; }}
@media (prefers-color-scheme: dark) {{ body {{ background:#151412; color:#eae7e2; }} }}
main {{ max-width:54rem; margin:0 auto; padding:2rem 1.25rem 4rem; }}
h1 {{ font-size:1.45rem; margin:0 0 .3rem; letter-spacing:.01em; }}
.sub {{ opacity:.7; margin:.2rem 0 1.4rem; }}
.card {{ border:1px solid rgba(127,127,127,.28); border-radius:.8rem; padding:1.1rem 1.2rem; margin:1rem 0; }}
label {{ display:block; font-weight:600; margin-bottom:.45rem; }}
input[type=file] {{ width:100%; }}
button,a.btn {{ display:inline-block; font:inherit; padding:.55rem 1.05rem; border-radius:.55rem;
  border:1px solid rgba(127,127,127,.4); background:rgba(127,127,127,.12); color:inherit;
  text-decoration:none; cursor:pointer; }}
button:disabled {{ opacity:.45; cursor:not-allowed; }}
.meta {{ font-variant-numeric:tabular-nums; }}
.err {{ color:#c03028; }}
.ok {{ color:#227a46; font-weight:600; }}
.mono {{ font-family:ui-monospace,"DejaVu Sans Mono",monospace; font-size:.9em; word-break:break-all; }}
ul {{ margin:.35rem 0 0; padding-left:1.2rem; }}
li {{ margin:.15rem 0; }}
.progress {{ height:.5rem; border-radius:.3rem; overflow:hidden; background:rgba(127,127,127,.2); }}
.bar {{ height:100%; width:0; background:#2a7ac0; transition:width .15s linear; }}
.note {{ font-size:.88rem; opacity:.72; }}
</style>
</head>
<body><main>
{body}
</main></body></html>
"""


def ui_page():
    body = """
<h1>拓片卷 · 阅图补齐</h1>
<p class="sub">上传只含普通文件与硬链接的未压缩 USTAR 卷，把每页落成自己的普通文件，
正文逐字节不变；成品仍是未压缩 USTAR。链接可以指向后面的条目，也可以沿别的链接找到正文。</p>

<div class="card">
  <form id="f" novalidate>
    <label for="v">卷文件（.tar）</label>
    <input id="v" name="volume" type="file" accept=".tar,application/x-tar">
    <p class="meta sub" id="fstat">未选择文件。</p>
    <button id="go" type="submit" disabled>转换</button>
    <button id="again" type="button" hidden>换一卷继续</button>
  </form>
  <p class="note">上传上限 {maxup}，页数上限 {maxpages}。处理过程不把整卷读进内存。</p>
</div>

<div class="card" id="out" hidden>
  <div class="progress" id="pw" hidden><div class="bar" id="bar"></div></div>
  <p class="meta" id="status"></p>
  <div id="detail"></div>
</div>

<script>
const el = (s) => document.querySelector(s);
const form = el('#f'), btn = el('#go'), out = el('#out'), status = el('#status'),
      detail = el('#detail'), bar = el('#bar'), prog = el('#pw'), again = el('#again');
let file = null;

el('#v').addEventListener('change', (e) => {{
  file = e.target.files[0] || null;
  btn.disabled = !file;
  el('#fstat').textContent = file
    ? `${{file.name}} · ${{file.size.toLocaleString()}} 字节`
    : '未选择文件。';
  out.hidden = true;
}});
again.addEventListener('click', () => location.reload());

function fmt(n) {{
  if (n == null) return '—';
  const u = ['B','KiB','MiB','GiB','TiB']; let i = 0; let v = n;
  while (v >= 1024 && i < u.length - 1) {{ v /= 1024; i++; }}
  return (i ? v.toFixed(1) : v.toFixed(0)) + ' ' + u[i];
}}
function para(text, cls) {{
  const p = document.createElement('p'); p.className = cls || 'meta';
  p.textContent = text; detail.append(p); return p;
}}

form.addEventListener('submit', (e) => {{
  e.preventDefault();
  if (!file) return;
  const fd = new FormData(); fd.append('volume', file, file.name);
  const xhr = new XMLHttpRequest();
  btn.disabled = true; again.hidden = true;
  out.hidden = false; detail.textContent = ''; status.textContent = '';
  prog.hidden = false; bar.style.width = '0%';
  status.textContent = '上传中…';
  xhr.upload.addEventListener('progress', (ev) => {{
    if (!ev.lengthComputable) return;
    bar.style.width = (ev.loaded / ev.total * 100).toFixed(1) + '%';
    status.textContent = `上传 ${{fmt(ev.loaded)}} / ${{fmt(ev.total)}}`;
  }});
  xhr.addEventListener('load', () => {{
    prog.hidden = true; status.textContent = ''; again.hidden = false;
    let r = null;
    try {{ r = JSON.parse(xhr.responseText); }} catch (_) {{}}
    if (!r) {{ para('服务器返回无法解析（HTTP ' + xhr.status + '）', 'err'); return; }}
    if (!r.ok) {{
      const err = r.error || {{}};
      para(`这卷不给下载：${{err.message || err.code || '未知原因'}}`, 'err');
      if (err.member) para('成员：' + err.member, 'mono');
      if (err.offset != null) para('字节偏移：' + err.offset, 'mono');
      if (err.detail && Object.keys(err.detail).length)
        para('详情：' + JSON.stringify(err.detail, null, 2), 'mono');
      if (r.checks && r.checks.length) {{
        para('扫描发现的问题：');
        const ul = document.createElement('ul');
        for (const c of r.checks) {{
          const li = document.createElement('li'); li.className = 'mono';
          let s = `${{c.code}} · `;
          s += c.member ? `${{c.member}} · ` : '（无成员）· ';
          s += c.offset != null ? `偏移 ${{c.offset}} · ` : '偏移 — · ';
          s += c.message;
          li.textContent = s; ul.append(li);
        }}
        detail.append(ul);
      }}
      return;
    }}
    para(`转换完成：${{r.pages}} 页，成品 ${{r.output_bytes.toLocaleString()}} 字节（${{fmt(r.output_bytes)}}）。`, 'ok');
    para(`空闲 ${{r.free_bytes.toLocaleString()}} 字节 · 需要 ${{r.output_bytes.toLocaleString()}} 字节 · 余 ${{r.remaining.toLocaleString()}} 字节`);
    const a = document.createElement('a'); a.className = 'btn';
    a.href = r.download_url; a.setAttribute('download', r.filename);
    a.textContent = `下载 ${{r.filename}}`;
    const p = document.createElement('p'); p.append(a); detail.append(p);
  }});
  xhr.addEventListener('error', () => {{ prog.hidden = true; status.textContent = '上传失败（网络中断）'; btn.disabled = false; }});
  xhr.addEventListener('abort', () => {{ prog.hidden = true; status.textContent = '已取消'; btn.disabled = false; }});
  xhr.open('POST', 'api/convert');
  xhr.send(fd);
}});
</script>
""".format(maxup=human_bytes(MAX_UPLOAD), maxpages="{:d}".format(MAX_PAGES))
    return PAGE.format(title=APP_TITLE, body=body)


# ------------------------------------------------------------------- handlers

def handle_convert(environ, start_response):
    try:
        return _handle_convert(environ, start_response)
    except multipart.BadRequest as exc:
        return _reject(start_response, "400 Bad Request",
                       {"code": "bad-upload", "message": str(exc),
                        "member": None, "offset": None, "detail": {}})
    except tarvol.TarError as exc:
        return _reject(start_response, "422 Unprocessable Entity",
                       exc.report())


def _handle_convert(environ, start_response):
    tmp_dir = tempfile.mkdtemp(prefix="upload-", dir=TMP_DIR)
    up_path = os.path.join(tmp_dir, "volume.tar")
    out_path = os.path.join(tmp_dir, "filled.tar")
    try:
        with open(up_path, "wb") as up:
            length = [0]

            def on_volume(part, reader):
                while True:
                    data = reader.read(CHUNK)
                    if not data:
                        break
                    length[0] += len(data)
                    if length[0] > MAX_UPLOAD:
                        raise multipart.BadRequest(
                            "volume is larger than the %d byte upload limit"
                            % MAX_UPLOAD)
                    up.write(data)
            multipart.parse(environ, {"volume": on_volume})
            up.flush()
            os.fsync(up.fileno())

        size = length[0]
        # Keep an fd for scanning; the file stays open while we work.
        up_fd = os.open(up_path, os.O_RDONLY)
        try:
            free = free_space(TMP_DIR)
            sc, order, sources, errors = inspect_upload(up_fd, size)
            if errors:
                given = [e.report() for e in errors]
                return _reject(
                    start_response, "422 Unprocessable Entity", given[0],
                    checks=(given if len(given) > 1 else None),
                    extra={"input_bytes": size})
            lay = tarvol.layout(sc, order, sources)
            needed = tarvol.output_size(lay)
            if len(order) == 0:
                return _reject(start_response, "422 Unprocessable Entity", {
                    "code": "empty", "message": "volume contains no pages",
                    "member": None, "offset": None, "detail": {}})
            if needed > free:
                return _reject(start_response, "422 Unprocessable Entity", {
                    "code": "no-space",
                    "message": "成品所需空间超过剩余空间，不提供下载",
                    "member": None, "offset": None,
                    "detail": {"needed": needed, "free": free,
                               "input_bytes": size}})
            # buffering=0 matters: it keeps conversion to exactly one
            # CHUNK buffer plus the file descriptor's own small cache.
            with os.fdopen(os.dup(up_fd), "rb", buffering=0) as src, \
                    open(out_path, "w+b", buffering=0) as out:
                written = tarvol.build(src, out, lay, chunk=CHUNK)
                out.flush()
                os.fsync(out.fileno())
            if written != needed:
                return _reject(start_response, "500 Internal Server Error", {
                    "code": "internal",
                    "message": "成品字节数与承诺不符，未提供下载",
                    "member": None, "offset": None,
                    "detail": {"expected": needed, "written": written}})
        finally:
            os.close(up_fd)

        # Hand the finished file over to a job; the fd outlives the dir.
        out_fd = os.open(out_path, os.O_RDONLY)
        job = Job(secrets.token_urlsafe(16), out_fd, written, len(order),
                  free, time.time() + JOB_TTL)
        store_job(job)
        return _json_response(start_response, "200 OK", {
            "ok": True,
            "pages": len(order),
            "output_bytes": written,
            "free_bytes": free,
            "remaining": free - written,
            "filename": "pages-filled.tar",
            "download_url": "api/download/" + job.id,
            "names": [tarvol.disp(n) for n in order],
        })
    finally:
        # Upload bytes are gone as soon as the conversion ends: success or
        # rejection, another volume can be processed immediately.
        try:
            os.remove(up_path)
        except OSError:
            pass
        try:
            os.remove(out_path)
        except OSError:
            pass
        try:
            os.rmdir(tmp_dir)
        except OSError:
            pass


def handle_download(environ, start_response, job_id):
    job = take_job(job_id)
    if job is None:
        body = b"not found or expired\n"
        start_response("404 Not Found", [
            ("Content-Type", "text/plain; charset=utf-8"),
            ("Content-Length", str(len(body))),
        ])
        return [body]
    start_response("200 OK", [
        ("Content-Type", "application/x-tar"),
        ("Content-Length", str(job.size)),
        ("Content-Disposition", 'attachment; filename="pages-filled.tar"'),
        ("Cache-Control", "no-store"),
    ])

    def stream():
        buf = bytearray(CHUNK)
        view = memoryview(buf)
        off = 0
        try:
            while True:
                n = os.pread(job.fd, len(buf), off)
                if not n:
                    break
                yield n
                off += len(n)
        finally:
            drop_job(job_id, job)

    return stream()


def handle_info(environ, start_response):
    free = free_space(TMP_DIR)
    return _json_response(start_response, "200 OK", {
        "free_bytes": free,
        "free_human": human_bytes(free),
        "max_upload_bytes": MAX_UPLOAD,
        "max_pages": MAX_PAGES,
    })


def application(environ, start_response):
    path = environ.get("PATH_INFO", "/") or "/"
    if path != "/":
        path = path.rstrip("/")
    method = environ.get("REQUEST_METHOD", "GET").upper()
    try:
        if method in ("GET", "HEAD") and path == "/":
            return _html_response(start_response, ui_page())
        if method == "GET" and path == "/api/info":
            return handle_info(environ, start_response)
        if method == "POST" and path == "/api/convert":
            return handle_convert(environ, start_response)
        if method == "GET" and path.startswith("/api/download/"):
            return handle_download(environ, start_response,
                                   path[len("/api/download/"):].strip("/"))
        if method == "GET" and path == "/healthz":
            start_response("200 OK", [("Content-Type", "text/plain"),
                                      ("Content-Length", "2")])
            return [b"ok"]
        body = b"not found\n"
        start_response("404 Not Found", [
            ("Content-Type", "text/plain; charset=utf-8"),
            ("Content-Length", str(len(body)))])
        return [body]
    except Exception:
        traceback.print_exc()
        return _json_response(start_response, "500 Internal Server Error", {
            "ok": False,
            "error": {"code": "internal", "message": "server error",
                      "member": None, "offset": None, "detail": {}},
        })


def main():
    os.makedirs(TMP_DIR, exist_ok=True)
    from wsgiref.simple_server import (WSGIServer, WSGIRequestHandler,
                                      make_server)

    class Server(WSGIServer):
        allow_reuse_address = True

    class Handler(WSGIRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

        def finish(self):
            # Keep-alive: drain a small leftover request; otherwise close.
            try:
                if not self.wfile.closed:
                    self.wfile.flush()
            except OSError:
                pass

    httpd = make_server("0.0.0.0", int(os.environ.get("PORT", "8080")),
                        application, server_class=Server,
                        handler_class=Handler)
    httpd.set_app(application)
    sys.stderr.write("listening on 0.0.0.0:%s\n" %
                     os.environ.get("PORT", "8080"))
    httpd.serve_forever()


if __name__ == "__main__":
    main()
