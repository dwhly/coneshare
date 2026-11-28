#!/bin/sh
set -eu
cd "$(dirname "$0")/../../.."
exec /root/work/sign-product/send-venv/bin/python docs/implementation/c2a-r33/run_full_suite.py --output "${1:-/tmp/d1-full-suite}" --jobs 2
