"""Heatseeker-LB — 0DTE NetGEX map for SPY / QQQ, SpotGamma-style.

One panel per ticker, each a vertical strike ladder. Node definitions (unified
with gex-matrix-lb and with the Heatseeker / Nightwatch convention, 2026-12):
  - ★ KING  = strike with the largest |GEX|, either sign. Positive King = pin /
              magnet; negative King = acceleration level, never support/resistance.
  - FLOOR   = strongest POSITIVE wall BELOW spot  → support
  - CEILING = strongest POSITIVE wall ABOVE spot  → resistance
  - ACCEL   = strongest NEGATIVE wall (if it is not already King) → flip /
              acceleration level. Negative walls are never called support or
              resistance: dealers hedge with the move there, so they don't hold price.
  - Price   = current spot, snapped to its nearest strike, white ◀ marker
  - Auto-generated structure narrative at the bottom, plus a per-row
    auto-contrast text colour.

Colour: green = positive GEX (absorbs / dampens volatility), rose→magenta =
negative (amplifies), yellow = extreme positive.

Data source: longbridge CLI only (~/bin/longbridge). Coverage is SPY + QQQ —
Longbridge serves no US index options, so there is no index column.

NOT included: the left % bubbles (need intraday snapshots for a baseline) and
the VEX/vanna surface (no vanna in the feed). For VEX numbers in the chat
report, run report_gv.py alongside this script.

Output: <skill>/output/heatseeker_gex.html
"""
from __future__ import annotations

import atexit
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path

import pandas as pd

# ---- Config ----
TICKERS = [("SPY", "SPY"), ("QQQ", "QQQ")]   # Longbridge has no index options
N_STRIKES_EACH_SIDE = 25
CALC_BATCH = 40
CALC_GAP = 1.0
def _find_longbridge() -> str:
    """定位 longbridge CLI:先看 ~/bin,再退回 PATH(别人可能装在别处)。"""
    p = Path.home() / "bin" / "longbridge"
    if p.exists():
        return str(p)
    return shutil.which("longbridge") or str(p)


LB = _find_longbridge()


# ── serve 后端（需要 CLI >= 0.28.0，可选）─────────────────────
# 每条 `longbridge <cmd>` 都要重启进程、加载 token、探测区域。serve 把这份
# 开销付一次，之后走 JSON-RPC。实测 102 个合约的 gamma：CLI 分批 6.7s →
# serve 0.2s。起不来就自动回退到下面的逐条 CLI 路径，功能不受影响。
# 想强制走 CLI（比如两条路径对账）：LB_NO_SERVE=1
_SERVE = None
_SERVE_TRIED = False


def _serve():
    global _SERVE, _SERVE_TRIED
    if _SERVE_TRIED:
        return _SERVE
    _SERVE_TRIED = True
    if os.environ.get("LB_NO_SERVE") == "1":
        return None
    try:
        sys.path.insert(0, str(Path.home() / ".claude/skills/_shared"))
        from lb_serve import LBServe
        _SERVE = LBServe(LB)
        atexit.register(_SERVE.close)
    except Exception as e:
        print(f"  (serve 不可用，回退 CLI：{e})", flush=True)
        _SERVE = None
    return _SERVE
OUTPUT_DIR = Path(__file__).resolve().parents[1] / "output"
COL_CYAN = "#00f5d4"
COL_GOLD = "#ffd166"
COL_BG = "#0a1216"
COL_PANEL = "#0d1f24"
COL_TEXT = "#e8f4f0"
COL_DIM = "#8aa5a0"
COL_AXIS = "#2a3a40"


# ============================================================
# Longbridge CLI fetchers  (self-contained copy)
# ============================================================

