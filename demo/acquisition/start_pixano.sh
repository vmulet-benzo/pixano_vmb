#!/usr/bin/env bash
# =====================================
# Copyright: CEA-LIST/DIASI/SIALV/LVA
# Author : pixano@cea.fr
# License: CECILL-C
# =====================================
#
# Start Pixano from this repository for the acquisition demo.
#
# Usage: demo/acquisition/start_pixano.sh <data dir> [port]
#
# It initialises the data directory if needed, refuses to start without ffmpeg and ffprobe (the LeRobot
# import extracts the video frames with them), builds the legacy UI if it was never built, and runs
# `pixano server run` with a LanceDB memory pool large enough for the add imports. No PostgreSQL is
# needed: the demo server runs without the job queue.
#
# Environment:
#   LANCE_MEM_POOL_SIZE  LanceDB's memory pool, in bytes (default 2147483648).
#   PIXANO_DEMO_HOST     The address the server listens on (default 127.0.0.1, this machine only).

set -euo pipefail

readonly DEFAULT_PORT=7492
readonly DEFAULT_HOST=127.0.0.1
# An add import whose new rows exceed about 100 MB in one table fails inside LanceDB with the default
# pool, and leaves a record without frames. 2 GiB carried an add of 209 MB.
readonly DEFAULT_LANCE_MEM_POOL_SIZE=2147483648
readonly LEGACY_UI_INDEX="src/pixano/api/legacy_dist/index.html"
readonly LEGACY_UI_APP="ui/apps/pixano"

usage() {
  echo "usage: $0 <data dir> [port]" >&2
  echo "  port defaults to ${DEFAULT_PORT}; LANCE_MEM_POOL_SIZE and PIXANO_DEMO_HOST can be set." >&2
}

fail() {
  echo "error: $*" >&2
  exit 1
}

if [ "$#" -lt 1 ] || [ "$#" -gt 2 ]; then
  usage
  exit 2
fi

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repository="$(cd "${script_dir}/../.." && pwd)"
port="${2:-${DEFAULT_PORT}}"
host="${PIXANO_DEMO_HOST:-${DEFAULT_HOST}}"

for tool in uv ffmpeg ffprobe; do
  command -v "${tool}" > /dev/null 2>&1 || fail "${tool} is not installed (brew install ${tool/ffprobe/ffmpeg})."
done

# uv runs from the repository: the data directory must be an absolute path.
mkdir -p "$1"
data_dir="$(cd "$1" && pwd)"
if [ ! -d "${data_dir}/library" ]; then
  uv run --directory "${repository}" pixano init "${data_dir}"
fi

if [ ! -f "${repository}/${LEGACY_UI_INDEX}" ]; then
  command -v pnpm > /dev/null 2>&1 || fail "pnpm is needed once, to build the UI (${LEGACY_UI_APP})."
  echo "Building the UI once (${LEGACY_UI_APP})..."
  pnpm -C "${repository}/${LEGACY_UI_APP}" run build
fi

export LANCE_MEM_POOL_SIZE="${LANCE_MEM_POOL_SIZE:-${DEFAULT_LANCE_MEM_POOL_SIZE}}"
if [ -n "${PIXANO_DATABASE_URL:-}" ]; then
  echo "PIXANO_DATABASE_URL is set in this shell: the demo server runs without it."
fi
unset PIXANO_DATABASE_URL

echo "Pixano: http://${host}:${port}  (data ${data_dir}, LANCE_MEM_POOL_SIZE=${LANCE_MEM_POOL_SIZE})"
exec uv run --directory "${repository}" pixano server run "${data_dir}" --host "${host}" --port "${port}"
