# -*- coding: utf-8 -*-
"""同步「回测及实盘汇报」一页通的实盘数据区 (2026-12-14 老板要求)。

页面内与净值面板重复的数据每日跟随 nav-data.json + nav-history.json 刷新:
  单位净值/净值日/成立以来收益/年化/最大回撤/波动率/单日极值/日胜率/
  卡马/夏普/近1月/走势图数据/报告日期。
回测区、行业分布、指数对比列维持页面原样 (外部数据, 不进自动管线)。
只前进不后退: 页面数据比面板新 (估值表快一天) 时跳过, 等面板追上再接管。

用法:
  py onepager_report_sync.py --dry-run   # 只报告, 不写文件
  py onepager_report_sync.py             # 写回两个汇报页
"""
import json
import re
import sys
from datetime import date
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

BASE = Path(__file__).parent
SITE = BASE.parent
PAGES = [
    {"file": SITE / "product-onepagers" / "价值1号_回测及实盘汇报.html", "code": "ZY0049"},
    {"file": SITE / "product-onepagers" / "红利质量_回测及实盘汇报.html", "code": "ZY0053"},
]
NUM = r'[+-]?[0-9][0-9,]*\.?[0-9]*%?'


def fmt_pct(x, sign=True):
    return ("%+.2f%%" if sign else "%.2f%%") % x


def metrics(prod, series):
    navs = [x["nav"] for x in series]
    # 日收益按净值序列直算 (不用 x["pct"]: iFinD 增长率字段有复权口径差异)
    pcts = [(navs[i] / navs[i - 1] - 1) * 100 for i in range(1, len(navs))]
    last = navs[-1]
    win = sum(1 for p in pcts if p > 0) / len(pcts) * 100
    mdd = abs(prod["max_drawdown"])
    ann = prod["annualized"]
    vol = prod["vol"]
    ret1m = (last / navs[-22] - 1) * 100 if len(navs) >= 22 else None
    return {
        "nav": prod["nav"], "date": prod["latest_date"],
        "cum": prod["cum_return"], "ann": ann, "mdd": mdd, "vol": vol,
        "mx_up": max(pcts), "mx_dn": abs(min(pcts)), "win": win,
        "calmar": ann / mdd if mdd else 0.0,
        "sharpe": ann / vol if vol else 0.0,
        "ret1m": ret1m,
        "n_nat": (date.fromisoformat(prod["latest_date"])
                  - date.fromisoformat(prod["inception"])).days,
        "n_trade": len(pcts),
    }


def find_block(html, name):
    b = "<!-- AUTO-BEGIN: %s -->" % name
    e = "<!-- AUTO-END: %s -->" % name
    i, j = html.find(b), html.find(e)
    if i < 0 or j < 0:
        return None
    return i + len(b), j


def patch_block(html, name, func):
    span = find_block(html, name)
    if span is None:
        print("    ⚠ 缺少 AUTO 块: %s" % name)
        return html
    i, j = span
    return html[:i] + func(html[i:j]) + html[j:]


def sub_row(seg, label, value):
    """表格行: <tr><td>label</td><td class="num...">旧值</td> → 换第 2 列"""
    pat = r'(<tr><td>%s</td><td class="num[^"]*">)[^<]*(</td>)' % re.escape(label)
    new, n = re.subn(pat, lambda m: m.group(1) + value + m.group(2), seg, count=1)
    if not n:
        print("    ⚠ 行未命中: %s" % label)
    return new


