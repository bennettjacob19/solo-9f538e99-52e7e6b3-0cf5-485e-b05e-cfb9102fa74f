FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DATA_DIR=/data \
    BODY_QUOTA_BYTES=268435456 \
    DEFAULT_CHUNK_SIZE=524288 \
    MAX_CHUNK_BYTES=8388608 \
    UPLOAD_STALE_SECONDS=300 \
    REAPER_INTERVAL_SECONDS=20 \
    SEED_SAMPLES=1 \
    SPARSE_MAX_LOGICAL_BYTES=67108864 \
    SPARSE_CHUNK_BYTES=65536

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh \
    && mkdir -p /data \
    && useradd --create-home --uid 10001 archive \
    && chown -R archive:archive /data /app

USER archive
VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4).status==200 else 1)"

ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["gunicorn", "-w", "1", "-k", "gthread", "--threads", "16", "--bind", "0.0.0.0:8000", "--access-logfile", "-", "--error-logfile", "-", "app.wsgi:app"]
