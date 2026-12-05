#!/usr/bin/env python3
"""geohazard-uptime：地质灾害（及山洪）自动化监测设备运维统计。

设备清单 CSV + 平台导出的上报记录 CSV（+ 可选巡检/作业工单 CSV）
→ 逐台逐日在线、定时自报应收/实收、掉线时长、粗差
→ 按月/季/年汇总在线率、传输畅通率、数据完整率、粗差比、作业完成率，按省口径判达标
→ 出运维月报 / 季报 / 年度工作总结初稿（Markdown + Word docx）和现场处理清单（CSV）。

只用 Python 3.8+ 标准库。
"""
import argparse
import csv
import datetime as dt
import io
import json
import math
import os
import sys
import zipfile
from collections import defaultdict
from xml.sax.saxutils import escape

VERSION = "0.2.0"

# ---------------------------------------------------------------- 口径预设
# 阈值来源见 README“口径从哪来”。各省每年的考核办法会变，以本省当年文件为准，预设只是起点。
PRESETS = {
    "标准": {
        "name": "DZ/T 0450-2023 基准（在线率、月均畅通率、作业月均完成率均 ≥90%）",
        "online_rate": {"flood": 0.90, "nonflood": 0.90},
        "smooth_rate": 0.90,
        "task_rate": 0.90,
        "gross_error_max": None,
        "flood_season": None,
    },
    "山东": {
        "name": "山东省自然资源厅 2026 年口径（汛期在线率 ≥95%、非汛期 ≥90%）",
        "online_rate": {"flood": 0.95, "nonflood": 0.90},
        "smooth_rate": 0.90,
        "task_rate": 0.90,
        "gross_error_max": None,
        "flood_season": ["06-01", "09-30"],
    },
    "广东": {
        "name": "广东 DB44/T 2457—2024 口径（在线率 ≥85%、粗差比 ≤10%）",
        "online_rate": {"flood": 0.85, "nonflood": 0.85},
        "smooth_rate": 0.90,
        "task_rate": 0.90,
        "gross_error_max": 0.10,
        "flood_season": ["04-15", "10-15"],
    },
    # 取用水在线计量：到报率 = 成功传到管理平台的比例。宝鸡市水利局 2025-10-27：规模以上非农、大中型灌区取水口 ≥90%，
    # 中央水利发展资金建设的非农、灌区、以电折水取水口 ≥95%；中国水利报 2025-11-26：每个取水点每天应成功上传 20 次。
    "取水计量": {
        "name": "取用水在线计量口径（到报率 ≥95%：中央资金建设取水口；规模以上取水口一般 ≥90%，以本省考核细则为准）",
        "online_rate": {"flood": None, "nonflood": None},
        "smooth_rate": 0.95,
        "task_rate": 0.90,
        "gross_error_max": 0.10,
        "flood_season": None,
        "labels": {"传输畅通率": "到报率", "畅通率": "到报率", "粗差比": "数据异常率", "粗差条数": "异常条数", "粗差": "异常"},
        "daily_min_reports": 20,
        "count_invalid_as_abnormal": True,
        "arrival_counts_invalid": True,   # 到报 = 传到了平台；校验不通过的算到报，另计入异常率
        "gross_jump": False,
        "project": "某县取用水在线计量设施运维项目",
        "metering_assess": True,          # 出“计量不规范期间核定水量”估算（福建闽水规〔2025〕3号口径）
    },
}

DEFAULTS = {
    "preset": "标准",
    "day_start_hour": 8,            # DZ/T 0450 畅通率按 08:00～次日 08:00 计一天
    "default_interval_min": 60,     # 设备清单没写定时自报间隔时的默认值
    "offline_gap_factor": 2.0,      # 两条记录间隔超过 定时间隔×此系数 计为掉线
    "smooth_method": "device_mean", # device_mean：各设备 M/N 求平均；pooled：ΣM/ΣN
    "long_offline_days": 3,         # 连续离线超过 N 天列入现场处理清单
    "low_smooth_device": 0.80,      # 单台月畅通率低于此值列入现场处理清单
    "gross": {
        "enabled": True,
        "window": 12,               # 取前 N 个有效值做滑动中位数
        "k_mad": 6.0,               # |x-中位数| > k×1.4826×MAD 计粗差
        "min_abs": {},              # 各传感器类型的最小判定幅度，避免平稳数据 MAD≈0 误判
        "range": {                  # 物理量程（超出直接计粗差）
            "雨量": [0, 200],
            "裂缝": [-2000, 2000],
            "倾角": [-90, 90],
            "含水率": [0, 100],
            "泥水位": [-50, 200],
            "GNSS": [-10000, 10000],
            "水位": [-50, 500],
        },
    },
}

TYPE_RANGE_EXTRA = {"流量": [0, 1e7], "瞬时流量": [0, 1e7], "累计水量": [0, 1e12], "水量": [0, 1e10], "水表": [0, 1e12]}
TYPE_MIN_ABS = {"雨量": 20, "裂缝": 5, "倾角": 1, "含水率": 10, "泥水位": 1, "GNSS": 20, "水位": 1}


def load_config(path=None, preset=None):
    cfg = json.loads(json.dumps(DEFAULTS))
    cfg["gross"]["min_abs"] = dict(TYPE_MIN_ABS)
    cfg["gross"]["range"].update(TYPE_RANGE_EXTRA)
    user = {}
    if path:
        with open(path, encoding="utf-8-sig") as f:
            user = json.load(f)
    name = preset or user.get("preset") or cfg["preset"]
    if name not in PRESETS:
        raise SystemExit("未知口径预设：%s（可选：%s）" % (name, "、".join(PRESETS)))
    cfg.update(json.loads(json.dumps(PRESETS[name])))
    cfg["preset"] = name
    if cfg.get("gross_jump") is False:
        cfg["gross"]["jump"] = False
    for k, v in user.items():
        if k == "gross" and isinstance(v, dict):
            for gk, gv in v.items():
                if isinstance(gv, dict) and isinstance(cfg["gross"].get(gk), dict):
                    cfg["gross"][gk].update(gv)
                else:
                    cfg["gross"][gk] = gv
        elif k == "online_rate" and isinstance(v, (int, float)):
            cfg["online_rate"] = {"flood": float(v), "nonflood": float(v)}
        elif k != "preset":
            cfg[k] = v
    return cfg


# ---------------------------------------------------------------- 读数据
COLS_DEV = {
    "device_id": ["device_id", "设备编号", "设备ID", "设备id", "编号"],
    "site": ["site", "点位", "隐患点", "隐患点名称", "监测点"],
    "site_type": ["site_type", "灾种", "隐患类型"],
    "sensor_type": ["sensor_type", "设备类型", "传感器类型", "类型"],
    "county": ["county", "区县", "县区", "所属区县"],
    "interval_min": ["interval_min", "定时间隔", "定时自报间隔", "上报间隔(分钟)", "上报间隔"],
    "install_date": ["install_date", "安装日期", "启用日期"],
    "status": ["status", "状态", "在用状态"],
    "remove_date": ["remove_date", "停用日期", "拆除日期"],
    "capacity_m3d": ["capacity_m3d", "日最大取水能力", "日最大取水能力(m3/d)", "日最大取水量"],
    "rated_flow_m3h": ["rated_flow_m3h", "额定流量", "额定流量(m3/h)", "水泵额定流量"],
    "max_hours": ["max_hours", "日最大运行时数", "日最大运行小时"],
}
COLS_REC = {
    "device_id": ["device_id", "设备编号", "设备ID", "设备id", "编号"],
    "time": ["time", "时间", "上报时间", "采集时间", "接收时间"],
    "kind": ["kind", "类型", "报文类型", "上报类型"],
    "value": ["value", "数值", "测值", "监测值"],
    "valid": ["valid", "有效", "是否有效", "校验"],
}
COLS_TASK = {
    "task_id": ["task_id", "工单号", "编号"],
    "device_id": ["device_id", "设备编号"],
    "kind": ["kind", "类型", "作业类型"],
    "plan_date": ["plan_date", "计划日期", "派发日期", "下发日期"],
    "done_date": ["done_date", "完成日期", "完成时间"],
    "status": ["status", "状态"],
}


