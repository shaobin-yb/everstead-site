# -*- coding: utf-8 -*-
"""交易日 9:00 净值+一页通自动更新 (计划任务 TiedanNavDaily, pythonw 无窗口拉起)。

链路: 检查 iFinD 主窗口 → 未运行则经启动 lnk 拉起 → nav_export_pipeline.py
      (三支产品 ZY0049/ZY0053/ZY0001 导出 Excel → 导入 → 发布一页通)
日志: D:\\cloude code\\logs\\nav_daily\\nav_daily_YYYYMMDD.log
注意: 运行期约 2 分钟占用鼠标, 且需桌面已解锁 (锁屏下 UI 自动化无法点击)。
"""
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).parent
PIPELINE = BASE / "nav_export_pipeline.py"
REPORT_SYNC = BASE / "onepager_report_sync.py"
ONEPAGER_UPDATE = Path(r"D:\cloude code\中邮国新合作产品\scripts\onepager_update.py")
PYTHON = r"C:\Users\13167\AppData\Roaming\uv\python\cpython-3.12.14-windows-x86_64-none\python.exe"
LOG_DIR = Path(r"D:\cloude code\logs\nav_daily")
IFIND_LNK = Path(os.path.expandvars(
    r"%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\iFinD.lnk"))


def log(msg):
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    line = "[%s] %s" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    with open(LOG_DIR / ("nav_daily_%s.log" % datetime.now().strftime("%Y%m%d")),
              "a", encoding="utf-8") as f:
        f.write(line + "\n")


def ifind_running():
    import win32gui
    found = []

    def cb(h, _):
        if "iFinD - " in win32gui.GetWindowText(h) and win32gui.IsWindowVisible(h):
            found.append(h)
        return True

    win32gui.EnumWindows(cb, found)
    return bool(found)


def launch_ifind():
    if not IFIND_LNK.exists():
        log("❌ 找不到 iFinD 启动 lnk: %s" % IFIND_LNK)
        return False
    log("拉起 iFinD (%s)" % IFIND_LNK)
    os.startfile(str(IFIND_LNK))
    for _ in range(24):  # 最多等 2 分钟主窗口
        time.sleep(5)
        if ifind_running():
            log("iFinD 主窗口已出现, 再等 10 秒让界面就绪")
            time.sleep(10)
            return True
    log("❌ iFinD 2 分钟内未出现主窗口 (可能停在登录页, 需人工登录)")
    return False


def dismiss_error_dialogs():
    """关闭 iFinD 错误弹窗(标题恰为『同花顺iFinD』的顶层窗, 不带 " - " 主窗前缀)。

    2026-12-09 实测: 剪贴板竞态会弹 "Cannot open the Clipboard !" 挡住自动化,
    重试前先清掉。
    """
    import win32con
    import win32gui

    closed = []

    def cb(h, _):
        if win32gui.IsWindowVisible(h) and win32gui.GetWindowText(h).strip() == "同花顺iFinD":
            win32gui.PostMessage(h, win32con.WM_CLOSE, 0, 0)
            closed.append(h)
        return True

    win32gui.EnumWindows(cb, None)
    return closed


def run_step(name, args):
    try:
        r = subprocess.run([PYTHON] + args, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=1800)
    except subprocess.TimeoutExpired:
        log("❌ %s 超过 30 分钟未结束" % name)
        return 3
    log("%s 退出码 %d" % (name, r.returncode))
    log("---- stdout ----\n" + (r.stdout or ""))
    if r.stderr:
        log("---- stderr ----\n" + (r.stderr or ""))
    return r.returncode


def run_pipeline_once():
    """导出写库(不发布) → 同步回测实盘汇报页 → 统一发布一次。"""
    rc = run_step("nav_export_pipeline", [str(PIPELINE), "--no-push"])
    if rc != 0:
        return rc
    rc = run_step("onepager_report_sync", [str(REPORT_SYNC)])
    if rc != 0:
        return rc
    return run_step("onepager_update", [str(ONEPAGER_UPDATE), "--no-nav"])


def main():
    log("==== 每日净值更新启动 ====")
    now = datetime.now()
    if now.weekday() >= 5:
        log("周末, 跳过")
        return 0
    mark = LOG_DIR / (".done_%s" % now.strftime("%Y%m%d"))
    if mark.exists():
        log("今日已成功过(%s), 跳过; 强制重跑请删除该标记" % mark.name)
        return 0
    if ifind_running():
        log("iFinD 已在运行")
    elif not launch_ifind():
        return 2
    log("开始 nav_export_pipeline.py")
    rc = run_pipeline_once()
    if rc != 0:
        closed = dismiss_error_dialogs()
        if closed:
            log("关闭了 %d 个 iFinD 错误弹窗" % len(closed))
        log("首次失败, 60 秒后自动重试一次")
        time.sleep(60)
        rc = run_pipeline_once()
    if rc == 0:
        mark.write_text(now.strftime("%Y-%m-%d %H:%M:%S"), encoding="utf-8")
        log("✅ 成功, 标记 %s" % mark.name)
    log("==== 结束 ====")
    return rc


if __name__ == "__main__":
    sys.exit(main())
