#!/bin/sh
# Build native helpers + python env for skydive-peek.
set -e
cd "$(dirname "$0")"
mkdir -p bin perception/bin
swiftc -O native/skydive_native.swift -o bin/skydive_native
swiftc -O native/skydive_cg.swift -o bin/skydive_cg
swiftc -O native/skydive_peek.swift -o perception/bin/skydive-peek
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
echo "built. try: ./bin/skydive info"
