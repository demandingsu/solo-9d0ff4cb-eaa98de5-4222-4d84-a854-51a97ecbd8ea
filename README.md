# 拓片卷 · 阅图补齐

A tiny web service that repairs a page-tile volume for a page-view site.

The viewer only accepts regular files inside the TAR. A volume may contain
hard links, and it may link *forward* (to an entry later in the archive) or
through another link before it reaches the body. This service rewrites such a
volume so that **every page name has its own regular file** while keeping each
page's body **byte-for-byte identical**. The result is still an uncompressed
POSIX **USTAR** volume.

If anything is wrong with the volume — duplicate page names, dangling
links, link cycles, a broken header checksum, or a truncated header/payload —
the service refuses to offer the result and reports the member and byte
offset. The UI stays usable and another volume can be converted right away.

## Run with Docker Compose

```sh
docker compose up --build
# open http://localhost:8080
```

The image is `python:3.11-slim` with no third-party packages. One process runs
under `wsgiref`; the container needs no volume mounts.

## What the page does

1. Choose a `.tar` volume (only regular files and hard links).
2. Upload and convert. Progress is shown for the upload.
3. The result card shows
   * the page count,
   * **the exact number of bytes the converted volume needs**,
   * the free space measured at conversion time and the remaining space,
   * a download button — **shown only when the result fits**.
4. On rejection, the card names the offending member and byte offset
   (in the uploaded file), and the download button is not rendered.

The free-space number in the UI is the service's own view of free space
(container disk / cgroup limit), not the browser's disk. A conversion is
atomic in the sense that a rejected volume never yields bytes.

## The sample volume

`sample/shared-body.tar` (64 MiB + 4 headers) uses exactly four page names
sharing one 64 MiB body:

| member in the sample | type | points to |
|---|---|---|
| `page-01.tif` | hard link | `page-02.tif` (forward link, two hops) |
| `page-02.tif` | hard link | `page-04.tif` |
| `page-03.tif` | hard link | `page-04.tif` |
| `page-04.tif` | regular file | — carries the 64 MiB body |

Converting it produces a 256 MiB + 2 KiB volume (~268.4 MB) in which
`page-01.tif` … `page-04.tif` are all regular files holding the same bytes.
Regenerate it with:

```sh
python3 -m app.samplevol sample/shared-body.tar
```

## Memory

The service is a single process. It never buffers a whole volume, a whole
part, or a whole page:

* the upload is streamed by a small multipart parser straight to a
  temporary file;
* the header scan seeks over payloads;
* conversion seeks to the source range and copies **one** 1 MiB buffer,
  regardless of the size of the body or the number of pages sharing it;
* download does `pread` of 1 MiB blocks from an already-open file.

Measured peak VmHWM for the bundled sample (service idle vs. while
converting + downloading):

```
idle 20632 KiB → 23696 KiB   (+3 MiB, well under the +32 MiB budget)
```

`tests/test_service.py` asserts this bound on every run.

## Rejection report format

Rejections are HTTP 422 with a JSON body:

```json
{
  "ok": false,
  "error": {
    "code": "dangling",
    "message": "hard link target does not exist in this volume",
    "member": "page-02.tif",
    "offset": 1024,
    "detail": {"target": "missing.tif", "chain": ["page-02.tif"]}
  },
  "checks": [ ... every problem found, with member/offset ... ]
}
```

`offset` is the byte offset of the faulty member header (or of the cut) in
the uploaded volume.

| code | meaning |
|---|---|
| `duplicate` | a page name occurs twice (offset = second occurrence) |
| `dangling` | link target is absent, or the chain ends at a non-file |
| `cycle` | link chain loops |
| `checksum` | header checksum mismatch |
| `truncated` | header or payload cut off |
| `unsupported-type` | a member is neither a regular file nor a hard link |
| `format` | not POSIX ustar |
| `trailing` | junk after the end-of-archive marker |
| `name-too-long` | a page name cannot be expressed in a ustar header |
| `no-space` | converted volume does not fit in free space (no download) |

## Command-line helper

```sh
python3 -m app.cli INPUT.tar OUTPUT.tar
```

Prints the page count, output byte count, and each page's source member,
hop count and offset. Exit code 1 means the volume was rejected.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

Covers conversion of the four-page sample, byte-exact bodies, duplicate
names, dangling links, cycles, checksum corruption, truncation, trailing
garbage, forward/chained links, rejection-then-success, refusal when the
result does not fit, and the +32 MiB RSS bound.

## Layout

```
app/server.py     WSGI app: UI, upload, convert, download, free-space check
app/tarvol.py     USTAR header scanner / resolver / byte-exact rewriter
app/multipart.py  bounded multipart parser (no whole-part buffering)
app/samplevol.py  sample generator (four page names, one 64 MiB body)
app/cli.py        command-line converter
sample/           bundled sample volume
tests/            end-to-end tests
Dockerfile, docker-compose.yml
```
