#!/bin/bash
# 手环功能测试，不用真手环：./run.sh   要有 ffmpeg 和 server/ 的 Python 依赖（PYTHON=... 可以指定解释器）
set -e
H="$(cd "$(dirname "$0")" && pwd)"; W="$(mktemp -d)"; mkdir -p "$W/out"; trap 'rm -rf "$W"' EXIT
D="$H/../../../server/.venv/bin/python"; [ -x "$D" ] || D=python3
"${PYTHON:-$D}" "$H/prepare.py" "$W" & P=$!
swiftc -O -D DEBUG -swift-version 5 "$H"/../../Sources/Band/{Codec,Files,Band,SimBand}.swift "$H/main.swift" -o "$W/bandtest"
wait $P
"$W/bandtest" "$W" codec > "$W/codec.log" 2>&1 & A=$!
R=0; "$W/bandtest" "$W" engine 2>&1 || R=1
wait $A || R=1; cat "$W/codec.log"; exit $R
