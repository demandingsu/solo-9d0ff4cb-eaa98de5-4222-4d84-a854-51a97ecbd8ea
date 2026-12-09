# 交接镜像 · 分卷台

A tiny web service that lists and serves the volumes inside a concatenated
USTAR handover image.

The scanning station joins several handover volumes into one image.  Every
volume is 512-byte aligned, contains only regular files and hard links, and
ends with **two consecutive 512-byte zero blocks**.  Extra zero blocks
between volumes are padding: they stay in the image and belong to no
volume.

A librarian uploads the image on the web page and sees every confirmed
volume's start/end offsets.  **Intact volumes can be downloaded one by
one** — the bytes served are exactly the image's original bytes for that
range, hard links included (a hard link is only ever resolved against
entries of the *same* volume when a volume is validated).

A volume whose boundary is confirmed is **never re-split**: a complete TAR
embedded in a member's payload stays an ordinary payload.

## Bad headers and candidates

A header that fails checksum or format validation makes the current
volume's boundary undeterminable — its declared payload length cannot be
trusted.  The service then

* marks the **bad header offset** (with the offset of the volume it
  belonged to and how many entries were read before it), and
* probes later 512-aligned offsets for **candidate volumes**: ranges that
  parse cleanly, end right at a double-zero block, and pass validation on
  their own.

Candidates may overlap (a real volume and a TAR embedded in some payload
both qualify).  Each candidate is listed with its own range; whichever one
the librarian selects, only the original bytes of that range are
downloaded.  The probe has a work budget, so a pathological image cannot
keep the service busy forever; if the budget runs out the listing says so.

## Run with Docker Compose

```sh
docker compose up --build
# open http://localhost:8080
```

The image is `python:3.11-slim` with no third-party packages.  One process
runs under `wsgiref`; the container needs no volume mounts.

## What the page does

1. Choose an image file and upload; progress is shown for the upload.
2. The result lists every confirmed volume: index, start offset, end
   offset, byte count, entry count, a member-name preview, and its state.
   * **完好** (intact) volumes have a download button.
   * Volumes whose boundary is known but that fail validation (dangling
     hard link, duplicate name, unsupported member type, short terminator)
     are listed with their problems and offer no download.
3. If a bad header was found, a card shows its offset and reason, and the
   candidate table lists every candidate range (overlaps flagged), each
   with its own download button.
4. Downloads are the original bytes of exactly the listed range —
   `[start, end)` including the volume's two terminating zero blocks.

## The sample image

`sample/handover-image.tar` stitches three volumes the way the station
does:

| volume | contents |
|---|---|
| 0 | two small manifest files |
| — | six extra zero blocks of padding (stay in the image, in no volume) |
| 1 | `page-01.tif` … `page-04.tif`: four names sharing one 8 MiB body through hard links (forward links, a two-hop chain) |
| 2 | `bundle/inner.tar` — a regular file whose payload is itself a complete TAR — plus a hard link to it |

Regenerate it (optionally with a different body size) with:

```sh
python3 -m app.samplevol sample/handover-image.tar [BODY_BYTES]
```

## Memory

The service is a single process and never buffers the image, a volume, or
a member payload:

* the upload is streamed by a small multipart parser straight to a
  temporary file;
* the scan reads 512-byte header blocks and seeks over payloads;
* validation keeps only the entries of the volume being checked;
* downloads `pread` 1 MiB blocks from an already-open descriptor.

Measured peak VmHWM for an image whose bodies total 64 MiB (service idle
vs. while listing and fetching):

```
idle 20176 KiB → scan 20440 KiB → downloads done 23156 KiB   (+2.9 MiB, budget +32 MiB)
```

`tests/test_service.py` asserts this bound on every run.

## API

| endpoint | meaning |
|---|---|
| `GET /` | the upload / listing page |
| `POST /api/scan` | multipart upload (field `image`) → volume list, bad header, candidates |
| `GET /api/download/{image_id}/v{index}` | an intact confirmed volume |
| `GET /api/download/{image_id}/c{start}-{end}` | a candidate range |
| `GET /api/info`, `GET /healthz` | limits / liveness |

The scan response is JSON:

```json
{
  "ok": true,
  "image_id": "…",
  "image_bytes": 8402944,
  "volumes": [
    {"index": 0, "start": 0, "end": 3072, "bytes": 3072, "entries": 2,
     "intact": true, "names": ["manifest/index.txt", "…"],
     "download_url": "api/download/…/v0", "filename": "volume-00-0-3072.tar",
     "problems": []}
  ],
  "bad_header": null,
  "candidates": [],
  "candidate_search_truncated": false,
  "padding_bytes": 3072
}
```

With a bad header, `bad_header` is
`{"code": "checksum", "offset": …, "volume_start": …, "entries_before": …}`
and `candidates` holds `{"start", "end", "entries", "overlap",
"download_url"}` objects.  Uploaded images are kept for downloads for
`JOB_TTL_SECONDS` (default 1800) and then reaped.

## Command-line helper

```sh
python3 -m app.cli IMAGE.tar                      # list volumes + candidates
python3 -m app.cli IMAGE.tar --extract S E OUT.tar  # copy one byte range
```

## Tests

```sh
python3 -m unittest discover -s tests -v
```

Covers exact volume offsets with inter-volume padding, original-byte
downloads with hard links preserved, embedded TARs not being re-split,
hard-link scoping within one volume, defective terminators, bad-header
offset reporting, overlapping candidates with exact-range downloads,
truncation, and the +32 MiB RSS bound for a 64 MiB-body image.

## Layout

```
app/server.py     WSGI app: UI, upload, scan, range downloads
app/tarvol.py     image scanner: volume walk, validation, candidate probe
app/multipart.py  bounded multipart parser (no whole-part buffering)
app/samplevol.py  sample image generator (three volumes, padding, links)
app/cli.py        command-line listing / range extraction
sample/           bundled sample image
tests/            end-to-end tests
Dockerfile, docker-compose.yml
```
