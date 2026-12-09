# -*- coding: utf-8 -*-
"""产品净值「导出 Excel → 导入 → 发布」闭环脚本 (2026-12-02 老板拍板路线)。

链路:
  1. iFinD 客户端: 左导航「自选股」列表点行 → F9 → 保险资管-深度资料 → 业绩走势
     (2026-12-09 老板指定: 产品已装入自选, 替代键盘精灵搜索, 绕开剪贴板竞态)
  2. 点数据表格右上角「导出」图标 → 文件下载框 → 点「下载」(默认落桌面, 老板确认)
  3. 从桌面取件 → ifind_exports/, 读完即删 (不打开文件, 不拉起 WPS)
  4. update_nav.import_excel 导入全量历史 → calc_metrics → 写 nav-data.json
  5. (默认) 调 onepager_update.py --no-nav 同步页面并发布

用法:
  py nav_export_pipeline.py              # 完整闭环(会发布)
  py nav_export_pipeline.py --dry-run    # 只导出+导入校验, 不写库不发布
  py nav_export_pipeline.py --no-push    # 写库但不发布

前置: iFinD 客户端已启动并登录; 运行时会占用鼠标约 2 分钟。
坑位记录见 memory/L4_knowledge/pitfalls/ifind-cef-ocr-nav-scraping.md
"""
import ctypes
from ctypes import wintypes
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
import win32con
import win32gui
import win32process
from datetime import datetime
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

BASE = Path(__file__).parent
SITE = BASE.parent
EXPORT_DIR = BASE / "ifind_exports"
DESKTOP = Path(os.path.expandvars(r"%USERPROFILE%\Desktop"))
PRODUCTS = {
    "ZY0049": "中邮资管价值策略1号",
    "ZY0053": "中邮资管红利质量量化选股策略",
    "ZY0001": "中邮资管玖泰1号",  # 2026-12-02 老板确认玖泰也有业绩表现导出
}
# 键盘精灵查询词(老板方法: 输名称关键词不输代码; 代码会匹配到别家同号产品)
ELF_QUERY = {
    "ZY0049": "价值策略1号",
    "ZY0053": "中邮资管红利质量",  # 只搜"红利质量"会只命中 ETF, 必须带"中邮资管"前缀 (2026-12-08 实测)
    "ZY0001": "玖泰1号",
}

u = ctypes.windll.user32
u.SetProcessDPIAware()  # 必须: 否则 SetCursorPos/GetWindowRect 被 DPI 虚拟化, 坐标全偏


def log(msg):
    print("[%s] %s" % (datetime.now().strftime("%H:%M:%S"), msg), flush=True)


def ifind_hwnd():
    found = []

    def cb(h, _):
        t = win32gui.GetWindowText(h)
        if "iFinD - " in t and win32gui.IsWindowVisible(h):
            found.append(h)
        return True

    win32gui.EnumWindows(cb, found)
    if not found:
        raise RuntimeError("找不到 iFinD 主窗口(客户端未运行?)")
    return found[0]


def ensure_fg(hwnd):
    """强制置前 + 最大化: ALT 解锁前台限制 + 最小化抢焦点的 Qt 窗口(微信等), 重试 5 次。"""
    for _ in range(5):
        fg = u.GetForegroundWindow()
        if fg == hwnd:
            return True
        cls = ctypes.create_unicode_buffer(256)
        u.GetClassNameW(fg, cls, 256)
        if "Qt5" in cls.value or "WeChat" in cls.value:  # 微信/图片编辑等
            u.ShowWindow(fg, 6)  # 先最小化避免反复抢
            time.sleep(0.3)
        VK_MENU = 0x12
        u.keybd_event(VK_MENU, 0, 0, 0)
        u.keybd_event(VK_MENU, 0, 2, 0)
        fg_t = u.GetWindowThreadProcessId(fg, None)
        t_t = u.GetWindowThreadProcessId(hwnd, None)
        u.AttachThreadInput(fg_t, t_t, True)
        win32gui.ShowWindow(hwnd, win32con.SW_MAXIMIZE)
        u.SetForegroundWindow(hwnd)
        u.BringWindowToTop(hwnd)
        u.AttachThreadInput(fg_t, t_t, False)
        time.sleep(0.8)
    return u.GetForegroundWindow() == hwnd


