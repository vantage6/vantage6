#!/bin/sh

echo "[server.sh start]"

HTTP_PORT="${V6_PROXY_PORT:-80}"
GEVENT="${UWSGI_GEVENT:-100}"

# check if environment variable is set
if [ -z "$VANTAGE6_CONFIG_LOCATION" ]; then
    echo "VANTAGE6_CONFIG_LOCATION is not set"
    echo "  using default location /mnt/config.yaml"
    VANTAGE6_CONFIG_LOCATION="/mnt/config.yaml"
fi


# initialize the database
python -m vantage6.algorithm.store.init_db "${VANTAGE6_CONFIG_LOCATION}"
status=$?
if [ "$status" -ne 0 ]; then
    echo "ERROR: failed to initialize algorithm store database" >&2
    exit "$status"
fi

# start the algorithm store. uWSGI allocates memory per allowed file descriptor, so
# cap them: some container runtimes allow ~1 billion, which costs gigabytes.
exec uwsgi \
    --http ":${HTTP_PORT}" \
    --gevent "${GEVENT}" \
    --max-fd 65536 \
    --http-websockets \
    --master \
    --callable app \
    --disable-logging \
    --wsgi-file /vantage6/vantage6-algorithm-store/vantage6/algorithm/store/wsgi.py \
    --pyargv "${VANTAGE6_CONFIG_LOCATION}"

echo "[server.sh exit]"
