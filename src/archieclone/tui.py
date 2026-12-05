"""文字介面（Textual）。操作方式只有一種：↑↓ 選擇、Enter 確定、Esc 返回、Tab 切換區塊。"""

from __future__ import annotations

import os
import shutil
import subprocess
import threading

from rich.cells import cell_len
from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.widgets import Input, OptionList, ProgressBar, Static
from textual.widgets.option_list import Option

from . import APP_NAME, AUTHOR, __version__
from .cli import lock_all_idle
from .disks import Disk, blocking_problems_as_target, list_disks
from .engine import Cancelled, Engine, Progress, Result, analyze
from .ntfs import inspect
from .plan import LEVEL_TEXT, METHOD_TEXT, Analysis, MethodOption, Plan, evaluate, make_plan
from .safety import Guard, SafetyError, is_ro, set_ro
from .util import human, human_duration, log, log_path

GOLD = "#D4AF37"

CSS = f"""
Screen {{ background: #101418; color: #E6E6E6; }}
#topbar {{ height: 1; background: #1F3A5F; color: white; text-style: bold; padding: 0 1; }}
.step {{ height: auto; padding: 1 2 0 2; text-style: bold; color: #9CC8FF; }}
.body {{ padding: 0 2; height: 1fr; }}
OptionList {{ height: auto; max-height: 60%; border: round #3A4A5A; background: #101418; }}
OptionList:focus {{ border: round #6FA8FF; }}
.panel {{ height: auto; padding: 0 1; }}
.warn {{ color: #FFB347; }}
.err {{ color: #FF6B6B; }}
.okc {{ color: #7CD992; }}
.hints {{ height: 1; dock: bottom; padding: 0 2; color: #9AA5B1; margin-bottom: 1; }}
.author {{ height: 1; dock: bottom; text-align: right; padding: 0 2;
          color: {GOLD}; text-style: italic; }}
Input {{ width: 20; }}
Input.bad {{ border: tall #FF6B6B; }}
ProgressBar {{ padding: 0 0 0 2; }}
ModalScreen {{ align: center middle; background: rgba(0,0,0,0.6); }}
.dialog {{ width: 70; height: auto; border: thick #FFB347; background: #1A2028; padding: 1 2; }}
"""


def pad(s: str, w: int) -> str:
    """依「顯示寬度」補空白（中文字佔兩格）。"""
    return s + " " * max(0, w - cell_len(s))


def rpad(s: str, w: int) -> str:
    return " " * max(0, w - cell_len(s)) + s


def mark(event: str) -> None:
    """自動化測試用：只在 QEMU 虛擬機裡，把目前畫面寫到序列埠。實體電腦不會做任何事。"""
    try:
        with open("/sys/class/dmi/id/sys_vendor") as f:
            if f.read().strip() != "QEMU":
                return
        with open("/dev/ttyS0", "w") as tty:
            tty.write(f"ARCHIE:{event}\n")
    except OSError:
        pass


def _author() -> Static:
    return Static(f"作者：{AUTHOR}  v{__version__}", classes="author")


def _topbar() -> Static:
    t = Text(APP_NAME)
    t.append(" " * 4)
    t.append(f"v{__version__}", style="dim")
    return Static(t, id="topbar")


# ───────────────────────── 對話框 ─────────────────────────

class MessageModal(ModalScreen[None]):
    BINDINGS = [Binding("enter,escape", "close", "返回")]

    def __init__(self, title: str, lines: list[str], color: str = "#FFB347"):
        super().__init__()
        self.title_text, self.lines, self.color = title, lines, color

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static(Text(self.title_text, style=f"bold {self.color}"))
            yield Static("\n".join(self.lines))
            yield Static(Text("\nEnter 返回", style="dim"))

    def action_close(self) -> None:
        self.dismiss(None)


class YesNoModal(ModalScreen[bool]):
    BINDINGS = [Binding("y", "yes", "是"), Binding("escape,n", "no", "否")]

    def __init__(self, title: str, lines: list[str], yes: str = "Y 同意", no: str = "Esc 返回"):
        super().__init__()
        self.title_text, self.lines, self.yes, self.no = title, lines, yes, no

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static(Text(self.title_text, style="bold #FFB347"))
            yield Static("\n".join(self.lines))
            yield Static(Text(f"\n{self.yes}    {self.no}", style="dim"))

    def action_yes(self) -> None:
        self.dismiss(True)

    def action_no(self) -> None:
        self.dismiss(False)


