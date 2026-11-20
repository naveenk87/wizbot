#!/bin/sh
# Apply database migrations, then start the API (or whatever command was passed).
set -e
if [ "${RUN_MIGRATIONS:-true}" = "true" ]; then
  alembic upgrade head
fi
exec "$@"
