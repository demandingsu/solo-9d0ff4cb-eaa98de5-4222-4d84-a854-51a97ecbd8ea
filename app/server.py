"""Small WSGI app: upload a concatenated USTAR image, list its volumes,
and hand back any intact volume or candidate range as original bytes.

Design notes
------------
* Standard library only; the app is a plain WSGI callable, so it runs
  under wsgiref or any other WSGI server.
* Uploads are streamed by a small multipart parser into a temp file; the
  scan walks 512-byte headers and seeks over payloads; downloads pread
  1 MiB chunks.  A 64 MiB body never touches the heap.
* The service is a single process.  Peak RSS during listing and download
  is bounded by one 1 MiB buffer plus socket buffers, independent of the
  bodies inside the image.
* Confirmed volumes are never re-split: an embedded TAR inside a payload
  stays payload.  After a bad header, later 512-aligned offsets are
  probed for candidate volumes; overlapping candidates are each
  downloadable as exactly their own byte range.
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

APP_TITLE = "交接镜像 · 分卷台"
MAX_UPLOAD = int(os.environ.get("MAX_UPLOAD_BYTES", str(1024 * 1024 * 1024)))
TMP_DIR = os.environ.get("TMP_DIR", "/tmp/ustar-split")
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


class Job:
    """One uploaded image, kept as an open fd so downloads can pread."""

    __slots__ = ("id", "fd", "size", "ranges", "created", "expires")

    def __init__(self, job_id, fd, size, ranges, expires):
        self.id = job_id
        self.fd = fd
        self.size = size
        self.ranges = ranges          # token -> (start, end, filename)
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


def _reject(start_response, status, report, extra=None):
    payload = {"ok": False, "error": report}
    if extra:
        payload.update(extra)
    return _json_response(start_response, status, payload)


def _not_found(start_response, msg=b"not found or expired\n"):
    start_response("404 Not Found", [
        ("Content-Type", "text/plain; charset=utf-8"),
        ("Content-Length", str(len(msg))),
    ])
    return [msg]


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
main {{ max-width:60rem; margin:0 auto; padding:2rem 1.25rem 4rem; }}
h1 {{ font-size:1.45rem; margin:0 0 .3rem; letter-spacing:.01em; }}
h2 {{ font-size:1.05rem; margin:1.4rem 0 .5rem; }}
.sub {{ opacity:.7; margin:.2rem 0 1.4rem; }}
.card {{ border:1px solid rgba(127,127,127,.28); border-radius:.8rem; padding:1.1rem 1.2rem; margin:1rem 0; }}
label {{ display:block; font-weight:600; margin-bottom:.45rem; }}
input[type=file] {{ width:100%; }}
button,a.btn {{ display:inline-block; font:inherit; padding:.5rem 1rem; border-radius:.55rem;
  border:1px solid rgba(127,127,127,.4); background:rgba(127,127,127,.12); color:inherit;
  text-decoration:none; cursor:pointer; }}
button:disabled {{ opacity:.45; cursor:not-allowed; }}
.meta {{ font-variant-numeric:tabular-nums; }}
.err {{ color:#c03028; }}
.badcard {{ border-color:rgba(192,48,40,.55); }}
.ok {{ color:#227a46; font-weight:600; }}
.mono {{ font-family:ui-monospace,"DejaVu Sans Mono",monospace; font-size:.9em; word-break:break-all; }}
table {{ border-collapse:collapse; width:100%; margin:.4rem 0 0; }}
th,td {{ text-align:left; padding:.35rem .5rem; border-bottom:1px solid rgba(127,127,127,.22);
  font-variant-numeric:tabular-nums; vertical-align:top; }}
th {{ font-size:.85rem; opacity:.7; font-weight:600; }}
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
<h1>交接镜像 · 分卷台</h1>
<p class="sub">扫描站把几次交接的未压缩 USTAR 卷接成一份镜像。上传后查看各卷的起止偏移；
完好的卷可逐个下载（硬链接只在同一卷内找目标）。卷尾是两个连续的 512 字节全零块，
卷间多出的零块留在原镜像里。边界已确认的卷，正文里即使嵌着完整的 TAR 也不另拆；
坏头使边界无法确定时，会标出坏头偏移，并把其后紧跟双零块且能独立通过校验的卷列为候选。</p>

<div class="card">
  <form id="f" novalidate>
    <label for="v">镜像文件（.tar / .img）</label>
    <input id="v" name="image" type="file" accept=".tar,.img,application/x-tar">
    <p class="meta sub" id="fstat">未选择文件。</p>
    <button id="go" type="submit" disabled>扫描分卷</button>
    <button id="again" type="button" hidden>换一份镜像</button>
  </form>
  <p class="note">上传上限 {maxup}。列卷与取卷都不把镜像正文读进内存。</p>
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
function off(n) {{ return `${{n.toLocaleString()}} (0x${{n.toString(16)}})`; }}
function para(text, cls) {{
  const p = document.createElement('p'); p.className = cls || 'meta';
  p.textContent = text; detail.append(p); return p;
}}
function head2(text) {{
  const h = document.createElement('h2'); h.textContent = text; detail.append(h); return h;
}}
function problemList(problems) {{
  const ul = document.createElement('ul');
  for (const c of problems) {{
    const li = document.createElement('li'); li.className = 'mono';
    let s = `${{c.code}} · `;
    s += c.member ? `${{c.member}} · ` : '（无成员）· ';
    s += c.offset != null ? `偏移 ${{c.offset}} · ` : '偏移 — · ';
    s += c.message;
    li.textContent = s; ul.append(li);
  }}
  return ul;
}}
function volTable(rows, caption, showStatus) {{
  head2(caption);
  const t = document.createElement('table');
  const heads = showStatus
    ? ['卷', '起始偏移', '结束偏移', '字节', '条目', '状态', '下载']
    : ['候选', '起始偏移', '结束偏移', '字节', '条目', '重叠', '下载'];
  const tr = document.createElement('tr');
  for (const h of heads) {{ const th = document.createElement('th'); th.textContent = h; tr.append(th); }}
  t.append(tr);
  for (const r of rows) {{
    const tr = document.createElement('tr');
    const cells = showStatus
      ? ['#' + r.index, off(r.start), off(r.end), r.bytes.toLocaleString(), r.entries]
      : ['#' + r.seq, off(r.start), off(r.end), r.bytes.toLocaleString(), r.entries,
         r.overlap ? '是' : '否'];
    for (const c of cells) {{
      const td = document.createElement('td'); td.className = 'mono'; td.textContent = c; tr.append(td);
    }}
    if (showStatus) {{
      const td = document.createElement('td');
      td.textContent = r.intact ? '完好' : '未通过校验';
      td.className = r.intact ? 'ok' : 'err';
      tr.append(td);
    }}
    const td = document.createElement('td');
    if (r.download_url) {{
      const a = document.createElement('a'); a.className = 'btn';
      a.href = r.download_url; a.setAttribute('download', r.filename);
      a.textContent = '下载'; td.append(a);
    }} else {{
      td.textContent = '—';
    }}
    tr.append(td);
    t.append(tr);
    if (r.names && r.names.length) {{
      const nr = document.createElement('tr');
      const nt = document.createElement('td'); nt.colSpan = heads.length;
      nt.className = 'note mono';
      nt.textContent = '成员预览：' + r.names.join(', ') + (r.entries > r.names.length ? ' …' : '');
      nr.append(nt); t.append(nr);
    }}
  }}
  detail.append(t);
}}

form.addEventListener('submit', (e) => {{
  e.preventDefault();
  if (!file) return;
  const fd = new FormData(); fd.append('image', file, file.name);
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
      para(`这份镜像无法扫描：${{err.message || err.code || '未知原因'}}`, 'err');
      if (err.offset != null) para('字节偏移：' + err.offset, 'mono');
      return;
    }}
    para(`镜像 ${{r.image_bytes.toLocaleString()}} 字节（${{fmt(r.image_bytes)}}）· ` +
         `确认卷 ${{r.volumes.length}} · 候选 ${{r.candidates.length}}` +
         (r.padding_bytes ? ` · 卷间零块 ${{fmt(r.padding_bytes)}}` : ''), 'ok');
    if (r.volumes.length) {{
      volTable(r.volumes, '确认的卷', true);
      for (const v of r.volumes) {{
        if (v.problems && v.problems.length) {{
          para(`卷 #${{v.index}} 的问题：`, 'err');
          detail.append(problemList(v.problems));
        }}
      }}
    }} else if (!r.bad_header) {{
      para('镜像里没有找到任何卷。');
    }}
    if (r.bad_header) {{
      const b = r.bad_header;
      const div = document.createElement('div');
      div.className = 'card badcard';
      const p = document.createElement('p'); p.className = 'err';
      p.textContent = `坏头偏移 ${{off(b.offset)}} · ${{b.code}} · ${{b.message}}`;
      div.append(p);
      if (b.member) {{
        const m = document.createElement('p'); m.className = 'mono';
        m.textContent = '成员：' + b.member; div.append(m);
      }}
      if (b.volume_start != null) {{
        const m = document.createElement('p'); m.className = 'mono';
        m.textContent = `所在卷起于 ${{off(b.volume_start)}}，坏头前已读出 ${{b.entries_before}} 个条目；该卷边界无法确定。`;
        div.append(m);
      }}
      detail.append(div);
    }}
    if (r.candidates.length) {{
      para('坏头之后、紧跟双零块且能独立通过校验的卷列为候选。候选范围可能互相重叠；' +
           '选中哪个就只下载该范围的原字节。', 'note');
      volTable(r.candidates, '候选卷', false);
      if (r.candidate_search_truncated)
        para('候选搜索超出工作量预算，列表可能不全。', 'err');
    }} else if (r.bad_header) {{
      para('坏头之后没有找到能通过校验的候选卷。', 'note');
    }}
  }});
  xhr.addEventListener('error', () => {{ prog.hidden = true; status.textContent = '上传失败（网络中断）'; btn.disabled = false; }});
  xhr.addEventListener('abort', () => {{ prog.hidden = true; status.textContent = '已取消'; btn.disabled = false; }});
  xhr.open('POST', 'api/scan');
  xhr.send(fd);
}});
</script>
""".format(maxup=human_bytes(MAX_UPLOAD))
    return PAGE.format(title=APP_TITLE, body=body)