# ───────────────────────── 畫面 1：來源 ─────────────────────────

class SourceScreen(Screen):
    BINDINGS = [Binding("escape", "app.ask_quit", "離開"), Binding("f5", "rescan", "重新偵測")]

    def compose(self) -> ComposeResult:
        yield _topbar()
        yield Static("步驟 1/5  選擇來源碟（只讀，不會寫入）", classes="step")
        with VerticalScroll(classes="body"):
            yield OptionList(id="disks")
            yield Static("偵測硬碟中…", id="detail", classes="panel")
        yield _author()
        yield Static("↑↓ 選擇   Enter 確定   F5 重新偵測   Esc 離開", classes="hints")

    def on_mount(self) -> None:
        self.action_rescan()

    def action_rescan(self) -> None:
        self.query_one("#detail", Static).update("偵測硬碟中…")
        self.scan()

    @work(thread=True, exclusive=True)
    def scan(self) -> None:
        app: CloneApp = self.app  # type: ignore[assignment]
        disks = list_disks()
        lock_all_idle(app.guard)
        infos = {}
        for d in disks:
            if d.mounted or d.is_boot_medium:
                continue
            for p in d.partitions:
                if p.fstype == "ntfs":
                    try:
                        infos[p.path] = inspect(p.path)
                    except Exception as e:  # noqa: BLE001
                        log.warning("分析 %s 失敗：%s", p.path, e)
        self.app.call_from_thread(self._show, disks, infos)

    def _show(self, disks: list[Disk], infos: dict) -> None:
        self.disks = {d.path: d for d in disks}
        ol = self.query_one("#disks", OptionList)
        ol.clear_options()
        for d in disks:
            t = Text(d.title(), style="bold")
            note = ""
            if d.is_boot_medium:
                note = "  開機碟 ✖"
            elif d.mounted:
                note = "  使用中 ✖"
            t.append(note, style="#FF6B6B")
            for i, p in enumerate(d.partitions):
                branch = "└" if i == len(d.partitions) - 1 else "├"
                t.append(f"\n    {branch} {pad(p.role(), 10)} {rpad(human(p.size), 9)}  {pad((p.fstype or '').upper(), 6)}")
                info = infos.get(p.path)
                if info and info.ok:
                    t.append(f" 已用 {human(info.used)}", style="#9AA5B1")
                    if info.is_windows:
                        t.append("  Windows", style="#9CC8FF")
                    t.append("  ✔乾淨", style="#7CD992")
                elif info:
                    t.append("  ✖ " + (info.problem or "")[:40], style="#FF6B6B")
            ol.add_option(Option(t, id=d.path, disabled=d.mounted or d.is_boot_medium))
        self.query_one("#detail", Static).update(
            "" if disks else Text("找不到任何硬碟", style="#FF6B6B"))
        ol.focus()
        mark("source " + " ".join(f"{d.path}={'off' if d.mounted or d.is_boot_medium else 'on'}" for d in disks))

    def on_option_list_option_selected(self, ev: OptionList.OptionSelected) -> None:
        self.query_one("#detail", Static).update("分析來源中（只讀）…")
        self.analyze_source(self.disks[ev.option.id])

    @work(thread=True, exclusive=True)
    def analyze_source(self, disk: Disk) -> None:
        app: CloneApp = self.app  # type: ignore[assignment]
        try:
            an = analyze(disk, app.guard)
        except SafetyError as e:
            self.app.call_from_thread(self.app.push_screen, MessageModal("安全檢查失敗", [str(e)], "#FF6B6B"))
            return
        self.app.call_from_thread(self._analyzed, an)

    def _analyzed(self, an: Analysis) -> None:
        self.query_one("#detail", Static).update("")
        if an.problems:
            mark("source-rejected " + " | ".join(an.problems))
            self.app.push_screen(MessageModal("此碟無法當來源", ["• " + p for p in an.problems]))
            return
        self.app.push_screen(TargetScreen(an))


# ───────────────────────── 畫面 2：目標 ─────────────────────────

