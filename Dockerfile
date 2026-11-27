FROM python:3.13-alpine

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    FILES_DIR=/app/files \
    TRUSTED_PROXIES=1

WORKDIR /app

# dependencies first, so code changes don't reinstall them
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt gunicorn

COPY . .
RUN chmod +x /app/run.sh \
    && adduser -D -H -u 1000 app

USER app
EXPOSE 9000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.getenv('GUNICORN_BIND', '0.0.0.0:9000').rsplit(':', 1)[1], timeout=4)"

ENTRYPOINT ["/app/run.sh"]
