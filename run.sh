#!/bin/sh
set -e

# access log: stdout by default, a file path, or empty to turn it off (the proxy usually logs requests too)
ACCESS_LOG="${GUNICORN_ACCESS_LOG--}"
set --
if [ -n "$ACCESS_LOG" ]; then
  set -- --access-logfile "$ACCESS_LOG"
fi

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
  --chdir /app/ \
  "$@" \
  app:app