class TargetScreen(Screen):
    BINDINGS = [Binding("escape", "back", "返回")]

    def __init__(self, an: Analysis):
        super().__init__()
        self.an = an
        self.disks: dict[str, Disk] = {}
        self.options: dict[str, list[MethodOption]] = {}
        self.current: Disk | None = None

    def compose(self) -> ComposeResult:
        yield _topbar()
        yield Static("步驟 2/5  選擇目標碟（將整顆清除並重新切割）", classes="step")
        with VerticalScroll(classes="body"):
            yield OptionList(id="targets")
            yield Static("", id="detail", classes="panel")
            yield Static("可用方式：", classes="panel")
            yield OptionList(id="methods")
        yield _author()
        yield Static("↑↓ 選擇   Tab 切換區塊   Enter 確定   Esc 返回", classes="hints")

    def on_mount(self) -> None:
        ol = self.query_one("#targets", OptionList)
        src = self.an.source
        for d in list_disks():
            self.disks[d.path] = d
            probs = blocking_problems_as_target(d, src)
            t = Text(d.title(), style="bold")
            if probs:
                short = "（來源碟）" if "這是來源碟" in probs else probs[0].split("。")[0]
                t.append(f"  ✖ {short}", style="#FF6B6B")
            ol.add_option(Option(t, id=d.path, disabled=bool(probs)))
        enabled = [o for o in ol.options if not o.disabled]
        mark("target " + " ".join(f"{o.id}={'off' if o.disabled else 'on'}" for o in ol.options))
        if not enabled:
            self.query_one("#detail", Static).update(Text("沒有可以當目標的硬碟", style="#FF6B6B"))
        ol.focus()

    def on_option_list_option_highlighted(self, ev: OptionList.OptionHighlighted) -> None:
        if ev.option_list.id == "targets" and ev.option.id in self.disks:
            self._describe(self.disks[ev.option.id])

    def _describe(self, d: Disk) -> None:
        self.current = d
        src = self.an.source
        t = Text()
        if d.is_usb:
            t.append(f"連接 {d.usb_label()}   ")
        t.append(f"磁區 {d.log_sec} B {'✔' if d.log_sec == src.log_sec else '✖'}   ")
        t.append(f"TRIM {'✔' if d.discard else '—'}   {d.kind}\n")
        for n in d.notices():
            t.append(n + "\n", style="#FFB347" if n.startswith("⚠") else "#9AA5B1")
        probs = blocking_problems_as_target(d, src)
        for p in probs:
            t.append(f"✖ {p}\n", style="#FF6B6B")
        info = self.an.windows_info
        if not probs:
            t.append("相容性：✔ 磁區相同", style="#7CD992")
            if info and info.is_windows:
                if d.kind == "NVMe SSD" and not info.has_nvme_driver:
                    t.append("   ✖ 來源 Windows 沒有 NVMe 驅動", style="#FF6B6B")
                else:
                    t.append("   ✔ Windows 支援此類硬碟", style="#7CD992")
        self.query_one("#detail", Static).update(t)
        ml = self.query_one("#methods", OptionList)
        ml.clear_options()
        if probs:
            return
        opts = evaluate(self.an, d)
        self.options[d.path] = opts
        for o in opts:
            label = Text(o.text())
            if not o.ok:
                label.append(f"  — {o.reason}", style="#FF6B6B")
            ml.add_option(Option(label, id=str(o.method), disabled=not o.ok))

    def on_option_list_option_selected(self, ev: OptionList.OptionSelected) -> None:
        if ev.option_list.id == "targets":
            ml = self.query_one("#methods", OptionList)
            if any(not o.disabled for o in ml.options):
                ml.focus()
                ml.highlighted = next(i for i, o in enumerate(ml.options) if not o.disabled)
            return
        method = int(ev.option.id)
        if method == 3:
            def after(ok: bool | None) -> None:
                if ok:
                    self._go(3)
            self.app.push_screen(YesNoModal(
                "方式 3 不是完全相同",
                ["檔案、權限、屬性、時間都會一樣，但 NTFS 是重新建立的：",
                 "• 系統還原點會遺失", "• Windows 搜尋索引會重建",
                 "• EFS 加密檔可能無法複製", "", "確定要使用方式 3 嗎？"]), after)
        else:
            self._go(method)

    def _go(self, method: int) -> None:
        assert self.current
        app: CloneApp = self.app  # type: ignore[assignment]
        app.guard.set_target(self.current.path)
        self.app.push_screen(ConfirmScreen(make_plan(self.an, self.current, method)))

    def action_back(self) -> None:
        self.app.pop_screen()


# ───────────────────────── 畫面 3：確認 ─────────────────────────

