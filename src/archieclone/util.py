"""共用工具：執行外部指令、紀錄檔、單位格式化。"""

from __future__ import annotations

import datetime as _dt
import logging
import os
import shlex
import subprocess
from pathlib import Path

LOG_DIR = Path(os.environ.get("ARCHIE_LOG_DIR", "/tmp/archie-clone"))
log = logging.getLogger("archieclone")
_log_path: Path | None = None


class CommandError(RuntimeError):
    def __init__(self, cmd: list[str], rc: int, out: str, err: str):
        self.cmd, self.rc, self.out, self.err = cmd, rc, out, err
        tail = (err or out).strip().splitlines()[-3:]
        super().__init__(f"指令失敗（{rc}）：{shlex.join(cmd)}\n" + "\n".join(tail))


def setup_logging() -> Path:
    """建立紀錄檔（放在 RAM 的 /tmp，絕不寫到任何硬碟）。"""
    global _log_path
    if _log_path:
        return _log_path
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    _log_path = LOG_DIR / f"clone-{stamp}.txt"
    handler = logging.FileHandler(_log_path, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.DEBUG)
    from . import AUTHOR, __version__
    log.info("硬碟完全拷貝 v%s  作者：%s", __version__, AUTHOR)
    return _log_path


def log_path() -> Path | None:
    return _log_path


def run(cmd: list[str], *, check: bool = True, input: str | None = None,
        timeout: float | None = None) -> subprocess.CompletedProcess:
    """執行指令並記錄。不經過 shell，避免引號問題。"""
    log.debug("$ %s", shlex.join(cmd))
    p = subprocess.run(cmd, capture_output=True, text=True, input=input, timeout=timeout,
                       env={**os.environ, "LC_ALL": "C"})
    if p.stdout.strip():
        log.debug("stdout: %s", p.stdout.strip()[-4000:])
    if p.stderr.strip():
        log.debug("stderr: %s", p.stderr.strip()[-4000:])
    if check and p.returncode != 0:
        raise CommandError(cmd, p.returncode, p.stdout, p.stderr)
    return p


def human(n: float, unit: str = "B") -> str:
    """十進位單位（和硬碟廠商標示一致）。"""
    for prefix in ("", "K", "M", "G", "T", "P"):
        if abs(n) < 1000 or prefix == "P":
            if prefix == "":
                return f"{int(n)} {unit}"
            return f"{n:.1f} {prefix}{unit}" if n < 100 else f"{n:.0f} {prefix}{unit}"
        n /= 1000
    return f"{n} {unit}"


def human_duration(sec: float) -> str:
    sec = int(max(0, sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h} 時 {m} 分"
    if m:
        return f"{m} 分 {s} 秒"
    return f"{s} 秒"


def align_down(v: int, a: int) -> int:
    return v // a * a


def align_up(v: int, a: int) -> int:
    return -(-v // a) * a