def click(x, y):
    u.SetCursorPos(x, y)
    time.sleep(0.25)
    u.mouse_event(0x0002, 0, 0, 0, 0)
    time.sleep(0.1)
    u.mouse_event(0x0004, 0, 0, 0, 0)
    time.sleep(0.3)


def uia_table_rows(hwnd):
    """当前页 10x5 净值表格 → [[date,nav,...], ...] 或 None"""
    from pywinauto import Application

    app = Application(backend="uia").connect(handle=hwnd)
    win = app.window(handle=hwnd)
    for t in win.descendants(control_type="Table"):
        items = [it.window_text() for it in t.descendants(control_type="DataItem")
                 if it.window_text().strip()]
        if len(items) == 50 and items[0].startswith("20"):
            return [items[i:i + 5] for i in range(0, 50, 5)]
    return None


def ocr_texts(img):
    from rapidocr_onnxruntime import RapidOCR
    import numpy as np

    res, _ = RapidOCR()(np.array(img))
    return [(round(sum(p[1] for p in it[0]) / 4), round(sum(p[0] for p in it[0]) / 4), it[1].strip())
            for it in (res or [])]


def locate_export_icon(hwnd):
    """OCR 找『数据表格』标题行 y, 再像素扫描该条右侧 2600-2892 的深色小图标。

    2026-12-02 实测: 窗口最大化(2904x1740)时图标在 (2791-2813, 933-954)。
    """
    from PIL import ImageGrab
    import numpy as np

    shot = ImageGrab.grab()
    # 页面布局随产品不同而变(玖泰页数据表格比另两只高), 全页搜索取最底部命中
    y_hdr = None
    for y, x, t in ocr_texts(shot.crop((400, 450, 1700, 1780))):
        if t == "数据表格":
            y_hdr = y + 450
    if y_hdr is None:
        raise RuntimeError("页面上找不到『数据表格』标题")
    band = np.array(shot.convert("L"))[y_hdr - 30:y_hdr + 30, 2300:2892]
    colsum = (band < 140).sum(axis=0)
    runs, start = [], None
    for i, v in enumerate(colsum):
        if v and start is None:
            start = i
        elif not v and start is not None:
            runs.append((start, i))
            start = None
    if start is not None:
        runs.append((start, len(colsum)))
    # 取最右侧、宽度 8-80px 的区间(表头数值列在最左侧, 图标在行尾)
    runs = [r for r in runs if 8 <= r[1] - r[0] <= 80]
    if not runs:
        raise RuntimeError("数据表格标题行右侧未找到导出图标")
    s, e = runs[-1]
    ys, xs = np.where(band[:, s:e] < 140)
    cy = y_hdr - 30 + int(ys.mean())
    cx = 2300 + (s + e) // 2
    return cx, cy


def wait_dialog_open(timeout=15):
    """OCR 检测『文件下载』对话框 (2026-12-02: 小条裁剪 OCR 会失败, 必须整块裁)"""
    from PIL import ImageGrab

    t0 = time.time()
    while time.time() - t0 < timeout:
        texts = ocr_texts(ImageGrab.grab().crop((700, 400, 2150, 700)))
        if any("文件下载" in t for _, _, t in texts):
            return True
        time.sleep(1)
    return False


def locate_dialog_button(label, shot=None):
    """在文件下载对话框整块区域 OCR 找按钮中心坐标 (弹窗可能晚渲染, 重试一次)"""
    from PIL import ImageGrab

    for _ in range(2):
        shot = ImageGrab.grab()
        for y, x, t in ocr_texts(shot.crop((700, 400, 2150, 1250))):
            if t.strip() == label:
                return x + 700, y + 400
        time.sleep(1.5)
    return None