class ConfirmScreen(Screen):
    BINDINGS = [Binding("escape", "back", "返回")]

    def __init__(self, plan: Plan):
        super().__init__()
        self.plan = plan

    def compose(self) -> ComposeResult:
        p = self.plan
        yield _topbar()
        yield Static("步驟 3/5  確認", classes="step")
        with VerticalScroll(classes="body"):
            t = Text()
            t.append(f"{METHOD_TEXT[p.method]}   相同程度：{LEVEL_TEXT[p.level]}\n\n", style="bold")
            t.append(pad(f" 來源 {os.path.basename(p.source.path)}（只讀）", 30))
            t.append(f"→   目標 {os.path.basename(p.target.path)}（將清除）\n", style="#FFB347")
            ss = p.sector
            for part in p.parts:
                left = " " + pad(part.role, 10) + rpad(human(part.src_size * ss), 10)
                right = pad(part.role, 10) + rpad(human(part.size * ss), 10)
                t.append(pad(left, 30) + "→   " + right + ("  ↑擴大" if part.grows else "") + "\n")
            t.append(" GUID：保留原值\n")
            for w in p.warnings:
                t.append(f"\n⚠ {w}", style="#FFB347")
            yield Static(t, classes="panel")
            yield Static(Text(f"\n⚠ {p.target.path}（{p.target.model or p.target.kind}）上所有資料將永久清除",
                              style="bold #FF6B6B"), classes="panel")
            tok = p.target.confirm_token
            ask = "請輸入目標序號末 4 碼確認：" if tok != "ERASE" else "此碟沒有序號，請輸入 ERASE 確認："
            yield Static(ask, classes="panel")
            yield Input(id="token", max_length=8)
            yield Static("", id="msg", classes="panel err")
        yield _author()
        yield Static("Enter 開始   Esc 返回", classes="hints")

    def on_mount(self) -> None:
        self.query_one("#token", Input).focus()
        mark(f"confirm method={self.plan.method}")

    def on_input_changed(self, ev: Input.Changed) -> None:
        self.query_one("#token", Input).remove_class("bad")
        self.query_one("#msg", Static).update("")

    def on_input_submitted(self, ev: Input.Submitted) -> None:
        inp = self.query_one("#token", Input)
        if ev.value.strip().upper() != self.plan.target.confirm_token:
            inp.add_class("bad")
            self.query_one("#msg", Static).update("確認碼不正確")
            return
        inp.remove_class("bad")
        self.app.switch_screen(ProgressScreen(self.plan))

    def action_back(self) -> None:
        self.app.pop_screen()


# ───────────────────────── 畫面 4：進度 ─────────────────────────

class ProgressScreen(Screen):
    BINDINGS = [Binding("ctrl+c", "abort", "中止", priority=True)]

    def __init__(self, plan: Plan):
        super().__init__()
        self.plan = plan
        self.cancel = threading.Event()

    def compose(self) -> ComposeResult:
        yield _topbar()
        yield Static("步驟 4/5  複製中（來源已鎖定唯讀）", classes="step")
        with Vertical(classes="body"):
            yield Static("", id="steps", classes="panel")
            yield ProgressBar(total=100, show_eta=False, id="bar")
            yield Static("", id="info", classes="panel")
        yield _author()
        yield Static("Ctrl+C 中止（只會中止目標，來源不受影響）", classes="hints")

    def on_mount(self) -> None:
        app: CloneApp = self.app  # type: ignore[assignment]
        app.copying = True
        mark("progress")
        self.run_engine()

    @work(thread=True, exclusive=True)
    def run_engine(self) -> None:
        app: CloneApp = self.app  # type: ignore[assignment]
        eng = Engine(self.plan, app.guard,
                     lambda p: self.app.call_from_thread(self._update, p), self.cancel)
        self.app.call_from_thread(self._update, Progress(0, eng.steps, 0, 0, 0, 0, 0, 0))
        try:
            res = eng.run()
            self.app.call_from_thread(self._finish, res, None)
        except Cancelled:
            self.app.call_from_thread(self._finish, None, "已中止。目標碟的分割表已清除（未完成的複製不能使用）")
        except Exception as e:  # noqa: BLE001
            log.exception("複製失敗")
            self.app.call_from_thread(self._finish, None, str(e))

    def _update(self, p: Progress) -> None:
        t = Text()
        for i, name in enumerate(p.steps):
            if i < p.step:
                t.append(f"✔ {name}\n", style="#7CD992")
            elif i == p.step:
                t.append(f"▶ {name}\n", style="bold #9CC8FF")
            else:
                t.append(f"☐ {name}\n", style="#6B7785")
        self.query_one("#steps", Static).update(t)
        self.query_one("#bar", ProgressBar).update(progress=p.fraction * 100)
        info = Text()
        if p.total:
            info.append(f"{human(p.done)} / {human(p.total)}   ")
        if p.speed:
            info.append(f"速度 {human(p.speed)}/s   ")
        if p.eta:
            info.append(f"剩餘約 {human_duration(p.eta)}")
        info.append(f"\n讀取錯誤：{p.read_errors}", style="#FF6B6B" if p.read_errors else "")
        if p.message:
            info.append(f"\n{p.message}", style="#9AA5B1")
        self.query_one("#info", Static).update(info)

    def _finish(self, res: Result | None, err: str | None) -> None:
        app: CloneApp = self.app  # type: ignore[assignment]
        app.copying = False
        self.app.switch_screen(DoneScreen(self.plan, res, err))

    def action_abort(self) -> None:
        def after(ok: bool | None) -> None:
            if ok:
                self.cancel.set()
        self.app.push_screen(YesNoModal("確定要中止嗎？",
                                        ["目標碟會被清除，來源碟不受影響。"],
                                        yes="Y 確定中止", no="Esc 繼續複製"), after)


