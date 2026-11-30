#!/usr/bin/env bash
# Build and copy the shipped Vite assets, independent of the caller's directory.
set -euo pipefail
cd "$(dirname "$0")/.."
exec python3 -m scripts.publish_vite_assets
