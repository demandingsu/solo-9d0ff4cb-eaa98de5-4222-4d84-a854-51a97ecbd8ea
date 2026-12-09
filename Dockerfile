FROM python:3.11-slim

# No third-party packages: the service is a plain WSGI app using only the
# Python standard library.
WORKDIR /srv
COPY app /srv/app
COPY sample /srv/sample

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=8080 \
    TMP_DIR=/var/tmp/ustar-fill \
    MAX_UPLOAD_BYTES=536870912 \
    MAX_PAGES=65536

RUN mkdir -p /var/tmp/ustar-fill
EXPOSE 8080

# Single process keeps the memory promise: no prefork workers, no gunicorn
# threads buffering request bodies.
CMD ["python", "-m", "app.server"]
