#!/bin/sh
set -eu
set -- --host 0.0.0.0 --port "${MINERU_API_PORT:-8000}" \
  --tier "${MINERU_V1_TIER:-advanced}" --upload-dir /var/lib/mineru-api \
  --concurrency "${MINERU_V1_CONCURRENCY:-1}" \
  --task-timeout "${MINERU_PARSE_TIMEOUT_SECONDS:-1200}" \
  --retention-seconds "${MINERU_API_RETENTION_SECONDS:-86400}" \
  --url-timeout "${MINERU_V1_URL_TIMEOUT:-60}"
if [ "${MINERU_ENABLE_VLM_PRELOAD:-false}" = true ]; then set -- "$@" --preload-models; fi
if [ "${MINERU_V1_ALLOW_HTTP_SOURCE:-false}" = true ]; then set -- "$@" --allow-http-source; fi
if [ "${MINERU_V1_DISABLE_IMAGE_ANALYSIS:-false}" = true ]; then set -- "$@" --disable-image-analysis; fi
if [ -n "${MINERU_V1_API_KEY:-}" ]; then set -- "$@" --api-key "$MINERU_V1_API_KEY"; fi
exec python3 -m mineru.kit.main api-server "$@"
