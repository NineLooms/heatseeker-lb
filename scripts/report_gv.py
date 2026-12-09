"""Pull SPY/QQQ 0DTE, compute real GEX + BS-modelled VEX (vanna).
Prints structured numbers for the heatseeker chat report (点位 + GEX×VEX).
Persisted in the skill dir (scratchpad is not durable). Does not write HTML."""
import json, shutil, subprocess, sys, time, math
from datetime import date, datetime
from zoneinfo import ZoneInfo
from pathlib import Path
from collections import defaultdict


def _find_longbridge() -> str:
    """定位 longbridge CLI:先看 ~/bin,再退回 PATH(别人可能装在别处)。"""
    p = Path.home() / "bin" / "longbridge"
    if p.exists():
        return str(p)
    return shutil.which("longbridge") or str(p)


sys.path.insert(0, str(Path(__file__).resolve().parent))
from heatseeker_gex import find_flip, flip_summary   # FLIP 只维护一份实现

LB = _find_longbridge()
N = 25
T_HOURS = 3.0                      # nominal 0DTE time-to-close assumption (stated)
T = T_HOURS / 24 / 365


def lb(args) -> list:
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


def spot_of(c):
    return float(lb(["quote", f"{c}.US"])[0]["last"])


def near_exp(c):
    d = lb(["option", "chain", f"{c}.US"])
    t = datetime.now(ZoneInfo("America/New_York")).date().isoformat()   # 美东日期，防北京午夜后跳到次日
    fut = sorted(r["expiry_date"] for r in d if r.get("expiry_date") and r["expiry_date"] >= t)
    return fut[0]


def strikes_of(c, e):
    d = lb(["option", "chain", f"{c}.US", "--date", e])
    return sorted({float(r["strike"]) for r in d if r.get("strike")})


def num(v):
    if v is None:
        return 0.0
    if isinstance(v, str):
        v = v.strip()
        if v.endswith("%"):
            return float(v[:-1]) / 100
        return float(v) if v else 0.0
    return float(v)


def phi(x):
    return math.exp(-x * x / 2) / math.sqrt(2 * math.pi)


def m(x):
    return f"{x/1e6:+.1f}M"


def find_nodes(levels: dict, spot: float) -> dict:
    """统一节点口径，与 heatseeker_gex.py 同一份定义：
    KING = |GEX| 最大档(正负皆可)；FLOOR / CEILING = 现价下方 / 上方最强正墙；
    ACCEL = 最强负墙(翻转/加速位)。负墙不叫支撑或阻力。"""
    items = list(levels.items())
    below = [kv for kv in items if kv[0] < spot and kv[1] > 0]
    above = [kv for kv in items if kv[0] > spot and kv[1] > 0]
    negs = [kv for kv in items if kv[1] < 0]
    return {
        "KING": max(items, key=lambda kv: abs(kv[1])) if items else None,
        "FLOOR": max(below, key=lambda kv: kv[1]) if below else None,
        "CEILING": max(above, key=lambda kv: kv[1]) if above else None,
        "ACCEL": min(negs, key=lambda kv: kv[1]) if negs else None,
    }


def tags_of(k, nodes):
    t = [n for n, v in nodes.items() if v is not None and v[0] == k]
    return [n for n in t if not (n == "ACCEL" and "KING" in t)]   # 负 King 不重复标 ACCEL


for name, code in [("SPY", "SPY"), ("QQQ", "QQQ")]:
    S = spot_of(code)
    e = near_exp(code)
    ks = strikes_of(code, e)
    sk = min(ks, key=lambda x: abs(x - S))
    i = ks.index(sk)
    win = ks[max(0, i - N): i + N + 1]
    ymd = datetime.strptime(e, "%Y-%m-%d").strftime("%y%m%d")
    syms = []
    for k in win:
        kc = int(round(k * 1000))
        syms.append((k, "C", f"{code}{ymd}C{kc}.US"))
        syms.append((k, "P", f"{code}{ymd}P{kc}.US"))
    g = {}
    alls = [s[2] for s in syms]
    for j in range(0, len(alls), 40):
        rows = lb(["calc-index", *alls[j:j + 40], "--fields", "gamma,oi,iv,strike"])
        if not rows:
            for one in alls[j:j + 40]:
                rr = lb(["calc-index", one, "--fields", "gamma,oi,iv,strike"])
                if rr:
                    g[rr[0]["symbol"]] = rr[0]
                time.sleep(0.2)
        else:
            for r in rows:
                g[r["symbol"]] = r
        time.sleep(1)

    gex = defaultdict(float)
    vex = defaultdict(float)
    for k, cp, sym in syms:
        d = g.get(sym)
        if not d:
            continue
        gm = num(d.get("gamma"))
        oi = num(d.get("oi"))
        iv = num(d.get("iv"))
        sign = 1 if cp == "C" else -1
        gex[k] += sign * gm * oi * S * 100
        if iv > 0:
            srt = iv * math.sqrt(T)
            d1 = (math.log(S / k) + 0.5 * iv * iv * T) / srt
            d2 = d1 - srt
            vanna = -phi(d1) * d2 / iv
            vex[k] += sign * vanna * oi * S

    print(f"\n#### {name}  spot {S:.2f}  exp {e}")
    nodes = find_nodes(gex, S)
    print("  节点: " + " · ".join(f"{n} {v[0]:g}({m(v[1])})"
                                  for n, v in nodes.items() if v is not None))
    print("  " + flip_summary(find_flip(gex, S), S))
    top = sorted(gex.items(), key=lambda kv: abs(kv[1]), reverse=True)[:6]
    shown = {k for k, _ in top}
    # 节点档即使不在 |GEX| 前 6 也要列出来，报文要用
    top += [(v[0], gex[v[0]]) for v in nodes.values()
            if v is not None and v[0] not in shown and not shown.add(v[0])]
    for k, gv in sorted(top, key=lambda kv: kv[0], reverse=True):
        vv = vex.get(k, 0.0)
        pos = "上方" if k > S else ("下方" if k < S else "现价")
        agree = "同向" if (gv >= 0) == (vv >= 0) else "背离"
        tag = "/".join(tags_of(k, nodes))
        print(f"  {k:>6g} {pos}  GEX {m(gv):>7}   VEX {m(vv):>7}  {agree}  {tag}")
    vtop = sorted(vex.items(), key=lambda kv: abs(kv[1]), reverse=True)[:3]
    print("  |VEX| 最大档:", ", ".join(f"{k:g}({m(v)})" for k, v in vtop))