# ───────────────────────── 畫面 5：完成 ─────────────────────────

class DoneScreen(Screen):
    BINDINGS = [Binding("enter", "poweroff", "關機"), Binding("r", "reboot", "重新開機"),
                Binding("s", "save_log", "儲存紀錄檔"), Binding("escape", "restart", "回到開頭")]

    def __init__(self, plan: Plan, res: Result | None, err: str | None):
        super().__init__()
        self.plan, self.res, self.err = plan, res, err

    def compose(self) -> ComposeResult:
        yield _topbar()
        ok = self.res is not None and self.res.verified
        mark("done " + ("ok" if ok else f"fail {self.err or 'verify'}"))
        if self.err:
            title = Text("步驟 5/5  失敗 ✖", style="bold #FF6B6B")
        elif ok:
            title = Text("步驟 5/5  完成 ✔", style="bold #7CD992")
        else:
            title = Text("步驟 5/5  完成，但驗證有不一致 ⚠", style="bold #FFB347")
        yield Static(title, classes="step")
        t = Text()
        if self.err:
            t.append(self.err + "\n", style="#FF6B6B")
            t.append("來源碟沒有被寫入。\n")
        else:
            r = self.res
            assert r
            t.append(f"{METHOD_TEXT[r.method]}      相同程度：{LEVEL_TEXT[r.level]}\n")
            t.append(f"複製 {human(r.copied)}，用時 {human_duration(r.elapsed)}\n")
            t.append(f"驗證：{'一致 ✔' if r.verified else f'不一致 {r.mismatches} 處 ✖'}    ",
                     style="#7CD992" if r.verified else "#FF6B6B")
            t.append(f"讀取錯誤：{r.read_errors}    TRIM：{'已執行' if r.trimmed else '未執行'}\n")
            if r.bad_sectors:
                t.append(f"無法讀取的磁區（以 0 填補）：{len(r.bad_sectors)} 個，詳見紀錄檔\n", style="#FF6B6B")
            for n in r.notes:
                t.append(f"ⓘ {n}\n", style="#9AA5B1")
        t.append(f"紀錄檔：{log_path()}\n\n")
        if not self.err:
            steps = ["關機"]
            if self.plan.target.is_usb:
                steps.append("把外接盒裡的新碟拆出，裝進電腦內部")
            steps.append("舊碟拆掉或先拔線（不要兩顆同時接著開機）")
            steps.append("BIOS 的 SATA 模式保持不變，用新碟開機測試")
            steps.append("舊碟先收好當備份；確認新碟正常前，不要把舊碟接回同一台電腦\n"
                         "     （Windows 會把其中一顆設成離線，若改成線上會修改它的識別碼，舊碟可能就開不了機）")
            t.append("接下來：\n")
            for i, s in enumerate(steps, 1):
                t.append(f"  {i}. {s}\n")
        with VerticalScroll(classes="body"):
            yield Static(t, classes="panel")
        yield _author()
        yield Static("Enter 關機   R 重新開機   S 儲存紀錄檔   Esc 回到開頭", classes="hints")

    def action_poweroff(self) -> None:
        subprocess.run(["systemctl", "poweroff"], check=False)

    def action_reboot(self) -> None:
        subprocess.run(["systemctl", "reboot"], check=False)

    def action_restart(self) -> None:
        self.app.switch_screen(SourceScreen())

    def action_save_log(self) -> None:
        self.app.push_screen(SaveLogModal(self.plan))