def _clip_set(text):
    import win32clipboard

    for _ in range(6):
        try:
            win32clipboard.OpenClipboard()
            break
        except Exception:
            time.sleep(0.3)
    else:
        raise RuntimeError("剪贴板被占用, 无法写入")
    win32clipboard.EmptyClipboard()
    win32clipboard.SetClipboardData(win32clipboard.CF_UNICODETEXT, text)
    win32clipboard.CloseClipboard()


def _fg_in_ifind(hwnd):
    """按键前最后一道保险: 键盘焦点必须还在 iFinD 进程内(防打进微信)。"""
    _, pid = win32process.GetWindowThreadProcessId(hwnd)
    fg = u.GetForegroundWindow()
    return win32process.GetWindowThreadProcessId(fg)[1] == pid


class _GUITHREADINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.wintypes.DWORD), ("flags", ctypes.wintypes.DWORD),
                ("hwndActive", ctypes.wintypes.HWND), ("hwndFocus", ctypes.wintypes.HWND),
                ("hwndCapture", ctypes.wintypes.HWND), ("hwndMenuOwner", ctypes.wintypes.HWND),
                ("hwndMoveSize", ctypes.wintypes.HWND), ("hwndCaret", ctypes.wintypes.HWND),
                ("rcCaret", ctypes.wintypes.RECT)]


def _elf_root(hwnd):
    """键盘精灵根窗(CKeyDownWnd): 沿 iFinD 线程的键盘焦点向上走。

    精灵窗是主窗的子窗口, EnumWindows 枚举不到; 但它的 Edit 持有键盘焦点,
    GetGUIThreadInfo 能拿到焦点句柄 → 父链找到 CKeyDownWnd 根。
    """
    tid = win32process.GetWindowThreadProcessId(hwnd)[0]
    gti = _GUITHREADINFO()
    gti.cbSize = ctypes.sizeof(_GUITHREADINFO)
    if not u.GetGUIThreadInfo(tid, ctypes.byref(gti)):
        return None
    cur = gti.hwndFocus
    while cur:
        if win32gui.GetClassName(cur) == "CKeyDownWnd":
            return cur
        cur = win32gui.GetParent(cur)
    return None