def lb_json(args: list[str]) -> list:
    """跑 `longbridge <args> --format json`，返回解析后的 JSON。

    CLI 真的出错时抛异常，不再静默返回 []——静默返空会让上层照常算下去、
    画出一张全 0 的热图，比直接失败危险得多。
    「CLI 成功但该标的确实没数据」仍然正常返回 []，上层的分批重试逻辑照旧。
    更新提示走 stderr，不污染 stdout 的 JSON（0.28.4 实测）。
    """
    r = subprocess.run([LB, *args, "--format", "json"],
                       capture_output=True, text=True)
    cmd = "longbridge " + " ".join(args)
    if r.returncode != 0:
        raise RuntimeError(f"{cmd} 退出码 {r.returncode}: "
                           f"{(r.stderr or r.stdout).strip()[:300]}")
    s = r.stdout.lstrip()
    if not s:
        raise RuntimeError(f"{cmd} 无输出（stderr: {r.stderr.strip()[:200]}）")
    if s[0] not in "[{":
        raise RuntimeError(f"{cmd} 输出不是 JSON（未登录？）: {s[:200]!r}")
    try:
        d, _ = json.JSONDecoder().raw_decode(s)
    except ValueError as e:
        raise RuntimeError(f"{cmd} JSON 解析失败: {e}；输出开头 {s[:200]!r}")
    return d


def get_spot(code: str) -> float:
    s = _serve()
    if s is not None:
        return s.spot(code)
    d = lb_json(["quote", f"{code}.US"])
    if not d:
        raise RuntimeError(f"{code}: quote failed (auth? market data?)")
    return float(d[0]["last"])



def us_session_date(now=None):
    """美股「当前交易日」：美东日期，16:00 收盘后顺延一天。

    本机日期不行（北京过午夜美东仍在盘中，会跳过当天到期）；只换时区也不行
    （美东收盘后到午夜、北京约 05:00–13:00，会选到已到期合约）。
    半日市 13:00 收盘，13:00–16:00 仍算当天（一年几天，已知缺口）。
    """
    t = (now or datetime.now(ZoneInfo("America/New_York"))).astimezone(ZoneInfo("America/New_York"))
    return t.date() + timedelta(days=1) if t.hour >= 16 else t.date()

def nearest_expiry(code: str) -> str:
    s = _serve()
    if s is not None:
        return s.nearest_expiry(code)
    d = lb_json(["option", "chain", f"{code}.US"])
    today = us_session_date().isoformat()   # 美东交易日，收盘后顺延
    exps = sorted(r["expiry_date"] for r in d if r.get("expiry_date"))
    future = [e for e in exps if e >= today]
    if not future:
        raise RuntimeError(f"{code}: no future expiry in chain")
    return future[0]


def get_strikes(code: str, exp: str) -> list[float]:
    s = _serve()
    if s is not None:
        d = s.option_strikes(code, exp)
    else:
        d = lb_json(["option", "chain", f"{code}.US", "--date", exp])
    return sorted({float(r["strike"]) for r in d if r.get("strike") is not None})


def build_symbols(code: str, exp: str, strikes: list[float]) -> list[tuple]:
    ymd = datetime.strptime(exp, "%Y-%m-%d").strftime("%y%m%d")
    out = []
    for k in strikes:
        kc = int(round(k * 1000))
        out.append((k, "CALL", f"{code}{ymd}C{kc}.US"))
        out.append((k, "PUT", f"{code}{ymd}P{kc}.US"))
    return out


def fetch_greeks(sym_tuples: list[tuple]) -> dict:
    syms = [t[2] for t in sym_tuples]
    result: dict = {}
    s = _serve()
    if s is not None:
        # 一个请求拿完全部合约——上游 8 并发，几百个也是一次
        for r in s.calc_indexes(syms, ["gamma", "oi", "strike", "exp"]):
            if r.get("gamma") is not None:
                result[r["symbol"]] = r
    else:
        for i in range(0, len(syms), CALC_BATCH):
            chunk = syms[i:i + CALC_BATCH]
            rows = lb_json(["calc-index", *chunk, "--fields", "gamma,oi,strike,exp"])
            if not rows:
                for one in chunk:
                    r = lb_json(["calc-index", one, "--fields", "gamma,oi,strike,exp"])
                    if r:
                        result[r[0]["symbol"]] = r[0]
                    time.sleep(0.25)
            else:
                for r in rows:
                    result[r["symbol"]] = r
            time.sleep(CALC_GAP)
    # 数据完整性闸门：宁可报错，也不要拿半张表算出一张看似正常的热图
    if not result:
        raise RuntimeError(
            f"calc-index 一个合约都没取到（共 {len(syms)} 个）——"
            "检查 `longbridge check` 登录状态与美股期权行情权限")
    if len(result) < len(syms) * 0.5:
        missing = [x for x in syms if x not in result][:5]
        raise RuntimeError(
            f"calc-index 只取到 {len(result)}/{len(syms)}，数据不足以出图；"
            f"缺失示例 {missing}")
    return result


