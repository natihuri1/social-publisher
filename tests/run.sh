#!/bin/sh
# Runs one end-to-end test against the mock APIs: tests/run.sh flow | tests/run.sh mcp
# Starts the mock (port 9001) and a fresh app (port 8080, data in tests/.tmp), then stops both.
set -u
cd "$(dirname "$0")/.."
PY="${PY:-.venv/bin/python}"
rm -rf tests/.tmp
M=http://127.0.0.1:9001
"$PY" -m uvicorn tests.mock_api:app --port 9001 --log-level warning &
MOCK=$!
DATA_DIR=tests/.tmp PUBLIC_URL=http://127.0.0.1:8080 OWNER_EMAIL=owner@example.com ALLOW_PRIVATE_URLS=1 \
TICK_SECONDS=1 POLL_SECONDS=0.2 GRAPH_BASE=$M FB_DIALOG_URL=$M/dialog GOOGLE_AUTH_URL=$M/gdialog \
GOOGLE_TOKEN_URL=$M/gtoken GOOGLE_USERINFO_URL=$M/guserinfo YT_API_BASE=$M/yt YT_UPLOAD_URL=$M/ytstart \
YT_THUMB_URL=$M/ytthumb "$PY" -m uvicorn app.main:app --port 8080 --log-level warning &
APP=$!
trap 'kill $MOCK $APP 2>/dev/null' EXIT
sleep 3
"$PY" "tests/run_${1:-flow}.py"
