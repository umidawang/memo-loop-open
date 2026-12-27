#!/bin/bash
# 双击启动。第一次会装依赖，之后直接开。关掉这个窗口就停了。
cd "$(dirname "$0")" || exit 1
command -v ffmpeg >/dev/null || [ -x /opt/homebrew/bin/ffmpeg ] || [ -x /usr/local/bin/ffmpeg ] || { echo "先装 ffmpeg：brew install ffmpeg"; exit 1; }
if [ ! -x .venv/bin/python ]; then
  PY=""
  for p in python3.14 python3.13 python3.12 python3.11 python3; do
    for d in "" /opt/homebrew/bin/ /usr/local/bin/; do
      [ -z "$PY" ] && command -v "$d$p" >/dev/null && "$d$p" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null && PY="$d$p"
    done
  done
  [ -n "$PY" ] || { echo "要 Python 3.11 以上：brew install python"; exit 1; }
  echo "第一次启动，正在装依赖……"
  "$PY" -m venv .venv && .venv/bin/pip install -q -r requirements.txt || { echo "依赖没装好"; exit 1; }
fi
exec .venv/bin/python web_app.py "$@"
