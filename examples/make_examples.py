"""生成虚构示例数据：3 个区县、10 个点位、16 台设备，2026-07-01～2026-09-30 的上报记录和巡检工单。
全部是随机造的假数据，不对应任何真实隐患点。

    python examples/make_examples.py            # 写到 examples/demo/
"""
import csv
import gzip
import io
import datetime as dt
import os
import random

HERE = os.path.dirname(os.path.abspath(__file__))


def make(out=os.path.join(HERE, "demo"), seed=20260701):
    rnd = random.Random(seed)
    os.makedirs(out, exist_ok=True)
    counties = ["甲县", "乙县", "丙区"]
    devs = []
    n = 0
    for i in range(10):
        cty = counties[i % 3]
        site = "%s%s号%s" % (cty, i + 1, ["滑坡", "崩塌", "泥石流"][i % 3])
        types = [("雨量", 60), ("裂缝", 60)] if i % 3 != 2 else [("雨量", 60), ("泥水位", 30)]
        if i < 6:
            types = types[:2]
        else:
            types = types[:1] if i % 2 else types
        for st, iv in types:
            n += 1
            devs.append({"设备编号": "DEV%03d" % n, "点位": site, "灾种": site[-2:] if not site.endswith("泥石流") else "泥石流",
                         "设备类型": st, "区县": cty, "定时间隔": iv, "安装日期": "2025-04-01", "状态": "在用"})
    # 一台 8 月中旬新装，一台 9 月起停用
    devs.append({"设备编号": "DEV%03d" % (n + 1), "点位": "乙县11号滑坡", "灾种": "滑坡", "设备类型": "GNSS", "区县": "乙县",
                 "定时间隔": 60, "安装日期": "2026-08-15", "状态": "在用"})
    devs.append({"设备编号": "DEV%03d" % (n + 2), "点位": "丙区12号崩塌", "灾种": "崩塌", "设备类型": "倾角", "区县": "丙区",
                 "定时间隔": 60, "安装日期": "2025-04-01", "状态": "停用", "停用日期": "2026-09-01"})
    head = ["设备编号", "点位", "灾种", "设备类型", "区县", "定时间隔", "安装日期", "状态", "停用日期"]
    with open(os.path.join(out, "devices.csv"), "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, head)
        w.writeheader()
        for d in devs:
            w.writerow(d)

    d0 = dt.datetime(2026, 7, 1, 8)
    d1 = dt.datetime(2026, 10, 1, 8)
    # 故障剧本：DEV002 8 月 3～12 日断电；DEV005 9 月 20 日起一直离线；DEV007 信号差丢 25% 报文；DEV004 粗差偏多
    outage = {"DEV002": [(dt.datetime(2026, 8, 3, 14), dt.datetime(2026, 8, 12, 10))],
              "DEV005": [(dt.datetime(2026, 9, 20, 3), d1)]}
    rows = []
    for d in devs:
        did, iv, st = d["设备编号"], int(d["定时间隔"]), d["设备类型"]
        start = max(d0, dt.datetime.strptime(d["安装日期"], "%Y-%m-%d") + dt.timedelta(hours=8))
        end = d1
        if d.get("停用日期"):
            end = dt.datetime.strptime(d["停用日期"], "%Y-%m-%d") + dt.timedelta(hours=8)
        t = start
        base = rnd.uniform(5, 50)
        while t < end:
            down = any(a <= t < b for a, b in outage.get(did, []))
            drop = 0.25 if did == "DEV007" else 0.01
            if not down and rnd.random() > drop:
                jitter = dt.timedelta(seconds=rnd.randint(0, 90))
                if st == "雨量":
                    v = round(max(0.0, rnd.gauss(0, 1.5)) if rnd.random() < 0.3 else 0.0, 1)
                elif st == "裂缝":
                    base += rnd.gauss(0.002, 0.02)
                    v = round(base + rnd.gauss(0, 0.2), 2)
                elif st == "泥水位":
                    v = round(rnd.uniform(0.1, 0.4), 2)
                elif st == "GNSS":
                    v = round(rnd.gauss(0, 3), 1)
                else:
                    v = round(rnd.gauss(1.2, 0.05), 3)
                if did == "DEV004" and rnd.random() < 0.15:
                    v = round(v + rnd.choice([-1, 1]) * rnd.uniform(80, 300), 2)
                rows.append([did, (t + jitter).strftime("%Y-%m-%d %H:%M:%S"), "定时", v, 1])
                if t.minute == 0 and t.hour % 6 == 0:
                    rows.append([did, (t + dt.timedelta(minutes=3)).strftime("%Y-%m-%d %H:%M:%S"), "心跳", "", 1])
            t += dt.timedelta(minutes=iv)
        # 雨量设备暴雨时加报
        if st == "雨量":
            for k in range(5):
                tt = d0 + dt.timedelta(days=rnd.randint(5, 85), hours=rnd.randint(0, 23), minutes=17)
                if start <= tt < end and not any(a <= tt < b for a, b in outage.get(did, [])):
                    rows.append([did, tt.strftime("%Y-%m-%d %H:%M:%S"), "随机", round(rnd.uniform(5, 30), 1), 1])
    # 少量校验不通过的报文、一条不在清单里的设备
    for _ in range(30):
        r = list(rnd.choice(rows))
        r[4] = 0
        rows.append(r)
    rows.append(["DEV999", "2026-07-02 09:00:00", "定时", 1.0, 1])
    rows.sort(key=lambda r: (r[0], r[1]))
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["设备编号", "上报时间", "上报类型", "测值", "有效"])
    w.writerows(rows)
    with gzip.GzipFile(os.path.join(out, "records.csv.gz"), "wb", mtime=0) as f:   # 5 万多行，压缩后放仓库
        f.write(buf.getvalue().encode("utf-8-sig"))

    tasks = []
    k = 0
    for m in (7, 8, 9):
        for d in devs:
            if d["状态"] == "停用" and m >= 9:
                continue
            if d["安装日期"] > "2026-%02d-28" % m:
                continue
            k += 1
            plan = dt.date(2026, m, 10)
            done = "" if (d["设备编号"] == "DEV005" and m == 9) or rnd.random() < 0.03 else (plan + dt.timedelta(days=rnd.randint(0, 8))).isoformat()
            tasks.append(["T%04d" % k, d["设备编号"], "月度巡检", plan.isoformat(), done, "已完成" if done else "未完成"])
    with open(os.path.join(out, "tasks.csv"), "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["工单号", "设备编号", "作业类型", "计划日期", "完成日期", "状态"])
        w.writerows(tasks)
    return out


def make_water(out=os.path.join(HERE, "water_demo"), seed=20261001):
    """取用水在线计量示例：8 个取水口（虚构），2026-10 一个月，1 小时一报的累计水量。"""
    rnd = random.Random(seed)
    os.makedirs(out, exist_ok=True)
    devs = []
    for i in range(8):
        devs.append({"设备编号": "QS%02d" % (i + 1), "点位": "虚构取水户%d" % (i + 1), "设备类型": "累计水量",
                     "区县": ["东乡", "西乡"][i % 2], "定时间隔": 60, "状态": "在用", "日最大取水能力": 600})
    with open(os.path.join(out, "devices.csv"), "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, ["设备编号", "点位", "设备类型", "区县", "定时间隔", "状态", "日最大取水能力"])
        w.writeheader()
        w.writerows(devs)
    d0 = dt.datetime(2026, 10, 1, 8)
    d1 = dt.datetime(2026, 11, 1, 8)
    rows = []
    for d in devs:
        did = d["设备编号"]
        total = rnd.uniform(1e4, 1e5)
        t = d0
        while t < d1:
            # QS03 信号差丢 30%；QS06 10 月 12～20 日 SIM 卡欠费停机；QS08 表头故障报负值、校验不通过
            lost = (did == "QS03" and rnd.random() < 0.30) or (did == "QS06" and dt.datetime(2026, 10, 12) <= t < dt.datetime(2026, 10, 20, 9))
            if not lost and rnd.random() > 0.01:
                total += max(0.0, rnd.gauss(12, 4)) if 6 <= t.hour <= 22 else max(0.0, rnd.gauss(2, 1))
                v, ok = round(total, 1), 1
                if did == "QS08" and rnd.random() < 0.12:
                    v, ok = (-1.0, 1) if rnd.random() < 0.5 else (round(total, 1), 0)
                rows.append([did, (t + dt.timedelta(seconds=rnd.randint(0, 120))).strftime("%Y-%m-%d %H:%M:%S"), "定时", v, ok])
            else:
                total += 12.0 if 6 <= t.hour <= 22 else 2.0   # 没传上来，表照样走字（不消耗随机数，其他数字不变）
            t += dt.timedelta(minutes=60)
    with open(os.path.join(out, "records.csv"), "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["设备编号", "上报时间", "上报类型", "测值", "有效"])
        w.writerows(rows)
    return out


if __name__ == "__main__":
    print(make())
    print(make_water())