def compute_net_gex(sym_tuples: list[tuple], greeks: dict, spot: float) -> pd.DataFrame:
    net: dict = defaultdict(float)
    for strike, cp, symbol in sym_tuples:
        g = greeks.get(symbol)
        if not g:
            continue
        gamma = float(g.get("gamma") or 0)
        oi = float(g.get("oi") or 0)
        sign = 1 if cp == "CALL" else -1
        net[strike] += sign * gamma * oi * spot * 100
    if not net:
        return pd.DataFrame(columns=["strike", "net_gex"])
    df = pd.DataFrame([{"strike": k, "net_gex": v} for k, v in net.items()])
    return df.sort_values("strike", ascending=False).reset_index(drop=True)


# ============================================================
# Formatting + palette
# ============================================================

def fmt_money(v: float) -> str:
    if pd.isna(v):
        return "—"
    a = abs(v)
    sign = "-" if v < 0 else ""
    if a >= 1e6:
        return f"{sign}${a / 1e6:.1f}M"
    if a >= 1e3:
        return f"{sign}${a / 1e3:.0f}K"
    return f"{sign}${a:.0f}"


def _hex2rgb(h: str):
    return tuple(int(h[i:i + 2], 16) for i in (1, 3, 5))


def _blend(c0: str, c1: str, t: float) -> str:
    r0, g0, b0 = _hex2rgb(c0)
    r1, g1, b1 = _hex2rgb(c1)
    return f"rgb({int(r0 + (r1 - r0) * t)},{int(g0 + (g1 - g0) * t)},{int(b0 + (b1 - b0) * t)})"


NEG_STOPS = [(0.00, "#1c3a3f"), (0.20, "#1e4d6e"), (0.50, "#4a2670"),
             (0.80, "#9b2a7a"), (1.00, "#d946ef")]
POS_STOPS = [(0.00, "#1c3a3f"), (0.15, "#1a8a7d"), (0.40, "#26d9b0"),
             (0.70, "#9bdf3e"), (0.90, "#e6e040"), (1.00, "#ffd166")]


def _interp(stops, t: float) -> str:
    t = max(0.0, min(1.0, t))
    for i in range(len(stops) - 1):
        p0, c0 = stops[i]
        p1, c1 = stops[i + 1]
        if p0 <= t <= p1:
            local = (t - p0) / (p1 - p0) if p1 > p0 else 0
            return _blend(c0, c1, local)
    return stops[-1][1]


def value_color(v: float, vmax_abs: float) -> str:
    if vmax_abs <= 0:
        return "#1c3a3f"
    intensity = min(abs(v) / vmax_abs, 1.0)
    return _interp(POS_STOPS if v >= 0 else NEG_STOPS, intensity)


def text_on(rgb_str: str) -> str:
    """Pick a readable text colour for a given background: dark on light rows,
    near-white on dark rows (perceived luminance, threshold ~150)."""
    nums = re.findall(r"\d+", rgb_str)
    r, g, b = (int(x) for x in nums[:3])
    lum = 0.299 * r + 0.587 * g + 0.114 * b
    return "#0a1216" if lum > 150 else "#eef6f3"


# ============================================================
# Structure analysis + narrative
# ============================================================