def sync_page(page, prod, series, dry, force=False):
    f = page["file"]
    html = f.read_text(encoding="utf-8")
    m = metrics(prod, series)
    latest = date.fromisoformat(m["date"])

    span = find_block(html, "nav-chart-data")
    if span is None:
        print("  ❌ 无 nav-chart-data 块, 跳过")
        return False
    navseg = html[span[0]:span[1]]
    mmdds = [x for x in re.findall(r'\["(\d{2}-\d{2})", [0-9.]+\]', navseg)]
    if mmdds:
        page_last = date(latest.year, int(mmdds[-1][:2]), int(mmdds[-1][3:]))
        if (page_last - latest).days > 180:
            page_last = page_last.replace(year=latest.year - 1)
        if page_last > latest and not force:
            print("  ⏸ 页面数据(%s)比面板(%s)新, 跳过, 等面板追上" % (page_last, latest))
            return False

    d = m["date"]
    print("  净值 %s (%s) | 累计 %s | 年化 %s | 回撤 %s | 波动 %s"
          % (m["nav"], d, fmt_pct(m["cum"]), fmt_pct(m["ann"]),
             fmt_pct(m["mdd"], False), fmt_pct(m["vol"], False)))

    # 日期类 AUTO 块: 全部日期字符替换为最新净值日 (估值表数据截至/报告日期/页脚)
    for name in ("live-date", "page1-report-date", "page1-footer-date",
                 "report-date"):
        html = patch_block(html, name,
                           lambda seg: re.sub(r'\d{4}-\d{2}-\d{2}', d, seg))

    def fix_summary(seg):
        seg = re.sub(r'(id="nav-val"[^>]*>)[^<]*(</div>)',
                     lambda mm: mm.group(1) + ("%.4f" % m["nav"]) + mm.group(2), seg)
        seg = re.sub(r'(id="nav-val"[^>]*>[^<]*</div>\s*<div class="sub">)'
                     r'\d{4}-\d{2}-\d{2}(?:<div class="sub"[^>]*>.*?</div>)?',
                     lambda mm: mm.group(1) + d, seg)
        seg = re.sub(r'(成立以来收益</div>\s*<div class="value[^"]*">)[^<]*(</div>)',
                     lambda mm: mm.group(1) + fmt_pct(m["cum"]) + mm.group(2), seg)
        seg = re.sub(r'(\d{4}-\d{2}-\d{2} 至今\()\d+(个自然日\))',
                     lambda mm: mm.group(1) + str(m["n_nat"]) + mm.group(2), seg)
        seg = re.sub(r'(成立至今\()\d+(个交易日\))',
                     lambda mm: mm.group(1) + str(m["n_trade"]) + mm.group(2), seg)
        seg = re.sub(r'(id="daily-ret"[^>]*>)[^<]*(</div>)',
                     lambda mm: mm.group(1) + (fmt_pct(m["ret1m"]) if m["ret1m"] is not None else "—") + mm.group(2), seg)
        seg = re.sub(r'(年化收益</div>\s*<div class="value"[^>]*>)[^<]*(</div>)',
                     lambda mm: mm.group(1) + fmt_pct(m["ann"]) + mm.group(2), seg)
        return seg

    html = patch_block(html, "summary-metrics", fix_summary)

    def fix_perf(seg):
        rows = [
            ("成立以来收益", fmt_pct(m["cum"])),
            ("年化收益", fmt_pct(m["ann"])),
            ("最大回撤", fmt_pct(m["mdd"], False)),
            ("年化波动率", fmt_pct(m["vol"], False)),
            ("最大单日涨幅", fmt_pct(m["mx_up"])),
            ("最大单日跌幅", fmt_pct(m["mx_dn"], False)),
            ("日胜率", "%.1f%%" % m["win"]),
            ("卡马比率", "%.2f" % m["calmar"]),
            ("夏普比率", "%.2f" % m["sharpe"]),
        ]
        for label, val in rows:
            seg = sub_row(seg, label, val)
        return seg

    html = patch_block(html, "performance-table", fix_perf)

    def fix_cmp(seg):
        seg = re.sub(r'(净值截止 )\d{4}-\d{2}-\d{2}',
                     lambda mm: mm.group(1) + d, seg)
        rows = [
            ("成立以来收益", fmt_pct(m["cum"])),
            ("近1月收益", fmt_pct(m["ret1m"]) if m["ret1m"] is not None else "—"),
            ("年化收益", fmt_pct(m["ann"])),
            ("最大回撤", fmt_pct(m["mdd"], False)),
            ("年化波动率", fmt_pct(m["vol"], False)),
        ]
        for label, val in rows:
            seg = sub_row(seg, label, val)
        return seg

    html = patch_block(html, "benchmark-comparison", fix_cmp)

    def fix_chart(seg):
        items = ",\n".join('    ["%s", %.4f]' % (x["date"][5:], x["nav"])
                          for x in series)
        return re.sub(r'var navData = \[.*?\];',
                      lambda _: 'var navData = [\n%s\n  ];' % items,
                      seg, flags=re.S)

    html = patch_block(html, "nav-chart-data", fix_chart)

    if dry:
        print("  [dry-run] 未写入 %s" % f.name)
        return True
    f.write_text(html, encoding="utf-8")
    print("  ✅ 已写入 %s" % f.name)
    return True


def main():
    dry = "--dry-run" in sys.argv
    force = "--force" in sys.argv
    data = json.loads((BASE / "nav-data.json").read_text(encoding="utf-8"))
    hist = json.loads((BASE / "nav-history.json").read_text(encoding="utf-8"))
    for page in PAGES:
        code = page["code"]
        print("[%s] %s" % (code, page["file"].name))
        if not page["file"].exists():
            print("  ❌ 页面不存在")
            continue
        sync_page(page, data["products"][code], hist[code], dry, force)
    print("[ok] 同步完成" + (" (dry-run)" if dry else ""))


if __name__ == "__main__":
    main()
