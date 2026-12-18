#!/bin/sh
set -eu

persistent_raw=$(printf '%s' "${SKYBELL_PERSISTENT_STREAM:-false}" | tr '[:upper:]' '[:lower:]')
case "$persistent_raw" in
    1|true|yes|on)
        persistent=1
        ;;
    *)
        persistent=0
        ;;
esac

if [ "$persistent" -eq 0 ]; then
    exec go2rtc -config /config/go2rtc.yaml "$@"
fi

go2rtc -config /config/go2rtc.yaml "$@" &
GO2RTC_PID=$!

python3 -m skybell keepalive &
KEEPALIVE_PID=$!

cleanup() {
    kill -TERM "$KEEPALIVE_PID" 2>/dev/null || true
    kill -TERM "$GO2RTC_PID" 2>/dev/null || true
    wait "$KEEPALIVE_PID" 2>/dev/null || true
    wait "$GO2RTC_PID" 2>/dev/null || true
}

trap cleanup INT TERM

set +e
wait "$GO2RTC_PID"
rc=$?
kill -TERM "$KEEPALIVE_PID" 2>/dev/null || true
wait "$KEEPALIVE_PID" 2>/dev/null || true
exit "$rc"
