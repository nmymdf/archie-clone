"""複製引擎：分析來源、重建目標分割表、複製、驗證、擴大。

所有寫入都經過 Guard.check_target()；來源只用 O_RDONLY 讀取，且已被設成核心唯讀。
"""

from __future__ import annotations

import fcntl
import hashlib
import mmap
import os
import re
import struct
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

from . import ntfs
from .disks import Disk, blocking_problems_as_source, read_table
from .plan import Analysis, Plan, pick_windows_partition, sfdisk_script, target_part_path
from .safety import Guard, SafetyError, wait_partitions_ready
from .util import CommandError, human, log, run

CHUNK = 4 * 1024 * 1024
BLKZEROOUT = 0x127F
WIM_EXCLUDES = r"""[ExclusionList]
\pagefile.sys
\hiberfil.sys
\swapfile.sys
\System Volume Information\*{3808876b-c176-4e48-b7ae-04046e6cc752}
"""
_EXCLUDED_NAMES = {"pagefile.sys", "hiberfil.sys", "swapfile.sys"}


class Cancelled(Exception):
    pass


# ───────────────────────── 來源分析 ─────────────────────────

def analyze(source: Disk, guard: Guard) -> Analysis:
    guard.set_source(source.path)          # 先鎖唯讀，再做任何分析
    problems = blocking_problems_as_source(source)
    table: dict = {}
    if source.pttype:
        try:
            table = read_table(source.path)
        except CommandError as e:
            problems.append(f"無法讀取分割表：{e}")
    infos = {}
    for p in source.partitions:
        if p.fstype == "ntfs":
            info = ntfs.inspect(p.path)
            infos[p.path] = info
            if not info.ok:
                problems.append(f"{p.path}：{info.problem}")
    win = pick_windows_partition(source, infos) if table else None
    if table and not win:
        problems.append("找不到 Windows 分割區")
    nodes = {e["node"] for e in table.get("partitions", [])}
    if table and nodes != {p.path for p in source.partitions if p.number}:
        problems.append("分割表和系統偵測到的分割區不一致")
    return Analysis(source=source, table=table, ntfs=infos, windows_part=win,
                    problems=list(dict.fromkeys(problems)))


# ───────────────────────── 進度與結果 ─────────────────────────

@dataclass
class Progress:
    step: int
    steps: list[str]
    fraction: float           # 目前步驟的進度 0~1
    done: int                 # 目前步驟已處理 bytes
    total: int
    speed: float              # bytes/s
    eta: float                # 秒
    read_errors: int
    message: str = ""


@dataclass
class Result:
    method: int
    level: str
    copied: int = 0
    elapsed: float = 0.0
    verified: bool = False
    mismatches: int = 0
    read_errors: int = 0
    bad_sectors: list[int] = field(default_factory=list)
    trimmed: bool = False
    notes: list[str] = field(default_factory=list)


# ───────────────────────── 引擎 ─────────────────────────