def _open_csv(path):
    if path.lower().endswith(".gz"):
        import gzip
        with gzip.open(path, "rb") as f:
            raw = f.read()
    else:
        with open(path, "rb") as f:
            raw = f.read()
    for enc in ("utf-8-sig", "gb18030"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise SystemExit("读不懂文件编码：%s" % path)
    return list(csv.DictReader(io.StringIO(text)))


def _map_cols(rows, spec, path, required):
    if not rows:
        return []
    heads = list(rows[0].keys())
    m = {}
    for k, names in spec.items():
        for n in names:
            if n in heads:
                m[k] = n
                break
    miss = [k for k in required if k not in m]
    if miss:
        raise SystemExit("%s 缺少列：%s（可用列名见 README）" % (path, "、".join(spec[k][1] for k in miss)))
    out = []
    for r in rows:
        out.append({k: (r.get(col) or "").strip() for k, col in m.items()})
    return out


def parse_time(s):
    s = s.strip().replace("/", "-").replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d %H", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(s, fmt)
        except ValueError:
            pass
    if s.isdigit():
        n = int(s)
        if n > 10 ** 11:
            n //= 1000
        return dt.datetime.fromtimestamp(n)
    raise ValueError("时间格式认不出：%r" % s)


def parse_date(s):
    return parse_time(s).date() if s else None


def _num(x):
    try:
        return float(x) if x not in (None, "") else None
    except ValueError:
        return None


def load_devices(path, cfg):
    rows = _map_cols(_open_csv(path), COLS_DEV, path, ["device_id"])
    devs = {}
    for r in rows:
        did = r["device_id"]
        if not did:
            continue
        iv = r.get("interval_min") or ""
        try:
            iv = float(iv) if iv else float(cfg["default_interval_min"])
        except ValueError:
            iv = float(cfg["default_interval_min"])
        st = r.get("status") or "在用"
        devs[did] = {
            "device_id": did,
            "site": r.get("site") or "",
            "site_type": r.get("site_type") or "",
            "sensor_type": r.get("sensor_type") or "",
            "county": r.get("county") or "未填区县",
            "interval_min": iv,
            "install_date": parse_date(r.get("install_date") or ""),
            "remove_date": parse_date(r.get("remove_date") or ""),
            "in_use": not any(x in st for x in ("停用", "拆除", "报废")),
            "capacity_m3d": _num(r.get("capacity_m3d")),
            "rated_flow_m3h": _num(r.get("rated_flow_m3h")),
            "max_hours": _num(r.get("max_hours")),
        }
    return devs


def load_records(path, devs):
    rows = _map_cols(_open_csv(path), COLS_REC, path, ["device_id", "time"])
    recs = defaultdict(list)
    unknown = defaultdict(int)
    bad = 0
    for r in rows:
        did = r["device_id"]
        if did not in devs:
            unknown[did] += 1
            continue
        try:
            t = parse_time(r["time"])
        except ValueError:
            bad += 1
            continue
        kind = (r.get("kind") or "定时").strip()
        if kind.lower() in ("heartbeat", "hb") or "心跳" in kind:
            kind = "心跳"
        elif kind.lower() in ("random", "rand", "event") or "随机" in kind or "加报" in kind or "触发" in kind:
            kind = "随机"
        else:
            kind = "定时"
        val = r.get("value") or ""
        try:
            val = float(val) if val != "" else None
        except ValueError:
            val = None
        valid = (r.get("valid") or "1").strip().lower() not in ("0", "否", "false", "无效", "n")
        recs[did].append((t, kind, val, valid))
    for did in recs:
        recs[did].sort(key=lambda x: x[0])
    return recs, dict(unknown), bad


def load_tasks(path):
    rows = _map_cols(_open_csv(path), COLS_TASK, path, ["plan_date"])
    out = []
    for r in rows:
        pd = parse_date(r["plan_date"])
        dd = parse_date(r.get("done_date") or "")
        st = r.get("status") or ""
        neg = any(x in st for x in ("未完成", "未办", "待办", "进行中", "超期")) or st.lower() in ("todo", "open", "pending")
        done = dd is not None or (not neg and (any(x in st for x in ("完成", "已办", "办结")) or st.lower() in ("done", "closed")))
        out.append({"task_id": r.get("task_id") or "", "device_id": r.get("device_id") or "",
                    "kind": r.get("kind") or "", "plan_date": pd, "done_date": dd, "done": done})
    return out


# ---------------------------------------------------------------- 统计
def stat_day(t, day_start_hour):
    """把时刻归到统计日：day_start_hour 点之前算前一天。"""
    return (t - dt.timedelta(hours=day_start_hour)).date()


def day_window(d, day_start_hour):
    s = dt.datetime.combine(d, dt.time(day_start_hour))
    return s, s + dt.timedelta(days=1)


def is_flood(d, cfg):
    fs = cfg.get("flood_season")
    if not fs:
        return False
    a = dt.date(d.year, *map(int, fs[0].split("-")))
    b = dt.date(d.year, *map(int, fs[1].split("-")))
    return a <= d <= b


def detect_gross(recs, sensor_type, cfg):
    """返回 定时自报有效记录中被判为粗差的下标集合。"""
    g = cfg["gross"]
    if not g.get("enabled", True):
        return set()
    lo_hi = g["range"].get(sensor_type)
    min_abs = float(g["min_abs"].get(sensor_type, 0) or 0)
    win = int(g.get("window", 12))
    k = float(g.get("k_mad", 6.0))
    hist = []
    out = set()
    for i, (t, kind, v, valid) in enumerate(recs):
        if kind != "定时" or not valid or v is None:
            continue
        bad = False
        if lo_hi and not (lo_hi[0] <= v <= lo_hi[1]):
            bad = True
        elif g.get("jump", True) and len(hist) >= max(5, win // 2):
            w = sorted(hist[-win:])
            med = _median(w)
            mad = _median(sorted(abs(x - med) for x in w)) * 1.4826
            if abs(v - med) > max(k * mad, min_abs):
                bad = True
        if bad:
            out.add(i)
        else:
            hist.append(v)
    return out


def _median(xs):
    n = len(xs)
    if n == 0:
        return 0.0
    m = n // 2
    return xs[m] if n % 2 else (xs[m - 1] + xs[m]) / 2.0


def daily_stats(devs, recs, d0, d1, cfg):
    """逐台逐日：在用、在线、应收、实收（正确的定时自报，按时间槽去重）、粗差、掉线分钟。
    返回 {device_id: {date: {...}}}"""
    h = int(cfg["day_start_hour"])
    factor = float(cfg["offline_gap_factor"])
    arrive_any = bool(cfg.get("arrival_counts_invalid"))
    out = {}
    for did, dv in devs.items():
        rs = recs.get(did, [])
        gross_idx = detect_gross(rs, dv["sensor_type"], cfg)
        per_day = defaultdict(lambda: {"slots": set(), "gross": 0, "any": 0, "sched_rx": 0, "invalid": 0})
        times = []
        iv = dv["interval_min"]
        for i, (t, kind, v, valid) in enumerate(rs):
            sd = stat_day(t, h)
            if sd < d0 or sd > d1:
                times.append(t)
                continue
            p = per_day[sd]
            p["any"] += 1
            times.append(t)
            if kind == "定时" and not valid:
                p["invalid"] += 1
            if kind == "定时" and (valid or arrive_any):
                s, _ = day_window(sd, h)
                slot = int(((t - s).total_seconds() / 60.0 + iv / 2.0) // iv)   # 就近归到定时槽
                slot = min(max(slot, 0), int(round(1440.0 / iv)) - 1)
                p["slots"].add(slot)
                if valid:
                    p["sched_rx"] += 1
                if i in gross_idx:
                    p["gross"] += 1
        dd = {}
        d = d0
        while d <= d1:
            in_use = dv["in_use"] or (dv["remove_date"] and d < dv["remove_date"])
            if dv["install_date"] and d < dv["install_date"]:
                in_use = False
            if dv["remove_date"] and d >= dv["remove_date"]:
                in_use = False
            p = per_day.get(d)
            expected = int(round(1440.0 / iv)) if in_use else 0
            got = min(len(p["slots"]), expected) if p else 0
            s, e = day_window(d, h)
            dd[d] = {
                "in_use": bool(in_use),
                "online": bool(in_use and p and p["any"] > 0),
                "expected": expected,
                "received": got,
                "sched_rx": p["sched_rx"] if p else 0,
                "gross": p["gross"] if p else 0,
                "invalid": p["invalid"] if p else 0,
                "offline_min": _offline_minutes(times, s, e, iv * factor, iv) if in_use else 0.0,
            }
            d += dt.timedelta(days=1)
        out[did] = dd
    return out


def _offline_minutes(times, s, e, gap_min, iv=None):
    """统计窗口 [s,e) 内、相邻两条记录间隔超过 gap_min 的部分记为掉线（扣掉一个允许间隔）。
    窗口前没有任何记录（导出数据的第一天）时，假定窗口开始前一个定时间隔收到过一条。"""
    prev = None
    for t in times:
        if t < s:
            prev = t
        else:
            break
    pts = [t for t in times if s <= t < e]
    seq = ([prev] if prev else [s - dt.timedelta(minutes=iv if iv else gap_min)]) + pts + [e]
    total = 0.0
    for a, b in zip(seq, seq[1:]):
        a2 = max(a, s)
        gap = (b - a).total_seconds() / 60.0
        if gap > gap_min:
            off_start = a + dt.timedelta(minutes=gap_min)
            lo = max(off_start, a2)
            if b > lo:
                total += (b - lo).total_seconds() / 60.0
    return round(min(total, (e - s).total_seconds() / 60.0), 1)


def summarize(devs, daily, d0, d1, cfg, tasks=None, group=None):
    """汇总一个时段（可按 group=county/sensor_type 分组）。"""
    sel = [did for did in devs if group is None or group(devs[did])]
    days = []
    d = d0
    while d <= d1:
        days.append(d)
        d += dt.timedelta(days=1)
    # 在线率：逐日 当日在线在用设备数/当日在用设备数，再对日求平均（汛期、非汛期分开）
    daily_rate = []
    for d in days:
        use = [did for did in sel if daily[did][d]["in_use"]]
        if not use:
            continue
        on = sum(1 for did in use if daily[did][d]["online"])
        daily_rate.append((d, on, len(use), on / len(use)))
    fl = [x[3] for x in daily_rate if is_flood(x[0], cfg)]
    nf = [x[3] for x in daily_rate if not is_flood(x[0], cfg)]
    allr = [x[3] for x in daily_rate]
    # 畅通率
    per_dev = []
    sum_m = sum_n = sum_g = sum_rx = 0
    for did in sel:
        n = sum(daily[did][d]["expected"] for d in days)
        m = sum(daily[did][d]["received"] for d in days)
        g = sum(daily[did][d]["gross"] for d in days)
        rx = sum(daily[did][d]["sched_rx"] for d in days)
        if n:
            per_dev.append(m / n)
        sum_m += m
        sum_n += n
        sum_g += g
        rx_eff = rx
        sum_rx += rx_eff
    sum_inv = sum(daily[did][d]["invalid"] for did in sel for d in days)
    if cfg.get("count_invalid_as_abnormal"):
        sum_g += sum_inv
        sum_rx += sum_inv
    dmin = cfg.get("daily_min_reports")
    day_ok_rate = None
    if dmin:
        dd_all = [daily[did][d] for did in sel for d in days if daily[did][d]["in_use"]]
        if dd_all:
            day_ok_rate = sum(1 for x in dd_all if x["received"] >= min(int(dmin), x["expected"])) / len(dd_all)
    smooth_mean = sum(per_dev) / len(per_dev) if per_dev else None
    smooth_pool = sum_m / sum_n if sum_n else None
    smooth = smooth_mean if cfg["smooth_method"] == "device_mean" else smooth_pool
    complete = (sum_m - min(sum_g, sum_m)) / sum_n if sum_n else None
    gross_ratio = sum_g / sum_rx if sum_rx else None
    task_rate = None
    tk = None
    if tasks is not None:
        ids = set(sel)
        tk = [t for t in tasks if t["plan_date"] and d0 <= t["plan_date"] <= d1
              and (not t["device_id"] or t["device_id"] in ids or group is None)]
        if group is not None:
            tk = [t for t in tk if t["device_id"] in ids]
        if tk:
            task_rate = sum(1 for t in tk if t["done"] and (t["done_date"] is None or t["done_date"] <= d1)) / len(tk)
    off_min = sum(daily[did][d]["offline_min"] for did in sel for d in days)
    res = {
        "devices": len(sel),
        "devices_in_use": len([did for did in sel if any(daily[did][d]["in_use"] for d in days)]),
        "days": len(days),
        "online_rate": _avg(allr),
        "online_rate_flood": _avg(fl),
        "online_rate_nonflood": _avg(nf),
        "flood_days": len(fl),
        "smooth_rate": smooth,
        "smooth_rate_device_mean": smooth_mean,
        "smooth_rate_pooled": smooth_pool,
        "complete_rate": complete,
        "gross_ratio": gross_ratio,
        "gross_count": sum_g,
        "expected": sum_n,
        "received": sum_m,
        "task_rate": task_rate,
        "tasks": len(tk) if tk is not None else None,
        "offline_hours": round(off_min / 60.0, 1),
        "invalid_count": sum_inv,
        "daily_ok_rate": day_ok_rate,
        "daily_online": [(d.isoformat(), on, n) for d, on, n, _ in daily_rate],
    }
    res["verdict"] = judge(res, cfg)
    return res


def _avg(xs):
    return sum(xs) / len(xs) if xs else None


def judge(r, cfg):
    """逐项判达标。返回 [(指标, 实际, 要求, 是否达标)]。"""
    out = []
    orq = cfg["online_rate"]
    if r["online_rate_flood"] is not None and r["flood_days"] and orq.get("flood") is not None:
        out.append(("在线率（汛期）", r["online_rate_flood"], orq["flood"], r["online_rate_flood"] >= orq["flood"] - 1e-12))
    if r["online_rate_nonflood"] is not None and orq.get("nonflood") is not None:
        out.append(("在线率（非汛期）" if cfg.get("flood_season") else "在线率", r["online_rate_nonflood"], orq["nonflood"],
                    r["online_rate_nonflood"] >= orq["nonflood"] - 1e-12))
    if r["smooth_rate"] is not None and cfg.get("smooth_rate") is not None:
        out.append(("传输畅通率", r["smooth_rate"], cfg["smooth_rate"], r["smooth_rate"] >= cfg["smooth_rate"] - 1e-12))
    if r["gross_ratio"] is not None and cfg.get("gross_error_max") is not None:
        out.append(("粗差比", r["gross_ratio"], cfg["gross_error_max"], r["gross_ratio"] <= cfg["gross_error_max"] + 1e-12))
    if r["task_rate"] is not None and cfg.get("task_rate") is not None:
        out.append(("作业完成率", r["task_rate"], cfg["task_rate"], r["task_rate"] >= cfg["task_rate"] - 1e-12))
    return out


def field_list(devs, daily, d0, d1, cfg):
    """现场处理清单：连续离线超过 N 天、单台畅通率过低、粗差偏多、从未上线。"""
    days = []
    d = d0
    while d <= d1:
        days.append(d)
        d += dt.timedelta(days=1)
    n_long = int(cfg["long_offline_days"])
    low = float(cfg["low_smooth_device"])
    gmax = cfg.get("gross_error_max") or 0.10
    rows = []
    for did, dv in sorted(devs.items()):
        dd = daily[did]
        use_days = [d for d in days if dd[d]["in_use"]]
        if not use_days:
            continue
        run = best = 0
        best_end = None
        run_start = best_start = None
        for d in use_days:
            if not dd[d]["online"]:
                if run == 0:
                    run_start = d
                run += 1
                if run > best:
                    best, best_start, best_end = run, run_start, d
            else:
                run = 0
        n = sum(dd[d]["expected"] for d in use_days)
        m = sum(dd[d]["received"] for d in use_days)
        g = sum(dd[d]["gross"] for d in use_days)
        rx = sum(dd[d]["sched_rx"] for d in use_days)
        if cfg.get("count_invalid_as_abnormal"):
            inv = sum(dd[d]["invalid"] for d in use_days)
            g += inv
            rx += inv
        sr = m / n if n else None
        gr = g / rx if rx else None
        reasons = []
        if all(not dd[d]["online"] for d in use_days):
            reasons.append("统计期内一直没上线")
        elif best > n_long:
            reasons.append("连续离线 %d 天（%s～%s）" % (best, best_start.isoformat(), best_end.isoformat()))
        if sr is not None and sr < low and "统计期内一直没上线" not in reasons:
            reasons.append("畅通率 %.1f%% 低于 %.0f%%" % (sr * 100, low * 100))
        if gr is not None and gr > gmax:
            reasons.append("粗差比 %.1f%% 超过 %.0f%%" % (gr * 100, gmax * 100))
        if not reasons:
            continue
        still = not dd[use_days[-1]]["online"]
        advice = _advice(dv, reasons, still)
        rows.append({
            "device_id": did, "site": dv["site"], "county": dv["county"], "sensor_type": dv["sensor_type"],
            "max_offline_days": best, "smooth_rate": sr, "gross_ratio": gr,
            "still_offline": still, "reasons": "；".join(reasons), "advice": advice,
        })
    rows.sort(key=lambda r: (not r["still_offline"], -r["max_offline_days"], r["smooth_rate"] or 0))
    return rows


def _advice(dv, reasons, still):
    t = dv["sensor_type"]
    txt = " ".join(reasons)
    if "一直没上线" in txt or ("连续离线" in txt and still):
        return "到现场查供电（太阳能板遮挡、蓄电池电压）、SIM 卡欠费或停机、天线和信号；现场恢复后在平台确认重新上线"
    if "连续离线" in txt:
        return "已自行恢复，查离线期间的天气和供电记录，判断是否需更换蓄电池或改善信号"
    if "粗差比" in txt:
        if t == "雨量":
            return "清理雨量筒堵塞物、检查翻斗；核对是否有人为触碰"
        if t in ("裂缝", "GNSS", "倾角"):
            return "检查安装墩和拉线是否松动、是否被碰撞；必要时重新标定并记录基准值变化"
        return "检查传感器安装状态和线缆，必要时标定或更换"
    return "查定时自报间隔配置是否和平台一致、信号是否弱（看信号强度和重发次数）"


def clip_to_data(recs, d0, d1, cfg):
    """导出数据只覆盖统计期的一部分时（比如 12 月中旬就要出年度总结），把统计期收窄到有数据的日子，
    否则没导出的日子会全算成离线。返回 (d0, d1, 说明)。"""
    h = int(cfg["day_start_hour"])
    ts = [r[0] for rs in recs.values() for r in rs]
    if not ts:
        return d0, d1, ""
    a, b = stat_day(min(ts), h), stat_day(max(ts), h)
    n0, n1 = max(d0, a), min(d1, b)
    if n0 > n1:
        raise SystemExit("导出数据（%s～%s）和统计期（%s～%s）没有重叠" % (a, b, d0, d1))
    if (n0, n1) == (d0, d1):
        return d0, d1, ""
    return n0, n1, ("导出数据只覆盖 %s～%s，统计期 %s～%s 已按有数据的日子收窄为 %s～%s；要按整期算（没数据的日子记离线）请加 --no-clip。"
                    % (a, b, d0, d1, n0, n1))


def months_in(d0, d1):
    out = []
    y, m = d0.year, d0.month
    while (y, m) <= (d1.year, d1.month):
        a = dt.date(y, m, 1)
        b = (dt.date(y + (m == 12), m % 12 + 1, 1) - dt.timedelta(days=1))
        out.append((max(a, d0), min(b, d1)))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def parse_period(s):
    """2027-01 / 2027Q1 / 2027 / 2027-01-01:2027-03-31 → (kind, d0, d1, 标签)"""
    s = s.strip()
    if ":" in s:
        a, b = s.split(":", 1)
        return "custom", parse_date(a), parse_date(b), "%s 至 %s" % (a, b)
    up = s.upper()
    if "Q" in up:
        y, q = up.split("Q")
        y, q = int(y.strip("-")), int(q)
        if q not in (1, 2, 3, 4):
            raise SystemExit("季度只能是 1～4：%s" % s)
        d0 = dt.date(y, 3 * q - 2, 1)
        d1 = dt.date(y + (q == 4), (3 * q) % 12 + 1, 1) - dt.timedelta(days=1)
        return "quarter", d0, d1, "%d 年第%s季度" % (y, "一二三四"[q - 1])
    if len(s) == 4 and s.isdigit():
        y = int(s)
        return "year", dt.date(y, 1, 1), dt.date(y, 12, 31), "%d 年" % y
    y, m = map(int, s.split("-")[:2])
    d0 = dt.date(y, m, 1)
    d1 = dt.date(y + (m == 12), m % 12 + 1, 1) - dt.timedelta(days=1)
    return "month", d0, d1, "%d 年 %d 月" % (y, m)


# ---------------------------------------------------------------- 报告
def pct(x):
    return "—" if x is None else "%.2f%%" % (x * 100)


def build_report(devs, daily, kind, d0, d1, label, cfg, tasks=None, project="某地质灾害隐患点自动化监测设备运维项目"):
    """返回 (文档块列表, 汇总 dict, 现场清单)。块：("h",级,文) ("p",文) ("table",表头,行,表题)"""
    tot = summarize(devs, daily, d0, d1, cfg, tasks)
    fl = field_list(devs, daily, d0, d1, cfg)
    title = {"month": "运维月报", "quarter": "运维季报", "year": "度运维工作总结", "custom": "运维报告"}[kind]
    B = []
    B.append(("h", 1, "%s %s（初稿）" % (project, label + title)))
    B.append(("p", "统计时段：%s 至 %s（每日按 %02d:00 至次日 %02d:00 计）。口径：%s。本报告由 geohazard-uptime %s 根据平台导出数据自动生成，"
              "是初稿，数字须与省级平台考核结果核对后再报送。" % (d0.isoformat(), d1.isoformat(), cfg["day_start_hour"], cfg["day_start_hour"], cfg["name"], VERSION)))
    B.append(("h", 2, "一、总体情况"))
    ok_all = all(v[3] for v in tot["verdict"]) if tot["verdict"] else None
    bad = [v[0] for v in tot["verdict"] if not v[3]]
    B.append(("p", "本期在用监测设备 %d 台，分布在 %d 个点位、%d 个区县。设备平均在线率 %s，传输畅通率 %s，数据完整率 %s，粗差比 %s%s。%s" % (
        tot["devices_in_use"], len({devs[d]["site"] for d in devs}), len({devs[d]["county"] for d in devs}),
        pct(tot["online_rate"]), pct(tot["smooth_rate"]), pct(tot["complete_rate"]), pct(tot["gross_ratio"]),
        ("，巡检及维护作业完成率 %s（%d 项）" % (pct(tot["task_rate"]), tot["tasks"])) if tot["task_rate"] is not None else "",
        "各项考核指标均达标。" if ok_all else ("未达标项：%s。" % "、".join(bad) if bad else ""))))
    if tot.get("daily_ok_rate") is not None:
        B.append(("p", "按日看：每天成功上传不少于 %d 次的“设备·日”占 %s。" % (cfg["daily_min_reports"], pct(tot["daily_ok_rate"]))))
    B.append(("table", ["考核指标", "本期实际", "要求", "结论"],
              [[n, pct(a), ("≤" if "粗差" in n else "≥") + pct(b), "达标" if ok else "未达标"] for n, a, b, ok in tot["verdict"]],
              "表1 考核指标达标情况"))
    B.append(("h", 2, "二、分区县统计"))
    rows = []
    for cty in sorted({dv["county"] for dv in devs.values()}):
        r = summarize(devs, daily, d0, d1, cfg, tasks, group=lambda dv, c=cty: dv["county"] == c)
        rows.append([cty, r["devices_in_use"], pct(r["online_rate"]), pct(r["smooth_rate"]), pct(r["complete_rate"]),
                     pct(r["gross_ratio"]), r["offline_hours"], "是" if all(v[3] for v in r["verdict"]) else "否"])
    B.append(("table", ["区县", "在用设备(台)", "在线率", "畅通率", "完整率", "粗差比", "掉线(小时)", "达标"], rows, "表2 分区县统计"))
    B.append(("h", 2, "三、分设备类型统计"))
    rows = []
    for st in sorted({dv["sensor_type"] or "未填类型" for dv in devs.values()}):
        r = summarize(devs, daily, d0, d1, cfg, tasks, group=lambda dv, s=st: (dv["sensor_type"] or "未填类型") == s)
        rows.append([st, r["devices_in_use"], pct(r["online_rate"]), pct(r["smooth_rate"]), pct(r["gross_ratio"]), r["gross_count"]])
    B.append(("table", ["设备类型", "在用设备(台)", "在线率", "畅通率", "粗差比", "粗差条数"], rows, "表3 分设备类型统计"))
    if kind in ("quarter", "year", "custom") and len(months_in(d0, d1)) > 1:
        B.append(("h", 2, "四、分月统计"))
        rows = []
        for a, b in months_in(d0, d1):
            r = summarize(devs, daily, a, b, cfg, tasks)
            rows.append(["%d-%02d" % (a.year, a.month), r["devices_in_use"], pct(r["online_rate"]), pct(r["smooth_rate"]),
                         pct(r["complete_rate"]), pct(r["gross_ratio"]), "是" if all(v[3] for v in r["verdict"]) else "否"])
        B.append(("table", ["月份", "在用设备(台)", "在线率", "畅通率", "完整率", "粗差比", "当月达标"], rows, "表4 分月统计"))
        sec = "五"
    else:
        rows = []
        for ds, on, n in tot["daily_online"]:
            rows.append([ds, n, on, pct(on / n if n else None), "汛期" if is_flood(dt.date.fromisoformat(ds), cfg) else ""])
        B.append(("h", 2, "四、逐日在线情况"))
        B.append(("table", ["日期", "在用(台)", "在线(台)", "在线率", "备注"], rows, "表4 逐日在线率"))
        sec = "五"
    B.append(("h", 2, "%s、需现场处理的设备" % sec))
    if fl:
        B.append(("p", "共 %d 台，其中统计期末仍离线 %d 台，建议优先安排现场处理。" % (len(fl), sum(1 for r in fl if r["still_offline"]))))
        B.append(("table", ["设备编号", "点位", "区县", "类型", "问题", "期末仍离线", "处理建议"],
                  [[r["device_id"], r["site"], r["county"], r["sensor_type"], r["reasons"], "是" if r["still_offline"] else "否", r["advice"]] for r in fl],
                  "表5 现场处理清单"))
    else:
        B.append(("p", "本期没有连续离线超过 %d 天、畅通率过低或粗差偏多的设备。" % cfg["long_offline_days"]))
    nxt = {"五": "六", "六": "七"}[sec]
    B.append(("h", 2, "%s、本期运维工作（请运维人员补充）" % nxt))
    B.append(("p", "【待填】现场巡检台次、更换蓄电池/太阳能板/SIM 卡数量、设备迁移或新增、汛前检查、配合预警响应等。"))
    nxt2 = {"六": "七", "七": "八"}[nxt]
    B.append(("h", 2, "%s、存在问题和下阶段安排（请运维人员补充）" % nxt2))
    tips = []
    if bad:
        tips.append("未达标项（%s）要逐台对照表5说明原因和整改时限。" % "、".join(bad))
    if fl:
        tips.append("表5 中期末仍离线的设备，建议在下期第一周内完成现场处置并在平台确认上线。")
    if kind == "year":
        tips.append("结合全年分月统计，说明汛期前后的保障措施，提出明年设备更新（蓄电池老化、通信模块升级）建议。")
    B.append(("p", "【待填】" + ("".join(tips) if tips else "")))
    if cfg.get("labels"):
        B.append(("p", "说明：到报率只计校验通过的定时上报，按定时槽去重，补传重复不多算，%s；每日按 %02d:00 起算。数据异常率=（超量程或负值的上报 + 校验不通过的上报）/ 定时上报总数。"
                  "在线率按当日收到任一上报即算在线，仅供参考。各地考核细则的口径可能不同，以本省文件和全国取用水管理平台的统计为准。"
                  % ("各取水点“实收/应收”取平均" if cfg["smooth_method"] == "device_mean" else "全部取水点合计实收/合计应收", cfg["day_start_hour"])))
        return _relabel_blocks(B, cfg), tot, fl
    B.append(("p", "说明：在线率按“当日在线在用设备数/当日在用设备数”逐日计算后取平均；当日只要收到该设备任一报文（心跳、定时或随机自报）即算在线。"
              "传输畅通率按 DZ/T 0450—2023 第 11.2 节的思路，只计正确的定时自报，随机自报不计；%s。数据完整率=扣除粗差后的定时自报实收数/应收数。"
              "粗差按量程和滑动中位数判定，阈值可在配置里改。" % ("各设备“实收/应收”取平均" if cfg["smooth_method"] == "device_mean" else "全部设备合计实收/合计应收")))
    return B, tot, fl


def relabel(text, cfg):
    for a, b in (cfg.get("labels") or {}).items():
        text = text.replace(a, b)
    return text


def _relabel_blocks(blocks, cfg):
    out = []
    for b in blocks:
        if b[0] == "h":
            out.append(("h", b[1], relabel(b[2], cfg)))
        elif b[0] == "p":
            out.append(("p", relabel(b[1], cfg)))
        else:
            out.append(("table", [relabel(h, cfg) for h in b[1]], [[relabel(str(x), cfg) for x in r] for r in b[2]], relabel(b[3], cfg)))
    return out


def to_markdown(blocks):
    out = []
    for b in blocks:
        if b[0] == "h":
            out.append("#" * b[1] + " " + b[2] + "\n")
        elif b[0] == "p":
            out.append(b[1] + "\n")
        elif b[0] == "table":
            _, head, rows, cap = b
            out.append("**%s**\n" % cap)
            out.append("| " + " | ".join(head) + " |")
            out.append("|" + "---|" * len(head))
            for r in rows:
                out.append("| " + " | ".join(str(x).replace("|", "/") for x in r) + " |")
            out.append("")
    return "\n".join(out)


# ---- 最简 docx（只有标题、段落、表格，Word/WPS 打开直接改）
_CT = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/><Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/></Types>"""
_RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>"""
_DOCRELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/></Relationships>"""
_STYLES = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:docDefaults><w:rPrDefault><w:rPr><w:rFonts w:ascii="Times New Roman" w:hAnsi="Times New Roman" w:eastAsia="仿宋" w:cs="Times New Roman"/><w:sz w:val="28"/><w:lang w:eastAsia="zh-CN"/></w:rPr></w:rPrDefault><w:pPrDefault><w:pPr><w:spacing w:after="60" w:line="400" w:lineRule="auto"/></w:pPr></w:pPrDefault></w:docDefaults>
<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/><w:pPr><w:ind w:firstLineChars="200" w:firstLine="560"/><w:jc w:val="both"/></w:pPr></w:style>
<w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/><w:basedOn w:val="Normal"/><w:pPr><w:keepNext/><w:spacing w:before="240" w:after="240"/><w:ind w:firstLine="0" w:firstLineChars="0"/><w:jc w:val="center"/><w:outlineLvl w:val="0"/></w:pPr><w:rPr><w:rFonts w:eastAsia="方正小标宋简体"/><w:sz w:val="36"/></w:rPr></w:style>
<w:style w:type="paragraph" w:styleId="Heading2"><w:name w:val="heading 2"/><w:basedOn w:val="Normal"/><w:pPr><w:keepNext/><w:spacing w:before="160" w:after="80"/><w:outlineLvl w:val="1"/></w:pPr><w:rPr><w:rFonts w:eastAsia="黑体"/><w:sz w:val="30"/></w:rPr></w:style>
<w:style w:type="paragraph" w:styleId="Caption"><w:name w:val="caption"/><w:basedOn w:val="Normal"/><w:pPr><w:ind w:firstLine="0" w:firstLineChars="0"/><w:jc w:val="center"/></w:pPr><w:rPr><w:rFonts w:eastAsia="黑体"/><w:sz w:val="24"/></w:rPr></w:style>
<w:style w:type="paragraph" w:styleId="TableText"><w:name w:val="Table Text"/><w:basedOn w:val="Normal"/><w:pPr><w:spacing w:after="0" w:line="260" w:lineRule="auto"/><w:ind w:firstLine="0" w:firstLineChars="0"/><w:jc w:val="center"/></w:pPr><w:rPr><w:sz w:val="20"/></w:rPr></w:style>
<w:style w:type="table" w:styleId="TableGrid"><w:name w:val="Table Grid"/><w:tblPr><w:tblBorders><w:top w:val="single" w:sz="4" w:space="0" w:color="000000"/><w:left w:val="single" w:sz="4" w:space="0" w:color="000000"/><w:bottom w:val="single" w:sz="4" w:space="0" w:color="000000"/><w:right w:val="single" w:sz="4" w:space="0" w:color="000000"/><w:insideH w:val="single" w:sz="4" w:space="0" w:color="000000"/><w:insideV w:val="single" w:sz="4" w:space="0" w:color="000000"/></w:tblBorders></w:tblPr></w:style></w:styles>"""


def _p(text, style=None, bold=False):
    ppr = '<w:pPr><w:pStyle w:val="%s"/></w:pPr>' % style if style else ""
    rpr = "<w:rPr><w:b/></w:rPr>" if bold else ""
    return '<w:p>%s<w:r>%s<w:t xml:space="preserve">%s</w:t></w:r></w:p>' % (ppr, rpr, escape(str(text)))


def to_docx(blocks, path):
    body = []
    for b in blocks:
        if b[0] == "h":
            body.append(_p(b[2], "Heading%d" % min(b[1], 2)))
        elif b[0] == "p":
            body.append(_p(b[1]))
        elif b[0] == "table":
            _, head, rows, cap = b
            body.append(_p(cap, "Caption"))
            trs = ['<w:tr><w:trPr><w:tblHeader/></w:trPr>%s</w:tr>' % "".join(
                '<w:tc>%s</w:tc>' % _p(h, "TableText", True) for h in head)]
            for r in rows:
                trs.append("<w:tr>%s</w:tr>" % "".join('<w:tc>%s</w:tc>' % _p(v, "TableText") for v in r))
            body.append('<w:tbl><w:tblPr><w:tblStyle w:val="TableGrid"/><w:tblW w:w="5000" w:type="pct"/><w:jc w:val="center"/></w:tblPr>%s</w:tbl>' % "".join(trs))
            body.append(_p(""))
    doc = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
           '<w:body>%s<w:sectPr><w:pgSz w:w="11906" w:h="16838"/><w:pgMar w:top="1440" w:right="1304" w:bottom="1440" w:left="1304" w:header="851" w:footer="992" w:gutter="0"/></w:sectPr></w:body></w:document>' % "".join(body))
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", _CT)
        z.writestr("_rels/.rels", _RELS)
        z.writestr("word/_rels/document.xml.rels", _DOCRELS)
        z.writestr("word/styles.xml", _STYLES)
        z.writestr("word/document.xml", doc)


def write_csv(path, head, rows):
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(head)
        w.writerows(rows)


# ---------------------------------------------------------------- 计量不规范期间核定水量估算
# 口径：福建省水利厅等《取水计量不规范情形下的取水量核定办法（试行）》（闽水规〔2025〕3号，2026-01-16 发布）：
#   不规范期间取水总量 = 取水户日最大取水能力 × 计量不规范的天数；
#   设备参数法：日最大取水能力 = Σ(单设备额定流量 × 日最大运行时数)，未纳入在线监测的按 12 小时；
#   在水行政主管部门规定期限内更换或修复的，不属于核定情形；
#   已纳入在线监测但未上传有效数据或在线监测时间不足 90 天的，视为未纳入在线监测。
# 新《水法》（2027-03-22 施行）第八十七条另有罚款。其他省份以本省细则为准，这里只是估算。
COUNTER_TYPES = ("累计", "水表", "水量")


def _capacity(dv):
    if dv.get("capacity_m3d"):
        return dv["capacity_m3d"], "设备清单填的日最大取水能力"
    if dv.get("rated_flow_m3h"):
        hrs = dv.get("max_hours") or 12.0
        return dv["rated_flow_m3h"] * hrs, "额定流量 %g m³/h × %g 小时%s" % (
            dv["rated_flow_m3h"], hrs, "" if dv.get("max_hours") else "（未填运行时数，按福建口径 12 小时）")
    return None, "未填日最大取水能力或额定流量，只列天数"


def metering_assess(devs, recs, daily, d0, d1, cfg):
    """逐台找“无有效数据日”的连续段，按日最大取水能力估算可能被核定的水量，
    累计水量表用断报前后读数差估实际取水量。返回行列表。"""
    deadline = cfg.get("repair_deadline_days")
    rate = cfg.get("tax_rate")
    h = int(cfg["day_start_hour"])
    rows = []
    for did in sorted(daily):
        dv = devs[did]
        days = sorted(d for d, x in daily[did].items() if x["in_use"])
        if not days:
            continue
        bad = [d for d in days if daily[did][d]["sched_rx"] == 0]
        runs = []
        for d in bad:
            if runs and (d - runs[-1][-1]).days == 1:
                runs[-1].append(d)
            else:
                runs.append([d])
        counted, excused = [], []
        for r in runs:
            (excused if deadline is not None and len(r) <= deadline else counted).append(r)
        n_bad = sum(len(r) for r in counted)
        cap, cap_note = _capacity(dv)
        is_counter = any(k in (dv["sensor_type"] or "") for k in COUNTER_TYPES)
        vals = [(t, v) for (t, kind, v, ok) in recs.get(did, []) if ok and v is not None]
        actual, how = None, ""
        if counted and is_counter and vals:
            tot, ok_all = 0.0, True
            for r in counted:
                s, _ = day_window(r[0], h)
                _, e = day_window(r[-1], h)
                before = [v for t, v in vals if t < s]
                after = [v for t, v in vals if t >= e]
                if before and after and after[0] >= before[-1]:
                    tot += after[0] - before[-1]
                else:
                    ok_all = False
            if ok_all:
                actual, how = tot, "断报前后累计读数差"
            else:
                use = []
                for d in days:
                    if d in bad:
                        continue
                    s, e = day_window(d, h)
                    dvs = [v for t, v in vals if s <= t < e]
                    if len(dvs) >= 2 and dvs[-1] >= dvs[0]:
                        use.append(dvs[-1] - dvs[0])
                if use:
                    actual, how = sum(use) / len(use) * n_bad, "正常日平均日取水量 × 不规范天数（有断报段缺前后读数）"
        assessed = cap * n_bad if (cap and n_bad) else (0.0 if cap else None)
        diff = (assessed - actual) if (assessed is not None and actual is not None) else None
        inst = dv.get("install_date")
        short = bool(inst and (d1 - inst).days + 1 < 90)
        rows.append({
            "device_id": did, "site": dv["site"], "county": dv["county"],
            "bad_days": len(bad), "counted_days": n_bad, "excused_days": sum(len(r) for r in excused),
            "runs": "；".join("%s～%s(%d天)" % (r[0].isoformat(), r[-1].isoformat(), len(r)) for r in counted),
            "capacity_m3d": cap, "capacity_note": cap_note,
            "assessed_m3": assessed, "actual_m3": actual, "actual_note": how, "extra_m3": diff,
            "extra_tax": (diff * rate) if (diff is not None and rate) else None,
            "short_90d": short,
        })
    return rows


def metering_blocks(rows, cfg):
    B = [("h", 2, "附：计量不规范期间核定水量估算（福建闽水规〔2025〕3号口径）")]
    dl = cfg.get("repair_deadline_days")
    B.append(("p", "按福建《取水计量不规范情形下的取水量核定办法（试行）》：不规范期间取水总量＝日最大取水能力×计量不规范的天数，"
              "核定水量用于缴纳水资源税；在水行政主管部门规定期限内修复的不属于核定情形。新《水法》2027-03-22 起施行，"
              "第八十七条对在线计量设施运行不正常另有罚款。本表把“当天没有一条有效定时数据”的统计日算作可能被认定的不规范日，"
              "%s。这只是估算，是否认定、按哪种方法核定以主管部门为准，其他省份以本省细则为准。" % (
                  ("连续 %d 天以内的断报按限期内修复处理、不计入" % dl) if dl is not None else "没有设置修复期限（--repair-days），所有无数据日都计入")))
    flag = [r for r in rows if r["counted_days"] or r["short_90d"]]
    if not flag:
        B.append(("p", "本期没有无有效数据的统计日。"))
        return B
    f = lambda x: "-" if x is None else ("%.0f" % x)
    B.append(("table", ["设备编号", "点位", "计入天数", "断报时段", "日最大取水能力(m³/d)", "可能核定水量(m³)", "估计实际取水(m³)", "多核定(m³)", "多交税(元)"],
              [[r["device_id"], r["site"], r["counted_days"], r["runs"] or "-", f(r["capacity_m3d"]), f(r["assessed_m3"]),
                f(r["actual_m3"]), f(r["extra_m3"]), f(r["extra_tax"])] for r in flag], "附表 计量不规范期间核定水量估算"))
    notes = ["%s：%s" % (r["device_id"], r["capacity_note"]) for r in flag if r["capacity_m3d"] is None or "12 小时" in r["capacity_note"]]
    notes += ["%s：实际取水按%s估算" % (r["device_id"], r["actual_note"]) for r in flag if r["actual_note"]]
    notes += ["%s：投运不足 90 天，福建口径视为未纳入在线监测" % r["device_id"] for r in flag if r["short_90d"]]
    if notes:
        B.append(("p", "说明：" + "；".join(notes) + "。"))
    B.append(("p", "建议：把每次断报的报修时间、修复时间和主管部门规定的修复期限留档；累计水量表断报恢复后第一时间核对读数，用前后读数差证明实际取水量。"))
    return B


def run(args):
    cfg = load_config(args.config, args.preset)
    if args.flood_season:
        cfg["flood_season"] = args.flood_season.split(":") if args.flood_season != "none" else None
    devs = load_devices(args.devices, cfg)
    if not devs:
        raise SystemExit("设备清单是空的")
    recs, unknown, bad = load_records(args.records, devs)
    tasks = load_tasks(args.tasks) if args.tasks else None
    kind, d0, d1, label = parse_period(args.period)
    clip_note = ""
    if not args.no_clip:
        d0, d1, clip_note = clip_to_data(recs, d0, d1, cfg)
        if clip_note:
            print("提示：" + clip_note)
    daily = daily_stats(devs, recs, d0, d1, cfg)
    project = args.project or cfg.get("project") or "某地质灾害隐患点自动化监测设备运维项目"
    blocks, tot, fl = build_report(devs, daily, kind, d0, d1, label, cfg, tasks, project)
    if clip_note:
        blocks.insert(2, ("p", "注意：" + clip_note))
    if getattr(args, "tax_rate", None) is not None:
        cfg["tax_rate"] = args.tax_rate
    if getattr(args, "repair_days", None) is not None:
        cfg["repair_deadline_days"] = args.repair_days
    meter = None
    if cfg.get("metering_assess") or getattr(args, "assess", False):
        meter = metering_assess(devs, recs, daily, d0, d1, cfg)
        blocks += metering_blocks(meter, cfg)
    os.makedirs(args.out, exist_ok=True)
    md = to_markdown(blocks)
    with open(os.path.join(args.out, "report.md"), "w", encoding="utf-8") as f:
        f.write(md)
    to_docx(blocks, os.path.join(args.out, "report.docx"))
    write_csv(os.path.join(args.out, "field_list.csv"),
              [relabel(h, cfg) for h in ["设备编号", "点位", "区县", "设备类型", "最长连续离线(天)", "畅通率", "粗差比", "期末仍离线", "问题", "处理建议"]],
              [[r["device_id"], r["site"], r["county"], r["sensor_type"], r["max_offline_days"], pct(r["smooth_rate"]),
                pct(r["gross_ratio"]), "是" if r["still_offline"] else "否", relabel(r["reasons"], cfg), r["advice"]] for r in fl])
    rows = []
    for did in sorted(daily):
        for d, x in sorted(daily[did].items()):
            if x["in_use"]:
                rows.append([did, devs[did]["county"], devs[did]["sensor_type"], d.isoformat(), "是" if x["online"] else "否",
                             x["expected"], x["received"], x["gross"], x["offline_min"]])
    write_csv(os.path.join(args.out, "device_daily.csv"),
              ["设备编号", "区县", "设备类型", "统计日", "在线", "定时应收", "定时实收", "粗差", "掉线(分钟)"], rows)
    if meter is not None:
        write_csv(os.path.join(args.out, "metering_assess.csv"),
                  ["设备编号", "点位", "区县", "无有效数据天数", "计入天数", "限期内修复天数", "断报时段", "日最大取水能力(m3/d)", "能力来源",
                   "可能核定水量(m3)", "估计实际取水(m3)", "实际取水估算方法", "多核定(m3)", "多交税(元)", "投运不足90天"],
                  [[r["device_id"], r["site"], r["county"], r["bad_days"], r["counted_days"], r["excused_days"], r["runs"],
                    r["capacity_m3d"], r["capacity_note"], r["assessed_m3"], r["actual_m3"], r["actual_note"], r["extra_m3"],
                    r["extra_tax"], "是" if r["short_90d"] else "否"] for r in meter])
    summ = {k: v for k, v in tot.items() if k != "daily_online"}
    summ["verdict"] = [{"item": relabel(n, cfg), "actual": a, "required": b, "pass": ok} for n, a, b, ok in tot["verdict"]]
    summ.update({"period": label, "from": d0.isoformat(), "to": d1.isoformat(), "preset": cfg["preset"],
                 "metering": ({"devices_flagged": sum(1 for r in meter if r["counted_days"]),
                               "assessed_m3": sum(r["assessed_m3"] or 0 for r in meter),
                               "extra_m3": sum(r["extra_m3"] or 0 for r in meter)} if meter is not None else None),
                 "unknown_devices_in_records": unknown, "unparsed_time_rows": bad, "field_list": len(fl), "tool": "geohazard-uptime " + VERSION})
    with open(os.path.join(args.out, "summary.json"), "w", encoding="utf-8") as f:
        json.dump(summ, f, ensure_ascii=False, indent=1)
    print(relabel("%s：在线率 %s，畅通率 %s，完整率 %s，粗差比 %s；现场处理 %d 台。" % (
        label, pct(tot["online_rate"]), pct(tot["smooth_rate"]), pct(tot["complete_rate"]), pct(tot["gross_ratio"]), len(fl)), cfg))
    for n, a, b, ok in tot["verdict"]:
        print("  %-10s %s  要求 %s%s  %s" % (relabel(n, cfg), pct(a), "≤" if "粗差" in n else "≥", pct(b), "达标" if ok else "未达标"))
    if unknown:
        print("提示：记录里有 %d 个设备编号不在设备清单里（共 %d 条），已忽略：%s" % (
            len(unknown), sum(unknown.values()), "、".join(list(unknown)[:5])))
    if bad:
        print("提示：%d 行时间格式认不出，已跳过" % bad)
    print("输出：%s" % os.path.abspath(args.out))
    return 0 if all(v[3] for v in tot["verdict"]) else 1


def main(argv=None):
    ap = argparse.ArgumentParser(description="地灾（山洪）自动化监测设备运维统计：在线率、传输畅通率、数据完整率、粗差比，出月报/季报/年度总结初稿。")
    ap.add_argument("--devices", required=True, help="设备清单 CSV（设备编号、点位、区县、设备类型、定时间隔…）")
    ap.add_argument("--records", required=True, help="平台导出的上报记录 CSV 或 .csv.gz（设备编号、时间、类型、数值、有效）")
    ap.add_argument("--tasks", help="可选：巡检/维护工单 CSV（计划日期、完成日期、状态），算作业完成率")
    ap.add_argument("--period", required=True, help="2027-01（月报）/ 2027Q1（季报）/ 2027（年度总结）/ 2027-01-01:2027-01-15")
    ap.add_argument("--preset", help="口径预设：%s（默认 标准）" % "、".join(PRESETS))
    ap.add_argument("--config", help="JSON 配置，覆盖预设阈值（见 README）")
    ap.add_argument("--flood-season", help="汛期，如 05-01:09-30；none 表示不分汛期")
    ap.add_argument("--no-clip", action="store_true", help="不按导出数据的起止日期收窄统计期")
    ap.add_argument("--project", help="报告标题里的项目名（默认按口径预设）")
    ap.add_argument("--out", default="geohazard-report", help="输出目录")
    ap.add_argument("--assess", action="store_true", help="出计量不规范期间核定水量估算（取水计量预设默认就出）")
    ap.add_argument("--tax-rate", type=float, help="水资源税税额（元/m³），填了就估算多交的税")
    ap.add_argument("--repair-days", type=int, help="主管部门规定的修复期限（天）：连续断报不超过这个天数的按限期内修复，不计入核定")
    ap.add_argument("--version", action="version", version=VERSION)
    return run(ap.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