# ------------------------------------------------------------------- handlers

def handle_scan(environ, start_response):
    try:
        return _handle_scan(environ, start_response)
    except multipart.BadRequest as exc:
        return _reject(start_response, "400 Bad Request",
                       {"code": "bad-upload", "message": str(exc),
                        "member": None, "offset": None, "detail": {}})


def _handle_scan(environ, start_response):
    tmp_dir = tempfile.mkdtemp(prefix="image-", dir=TMP_DIR)
    up_path = os.path.join(tmp_dir, "image.tar")
    try:
        with open(up_path, "wb") as up:
            length = [0]

            def on_image(part, reader):
                while True:
                    data = reader.read(CHUNK)
                    if not data:
                        break
                    length[0] += len(data)
                    if length[0] > MAX_UPLOAD:
                        raise multipart.BadRequest(
                            "image is larger than the %d byte upload limit"
                            % MAX_UPLOAD)
                    up.write(data)
            multipart.parse(environ, {"image": on_image})
            up.flush()
            os.fsync(up.fileno())

        size = length[0]
        if size == 0:
            return _reject(start_response, "422 Unprocessable Entity", {
                "code": "empty", "message": "the uploaded image is empty",
                "member": None, "offset": None, "detail": {}})

        with os.fdopen(os.open(up_path, os.O_RDONLY), "rb", buffering=0) as f:
            scan = tarvol.scan_image(f, size)

        job_id = secrets.token_urlsafe(16)
        ranges = {}
        volumes = []
        for v in scan.volumes:
            item = {
                "index": v.index,
                "start": v.start,
                "end": v.end,
                "bytes": v.end - v.start,
                "entries": v.entry_count,
                "names": [tarvol.disp(n) for n in v.names],
                "intact": v.intact,
                "problems": [p.report() for p in v.problems],
            }
            if v.intact:
                token = "v%d" % v.index
                filename = "volume-%02d-%d-%d.tar" % (v.index, v.start, v.end)
                ranges[token] = (v.start, v.end, filename)
                item["download_url"] = "api/download/%s/%s" % (job_id, token)
                item["filename"] = filename
            volumes.append(item)

        candidates = []
        for i, c in enumerate(scan.candidates):
            overlap = any(
                j != i and c.start < o.end and o.start < c.end
                for j, o in enumerate(scan.candidates))
            token = "c%d-%d" % (c.start, c.end)
            filename = "candidate-%d-%d.tar" % (c.start, c.end)
            ranges[token] = (c.start, c.end, filename)
            candidates.append({
                "seq": i,
                "start": c.start,
                "end": c.end,
                "bytes": c.end - c.start,
                "entries": c.entry_count,
                "names": [tarvol.disp(n) for n in c.names],
                "overlap": overlap,
                "download_url": "api/download/%s/%s" % (job_id, token),
                "filename": filename,
            })

        bad = None
        if scan.bad is not None:
            bad = scan.bad.report()
            if scan.bad_context:
                bad.update(scan.bad_context)

        # The image stays available for downloads as an open, unlinked fd.
        job_fd = os.open(up_path, os.O_RDONLY)
        store_job(Job(job_id, job_fd, size, ranges, time.time() + JOB_TTL))
        return _json_response(start_response, "200 OK", {
            "ok": True,
            "image_id": job_id,
            "image_bytes": size,
            "volumes": volumes,
            "bad_header": bad,
            "candidates": candidates,
            "candidate_search_truncated": scan.search_truncated,
            "padding_bytes": scan.padding_bytes,
        })
    finally:
        try:
            os.remove(up_path)
        except OSError:
            pass
        try:
            os.rmdir(tmp_dir)
        except OSError:
            pass


