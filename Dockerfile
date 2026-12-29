# Pushed 2026-10-22; both stages use the same base.
FROM python:3.12.15-slim-trixie@sha256:a0f57064cbdcd6285fa45f51237ab0b35ea8ebaed06a1f5973e89e19dfb86704 AS build
COPY requirements.txt /tmp/requirements.txt
# Wheels only and every hash checked, so nothing is compiled or fetched unpinned.
RUN python -m venv --without-pip /opt/venv \
    && pip --python /opt/venv/bin/python install --no-cache-dir --disable-pip-version-check \
        --require-hashes --no-deps --only-binary :all: -r /tmp/requirements.txt

FROM python:3.12.15-slim-trixie@sha256:a0f57064cbdcd6285fa45f51237ab0b35ea8ebaed06a1f5973e89e19dfb86704
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PUID=1000 \
    PGID=1000 \
    UMASK=022 \
    HOST=0.0.0.0 \
    PORT=8000
# The default paths are relative (./config/.env, ./db/db.sqlite, ./hentai/, ./log/), so this
# folder alone puts them in the volumes. Setting LIBRARY_PATH here instead would override the
# stored setting on every start. HOST must reach past the container's own loopback for a
# published port to work at all.
WORKDIR /app
COPY --from=build /opt/venv /opt/venv
COPY migrations/ migrations/
COPY app/ app/
COPY --chmod=0755 packaging/entrypoint.sh /usr/local/bin/entrypoint.sh
VOLUME ["/app/config", "/app/db", "/app/hentai", "/app/log"]
EXPOSE 8000
# uvicorn re-raises SIGTERM after its shutdown, which kills the process before its stop line
# whenever it is not PID 1 (docker run --init); SIGINT ends the same shutdown with exit 0.
STOPSIGNAL SIGINT
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD ["python", "-I", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/api/health' % os.environ.get('PORT', '8000'), timeout=4)"]
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["python", "-m", "app.cli", "serve"]
