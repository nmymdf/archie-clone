"""在 QEMU 裡開機 ISO，用按鍵操作文字介面跑完整個複製流程，並截圖。

程式在 QEMU 中會把目前畫面寫到序列埠（ARCHIE:...），本腳本依此判斷進度。
用法：python3 tests/qemu_drive.py ISO 來源映像 目標映像 輸出資料夾
"""
import os
import socket
import subprocess
import sys
import time

ISO, SRC, TGT, OUT = sys.argv[1:5]
Q = os.path.join(OUT, "qemu")
os.makedirs(Q, exist_ok=True)
SERIAL = os.path.join(Q, "serial.log")
HERE = os.path.dirname(os.path.abspath(__file__))
T0 = time.monotonic()


def say(msg):
    print(f"[{time.monotonic() - T0:6.1f}s] {msg}", flush=True)


qemu = subprocess.Popen(["bash", os.path.join(HERE, "qemu_boot.sh"), ISO, SRC, TGT, Q])
mon = socket.socket(socket.AF_UNIX)
for _ in range(300):
    try:
        mon.connect(os.path.join(Q, "mon"))
        break
    except OSError:
        if qemu.poll() is not None:
            raise SystemExit("QEMU 啟動失敗")
        time.sleep(0.2)
else:
    raise SystemExit("連不上 QEMU 監控介面")
mon.settimeout(10)


def _read_prompt():
    buf = b""
    end = time.monotonic() + 15
    while not buf.rstrip().endswith(b"(qemu)") and time.monotonic() < end:
        try:
            buf += mon.recv(4096)
        except socket.timeout:
            break
    return buf.decode(errors="replace")


def hmp(cmd):
    mon.sendall((cmd + "\n").encode())
    return _read_prompt()


_read_prompt()   # 開頭的歡迎訊息
shot_n = [0]


def shot(name):
    path = os.path.join(OUT, f"{name}.png")
    hmp(f"screendump {path} -f png")
    say(f"截圖 {name}")


def key(*names, delay=0.15):
    for n in names:
        hmp(f"sendkey {n}")
        time.sleep(delay)


def serial():
    try:
        return open(SERIAL, errors="replace").read()
    except OSError:
        return ""


def wait_mark(prefix, timeout, shots_every=0, tag=""):
    end = time.monotonic() + timeout
    last = 0
    while time.monotonic() < end:
        for line in serial().splitlines():
            if line.startswith(f"ARCHIE:{prefix}"):
                return line
        if shots_every and time.monotonic() - last > shots_every:
            shot_n[0] += 1
            shot(f"{tag}{shot_n[0]:02d}")
            last = time.monotonic()
        if qemu.poll() is not None:
            raise SystemExit("QEMU 已結束")
        time.sleep(1)
    raise SystemExit(f"等不到 {prefix}")


def goto(listing, want_prefix):
    """依序列埠列出的清單（含 on/off），移到第一個符合 want_prefix 且可選的項目。"""
    items = [x.split("=") for x in listing.split()[1:]]
    enabled = [p for p, st in items if st == "on"]
    idx = next(i for i, p in enumerate(enabled) if p.startswith(want_prefix))
    key("home")
    key(*["down"] * idx)


try:
    time.sleep(12)
    shot("0-grub")
    key("ret")                      # 開機選單
    line = wait_mark("source", 300, shots_every=20, tag="boot-")
    say(line)
    time.sleep(2)
    goto(line, "/dev/nvme")
    time.sleep(1)
    shot("1-source")
    key("ret")
    line = wait_mark("target", 120)
    if line.startswith("ARCHIE:source-rejected"):
        shot("1b-rejected")
        raise SystemExit("來源被拒絕：" + line)
    say(line)
    time.sleep(2)
    goto(line, "/dev/sd")
    key("ret")                      # 選定目標 → 焦點到方式清單
    time.sleep(1.5)
    shot("2-target")
    key("ret")                      # 方式 2
    say(wait_mark("confirm", 30))
    time.sleep(1)
    key("9", "1", "c", "2")
    time.sleep(1)
    shot("3-confirm")
    key("ret")
    wait_mark("progress", 30)
    time.sleep(4)
    shot("4-progress")
    line = wait_mark("done", 900, shots_every=30, tag="progress-")
    say(line)
    time.sleep(2)
    shot("5-done")
    ok = line.startswith("ARCHIE:done ok")
finally:
    try:
        hmp("quit")
    except OSError:
        pass
    qemu.wait(timeout=30)

print("結果：", "成功" if ok else "失敗")
sys.exit(0 if ok else 1)