def handle_download(environ, start_response, job_id, token):
    job = take_job(job_id)
    if job is None:
        return _not_found(start_response)
    rng = job.ranges.get(token)
    if rng is None:
        return _not_found(start_response, b"no such volume or candidate\n")
    start, end, filename = rng
    length = end - start
    start_response("200 OK", [
        ("Content-Type", "application/x-tar"),
        ("Content-Length", str(length)),
        ("Content-Disposition", 'attachment; filename="%s"' % filename),
        ("Cache-Control", "no-store"),
    ])

    def stream():
        buf = bytearray(CHUNK)
        off = start
        left = length
        while left > 0:
            data = os.pread(job.fd, min(len(buf), left), off)
            if not data:
                break
            yield data
            off += len(data)
            left -= len(data)

    return stream()


def handle_info(environ, start_response):
    return _json_response(start_response, "200 OK", {
        "max_upload_bytes": MAX_UPLOAD,
        "job_ttl_seconds": JOB_TTL,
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
        if method == "POST" and path == "/api/scan":
            return handle_scan(environ, start_response)
        if method == "GET" and path.startswith("/api/download/"):
            rest = path[len("/api/download/"):]
            job_id, _, token = rest.partition("/")
            return handle_download(environ, start_response, job_id, token)
        if method == "GET" and path == "/healthz":
            start_response("200 OK", [("Content-Type", "text/plain"),
                                      ("Content-Length", "2")])
            return [b"ok"]
        return _not_found(start_response, b"not found\n")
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

    httpd = make_server("0.0.0.0", int(os.environ.get("PORT", "8080")),
                        application, server_class=Server,
                        handler_class=Handler)
    httpd.set_app(application)
    sys.stderr.write("listening on 0.0.0.0:%s\n" %
                     os.environ.get("PORT", "8080"))
    httpd.serve_forever()


if __name__ == "__main__":
    main()
