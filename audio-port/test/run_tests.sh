#!/bin/sh
# Runs port_client.py against a throwaway modem73: spare ports, --ptt none,
# an empty settings file, and fake_audio.py as the sound card. Never keys a
# radio and doesn't touch a modem73 already running on the default ports.
#   audio-port/test/run_tests.sh [test ...]
set -e
here=$(cd "$(dirname "$0")" && pwd)
top=$(cd "$here/../.." && pwd)
work=$(mktemp -d)
trap 'kill $m73 $fake 2>/dev/null; wait 2>/dev/null; rm -rf "$work"' EXIT
: > "$work/settings"
python3 -I "$here/fake_audio.py" 9700 --record "$work/tx.s16" ${FAKE_ARGS---echo} &
fake=$!
sleep 0.3
"$top/modem73" -h --config "$work/settings" --ptt none -d tcp:127.0.0.1:9700 \
    -p 9701 --control-port 9773 --audio-port 9774 $M73_ARGS > "$work/modem73.log" 2>&1 &
m73=$!
sleep 2
status=0
TX_RECORD="$work/tx.s16" python3 -I "$here/port_client.py" --port 9774 "$@" || status=$?
if [ $status -ne 0 ]; then echo "--- modem73 log"; tail -40 "$work/modem73.log"; fi
if [ -n "$KEEP_LOG" ]; then cp "$work/modem73.log" "$KEEP_LOG"; fi
exit $status
