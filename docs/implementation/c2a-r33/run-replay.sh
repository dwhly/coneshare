#!/bin/sh
set -eu
cd "$(dirname "$0")/../../.."
exec /root/work/sign-product/send-venv/bin/python docs/implementation/c2a-r33/replay29_adapter.py 6c42f99b "$(pwd)" "${1:-/tmp/d1-replay}" --family all