def elf_switch(hwnd, code):
    """键盘精灵切产品 — 老板 2026-12-02 指定的方法。

    链路: 首页→行情(原生页, CEF 深度页会吞键) → CJK 字符唤出精灵(弹窗滞后数秒) →
    剪贴板粘贴名称(逐字键入会被输入法打歪: 玖→刴) → 焦点链找到精灵根窗
    (CKeyDownWnd, 内含 SysListView32 候选列表) → 只 OCR 精灵矩形内的候选行,
    匹配完整产品名+「资管」→ 高亮色检测, ↑↓把选中行移到目标行 → 回车。

    注意: 精灵是点击穿透弹窗, 物理点击会穿透到背后页面(曾误开同花顺300033),
    选择只能用键盘; 候选首行默认高亮(底色 235,243,255), 其余白底。
    """
    from PIL import ImageGrab
    from pywinauto.keyboard import send_keys

    name = PRODUCTS[code]
    query = ELF_QUERY[code]
    elf = None
    for attempt in range(2):
        if not ensure_fg(hwnd):
            raise RuntimeError("精灵触发前前台丢失")
        click(36, 89)  # 首页
        time.sleep(2.0)
        if not ensure_fg(hwnd):
            raise RuntimeError("精灵触发前前台丢失")
        click(625, 89)  # 自选股页签(原生行情页, 2026-12-03 起新版页签栏; CEF 页会吞键)
        time.sleep(2.5)
        if not ensure_fg(hwnd):
            raise RuntimeError("键入前前台丢失")
        click(1400, 500)
        time.sleep(0.4)
        send_keys("玖泰", pause=0.15)  # 触发用字符无所谓(会打歪), 随后整体替换
        for _ in range(24):  # 轮询焦点链找精灵(比整屏 OCR 快一个量级)
            elf = _elf_root(hwnd)
            if elf:
                break
            time.sleep(0.5)
        if not elf:
            log("  精灵未弹出, 重试 %d/2" % (attempt + 1))
            continue
        time.sleep(1.0)
        if not _fg_in_ifind(hwnd):
            raise RuntimeError("精灵键盘焦点丢失")
        send_keys("^a")
        time.sleep(0.3)
        _clip_set(query)
        send_keys("^v")
        time.sleep(2.2)
        break
    if not elf:
        raise RuntimeError("%s: 键盘精灵两轮都未弹出" % code)
    # 精灵根窗(点击穿透弹窗): 沿键盘焦点找 CKeyDownWnd, 只 OCR 这块矩形
    import numpy as np
    rect = win32gui.GetWindowRect(elf)
    lines = {}
    for y, x, t in ocr_texts(ImageGrab.grab(bbox=rect)):
        lines.setdefault(round(y / 22), []).append((x + rect[0], y + rect[1], t))
    cand = []
    for k, cells in sorted(lines.items()):
        cy = round(sum(c[1] for c in cells) / len(cells))
        if cy > rect[1] + 115:  # 输入框以下才是候选行
            cand.append((cy, " ".join(t for _, _, t in cells)))
    dump = " || ".join(txt for _, txt in cand)
    target_y = None
    for cy, txt in cand:
        flat = txt.replace(" ", "")
        if name in flat or (code in flat and "资管" in flat):
            target_y = cy
            break
    if target_y is None:
        raise RuntimeError("%s: 精灵候选中未找到 %s (OCR: %s)" % (code, name, dump[:160]))
    log("  精灵候选命中: %s" % dump[:80])

    def _hl_y(img):
        """找高亮行 y(白底 255,255,255; 高亮行 235,243,255)。"""
        best, best_dev = None, 0
        for cy, _ in cand:
            patch = img[cy - 2:cy + 3, rect[0] + 4:rect[0] + 13]
            col = [int(v) for v in patch.reshape(-1, 3).mean(axis=0)]
            dev = sum(abs(a - 255) for a in col)
            if dev > best_dev:
                best, best_dev = cy, dev
        return best if best_dev > 8 else None

    for _ in range(8):
        hy = _hl_y(np.array(ImageGrab.grab()))
        if hy is None:
            send_keys("{DOWN}")
            time.sleep(0.5)
            continue
        if hy == target_y:
            break
        send_keys("{DOWN}" if target_y > hy else "{UP}")
        time.sleep(0.5)
    else:
        raise RuntimeError("%s: 上下键 8 次仍未把高亮移到目标行" % code)
    send_keys("{ENTER}")
    time.sleep(6)
    title = win32gui.GetWindowText(hwnd)
    if (code + ".BZJ") not in title:
        log("  精灵选中后不在深度资料页, 按 F9")
        if not ensure_fg(hwnd):
            raise RuntimeError("F9 前前台丢失")
        send_keys("{F9}")
        time.sleep(6)
        title = win32gui.GetWindowText(hwnd)
    if (code + ".BZJ") not in title:
        raise RuntimeError("%s: 精灵切换后标题仍不对 (%s)" % (code, title[:50]))
    log("  精灵切换成功: %s" % title[:50])


def fav_switch(hwnd, code):
    """自选股列表直接切产品 (老板 2026-12-09 指定路线, 替代键盘精灵)。

    链路: F6 全局快捷键开自选报价页 → OCR 列表找代码行 → 点名称单元格
    → F9 → 深度资料。绕开键盘精灵的剪贴板竞态与候选浮层。
    """
    from PIL import ImageGrab
    from pywinauto.keyboard import send_keys

    if not ensure_fg(hwnd):
        raise RuntimeError("%s: 切自选股前前台丢失" % code)
    send_keys("{F6}")  # 首页标注: 内地行情-自选股 F6
    time.sleep(2.5)
    zone = (100, 140, 1900, 860)
    row_y = None
    for _ in range(3):
        if not ensure_fg(hwnd):
            raise RuntimeError("%s: 自选股页前台丢失" % code)
        for y, x, t in ocr_texts(ImageGrab.grab().crop(zone)):
            if code in t.replace(" ", "").upper():
                row_y = y + zone[1]
                break
        if row_y:
            break
        time.sleep(1.5)
    if not row_y:
        raise RuntimeError("%s: 自选列表未找到 %s" % (code, code))
    click(374, row_y)  # 点名称单元格选中该行
    time.sleep(1.2)
    if not ensure_fg(hwnd):
        raise RuntimeError("%s: F9 前前台丢失" % code)
    send_keys("{F9}")
    time.sleep(6)
    title = win32gui.GetWindowText(hwnd)
    if (code + ".BZJ") not in title:
        if not ensure_fg(hwnd):
            raise RuntimeError("%s: F9 重试前前台丢失" % code)
        send_keys("{F9}")
        time.sleep(6)
        title = win32gui.GetWindowText(hwnd)
    if (code + ".BZJ") not in title:
        raise RuntimeError("%s: 自选切换后标题仍不对 (%s)" % (code, title[:50]))
    log("  自选切换成功: %s" % title[:50])