class SaveLogModal(ModalScreen[None]):
    """把紀錄檔存到來源與目標以外的碟（例如 Ventoy 隨身碟、另一支隨身碟）。"""
    BINDINGS = [Binding("escape", "close", "返回")]
    FS = {"vfat", "exfat", "ntfs", "ext4", "ext3", "ext2"}

    def __init__(self, plan: Plan):
        super().__init__()
        self.plan = plan
        self.parts: dict[str, tuple[Disk, object]] = {}

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static(Text("儲存紀錄檔到：", style="bold #FFB347"))
            yield OptionList(id="parts")
            yield Static("", id="msg")
            yield Static(Text("↑↓ 選擇   Enter 儲存   Esc 返回", style="dim"))

    def on_mount(self) -> None:
        ol = self.query_one("#parts", OptionList)
        bad = {os.path.realpath(self.plan.source.path), os.path.realpath(self.plan.target.path)}
        for d in list_disks():
            if os.path.realpath(d.path) in bad:
                continue
            for p in d.partitions:
                if p.fstype in self.FS:
                    self.parts[p.path] = (d, p)
                    ol.add_option(Option(f"{p.path}  {p.label or ''}  {human(p.size)}  {p.fstype}  "
                                         f"[{d.model or d.kind}]", id=p.path))
        if not self.parts:
            self.query_one("#msg", Static).update("找不到可寫入的碟。請插入另一支隨身碟後再按 S。")
        ol.focus()

    def on_option_list_option_selected(self, ev: OptionList.OptionSelected) -> None:
        d, p = self.parts[ev.option.id]
        try:
            dest = _save_log_to(d, p)
            self.query_one("#msg", Static).update(Text(f"已儲存：{dest}", style="#7CD992"))
        except Exception as e:  # noqa: BLE001
            self.query_one("#msg", Static).update(Text(f"儲存失敗：{e}", style="#FF6B6B"))

    def action_close(self) -> None:
        self.dismiss(None)


def _save_log_to(d: Disk, p) -> str:
    src = log_path()
    if not src:
        raise RuntimeError("沒有紀錄檔")
    mnt = p.mountpoints[0] if p.mountpoints else None
    restore = []
    if not mnt:
        for dev in (d.path, p.path):
            if is_ro(dev):
                set_ro(dev, False)
                restore.append(dev)
        mnt = "/run/archie-log"
        os.makedirs(mnt, exist_ok=True)
        subprocess.run(["mount", p.path, mnt], check=True)
    try:
        dest_dir = os.path.join(mnt, "archie-clone-logs")
        os.makedirs(dest_dir, exist_ok=True)
        dest = os.path.join(dest_dir, os.path.basename(src))
        shutil.copy2(src, dest)
        return dest
    finally:
        if not p.mountpoints:
            subprocess.run(["umount", mnt], check=False)
            for dev in restore:
                set_ro(dev, True)


# ───────────────────────── App ─────────────────────────

class CloneApp(App):
    CSS = CSS
    TITLE = APP_NAME
    ENABLE_COMMAND_PALETTE = False
    BINDINGS = [Binding("ctrl+q", "ask_quit", "離開", priority=True),
                Binding("ctrl+c", "ask_quit", "離開", show=False)]

    def __init__(self) -> None:
        super().__init__()
        self.guard = Guard()
        self.copying = False

    def on_mount(self) -> None:
        self.push_screen(SourceScreen())

    def action_ask_quit(self) -> None:
        if self.copying:
            self.notify("複製中不能離開；要中止請按 Ctrl+C", severity="warning")
            return

        def after(ok: bool | None) -> None:
            if ok:
                self.exit()
        self.push_screen(YesNoModal("離開程式？", ["離開後會回到命令列。"],
                                    yes="Y 離開", no="Esc 返回"), after)

    def on_unmount(self) -> None:
        self.guard.release()


def run_tui() -> int:
    CloneApp().run()
    return 0
