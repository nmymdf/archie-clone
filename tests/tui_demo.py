"""自動操作文字介面跑完整流程，並把每個畫面存成 SVG（需要 root 與 loop 裝置）。
用法：ARCHIE_ALLOW_LOOP=1 python3 tests/tui_demo.py 來源loop 目標loop 輸出資料夾
"""
import asyncio
import sys

from archieclone.tui import CloneApp
from archieclone.util import setup_logging
from textual.widgets import OptionList

SRC, TGT, OUT = sys.argv[1:4]


def pick(ol: OptionList, ident: str) -> None:
    ol.highlighted = next(i for i, o in enumerate(ol.options) if o.id == ident)


async def main() -> None:
    setup_logging()
    app = CloneApp()
    async with app.run_test(size=(84, 32)) as pilot:
        for _ in range(100):
            await pilot.pause(0.2)
            ol = app.screen.query_one("#disks", OptionList)
            if ol.option_count:
                break
        await pilot.pause(0.5)
        pick(ol, SRC)
        await pilot.pause()
        app.save_screenshot(f"{OUT}/1-source.svg")
        await pilot.press("enter")
        for _ in range(100):
            await pilot.pause(0.2)
            if type(app.screen).__name__ == "TargetScreen":
                break
        tl = app.screen.query_one("#targets", OptionList)
        pick(tl, TGT)
        await pilot.pause(0.5)
        await pilot.press("enter")      # 選定目標 → 焦點移到方式清單
        await pilot.pause(0.3)
        app.save_screenshot(f"{OUT}/2-target.svg")
        await pilot.press("enter")      # 選方式 2
        await pilot.pause(0.5)
        await pilot.press("W", "R", "O", "N", "G", "enter")
        await pilot.pause(0.3)
        app.save_screenshot(f"{OUT}/3a-confirm-wrong.svg")
        inp = app.screen.query_one("#token")
        inp.value = ""
        await pilot.press("E", "R", "A", "S", "E")
        await pilot.pause(0.2)
        app.save_screenshot(f"{OUT}/3-confirm.svg")
        await pilot.press("enter")
        shot = False
        for _ in range(600):
            await pilot.pause(0.1)
            name = type(app.screen).__name__
            if name == "ProgressScreen" and not shot:
                bar = app.screen.query_one("#bar")
                if 5 < bar.progress < 95:
                    app.save_screenshot(f"{OUT}/4-progress.svg")
                    shot = True
            if name == "DoneScreen":
                break
        await pilot.pause(0.5)
        app.save_screenshot(f"{OUT}/5-done.svg")
        print("最後畫面：", type(app.screen).__name__, "進度截圖：", shot)


asyncio.run(main())