def find_nodes(levels: dict, spot: float) -> dict:
    """统一节点口径（与 gex-matrix-lb、Heatseeker 原版 / Nightwatch 一致）。

    levels: {strike: net_gex}。返回 {name: (strike, value) 或 None}：
      KING    = |GEX| 最大的档，正负皆可。正 = 钉住/磁吸位；负 = 加速位
      FLOOR   = 现价下方最强正墙 → 支撑
      CEILING = 现价上方最强正墙 → 阻力
      ACCEL   = 最强负墙 → 翻转/加速位
    负墙一律不叫支撑或阻力：做市商在那里顺势对冲，接不住价格。
    """
    items = [(float(k), float(v)) for k, v in levels.items()]
    if not items:
        return {"KING": None, "FLOOR": None, "CEILING": None, "ACCEL": None}
    king = max(items, key=lambda kv: abs(kv[1]))
    below = [kv for kv in items if kv[0] < spot and kv[1] > 0]
    above = [kv for kv in items if kv[0] > spot and kv[1] > 0]
    negs = [kv for kv in items if kv[1] < 0]
    return {
        "KING": king,
        "FLOOR": max(below, key=lambda kv: kv[1]) if below else None,
        "CEILING": max(above, key=lambda kv: kv[1]) if above else None,
        "ACCEL": min(negs, key=lambda kv: kv[1]) if negs else None,
    }


def node_tags(k: float, nodes: dict) -> list[str]:
    """该档命中的节点名（一档可以同时是 KING 和 FLOOR/CEILING）。"""
    out = []
    for name in ("KING", "FLOOR", "CEILING", "ACCEL"):
        n = nodes.get(name)
        if n is not None and n[0] == k and not (name == "ACCEL" and "KING" in out):
            out.append(name)
    return out


# ── Gamma Flip（正负分界）────────────────────────────────────────────
# 算法照 github.com/Rouen007/gex-flip：相邻两档 net GEX 符号相反处线性插值，
# 多个零点取离现价最近的；它在 SPX 上与夜航社官方 gammaFlip 100% 一致。
# 不用「累加和穿零」——远处大仓位会冲淡现价附近的结构（SPX 中位误差 19 点）。
# 同一研究的回测：flip 对涨跌方向零信息量；唯一显著的是现价附近翻转点个数
# 与早盘「走不走得出单边」相关（SPX、n 小、SPY/QQQ 未验证）。只描述，不预测。
FLIP_NEAR_PCT = 0.35     # 「附近」= 现价 ±0.35%（≈ 原研究 SPX ±25 点）
FLIP_FRAGMENTED = 20     # 翻转点多于此数 = 结构破碎，最近翻转点只是贴着现价，不当价位


def _crossings(items: list) -> list:
    """items 已按行权价升序：[(k, v)]。返回 [(x, k0, k1, v0, v1)]。"""
    out = []
    for (k0, v0), (k1, v1) in zip(items, items[1:]):
        if v0 == 0 or v1 == 0 or v0 * v1 > 0:
            continue
        out.append((k0 + (k1 - k0) * (-v0) / (v1 - v0), k0, k1, v0, v1))
    return out


def find_flip(levels: dict, spot: float) -> dict:
    """levels: {strike: net_gex}。返回 flip 及可信度指标；没有翻转时 flip=None。

    thick  = 夹住 flip 两档中较大的 |GEX| ÷ 全窗口最大 |GEX|（%）：<5% 是小单撑出来的噪音
    robust = 只留 |GEX| ≥ 最大值 5% 的档后重算的 flip；None = 过滤后翻转消失（假位）
    n_near = 现价 ±FLIP_NEAR_PCT% 内的翻转点个数（结构碎不碎）
    """
    items = sorted((float(k), float(v)) for k, v in levels.items())
    cs = _crossings(items)
    w = spot * FLIP_NEAR_PCT / 100
    res = {"flip": None, "n_total": len(cs), "window": w,
           "n_near": sum(1 for c in cs if abs(c[0] - spot) <= w),
           "fragmented": len(cs) > FLIP_FRAGMENTED}
    if not cs:
        return res
    mx = max(abs(v) for _, v in items) or 1.0
    x, k0, k1, v0, v1 = min(cs, key=lambda c: abs(c[0] - spot))
    thick = max(abs(v0), abs(v1)) / mx * 100
    rc = _crossings([kv for kv in items if abs(kv[1]) >= mx * 0.05])
    res.update(
        flip=x, k0=k0, k1=k1, v0=v0, v1=v1, thick=thick,
        thick_label="厚" if thick >= 20 else ("中等" if thick >= 5 else "薄"),
        robust=min((c[0] for c in rc), key=lambda z: abs(z - spot)) if rc else None)
    return res


