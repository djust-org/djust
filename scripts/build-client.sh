#!/bin/bash
# Build djust's browser client bundles (client.js, client-core.js, chunks/*.js,
# debug-panel.js, minified/compressed siblings, and client-sizes.json) via the
# TypeScript + esbuild pipeline in scripts/build-client.mjs (#4526).
#
# Preserves `bash scripts/build-client.sh` / `make build-js` / pre-commit entry
# compatibility.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
exec node "$SCRIPT_DIR/build-client.mjs" "$@"
