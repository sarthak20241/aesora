#!/bin/sh
set -eu

cd "$(dirname "$0")/.."
uv run --locked --env-file .env alembic upgrade head
exec uv run --locked --env-file .env uvicorn app.main:app --host 127.0.0.1 --port 8000 --no-access-log