def flip_summary(f: dict, spot: float) -> str:
    """一行纯文本（stdout / report_gv 共用）。"""
    near = f"现价±{f['window']:.2f}内翻转点 {f['n_near']} 个（全窗口 {f['n_total']}）"
    if f["flip"] is None:
        return f"FLIP 无（窗口内 GEX 不翻转，结构单向） · {near}"
    if f["fragmented"]:
        return f"FLIP 不报（结构破碎，最近翻转点 {f['flip']:.2f} 贴着现价） · {near}"
    side = "上方" if spot > f["flip"] else "下方"
    rob = ("过滤小单后消失=假位" if f["robust"] is None else
           f"稳健值 {f['robust']:.2f}" + ("" if abs(f["robust"] - f["flip"]) / spot * 100 <= 1
                                         else "（偏离>1%，不稳）"))
    return (f"FLIP {f['flip']:.2f}（{f['k0']:g}↔{f['k1']:g}，现价在其{side}，"
            f"厚度 {f['thick']:.0f}% {f['thick_label']}，{rob}） · {near}")


def flip_story(f: dict, spot: float) -> str:
    """HTML 解读段。"""
    near_word = ("结构干净" if f["n_near"] == 0 else
                 "有少量翻转" if f["n_near"] <= 2 else "结构破碎")
    near = (f'<p>现价 ±{f["window"]:.2f}（±{FLIP_NEAR_PCT}%）内有 <b>{f["n_near"]} 个</b>'
            f'正负翻转点 → {near_word}。</p>')
    if f["flip"] is None:
        head = ('<p><b>FLIP</b>：窗口内 GEX 没有正负翻转，结构单向，没有分界价位。</p>')
    elif f["fragmented"]:
        head = (f'<p><b>FLIP</b>：窗口内有 {f["n_total"]} 个正负翻转点，结构破碎，'
                f'离现价最近的 {f["flip"]:.2f} 只是贴着现价，不当作价位。</p>')
    else:
        pos_side = "上方" if f["v1"] > 0 else "下方"
        side = "上方" if spot > f["flip"] else "下方"
        warn = ""
        if f["thick"] < 5:
            warn = "夹住它的两档都很小，是噪音，不当作价位。"
        elif f["robust"] is None:
            warn = "只留 ≥ 最大值 5% 的档后翻转消失，是假位。"
        elif abs(f["robust"] - f["flip"]) / spot * 100 > 1:
            warn = f"过滤小单后跑到 {f['robust']:.2f}，位置不稳。"
        head = (f'<p><b>FLIP {f["flip"]:.2f}</b>：离现价最近的正负分界，'
                f'夹在 {f["k0"]:g}（{fmt_money(f["v0"])}）和 {f["k1"]:g}（{fmt_money(f["v1"])}）之间，'
                f'正值在其{pos_side}；现价在 FLIP {side} {abs(spot - f["flip"]):.2f}。'
                f'厚度 {f["thick"]:.0f}%（{f["thick_label"]}）。{warn}</p>')
    note = ('<p class="legend">FLIP 是正负 GEX 的分界，不是 ACCEL（最强负墙），也不指方向。'
            '翻转点个数参考 gex-flip 的 SPX 回测：附近翻转点越多，早盘越容易走出单边'
            '（与涨跌无关；样本小，SPY/QQQ 未验证）。</p>')
    return head + near + note


