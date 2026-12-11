# MuseHub — works on amd64 and arm64 (ARM64 builds natively, e.g. on a VPS).
FROM python:3.11-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    MUSEHUB_DB=/data/musehub.db \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    HOME=/tmp

WORKDIR /app

# curl_cffi ships prebuilt wheels for cpython 3.11 on manylinux aarch64/x86_64.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Headless Chromium for "Email 驗證碼／密碼登入自動抓 Cookie".
# --with-deps installs the Debian ARM64/amd64 system libraries Chromium needs;
# libatomic1 is required by Playwright's bundled node driver on arm64.
# The browser lives in /ms-playwright and must be readable by the non-root user.
RUN apt-get update \
 && apt-get install -y --no-install-recommends libatomic1 \
 && playwright install --with-deps chromium \
 && chmod -R a+rX /ms-playwright \
 && rm -rf /var/lib/apt/lists/*

COPY app ./app

RUN mkdir -p /data && useradd -m -u 10001 musehub && chown -R musehub:musehub /data /app
USER musehub

EXPOSE 8080
VOLUME ["/data"]

# Chromium needs a writable HOME and /tmp when the container runs as an
# arbitrary HUB_UID (docker-compose passes HUB_UID:HUB_GID from .env).
ENV HOME=/tmp

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=4).status==200 else 1)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080", "--proxy-headers", "--forwarded-allow-ips", "*"]
