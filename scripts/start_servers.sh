#!/usr/bin/env bash
set -e

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$DIR"

echo "=== Starting Candidly AI Platform Services ==="

# A listening port alone does not prove the API or database is ready.
wait_for_candidly_health() {
    local url="$1"
    local attempt
    for attempt in {1..20}; do
        if curl --noproxy '*' --fail --silent --max-time 2 "$url" |
            "$DIR/.venv/bin/python" -c 'import json, sys
try:
    data = json.load(sys.stdin)
except ValueError:
    sys.exit(1)
sys.exit(0 if isinstance(data, dict) and data.get("status") == "healthy" and data.get("database") == "Connected" else 1)'; then
            return 0
        fi
        sleep 1
    done
    echo "Could not verify Candidly at $url. Check PostgreSQL and the API server." >&2
    return 1
}

# 1. Start Backend (FastAPI / Uvicorn)
if lsof -iTCP:8000 -sTCP:LISTEN -t >/dev/null 2>&1; then
    echo "Backend already running on port 8000 (PID $(lsof -i :8000 -t | head -n 1))"
else
    echo "Starting Uvicorn backend on port 8000..."
    nohup "$DIR/.venv/bin/uvicorn" backend.app.main:app --host 0.0.0.0 --port 8000 --reload </dev/null >/dev/null 2>&1 &
fi

wait_for_candidly_health http://127.0.0.1:8000/api/health

# 2. Start Frontend (Vite)
if lsof -iTCP:3000 -sTCP:LISTEN -t >/dev/null 2>&1; then
    echo "Frontend already running on port 3000 (PID $(lsof -i :3000 -t | head -n 1))"
else
    echo "Starting Vite frontend on port 3000..."
    cd "$DIR/frontend"
    nohup npm run dev -- --strictPort </dev/null >/dev/null 2>&1 &
fi

wait_for_candidly_health http://localhost:3000/api/health
echo "=== Frontend, API and PostgreSQL ready at http://localhost:3000 ==="