def export_one(hwnd, code):
    from pywinauto.keyboard import send_keys
    from PIL import ImageGrab  # 函数内后续多处使用; 若只在下方分支导入会触发 UnboundLocalError

    if not ensure_fg(hwnd):
        raise RuntimeError("%s: 前台被占, 放弃按键(防误输入)" % code)
    title = win32gui.GetWindowText(hwnd)
    if (code + ".BZJ") in title:
        log("  已在 %s 页, 不重复键入" % code)
    else:
        log("  切 %s (%s): 自选列表..." % (PRODUCTS[code], code))
        fav_switch(hwnd, code)
    # 确保在「业绩走势」子页(有 10x5 数据表格)
    if not uia_table_rows(hwnd):
        log("  当前不在业绩走势页, 点左导航")
        for cx, cy in ((150, 558), (170, 352)):
            if not ensure_fg(hwnd):
                raise RuntimeError("点导航前前台丢失")
            click(cx, cy)
            time.sleep(5)
            if uia_table_rows(hwnd):
                break
        if not uia_table_rows(hwnd):
            log("  固定坐标未命中, 左栏 OCR 找『业绩走势』")
            from PIL import ImageGrab

            for y, x, t in ocr_texts(ImageGrab.grab().crop((0, 200, 500, 1700))):
                if t.strip() == "业绩走势":
                    if not ensure_fg(hwnd):
                        raise RuntimeError("点导航前前台丢失")
                    click(x, y + 200)
                    time.sleep(5)
                    if uia_table_rows(hwnd):
                        break
        if not uia_table_rows(hwnd):
            raise RuntimeError("%s: 业绩走势页打开失败" % code)
    # 点导出图标 (前台被抢会点空, 重试一次)
    ok_dialog = False
    for attempt in range(2):
        if not ensure_fg(hwnd):  # 截图 OCR 前确保 iFinD 在最前, 否则截到别的窗口
            raise RuntimeError("定位导出图标前前台丢失")
        ix, iy = locate_export_icon(hwnd)
        log("  导出图标 @(%d,%d) 尝试%d" % (ix, iy, attempt + 1))
        if not ensure_fg(hwnd):
            raise RuntimeError("点导出前前台丢失")
        click(ix, iy)
        if wait_dialog_open():
            ok_dialog = True
            break
    if not ok_dialog:
        raise RuntimeError("%s: 文件下载对话框未出现" % code)
    # 点「下载」→ 默认落桌面 (老板 2026-12-02 确认: 点了就有; 不点「打开」, 不拉 WPS)
    if not DESKTOP.exists():
        raise RuntimeError("%s: 桌面目录不存在 %s" % (code, DESKTOP))
    btn = locate_dialog_button("下载")
    if btn is None:
        log("  ⚠ OCR 未定位『下载』按钮, 用实测坐标兜底")
        btn = (1788, 1116)
    before = set(DESKTOP.glob("业绩表现*"))
    click(*btn)
    src, prev, answered, tick, reclick = None, -1, 0, 0, 0
    t0 = time.time()
    while time.time() - t0 < 60:
        new = [f for f in DESKTOP.glob("业绩表现*") if f not in before]
        if new:
            size = new[0].stat().st_size
            if size > 1000 and size == prev:  # 等文件写完并稳定
                src = new[0]
                break
            prev = size
        elif tick % 4 == 0:
            # 同名文件在下载列表里会弹「是否重新下载」提示; 首次点击可能只激活
            # 提示窗不按按钮(2026-12-02 老板实测), 必须点到提示消失为止
            zone = (850, 550, 2050, 1250)
            texts = ocr_texts(ImageGrab.grab().crop(zone))
            hit = [(y, x) for y, x, t in texts if "重新下载" in t]
            if hit:
                y, x = hit[0]
                log("  弹出重复文件提示, 点『是(重新下载)』")
                for _ in range(4):
                    if not ensure_fg(hwnd):
                        raise RuntimeError("点『是』前前台丢失")
                    click(x + zone[0], y + zone[1])
                    time.sleep(1.2)
                    again = ocr_texts(ImageGrab.grab().crop(zone))
                    if not any("重新下载" in t for _, _, t in again):
                        answered += 1
                        log("  重复文件提示已应答")
                        break
                else:
                    raise RuntimeError("%s: 重复文件提示点不掉" % code)
            elif reclick < 3 and any("文件下载" in t for _, _, t in texts):
                # 下载框还开着且没落文件 = 首次点击没生效, 重新定位『下载』再点 (2026-12-08 老板实测)
                b2 = locate_dialog_button("下载")
                if b2:
                    reclick += 1
                    log("  下载框仍在, 重点『下载』第 %d 轮" % reclick)
                    if not ensure_fg(hwnd):
                        raise RuntimeError("重点下载前前台丢失")
                    click(*b2)
        tick += 1
        time.sleep(1)
    if src is None:
        raise RuntimeError("%s: 点『下载』后 60 秒内桌面没有出现导出文件" % code)
    # 收尾: 关掉可能残留的文件下载框
    h = win32gui.FindWindow("DuiDownAddDlg", None)
    if h:
        u.PostMessageW(h, 0x0010, 0, 0)
    dst = EXPORT_DIR / src.name
    shutil.copy2(src, dst)
    log("  取件成功: %s (%d 字节)" % (dst.name, dst.stat().st_size))
    try:
        src.unlink()  # 老板要求: 读完即删
        log("  桌面导出件已删除")
    except OSError as e:
        log("  ⚠ 桌面导出件删除失败: %s" % e)


