#!/bin/sh
set -e

# gthread workers keep the proxy's keep-alive connections and don't block a whole
# worker on one slow file download; requests are short, so a few threads per worker suffice.
exec gunicorn \
  --worker-class gthread \
  -w "${GUNICORN_WORKERS:-2}" \
  --threads "${GUNICORN_THREADS:-4}" \
  -b "${GUNICORN_BIND:-0.0.0.0:9000}" \
  --keep-alive "${GUNICORN_KEEP_ALIVE:-5}" \
  --max-requests "${GUNICORN_MAX_REQUESTS:-1000}" \
  --max-requests-jitter "${GUNICORN_MAX_REQUESTS_JITTER:-100}" \
  --forwarded-allow-ips "${FORWARDED_ALLOW_IPS:-127.0.0.1}" \
  --access-logfile "${GUNICORN_ACCESS_LOG:--}" \
  --chdir /app/ \
  app:app
