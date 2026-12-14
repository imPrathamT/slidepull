# SlidePull web app: python:3.12-slim + ffmpeg, listening on :8000
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    SLIDEPULL_DATA_DIR=/data \
    SLIDEPULL_WORKERS=2

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md ./
COPY slidepull ./slidepull
RUN pip install . \
    && useradd --create-home --uid 10001 slidepull \
    && mkdir -p /data && chown slidepull:slidepull /data

USER slidepull
VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=4).status == 200 else 1)"

CMD ["slidepull", "serve", "--host", "0.0.0.0", "--port", "8000", "--data-dir", "/data"]