def main():
    dry = "--dry-run" in sys.argv
    push = "--no-push" not in sys.argv and not dry
    hwnd = ifind_hwnd()
    log("iFinD 窗口: %s" % win32gui.GetWindowText(hwnd)[:50])
    codes = list(PRODUCTS)
    if "--only" in sys.argv:
        codes = [sys.argv[sys.argv.index("--only") + 1]]
    for code in codes:
        export_one(hwnd, code)
    if dry:
        log("[dry-run] 导出完成, 不写库")
        return
    # 导入 + 重算
    spec = importlib.util.spec_from_file_location("un", BASE / "update_nav.py")
    un = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(un)
    hist = un.load_history()
    hist = un.import_excel(EXPORT_DIR, hist)
    for k in PRODUCTS:
        log("%s 全量 %d 条, 最新 %s" % (k, len(hist[k]), hist[k][-1]))
    (BASE / "nav-history.json").write_text(
        json.dumps(hist, ensure_ascii=False, indent=1), encoding="utf-8")
    data = un.calc_metrics(hist)
    (BASE / "nav-data.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    log("nav-data.json 已刷新: %s" % data["updated"])
    if push:
        log("调用 onepager_update.py --no-nav 发布...")
        r = subprocess.run([sys.executable,
                            r"D:\cloude code\中邮国新合作产品\scripts\onepager_update.py", "--no-nav"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
        tail = ((r.stdout or "") + (r.stderr or ""))[-600:]
        log("发布退出码 %d\n%s" % (r.returncode, tail))
    log("[ok] 闭环完成")


if __name__ == "__main__":
    main()
