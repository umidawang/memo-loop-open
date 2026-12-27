"""所有跟「这台电脑、这个人」有关的东西都从这里取，代码里不写死。

数据放在 MEMOLOOP_HOME（默认 ~/Library/Application Support/MemoLoopOpen），跟代码分开：
录音、数据库、分类设置、手机连接密钥、.env 都在里面，代码目录可以随便更新、随便公开。
"""
import os
import shutil

HOME_DIR = os.path.abspath(os.path.expanduser(
    os.environ.get("MEMOLOOP_HOME") or "~/Library/Application Support/MemoLoopOpen"))
REC_DIR = os.path.join(HOME_DIR, "recordings")
ARCHIVE_DIR = os.path.join(HOME_DIR, "archive")
ENV_FILE = os.path.join(HOME_DIR, ".env")

for _d in (HOME_DIR, REC_DIR):
    os.makedirs(_d, mode=0o700, exist_ok=True)


def _read_env() -> dict:
    out = {}
    try:
        with open(ENV_FILE, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    out[k.strip()] = v.strip().strip("\"'")
    except OSError:
        pass
    return out


_FILE = _read_env()


def env(key: str, default: str = "") -> str:
    """先看环境变量，再看 .env"""
    return (os.environ.get(key) or _FILE.get(key) or default).strip()


# 后台运行时 PATH 很短，补上 Homebrew 和用户自己的 bin，才找得到 ffmpeg、vokie
os.environ["PATH"] = os.pathsep.join(dict.fromkeys(
    [os.path.expanduser("~/.local/bin"), "/opt/homebrew/bin", "/usr/local/bin"]
    + (os.environ.get("PATH") or "/usr/bin:/bin:/usr/sbin:/sbin").split(os.pathsep)))


def which(name: str) -> str:
    return shutil.which(name) or ""
