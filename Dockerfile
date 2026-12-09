FROM python:3.11-slim

# No third-party packages: the service is a plain WSGI app using only the
# Python standard library.
WORKDIR /srv
COPY app /srv/app
COPY sample /srv/sample

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=8080 \
    TMP_DIR=/var/tmp/ustar-split \
    MAX_UPLOAD_BYTES=1073741824

RUN mkdir -p /var/tmp/ustar-split
EXPOSE 8080

# Single process keeps the memory promise: no prefork workers, no gunicorn
# threads buffering request bodies.
CMD ["python", "-m", "app.server"]
