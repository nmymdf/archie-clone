"""命令列模式（給測試與進階使用）。不帶參數執行時會開啟文字介面。"""

from __future__ import annotations

import argparse
import os
import sys

from . import AUTHOR, __version__
from .disks import blocking_problems_as_target, get_disk, list_disks
from .engine import Engine, analyze
from .plan import LEVEL_TEXT, METHOD_TEXT, evaluate, make_plan
from .safety import Guard
from .util import human, human_duration, setup_logging


def lock_all_idle(guard: Guard) -> None:
    """一開始就把所有沒在使用的碟設成唯讀。"""
    guard.lock_disks([d.path for d in list_disks() if not d.mounted and not d.is_boot_medium])


def cmd_list(_a) -> int:
    for d in list_disks():
        print(d.title())
        for p in d.partitions:
            print(f"    {p.path:<16} {p.role():<10} {human(p.size):>9}  {p.fstype or ''}")
    return 0


def _prepare(a, guard: Guard):
    src, tgt = get_disk(a.source), get_disk(a.target)
    lock_all_idle(guard)
    an = analyze(src, guard)
    if an.problems:
        print("來源無法複製：\n  " + "\n  ".join(an.problems))
        return None
    probs = blocking_problems_as_target(tgt, src)
    if probs:
        print("目標無法使用：\n  " + "\n  ".join(probs))
        return None
    guard.set_target(tgt.path)
    return an, tgt


def cmd_plan(a) -> int:
    guard = Guard()
    try:
        r = _prepare(a, guard)
        if not r:
            return 2
        an, tgt = r
        for o in evaluate(an, tgt):
            print(("✔ " if o.ok else "✖ ") + o.text() + (f"  — {o.reason}" if o.reason else ""))
        return 0
    finally:
        guard.release()


def cmd_clone(a) -> int:
    guard = Guard()
    try:
        r = _prepare(a, guard)
        if not r:
            return 2
        an, tgt = r
        opts = {o.method: o for o in evaluate(an, tgt)}
        o = opts.get(a.method)
        if not o or not o.ok:
            print(f"方式 {a.method} 不可用：{o.reason if o else '只在方式 2 不可用時提供'}")
            return 2
        if a.method == 3 and not a.accept_method3:
            print("方式 3 不是完全相同，需加上 --accept-method3 表示同意")
            return 2
        if a.confirm != tgt.confirm_token:
            print(f"確認碼錯誤（應為目標序號末 4 碼或 ERASE：{tgt.confirm_token}）")
            return 2
        plan = make_plan(an, tgt, a.method)
        for w in plan.warnings:
            print("⚠ " + w)

        def show(p):
            sys.stdout.write(f"\r[{p.step + 1}/{len(p.steps)}] {p.steps[p.step]:<12} "
                             f"{p.fraction * 100:5.1f}%  {human(p.speed)}/s   ")
            sys.stdout.flush()

        res = Engine(plan, guard, show).run()
        print(f"\n完成：{METHOD_TEXT[res.method]}  相同程度 {LEVEL_TEXT[res.level]}  "
              f"驗證 {'一致 ✔' if res.verified else f'不一致 {res.mismatches}'}  "
              f"讀取錯誤 {res.read_errors}  用時 {human_duration(res.elapsed)}")
        for n in res.notes:
            print("ⓘ " + n)
        return 0 if res.verified else 1
    finally:
        guard.release()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="archie-clone",
                                 description=f"硬碟完全拷貝 v{__version__}  作者：{AUTHOR}")
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}  作者：{AUTHOR}")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("list", help="列出硬碟")
    for name in ("plan", "clone"):
        s = sub.add_parser(name)
        s.add_argument("source")
        s.add_argument("target")
        if name == "clone":
            s.add_argument("--method", type=int, default=2, choices=(1, 2, 3))
            s.add_argument("--confirm", required=True, help="目標序號末 4 碼（無序號時為 ERASE）")
            s.add_argument("--accept-method3", action="store_true")
    a = ap.parse_args(argv)
    if os.geteuid() != 0:
        print("需要 root 權限執行")
        return 1
    setup_logging()
    if a.cmd is None:
        from .tui import run_tui
        return run_tui()
    return {"list": cmd_list, "plan": cmd_plan, "clone": cmd_clone}[a.cmd](a)