class Engine:
    def __init__(self, plan: Plan, guard: Guard,
                 on_progress: Callable[[Progress], None] | None = None,
                 cancel: threading.Event | None = None):
        self.plan = plan
        self.guard = guard
        self.on_progress = on_progress or (lambda p: None)
        self.cancel = cancel or threading.Event()
        self.result = Result(method=plan.method, level=plan.level)
        self.target = plan.target.path
        self.steps = self._build_steps()
        self._step = 0
        self._hashes: dict[str, str] = {}          # 原始複製時計算的雜湊
        self._last_emit = 0.0
        self._speed_window: list[tuple[float, int]] = []
        self._proc: subprocess.Popen | None = None

    # ── 步驟 ──
    def _build_steps(self) -> list[str]:
        steps = ["準備目標碟"]
        if self.plan.method == 1:
            steps.append("整碟磁區複製")
        else:
            steps.append("重建分割表")
            steps += [self._part_step(p) for p in self.plan.parts]
        steps.append("驗證")
        win = next((p for p in self.plan.parts if p.is_windows), None)
        if self.plan.method == 2 and win and win.grows:
            steps.append("擴大 C:")
        steps.append("完成檢查")
        return steps

    def _part_step(self, p) -> str:
        """步驟名稱；同名分割區（例如兩個 NTFS）加上編號以免進度顯示錯位。"""
        same = [q for q in self.plan.parts if q.role == p.role]
        return f"複製 {p.role}" if len(same) == 1 else f"複製 {p.role}（第 {p.number} 分割區）"

    def _begin(self, name: str, total: int = 0, msg: str = "") -> None:
        self._step = self.steps.index(name)
        self._speed_window.clear()
        self._step_total = total
        self._emit(0, total, msg, force=True)
        log.info("== 步驟 %d/%d：%s", self._step + 1, len(self.steps), name)

    def _emit(self, done: int, total: int, msg: str = "", force: bool = False) -> None:
        if self.cancel.is_set():
            raise Cancelled()
        now = time.monotonic()
        if not force and now - self._last_emit < 0.25:
            return
        self._last_emit = now
        self._speed_window.append((now, done))
        self._speed_window = [(t, d) for t, d in self._speed_window if now - t <= 5]
        t0, d0 = self._speed_window[0]
        speed = (done - d0) / (now - t0) if now > t0 else 0.0
        eta = (total - done) / speed if speed > 0 and total else 0.0
        self.on_progress(Progress(self._step, self.steps, done / total if total else 0.0,
                                  done, total, speed, eta, self.result.read_errors, msg))

    # ── 寫入目標用的指令包裝 ──
    def _tcmd(self, cmd: list[str], *devs: str, **kw) -> subprocess.CompletedProcess:
        for d in devs:
            self.guard.check_target(d)
        return run(cmd, **kw)

    # ── 主流程 ──
    def run(self) -> Result:
        t0 = time.monotonic()
        try:
            self._prepare()
            if self.plan.method == 1:
                self._whole_disk()
            else:
                self._partition()
                for p in self.plan.parts:
                    self._copy_part(p)
            self._verify()
            if "擴大 C:" in self.steps:
                self._grow()
            self._final()
        except BaseException as e:
            self._abort(e)
            raise
        self.result.elapsed = time.monotonic() - t0
        log.info("完成：%s", self.result)
        return self.result

    def _abort(self, err: BaseException) -> None:
        log.error("中止：%r", err)
        if self._proc and self._proc.poll() is None:
            self._proc.kill()
        if isinstance(err, SafetyError):
            return  # 安全檢查失敗時不做任何寫入
        try:
            self.guard.check_target(self.target)
            run(["sgdisk", "--zap-all", self.target], check=False)
            run(["wipefs", "-a", self.target], check=False)
            log.info("已清除目標碟的分割表（未完成的複製不能使用）")
        except Exception as e:  # noqa: BLE001
            log.error("清除目標分割表失敗：%s", e)

    # ── 步驟實作 ──
    def _prepare(self) -> None:
        self._begin("準備目標碟", msg="解除目標唯讀、清除舊分割表")
        self.guard.unlock_target()
        if self.plan.target.discard:
            p = self._tcmd(["blkdiscard", "-f", self.target], self.target, check=False)
            self.result.trimmed = p.returncode == 0
        self._tcmd(["sgdisk", "--zap-all", self.target], self.target, check=False)
        self._tcmd(["wipefs", "-a", self.target], self.target, check=False)
        self._reread()

    def _reread(self) -> None:
        for _ in range(10):
            p = run(["blockdev", "--rereadpt", self.target], check=False)
            if p.returncode == 0:
                break
            time.sleep(0.5)
        run(["partx", "-u", self.target], check=False)   # 沒有 udev 的環境也能出現分割區節點
        run(["udevadm", "settle"], check=False) if _has("udevadm") else time.sleep(1)

    def _partition(self) -> None:
        self._begin("重建分割表", msg="依來源結構建立分割區，保留原本的 GUID")
        script = sfdisk_script(self.plan, self.target)
        log.info("sfdisk 腳本：\n%s", script)
        self._tcmd(["sfdisk", "--no-reread", "--wipe", "always", "--wipe-partitions", "always",
                    self.target], self.target, input=script)
        self._reread()
        wait_partitions_ready(self.target, [p.number for p in self.plan.parts])
        self.guard.refresh_target_partitions()
        if self.plan.label == "dos":
            # 複製 MBR 開機碼（前 440 bytes），磁碟簽章已由 label-id 設定
            sfd = self.guard.open_source(self.plan.source.path)
            try:
                code = os.pread(sfd, 440, 0)
            finally:
                os.close(sfd)
            tfd = self.guard.open_target(self.target)
            try:
                os.pwrite(tfd, code, 0)
                os.fsync(tfd)
            finally:
                os.close(tfd)
            # 寫入整顆碟後 udev 會重新掃描分割區，等它完成
            run(["udevadm", "settle"], check=False) if _has("udevadm") else None
            wait_partitions_ready(self.target, [p.number for p in self.plan.parts])
            self.guard.refresh_target_partitions()

    def _whole_disk(self) -> None:
        size = self.plan.source.size
        self._begin("整碟磁區複製", size)
        self._hashes[self.target] = self._raw_copy(self.plan.source.path, self.target, size)
        self.result.copied += size

    def _copy_part(self, p) -> None:
        dst = target_part_path(self.target, p.number)
        size = p.src_size * self.plan.sector
        self._begin(self._part_step(p), size)
        if p.action == "raw":
            self._hashes[dst] = self._raw_copy(p.src_path, dst, size)
        elif p.action == "ntfsclone":
            self._ntfsclone(p.src_path, dst, size)
        elif p.action == "wim":
            self._wim_copy(p, dst)
        if p.moved and p.fstype in ("ntfs", "vfat") and p.action != "wim":
            fd = self.guard.open_target(dst)
            try:
                ntfs.write_hidden_sectors(fd, p.start, p.fstype)
            finally:
                os.close(fd)
        self.result.copied += size

    # ── 原始區塊複製（含壞軌處理、零區塊略過） ──
    def _raw_copy(self, src: str, dst: str, length: int) -> str:
        sfd = self.guard.open_source(src)
        tfd = self.guard.open_target(dst)
        h = hashlib.sha256()
        sector = self.plan.sector
        zero = bytes(CHUNK)
        try:
            off = 0
            while off < length:
                n = min(CHUNK, length - off)
                data = self._read_rescue(sfd, off, n, sector)
                h.update(data)
                if data == zero[:n]:
                    self._zero_out(tfd, off, n)
                else:
                    _pwrite_all(tfd, data, off)
                off += n
                self._emit(off, length)
            os.fsync(tfd)
        finally:
            os.close(sfd)
            os.close(tfd)
        return h.hexdigest()

    def _read_rescue(self, fd: int, off: int, n: int, sector: int) -> bytes:
        for attempt in range(3):
            try:
                data = os.pread(fd, n, off)
                if len(data) == n:
                    return data
            except OSError as e:
                log.warning("讀取錯誤 offset=%d len=%d（第 %d 次）：%s", off, n, attempt + 1, e)
                time.sleep(0.2)
        # 逐磁區讀，讀不到的補 0 並記錄
        out = bytearray()
        for s in range(off, off + n, sector):
            try:
                out += os.pread(fd, sector, s).ljust(sector, b"\0")
            except OSError:
                self.result.read_errors += 1
                self.result.bad_sectors.append(s // sector)
                log.error("無法讀取磁區 LBA %d，以 0 填補", s // sector)
                out += bytes(sector)
        return bytes(out)

    @staticmethod
    def _zero_out(fd: int, off: int, n: int) -> None:
        try:
            fcntl.ioctl(fd, BLKZEROOUT, struct.pack("QQ", off, n))
        except OSError:
            _pwrite_all(fd, bytes(n), off)

    # ── ntfsclone ──
    def _ntfsclone(self, src: str, dst: str, size: int) -> None:
        self.guard.check_source(src)
        self.guard.check_target(dst)
        cmd = ["ntfsclone", "--overwrite", dst, "--rescue", src]
        out = self._popen_progress(cmd, size, r"([\d.]+) percent completed")
        bad = len(re.findall(r"(?i)(bad sector|read error|unreadable)", out))
        if bad:
            self.result.read_errors += bad
        if self._proc.returncode != 0:
            raise CommandError(cmd, self._proc.returncode, out, "")

    def _popen_progress(self, cmd: list[str], total: int, pattern: str,
                        stdin=None) -> str:
        log.debug("$ %s", " ".join(cmd))
        self._proc = subprocess.Popen(cmd, stdin=stdin, stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT, env={**os.environ, "LC_ALL": "C"})
        buf, collected = b"", []
        rx = re.compile(pattern.encode())
        assert self._proc.stdout
        while True:
            chunk = self._proc.stdout.read1(4096)
            if not chunk:
                break
            buf += chunk
            parts = re.split(rb"[\r\n]", buf)
            buf = parts.pop()
            for line in parts:
                if not line.strip():
                    continue
                m = rx.search(line)
                if m:
                    pct = float(m.group(1)) / 100
                    self._emit(int(total * pct), total)
                else:
                    collected.append(line.decode(errors="replace"))
        self._proc.wait()
        out = "\n".join(collected)
        log.debug("輸出：%s", out[-4000:])
        return out

    # ── 方式 3：檔案層級複製 ──
    def _wim_copy(self, p, dst: str) -> None:
        info = self.plan.ntfs_infos[p.src_path]
        self.guard.check_source(p.src_path)
        self._tcmd(["mkntfs", "-Q", "-F", "-s", str(info.sector_size), "-c", str(info.cluster_size),
                    "-p", str(p.start), "-L", info.label or "Windows", dst], dst)
        self._tcmd(["ntfslabel", f"--new-serial={info.serial}", dst, info.label or "Windows"], dst)
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as cfg:
            cfg.write(WIM_EXCLUDES)
        capture = subprocess.Popen(
            ["wimlib-imagex", "capture", p.src_path, "-", "--pipable", "--compress=none",
             f"--config={cfg.name}"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            out = self._popen_progress(["wimlib-imagex", "apply", "-", "1", dst],
                                       max(info.used, 1), r"\((\d+)%\) done", stdin=capture.stdout)
        finally:
            capture.stdout.close()
            cerr = capture.stderr.read().decode(errors="replace")
            capture.wait()
            os.unlink(cfg.name)
        log.debug("capture stderr：%s", cerr[-4000:])
        if capture.returncode != 0 or self._proc.returncode != 0:
            raise RuntimeError("檔案層級複製失敗：" + (cerr or out).strip()[-500:])
        for line in (cerr + out).splitlines():
            if "WARNING" in line.upper() and "pipable" not in line.lower():
                self.result.notes.append(line.strip())

    # ── 驗證 ──
    def _verify(self) -> None:
        total = self.plan.copy_bytes
        self._begin("驗證", total, "以唯讀方式比對來源與目標")
        done = 0
        if self.plan.method == 1:
            ok = self._rehash(self.target, self.plan.source.size, 0, total) == self._hashes[self.target]
            self.result.mismatches += 0 if ok else 1
        else:
            for p in self.plan.parts:
                dst = target_part_path(self.target, p.number)
                size = p.src_size * self.plan.sector
                patches = self._hidden_patches(p, dst)
                if p.action == "raw":
                    if self._rehash(dst, size, done, total, patches) != self._hashes[dst]:
                        self.result.mismatches += 1
                        log.error("驗證不一致：%s", dst)
                elif p.action == "ntfsclone":
                    self.result.mismatches += self._verify_ntfs(p.src_path, dst, done, total, patches)
                elif p.action == "wim":
                    self.result.mismatches += self._verify_tree(p.src_path, dst, done, total)
                done += size
        self.result.verified = self.result.mismatches == 0
        log.info("驗證結果：不一致 %d", self.result.mismatches)

    def _hidden_patches(self, p, dst: str) -> dict[int, bytes]:
        """搬移過的分割區：確認目標的隱藏磁區欄位等於新位置，
        比對時再把該欄位換回來源的值，其餘內容必須完全一致。"""
        if not p.moved or p.action == "wim" or p.fstype not in ("ntfs", "vfat"):
            return {}
        sfd = self.guard.open_source(p.src_path)
        tfd, direct = _open_verify(self.guard, dst)
        buf = mmap.mmap(-1, 4096)
        patches = {}
        try:
            for off in ntfs.hidden_field_offsets(sfd, p.fstype):
                want = struct.pack("<I", p.start & 0xFFFFFFFF)
                if _read_into(tfd, buf, off, 4, direct) != want:
                    self.result.mismatches += 1
                    log.error("隱藏磁區欄位錯誤 %s offset=%d", dst, off)
                patches[off] = os.pread(sfd, 4, off)
        finally:
            buf.close()
            os.close(sfd)
            os.close(tfd)
        return patches

    def _rehash(self, dev: str, length: int, base: int, total: int,
                patches: dict[int, bytes] | None = None) -> str:
        h = hashlib.sha256()
        fd, direct = _open_verify(self.guard, dev)
        buf = mmap.mmap(-1, CHUNK)
        try:
            off = 0
            while off < length:
                n = min(CHUNK, length - off)
                h.update(_patch(_read_into(fd, buf, off, n, direct), off, patches))
                off += n
                self._emit(base + off, total)
        finally:
            buf.close()
            os.close(fd)
        return h.hexdigest()

    def _verify_ntfs(self, src: str, dst: str, base: int, total: int,
                     patches: dict[int, bytes] | None = None) -> int:
        """依來源 $Bitmap 比對每一個「使用中」的叢集。"""
        sfd = self.guard.open_source(src)
        try:
            bs = ntfs.boot_sector(sfd)
            p = subprocess.run(["ntfscat", "-i", "6", src], capture_output=True)
            if p.returncode != 0:
                raise RuntimeError("無法讀取 $Bitmap：" + p.stderr.decode(errors="replace"))
            bitmap = p.stdout
            csize = bs["cluster"]
            nclus = bs["total_sectors"] * bs["bps"] // csize
            tfd, direct = _open_verify(self.guard, dst)
            buf = mmap.mmap(-1, CHUNK)
            bad = 0
            used = sum(n for _, n in ntfs.used_cluster_runs(bitmap, nclus)) * csize
            done = 0
            psize = os.lseek(sfd, 0, os.SEEK_END)
            try:
                for start, count in ntfs.used_cluster_runs(bitmap, nclus):
                    off, end = start * csize, (start + count) * csize
                    while off < end:
                        n = min(CHUNK, end - off)
                        a = os.pread(sfd, n, off)
                        b = _patch(_read_into(tfd, buf, off, n, direct), off, patches)
                        if a != b:
                            bad += 1
                            log.error("叢集不一致 %s offset=%d len=%d", dst, off, n)
                        off += n
                        done += n
                        self._emit(base + int(done / max(used, 1) * (psize)), total)
                # 開機磁區（含備份）
                for off in (0, bs["total_sectors"] * bs["bps"]):
                    if off + 512 <= psize and os.pread(sfd, 512, off) != _patch(
                            _read_into(tfd, buf, off, 512, direct), off, patches):
                        bad += 1
                        log.error("開機磁區不一致 %s offset=%d", dst, off)
            finally:
                buf.close()
                os.close(tfd)
            return bad
        finally:
            os.close(sfd)

    def _verify_tree(self, src: str, dst: str, base: int, total: int) -> int:
        """方式 3：唯讀掛載兩邊，逐檔比對內容。"""
        smnt = tempfile.mkdtemp(prefix="archie-src-")
        dmnt = tempfile.mkdtemp(prefix="archie-dst-")
        self.guard.check_source(src)
        self.guard.check_target(dst)
        run(["ntfs-3g", "-o", "ro", src, smnt])
        try:
            run(["ntfs-3g", "-o", "ro", dst, dmnt])
            try:
                return self._compare_dirs(smnt, dmnt, base, total)
            finally:
                run(["umount", dmnt], check=False)
        finally:
            run(["umount", smnt], check=False)
            os.rmdir(smnt)
            os.rmdir(dmnt)

    def _compare_dirs(self, a: str, b: str, base: int, total: int) -> int:
        bad = 0
        done = 0
        for root, dirs, files in os.walk(a):
            rel = os.path.relpath(root, a)
            if rel == "System Volume Information":
                dirs[:] = []
                continue
            for name in dirs + files:
                if rel == "." and name in _EXCLUDED_NAMES:
                    continue
                pa, pb = os.path.join(root, name), os.path.join(b, rel, name)
                try:
                    sa, sb = os.lstat(pa), os.lstat(pb)
                except FileNotFoundError:
                    bad += 1
                    log.error("目標缺少：%s", os.path.join(rel, name))
                    continue
                except OSError as e:
                    log.warning("無法比對 %s：%s", os.path.join(rel, name), e)
                    continue
                if (sa.st_mode & 0o170000) != (sb.st_mode & 0o170000):
                    bad += 1
                    log.error("類型不同：%s", os.path.join(rel, name))
                elif os.path.islink(pa):
                    if os.readlink(pa) != os.readlink(pb):
                        bad += 1
                        log.error("連結不同：%s", os.path.join(rel, name))
                elif os.path.isfile(pa):
                    if sa.st_size != sb.st_size or not _same_content(pa, pb):
                        bad += 1
                        log.error("內容不同：%s", os.path.join(rel, name))
                    done += sa.st_size
                    self._emit(base + done, total)
        return bad

    # ── 擴大 C: ──
    def _grow(self) -> None:
        win = next(p for p in self.plan.parts if p.is_windows)
        dst = target_part_path(self.target, win.number)
        self._begin("擴大 C:", msg=f"擴大到 {human(win.size * self.plan.sector)}")
        self._tcmd(["ntfsresize", "--force", "--no-progress-bar", dst], dst, input="y\n")

    def _final(self) -> None:
        self._begin("完成檢查")
        if self.plan.label == "gpt":
            if self.plan.method == 1 and self.plan.target.size > self.plan.source.size:
                self._tcmd(["sgdisk", "-e", self.target], self.target)
            p = run(["sgdisk", "-v", self.target], check=False)
            if "No problems found" not in p.stdout:
                self.result.notes.append("GPT 檢查訊息：" + p.stdout.strip().splitlines()[-1])
        run(["sync"])
        self._reread()
        try:
            wait_partitions_ready(self.target, [p.number for p in self.plan.parts])
        except SafetyError:
            self.result.notes.append("重新掃描後分割區節點未就緒，略過最後的 NTFS 狀態檢查")
            return
        for p in self.plan.parts:
            if p.fstype == "ntfs":
                dst = target_part_path(self.target, p.number)
                rc, why = ntfs.probe(dst)
                if rc not in (0, 15):  # 擴大後被標記檢查屬正常
                    self.result.notes.append(f"{dst}：{why}")


# ───────────────────────── 小工具 ─────────────────────────

def _has(cmd: str) -> bool:
    from shutil import which
    return which(cmd) is not None


def _pwrite_all(fd: int, data: bytes, off: int) -> None:
    view = memoryview(data)
    while view:
        n = os.pwrite(fd, view, off)
        view, off = view[n:], off + n


def _open_verify(guard: Guard, dev: str) -> tuple[int, bool]:
    """驗證時讀目標要繞過快取（O_DIRECT），才是真正讀硬碟。"""
    guard.check_target(dev)
    try:
        return os.open(dev, os.O_RDONLY | os.O_DIRECT | os.O_CLOEXEC), True
    except OSError:
        return os.open(dev, os.O_RDONLY | os.O_CLOEXEC), False


def _read_into(fd: int, buf: mmap.mmap, off: int, n: int, direct: bool) -> bytes:
    if not direct:
        return os.pread(fd, n, off)
    # O_DIRECT 需要對齊：以 4096 對齊讀取再切出需要的部分
    a_off = off - off % 4096
    a_len = -(-(off + n - a_off) // 4096) * 4096
    out = bytearray()
    pos = a_off
    while pos < a_off + a_len:
        step = min(len(buf), a_off + a_len - pos)
        got = os.preadv(fd, [memoryview(buf)[:step]], pos)
        out += buf[:got]
        if got < step:
            break
        pos += step
    return bytes(out[off - a_off: off - a_off + n])


def _patch(data: bytes, off: int, patches: dict[int, bytes] | None) -> bytes:
    if not patches:
        return data
    out = None
    for p_off, val in patches.items():
        if off <= p_off and p_off + len(val) <= off + len(data):
            out = out or bytearray(data)
            i = p_off - off
            out[i:i + len(val)] = val
    return bytes(out) if out is not None else data


def _same_content(a: str, b: str) -> bool:
    with open(a, "rb") as fa, open(b, "rb") as fb:
        while True:
            x, y = fa.read(CHUNK), fb.read(CHUNK)
            if x != y:
                return False
            if not x:
                return True
