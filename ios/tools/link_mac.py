#!/usr/bin/env python3
"""把连这台 Mac 的密钥和地址放进 App（Resources/sync.json）。先启动 server，再运行本脚本，然后编译安装。

sync.json 等于你这台 Mac 的钥匙：别提交、别把编译出来的包发给别人。
"""
import json
import os
import ssl
import sys
import urllib.request

HOME = os.path.expanduser(os.environ.get("MEMOLOOP_HOME") or "~/Library/Application Support/MemoLoopOpen")
OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "Resources", "sync.json")

try:
    with open(os.path.join(HOME, "phone_sync", "app.json"), encoding="utf-8") as f:
        conf = json.load(f)
    # 只连本机回环地址，证书是自己签的
    req = urllib.request.Request(f"https://127.0.0.1:{conf['port']}/v1/hello", headers={"Authorization": "Bearer " + conf["token"]})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=ssl._create_unverified_context()))
    with opener.open(req, timeout=10) as r:
        conf["lan"] = json.load(r)["lan"]
except OSError as e:
    sys.exit(f"连不上本机服务，先运行 server/start.command（{e}）")
os.makedirs(os.path.dirname(OUT), exist_ok=True)
with os.fdopen(os.open(OUT, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
    json.dump(conf, f)
print("好了。App 会连：", conf["host"], *conf["lan"], conf["public"] or "（没填外网地址，只能在同一个网络里同步）")