def build_story(spot, local_gex, nodes, flip=None) -> str:
    lines = []
    king, floor, ceil, accel = (nodes["KING"], nodes["FLOOR"],
                                nodes["CEILING"], nodes["ACCEL"])
    # Regime from the net gamma of the strikes AROUND price, not one noisy strike.
    regime = ("正 gamma —— 对冲流压制波动"
              if local_gex >= 0 else "负 gamma —— 对冲流放大波动")

    if floor and ceil:
        lines.append('<p class="h">FLOOR 与 CEILING 框定的正 gamma 区间</p>')
        lines.append(
            f'<p>下方最强正墙 <b>FLOOR {floor[0]:g}</b> {fmt_money(floor[1])}（支撑）、'
            f'上方最强正墙 <b>CEILING {ceil[0]:g}</b> {fmt_money(ceil[1])}（阻力），'
            f'现价 {spot:.2f} 在其间，区间宽 <b>{ceil[0] - floor[0]:g} 点</b>。</p>')
    elif floor:
        lines.append('<p class="h">现价上方没有正墙</p>')
        lines.append(
            f'<p><b>FLOOR {floor[0]:g}</b> {fmt_money(floor[1])} 是现价下方最强正墙（支撑）；'
            f'现价上方只有负 GEX，没有正墙形成的阻力。</p>')
    elif ceil:
        lines.append('<p class="h">现价下方没有正墙</p>')
        lines.append(
            f'<p><b>CEILING {ceil[0]:g}</b> {fmt_money(ceil[1])} 是现价上方最强正墙（阻力）；'
            f'现价下方只有负 GEX，没有正墙形成的支撑。</p>')
    else:
        lines.append('<p class="h">现价两侧都没有正墙</p>')
        lines.append('<p>窗口内全是负 GEX，没有正墙形成的支撑或阻力。</p>')

    if king:
        kk, kv = king
        if kv >= 0:
            desc = "正值 → 钉住/磁吸位"
            also = [n for n in ("FLOOR", "CEILING") if nodes[n] and nodes[n][0] == kk]
            if also:
                desc += f"（与 {also[0]} 同档）"
        else:
            desc = "负值 → 加速位，穿越后对冲流放大波动，不作支撑阻力"
        lines.append(f'<p><b>★ KING {kk:g}</b> {fmt_money(kv)}：'
                     f'全图 |GEX| 最大的档，{desc}。</p>')
    if accel and (not king or accel[0] != king[0]):
        side = "上方" if accel[0] > spot else "下方"
        lines.append(f'<p><b>ACCEL {accel[0]:g}</b> {fmt_money(accel[1])}：'
                     f'现价{side}最强负墙，翻转/加速位，不作支撑阻力。</p>')

    lines.append(f'<p>现价 {spot:.2f} 一带净 gamma <b>{fmt_money(local_gex)}</b> → <b>{regime}</b>。</p>')
    if flip is not None:
        lines.append(flip_story(flip, spot))
    lines.append('<p class="legend">绿 = 正 GEX（吸收波动，可作支撑/阻力）　·　'
                 '红紫 = 负 GEX（放大波动，翻转/加速位）　·　白 = 现价</p>')
    return f'<div class="story">{"".join(lines)}</div>'


TAG_HTML = {
    "KING": '<span class="tag t-king">★ KING</span>',
    "FLOOR": '<span class="tag t-floor">FLOOR</span>',
    "CEILING": '<span class="tag t-ceiling">CEILING</span>',
    "ACCEL": '<span class="tag t-accel">ACCEL</span>',
}


