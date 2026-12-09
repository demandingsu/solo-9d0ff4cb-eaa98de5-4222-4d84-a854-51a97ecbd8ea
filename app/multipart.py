"""Bounded multipart/form-data parser for the upload endpoint.

The standard library's ``cgi.FieldStorage`` copies every file part into RAM
or into a temp file before the application sees it, which is exactly what a
64 MiB shared body must not do.  This parser hands each part's bytes to a
handler in small chunks and never buffers a whole part.

Body framing follows MIME: a part body ends at CRLF ``--boundary``; the
delimiter is only recognised when it stands on its own line.  Payload bytes
that merely contain the marker text are therefore passed through intact.
"""

import re

READ_CHUNK = 64 * 1024
MAX_HEADER_BYTES = 16 * 1024
MAX_LINE = 16 * 1024

_RE_BOUNDARY = re.compile(r'boundary="?([^";]+)"?', re.I)
_RE_NAME = re.compile(r'\bname="([^"]*)"')
_RE_FILENAME = re.compile(r'\bfilename="([^"]*)"')


class BadRequest(Exception):
    """Malformed upload; the message is safe to show to the client."""


class Part:
    __slots__ = ("name", "filename", "content_type")

    def __init__(self, name, filename, content_type):
        self.name = name
        self.filename = filename
        self.content_type = content_type


class Reader:
    """Counted reader with pushback, layered over ``wsgi.input``."""

    __slots__ = ("fp", "limit", "consumed", "pending")

    def __init__(self, fp, limit):
        self.fp = fp
        self.limit = limit
        self.consumed = 0
        self.pending = b""

    def _from_fp(self, n):
        room = self.limit - self.consumed
        if room <= 0:
            return b""
        if n is None or n < 0 or n > room:
            n = room
        data = self.fp.read(n)
        self.consumed += len(data)
        if self.consumed > self.limit:
            raise BadRequest("upload exceeds its declared Content-Length")
        return data

    def read(self, n=-1):
        if self.pending:
            if n is None or n < 0 or n >= len(self.pending):
                out, self.pending = self.pending, b""
                return out
            out, self.pending = self.pending[:n], self.pending[n:]
            return out
        return self._from_fp(n)

    def readline(self, limit=MAX_LINE):
        out = bytearray()
        while len(out) < limit:
            if self.pending:
                idx = self.pending.find(b"\n")
                if idx >= 0:
                    out += self.pending[:idx + 1]
                    self.pending = self.pending[idx + 1:]
                    return bytes(out)
                out += self.pending
                self.pending = b""
                continue
            data = self._from_fp(READ_CHUNK)
            if not data:
                break
            self.pending = data
        if len(out) >= limit:
            raise BadRequest("multipart line is too long")
        return bytes(out)

    def pushback(self, data):
        if data:
            self.pending = data + self.pending


class BodyReader:
    """Streams one part's payload; stops at the next boundary line."""

    __slots__ = ("reader", "delim", "start_delim", "buf", "done",
                 "at_start", "final")

    def __init__(self, reader, boundary):
        self.reader = reader
        self.delim = b"\r\n--" + boundary
        self.start_delim = b"--" + boundary
        self.buf = bytearray()
        self.done = False
        self.at_start = True
        self.final = False

    def _finish_boundary(self, after):
        # ``after`` holds bytes following b"--boundary".  Only the delimiter
        # line is consumed here; anything afterwards goes back to the stream.
        while b"\n" not in after and len(after) < MAX_LINE:
            more = self.reader.read(READ_CHUNK)
            if not more:
                break
            after += more
        if b"\n" in after:
            line, rest = after.split(b"\n", 1)
            self.reader.pushback(rest)
            stripped = line.rstrip(b"\r")
        else:
            stripped = after.rstrip(b"\r")
        self.final = stripped.startswith(b"--")
        self.done = True

    def _empty_body(self):
        # An empty part's body is followed directly by "--boundary".
        after = bytes(self.buf[len(self.start_delim):])
        self.buf.clear()
        self._finish_boundary(after)

    def read(self, n=-1):
        if self.done:
            return b""
        keep = len(self.delim) + 4
        while True:
            if self.at_start:
                if not self.buf:
                    data = self.reader.read(READ_CHUNK)
                    if not data:
                        raise BadRequest("upload ended inside a form part")
                    self.buf.extend(data)
                    continue
                if self.buf.startswith(self.start_delim) \
                        and (len(self.buf) >= len(self.start_delim)):
                    self._empty_body()
                    return b""
                self.at_start = False
            idx = self.buf.find(self.delim)
            if idx >= 0:
                payload = bytes(self.buf[:idx])
                after = bytes(self.buf[idx + len(self.delim):])
                self.buf.clear()
                self._finish_boundary(after)
                return payload
            if len(self.buf) > keep:
                payload = bytes(self.buf[:-keep])
                del self.buf[:-keep]
                return payload
            data = self.reader.read(READ_CHUNK)
            if not data:
                raise BadRequest("upload ended before a form boundary")
            self.buf.extend(data)

    def drain(self):
        while self.read():
            pass


def parse(environ, handlers):
    """Parse a multipart body, dispatching each part to handlers[name].

    Every handler receives (Part, BodyReader) and must read the reader to
    EOF.  Returns True on success; raises BadRequest otherwise.
    """
    ctype = environ.get("CONTENT_TYPE", "")
    if not ctype.lower().startswith("multipart/form-data"):
        raise BadRequest("expected a multipart/form-data upload")
    m = _RE_BOUNDARY.search(ctype)
    if not m:
        raise BadRequest("multipart boundary is missing")
    boundary = m.group(1).encode("latin-1")
    raw_total = environ.get("CONTENT_LENGTH")
    if raw_total is None:
        raise BadRequest("Content-Length is required")
    try:
        total = int(raw_total)
    except ValueError:
        raise BadRequest("Content-Length is not a number")
    if total <= 0:
        raise BadRequest("request body is empty")
    reader = Reader(environ["wsgi.input"], total)

    first_delim = b"--" + boundary
    line = reader.readline()
    while line and line.rstrip(b"\r\n") != first_delim:
        line = reader.readline()
    if not line:
        raise BadRequest("multipart preamble never reached a boundary")

    while True:
        headers = {}
        hbytes = 0
        while True:
            line = reader.readline()
            if not line:
                raise BadRequest("upload ended inside multipart headers")
            if line in (b"\r\n", b"\n"):
                break
            hbytes += len(line)
            if hbytes > MAX_HEADER_BYTES:
                raise BadRequest("multipart headers are too large")
            if b":" not in line:
                raise BadRequest("malformed multipart header")
            key, val = line.split(b":", 1)
            headers[key.strip().lower().decode("latin-1")] = \
                val.strip().decode("latin-1")
        disposition = headers.get("content-disposition", "")
        if not disposition.lower().startswith("form-data"):
            raise BadRequest("unexpected multipart part")
        nm = _RE_NAME.search(disposition)
        name = nm.group(1) if nm else ""
        fm = _RE_FILENAME.search(disposition)
        part = Part(name, fm.group(1) if fm else None,
                    headers.get("content-type"))
        handler = handlers.get(name)
        if handler is None:
            raise BadRequest("unexpected form field %r" % (name,))
        body = BodyReader(reader, boundary)
        handler(part, body)
        if not body.done:
            body.drain()
        if body.final:
            return True
    return True