def render_detail(name, spot, exp, gex_df: pd.DataFrame) -> str:
    if gex_df.empty:
        return f'<section class="ticker"><div class="thead">{name} · no data</div></section>'

    vmax = float(gex_df["net_gex"].abs().max())
    nodes = find_nodes(dict(zip(gex_df["strike"], gex_df["net_gex"])), spot)
    spot_k = float(gex_df.iloc[(gex_df["strike"] - spot).abs().argmin()]["strike"])
    flip = find_flip(dict(zip(gex_df["strike"], gex_df["net_gex"])), spot)
    show_flip = flip["flip"] is not None and not flip["fragmented"]

    # Local regime = net GEX of the ±2 strikes around price (one strike is noisy).
    order = gex_df.reset_index(drop=True)
    pi = int((order["strike"] - spot).abs().idxmin())
    local_gex = float(order.iloc[max(0, pi - 2): pi + 3]["net_gex"].sum())

    rows_html = []
    prev_k = None
    for _, r in gex_df.iterrows():
        k = float(r["strike"])
        g = float(r["net_gex"])
        # FLIP 分隔线画在夹住它的两档之间（与行的升降序无关）
        if show_flip and prev_k is not None and {prev_k, k} == {flip["k0"], flip["k1"]}:
            rows_html.append(f'<div class="fliprow"><span>FLIP {flip["flip"]:.2f}</span></div>')
        prev_k = k
        color = value_color(g, vmax)
        fg = text_on(color)
        names = node_tags(k, nodes)
        cls = [n.lower() for n in names]
        tags = [TAG_HTML[n] for n in names]
        if k == spot_k:
            cls.append("price")
            tags.insert(0, '<span class="tag t-price">◀ PRICE</span>')
        kd = f"{int(round(spot))}" if k == spot_k else f"{k:g}"
        rows_html.append(
            f'<div class="drow {" ".join(cls)}" style="background:{color};color:{fg}">'
            f'<span class="dk">{kd}</span>'
            f'<span class="dv">{fmt_money(g)}</span>'
            f'<span class="tags">{"".join(tags)}</span></div>')

    story = build_story(spot, local_gex, nodes, flip)
    return (
        f'<section class="ticker">'
        f'<div class="thead">{name} <span class="g">GEX</span> · spot {spot:.2f} '
        f'· <span class="dte">0DTE {exp}</span></div>'
        f'<div class="ladder">{"".join(rows_html)}</div>{story}</section>')


PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Heatseeker-LB — 0DTE NetGEX</title>
<style>
  :root {{ --bg:{bg}; --panel:{panel}; --text:{text}; --dim:{dim}; --axis:{axis};
           --cyan:{cyan}; --gold:{gold}; }}
  * {{ box-sizing: border-box; }}
  body {{ background: var(--bg); color: var(--text); margin: 0; padding: 20px 24px;
    font-family: -apple-system, "SF Pro Display", Inter, system-ui, sans-serif; }}
  h1 {{ font-size: 17px; margin: 0 0 4px; }}
  .sub {{ color: var(--dim); font-size: 12px; margin-bottom: 18px; }}
  .grid {{ display: grid; grid-template-columns: repeat({ncols}, minmax(340px, 460px));
    gap: 26px; align-items: start; }}
  .ticker {{ background: var(--panel); border: 1px solid var(--axis);
    border-radius: 10px; overflow: hidden; }}
  .thead {{ padding: 12px 16px; font-weight: 800; font-size: 15px;
    border-bottom: 1px solid var(--axis); letter-spacing: .3px; }}
  .thead .g {{ color: var(--cyan); }}
  .thead .dte {{ color: var(--gold); font-weight: 700; }}
  .ladder {{ display: flex; flex-direction: column; }}
  .drow {{ display: grid; grid-template-columns: 62px 1fr auto; align-items: center;
    gap: 8px; height: 30px; padding: 0 12px;
    font-family: "SF Mono", Menlo, monospace; font-size: 13px;
    border-left: 3px solid transparent; }}
  .drow .dk {{ color: inherit; opacity: .82; }}
  .drow .dv {{ text-align: right; font-weight: 700; color: inherit; }}
  .drow.price {{ border-left-color: #fff; }}
  .drow.price .dk {{ font-weight: 800; opacity: 1; }}
  .drow.king {{ outline: 2px solid #f0abfc; outline-offset: -2px; }}
  .tag {{ font-size: 10px; font-weight: 800; letter-spacing: .4px;
    padding: 2px 7px; border-radius: 10px; white-space: nowrap; }}
  .t-price {{ background: #fff; color: #0a1216; }}
  .t-king {{ background: #f0abfc; color: #3b0764; }}
  .tags {{ display: flex; gap: 4px; justify-content: flex-end; }}
  .t-floor, .t-ceiling {{ background: #0a1216; color: var(--gold); border: 1px solid var(--gold); }}
  .t-accel {{ background: rgba(0,0,0,.4); color: #f0abfc; border: 1px solid #d946ef; }}
  .fliprow {{ position: relative; height: 0; border-top: 2px dashed var(--cyan); z-index: 2; }}
  .fliprow span {{ position: absolute; left: 70px; top: -10px; background: var(--bg);
    color: var(--cyan); font: 800 10px "SF Mono", Menlo, monospace; letter-spacing: .4px;
    padding: 2px 7px; border: 1px solid var(--cyan); border-radius: 10px; }}
  .story {{ padding: 14px 16px; border-top: 1px solid var(--axis); font-size: 12.5px;
    line-height: 1.55; }}
  .story p {{ margin: 0 0 8px; color: #cfe3de; }}
  .story .h {{ color: var(--gold); font-weight: 800; font-size: 13px; }}
  .story .legend {{ color: var(--dim); font-size: 11px; margin-top: 10px; }}
  .story b {{ color: var(--text); }}
</style></head>
<body>
  <h1>🎯 末日大盘期权 — NetGEX <span style="color:var(--dim);font-size:12px">· 0DTE · GEX per $1 move (call+ / put−)</span></h1>
  <div class="sub">{generated} · ±{n} strikes · ★KING = largest |GEX| (either sign) · FLOOR / CEILING = strongest +GEX below / above spot · ACCEL = strongest −GEX (acceleration, not support or resistance) · FLIP = +/− GEX boundary nearest spot (dashed line; describes volatility regime, not direction) · VEX/vanna not included (no Longbridge data)</div>
  <div class="grid">{sections}</div>
</body></html>
"""


def main() -> int:
    print(f"Heatseeker-LB — 0DTE NetGEX via {LB}")
    sections = []
    for name, code in TICKERS:
        print(f"\n=== {name} ({code}.US) ===")
        spot = get_spot(code)
        exp = nearest_expiry(code)
        strikes = get_strikes(code, exp)
        print(f"  spot ${spot:.2f} · expiry {exp} · {len(strikes)} strikes")
        if not strikes:
            sections.append(render_detail(name, spot, exp,
                                          pd.DataFrame(columns=["strike", "net_gex"])))
            continue
        spot_strike = min(strikes, key=lambda s: abs(s - spot))
        idx = strikes.index(spot_strike)
        window = strikes[max(0, idx - N_STRIKES_EACH_SIDE): idx + N_STRIKES_EACH_SIDE + 1]
        sym_tuples = build_symbols(code, exp, window)
        greeks = fetch_greeks(sym_tuples)
        gex_df = compute_net_gex(sym_tuples, greeks, spot)
        print(f"  greeks {len(greeks)}/{len(sym_tuples)} · strikes {len(gex_df)}")
        if not gex_df.empty:
            nodes = find_nodes(dict(zip(gex_df["strike"], gex_df["net_gex"])), spot)
            for nm, n in nodes.items():
                if n is not None:
                    print(f"  {nm:<8}{n[0]:g}  {fmt_money(n[1])}")
            print("  " + flip_summary(
                find_flip(dict(zip(gex_df["strike"], gex_df["net_gex"])), spot), spot))
        sections.append(render_detail(name, spot, exp, gex_df))

    html = PAGE.format(
        generated=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        n=N_STRIKES_EACH_SIDE, ncols=len(TICKERS), sections="".join(sections),
        bg=COL_BG, panel=COL_PANEL, text=COL_TEXT, dim=COL_DIM, axis=COL_AXIS,
        cyan=COL_CYAN, gold=COL_GOLD)

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUTPUT_DIR / "heatseeker_gex.html"
    out.write_text(html, encoding="utf-8")
    print(f"\n✅ Saved: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
