import csv
import datetime as dt
import json
import os
import shutil
import sys
import tempfile
import unittest
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "examples"))

import geohazard_uptime as G  # noqa: E402


def rd(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def rj(path):
    return json.loads(rd(path))


def write(path, head, rows, enc="utf-8-sig"):
    with open(path, "w", encoding=enc, newline="") as f:
        w = csv.writer(f)
        w.writerow(head)
        w.writerows(rows)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cfg = G.load_config(preset="标准")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def dev(self, rows, head=("设备编号", "点位", "设备类型", "区县", "定时间隔")):
        p = os.path.join(self.tmp, "dev.csv")
        write(p, head, rows)
        return G.load_devices(p, self.cfg)

    def rec(self, devs, rows, head=("设备编号", "上报时间", "上报类型", "测值", "有效")):
        p = os.path.join(self.tmp, "rec.csv")
        write(p, head, rows)
        return G.load_records(p, devs)


def hourly(did, day, hours=range(24), kind="定时", v=1.0, start_hour=8):
    s = dt.datetime.combine(day, dt.time(start_hour))
    return [[did, (s + dt.timedelta(hours=h, seconds=30)).strftime("%Y-%m-%d %H:%M:%S"), kind, v, 1] for h in hours]


D = dt.date(2027, 1, 5)


class TestParse(Base):
    def test_period_month_quarter_year_custom(self):
        self.assertEqual(G.parse_period("2027-02")[1:3], (dt.date(2027, 2, 1), dt.date(2027, 2, 28)))
        self.assertEqual(G.parse_period("2027Q4")[1:3], (dt.date(2027, 10, 1), dt.date(2027, 12, 31)))
        self.assertEqual(G.parse_period("2027q1")[0], "quarter")
        self.assertEqual(G.parse_period("2027")[1:3], (dt.date(2027, 1, 1), dt.date(2027, 12, 31)))
        k, a, b, _ = G.parse_period("2027-01-03:2027-01-09")
        self.assertEqual((k, a, b), ("custom", dt.date(2027, 1, 3), dt.date(2027, 1, 9)))
        with self.assertRaises(SystemExit):
            G.parse_period("2027Q5")

    def test_time_formats(self):
        self.assertEqual(G.parse_time("2027/1/5 8:00"), dt.datetime(2027, 1, 5, 8, 0))
        self.assertEqual(G.parse_time("2027-01-05T08:00:01"), dt.datetime(2027, 1, 5, 8, 0, 1))
        ts = int(dt.datetime(2027, 1, 5, 8).timestamp())
        self.assertEqual(G.parse_time(str(ts * 1000)), dt.datetime(2027, 1, 5, 8))

    def test_stat_day_starts_at_8(self):
        self.assertEqual(G.stat_day(dt.datetime(2027, 1, 5, 7, 59), 8), dt.date(2027, 1, 4))
        self.assertEqual(G.stat_day(dt.datetime(2027, 1, 5, 8, 0), 8), dt.date(2027, 1, 5))

    def test_gbk_csv_and_english_headers(self):
        p = os.path.join(self.tmp, "d.csv")
        write(p, ["设备编号", "区县"], [["A1", "某县"]], enc="gb18030")
        self.assertEqual(G.load_devices(p, self.cfg)["A1"]["county"], "某县")
        devs = self.dev([["B1", "x", "雨量", "y", "30"]], head=("device_id", "site", "sensor_type", "county", "interval_min"))
        self.assertEqual(devs["B1"]["interval_min"], 30.0)

    def test_missing_column(self):
        p = os.path.join(self.tmp, "r.csv")
        write(p, ["设备编号", "数值"], [["A", 1]])
        with self.assertRaises(SystemExit):
            G.load_records(p, {"A": {}})

    def test_kind_normalize_and_unknown_device(self):
        devs = self.dev([["A", "p", "雨量", "c", 60]])
        recs, unknown, bad = self.rec(devs, [["A", "2027-01-05 09:00", "heartbeat", "", 1],
                                             ["A", "2027-01-05 09:10", "加报", 3, 1],
                                             ["A", "2027-01-05 10:00", "", 0, 1],
                                             ["Z", "2027-01-05 10:00", "定时", 0, 1],
                                             ["A", "昨天", "定时", 0, 1]])
        self.assertEqual([r[1] for r in recs["A"]], ["心跳", "随机", "定时"])
        self.assertEqual(unknown, {"Z": 1})
        self.assertEqual(bad, 1)

    def test_task_status_not_done(self):
        p = os.path.join(self.tmp, "t.csv")
        write(p, ["工单号", "设备编号", "计划日期", "完成日期", "状态"],
              [["1", "A", "2027-01-05", "", "未完成"], ["2", "A", "2027-01-05", "", "已完成"], ["3", "A", "2027-01-05", "2027-01-06", ""]])
        t = G.load_tasks(p)
        self.assertEqual([x["done"] for x in t], [False, True, True])


class TestStats(Base):
    def test_full_day_is_100(self):
        devs = self.dev([["A", "p", "雨量", "c", 60]])
        recs, _, _ = self.rec(devs, hourly("A", D))
        daily = G.daily_stats(devs, recs, D, D, self.cfg)
        x = daily["A"][D]
        self.assertEqual((x["expected"], x["received"], x["online"]), (24, 24, True))
        self.assertEqual(x["offline_min"], 0)
        r = G.summarize(devs, daily, D, D, self.cfg)
        self.assertAlmostEqual(r["online_rate"], 1.0)
        self.assertAlmostEqual(r["smooth_rate"], 1.0)

    def test_random_reports_not_counted_in_smooth(self):
        devs = self.dev([["A", "p", "雨量", "c", 60]])
        rows = hourly("A", D, hours=range(12)) + hourly("A", D, hours=range(12, 24), kind="随机")
        recs, _, _ = self.rec(devs, rows)
        x = G.daily_stats(devs, recs, D, D, self.cfg)["A"][D]
        self.assertEqual(x["received"], 12)

    def test_duplicates_and_invalid_not_counted(self):
        devs = self.dev([["A", "p", "雨量", "c", 60]])
        rows = hourly("A", D, hours=range(10)) * 2
        rows += [r[:4] + [0] for r in hourly("A", D, hours=range(10, 20))]
        recs, _, _ = self.rec(devs, rows)
        x = G.daily_stats(devs, recs, D, D, self.cfg)["A"][D]
        self.assertEqual(x["received"], 10)
        self.assertTrue(x["online"])

    def test_heartbeat_only_is_online_but_not_smooth(self):
        devs = self.dev([["A", "p", "雨量", "c", 60]])
        recs, _, _ = self.rec(devs, hourly("A", D, hours=[2], kind="心跳"))
        x = G.daily_stats(devs, recs, D, D, self.cfg)["A"][D]
        self.assertTrue(x["online"])
        self.assertEqual(x["received"], 0)

    def test_record_before_8am_belongs_to_previous_day(self):
        devs = self.dev([["A", "p", "雨量", "c", 60]])
        recs, _, _ = self.rec(devs, [["A", "2027-01-06 07:30:00", "定时", 1, 1]])
        daily = G.daily_stats(devs, recs, D, dt.date(2027, 1, 6), self.cfg)
        self.assertTrue(daily["A"][D]["online"])
        self.assertFalse(daily["A"][dt.date(2027, 1, 6)]["online"])

    def test_smooth_device_mean_vs_pooled(self):
        devs = self.dev([["A", "p", "雨量", "c", 60], ["B", "p", "泥水位", "c", 30]])
        rows = hourly("A", D, hours=range(12))  # A 12/24
        s = dt.datetime.combine(D, dt.time(8))
        rows += [["B", (s + dt.timedelta(minutes=30 * i, seconds=5)).strftime("%Y-%m-%d %H:%M:%S"), "定时", 1, 1] for i in range(48)]  # B 48/48
        recs, _, _ = self.rec(devs, rows)
        daily = G.daily_stats(devs, recs, D, D, self.cfg)
        r = G.summarize(devs, daily, D, D, self.cfg)
        self.assertAlmostEqual(r["smooth_rate_device_mean"], (0.5 + 1.0) / 2)
        self.assertAlmostEqual(r["smooth_rate_pooled"], 60 / 72)
        self.assertAlmostEqual(r["smooth_rate"], 0.75)
        cfg2 = dict(self.cfg, smooth_method="pooled")
        self.assertAlmostEqual(G.summarize(devs, daily, D, D, cfg2)["smooth_rate"], 60 / 72)

    def test_offline_minutes(self):
        devs = self.dev([["A", "p", "雨量", "c", 60]])
        recs, _, _ = self.rec(devs, hourly("A", D, hours=list(range(6)) + list(range(16, 24))))
        x = G.daily_stats(devs, recs, D, D, self.cfg)["A"][D]
        # 第 5 小时到第 16 小时之间断 11 小时，扣掉允许间隔 2 小时 → 9 小时
        self.assertAlmostEqual(x["offline_min"], 9 * 60, delta=1)

    def test_install_and_remove_dates(self):
        p = os.path.join(self.tmp, "dev.csv")
        write(p, ["设备编号", "安装日期", "状态", "停用日期"],
              [["N", "2027-01-06", "在用", ""], ["R", "2026-01-01", "停用", "2027-01-06"]])
        devs = G.load_devices(p, self.cfg)
        recs, _, _ = self.rec(devs, hourly("N", dt.date(2027, 1, 6)) + hourly("R", D))
        daily = G.daily_stats(devs, recs, D, dt.date(2027, 1, 6), self.cfg)
        self.assertFalse(daily["N"][D]["in_use"])
        self.assertTrue(daily["N"][dt.date(2027, 1, 6)]["in_use"])
        self.assertTrue(daily["R"][D]["in_use"])
        self.assertFalse(daily["R"][dt.date(2027, 1, 6)]["in_use"])
        r = G.summarize(devs, daily, D, dt.date(2027, 1, 6), self.cfg)
        self.assertAlmostEqual(r["online_rate"], 1.0)

    def test_gross_range_and_jump(self):
        devs = self.dev([["A", "p", "裂缝", "c", 60]])
        rows = hourly("A", D)
        for i, r in enumerate(rows):
            r[3] = 10.0 + 0.01 * (i % 3)
        rows[15][3] = 250.0     # 跳变
        rows[20][3] = 99999.0   # 超量程
        recs, _, _ = self.rec(devs, rows)
        daily = G.daily_stats(devs, recs, D, D, self.cfg)
        self.assertEqual(daily["A"][D]["gross"], 2)
        r = G.summarize(devs, daily, D, D, self.cfg)
        self.assertAlmostEqual(r["gross_ratio"], 2 / 24)
        self.assertAlmostEqual(r["complete_rate"], 22 / 24)

    def test_gross_flat_rain_not_flagged(self):
        devs = self.dev([["A", "p", "雨量", "c", 60]])
        rows = hourly("A", D, v=0.0)
        rows[10][3] = 12.5   # 一场正常降雨不能当粗差
        recs, _, _ = self.rec(devs, rows)
        self.assertEqual(G.daily_stats(devs, recs, D, D, self.cfg)["A"][D]["gross"], 0)


class TestJudge(Base):
    def test_flood_season_split_shandong(self):
        cfg = G.load_config(preset="山东")
        self.assertTrue(G.is_flood(dt.date(2027, 6, 1), cfg))
        self.assertFalse(G.is_flood(dt.date(2027, 10, 1), cfg))
        r = {"online_rate_flood": 0.94, "flood_days": 10, "online_rate_nonflood": 0.92, "smooth_rate": 0.95,
             "gross_ratio": None, "task_rate": None}
        v = {n: ok for n, _, _, ok in G.judge(r, cfg)}
        self.assertFalse(v["在线率（汛期）"])
        self.assertTrue(v["在线率（非汛期）"])

    def test_guangdong_gross(self):
        cfg = G.load_config(preset="广东")
        r = {"online_rate_flood": 0.86, "flood_days": 5, "online_rate_nonflood": None, "smooth_rate": None,
             "gross_ratio": 0.11, "task_rate": None}
        v = {n: ok for n, _, _, ok in G.judge(r, cfg)}
        self.assertTrue(v["在线率（汛期）"])
        self.assertFalse(v["粗差比"])

    def test_config_override(self):
        p = os.path.join(self.tmp, "c.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump({"preset": "山东", "online_rate": 0.97, "gross": {"range": {"雨量": [0, 50]}}}, f)
        cfg = G.load_config(p)
        self.assertEqual(cfg["online_rate"], {"flood": 0.97, "nonflood": 0.97})
        self.assertEqual(cfg["gross"]["range"]["雨量"], [0, 50])
        self.assertIn("裂缝", cfg["gross"]["range"])
        with self.assertRaises(SystemExit):
            G.load_config(preset="火星")


class TestFieldList(Base):
    def test_long_offline_and_never_online(self):
        devs = self.dev([["A", "p", "雨量", "c", 60], ["B", "p2", "裂缝", "c", 60], ["C", "p3", "雨量", "c", 60]])
        days = [D + dt.timedelta(days=i) for i in range(10)]
        rows = []
        for i, d in enumerate(days):
            rows += hourly("C", d)
            if i < 3:
                rows += hourly("A", d)
        recs, _, _ = self.rec(devs, rows)
        daily = G.daily_stats(devs, recs, days[0], days[-1], self.cfg)
        fl = {r["device_id"]: r for r in G.field_list(devs, daily, days[0], days[-1], self.cfg)}
        self.assertIn("连续离线 7 天", fl["A"]["reasons"])
        self.assertTrue(fl["A"]["still_offline"])
        self.assertIn("一直没上线", fl["B"]["reasons"])
        self.assertNotIn("C", fl)


class TestWaterPreset(Base):
    def setUp(self):
        super().setUp()
        self.cfg = G.load_config(preset="取水计量")

    def test_no_online_threshold_and_labels(self):
        r = {"online_rate_flood": None, "flood_days": 0, "online_rate_nonflood": 0.5, "smooth_rate": 0.96,
             "gross_ratio": 0.12, "task_rate": None}
        v = {G.relabel(n, self.cfg): ok for n, _, _, ok in G.judge(r, self.cfg)}
        self.assertEqual(v, {"到报率": True, "数据异常率": False})

    def test_invalid_counts_as_arrived_and_abnormal(self):
        devs = self.dev([["Q", "p", "累计水量", "c", 60]])
        rows = hourly("Q", D, v=100.0)
        for r in rows[:3]:
            r[4] = 0          # 校验不通过：到了平台，算到报，也算异常
        rows[5][3] = -1.0     # 负值：超量程异常
        rows[10][3] = 5000.0  # 累计水量跳一下不算异常（取水口径不做跳变判定）
        recs, _, _ = self.rec(devs, rows)
        daily = G.daily_stats(devs, recs, D, D, self.cfg)
        self.assertEqual(daily["Q"][D]["received"], 24)
        r = G.summarize(devs, daily, D, D, self.cfg)
        self.assertAlmostEqual(r["smooth_rate"], 1.0)
        self.assertEqual(r["gross_count"], 4)
        self.assertAlmostEqual(r["gross_ratio"], 4 / 24)
        self.assertAlmostEqual(r["complete_rate"], 20 / 24)

    def test_daily_min_reports(self):
        devs = self.dev([["Q", "p", "累计水量", "c", 60]])
        d2 = D + dt.timedelta(days=1)
        recs, _, _ = self.rec(devs, hourly("Q", D, hours=range(20)) + hourly("Q", d2, hours=range(19)))
        daily = G.daily_stats(devs, recs, D, d2, self.cfg)
        r = G.summarize(devs, daily, D, d2, self.cfg)
        self.assertAlmostEqual(r["daily_ok_rate"], 0.5)


class TestEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import make_examples
        cls.tmp = tempfile.mkdtemp()
        cls.demo = make_examples.make(os.path.join(cls.tmp, "demo"))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def run_cli(self, period, preset, extra=()):
        out = os.path.join(self.tmp, "out_" + period + preset)
        rc = G.main(["--devices", os.path.join(self.demo, "devices.csv"), "--records", os.path.join(self.demo, "records.csv.gz"),
                     "--tasks", os.path.join(self.demo, "tasks.csv"), "--period", period, "--preset", preset, "--out", out] + list(extra))
        return rc, out

    def test_quarter_report(self):
        rc, out = self.run_cli("2026Q3", "广东")
        self.assertEqual(rc, 0)
        for f in ("report.md", "report.docx", "field_list.csv", "device_daily.csv", "summary.json"):
            self.assertTrue(os.path.exists(os.path.join(out, f)), f)
        md = rd(os.path.join(out, "report.md"))
        self.assertIn("分月统计", md)
        self.assertIn("2026-09", md)
        with open(os.path.join(out, "field_list.csv"), encoding="utf-8-sig") as f:
            ids = [r["设备编号"] for r in csv.DictReader(f)]
        self.assertEqual(set(ids), {"DEV002", "DEV004", "DEV005", "DEV007"})
        self.assertEqual(ids[0], "DEV005")   # 期末仍离线的排最前
        s = rj(os.path.join(out, "summary.json"))
        self.assertEqual(s["unknown_devices_in_records"], {"DEV999": 1})
        self.assertLess(s["task_rate"], 1.0)

    def test_docx_is_valid_zip_xml(self):
        rc, out = self.run_cli("2026-08", "山东")
        import xml.dom.minidom
        with zipfile.ZipFile(os.path.join(out, "report.docx")) as z:
            xml.dom.minidom.parseString(z.read("word/document.xml"))
            self.assertIn("[Content_Types].xml", z.namelist())
            self.assertIn("运维月报", z.read("word/document.xml").decode("utf-8"))

    def test_strict_threshold_fails(self):
        p = os.path.join(self.tmp, "strict.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump({"smooth_rate": 0.999}, f)
        rc, out = self.run_cli("2026-08", "标准", ["--config", p])
        self.assertEqual(rc, 1)

    def test_water_month_report(self):
        import make_examples
        wd = make_examples.make_water(os.path.join(self.tmp, "water"))
        out = os.path.join(self.tmp, "out_water")
        rc = G.main(["--devices", os.path.join(wd, "devices.csv"), "--records", os.path.join(wd, "records.csv"),
                     "--period", "2026-10", "--preset", "取水计量", "--out", out])
        md = rd(os.path.join(out, "report.md"))
        self.assertIn("取用水在线计量设施运维项目", md)
        self.assertIn("到报率", md)
        self.assertNotIn("畅通率", md)
        self.assertNotIn("粗差", md)
        self.assertIn("每天成功上传不少于 20 次", md)
        with open(os.path.join(out, "field_list.csv"), encoding="utf-8-sig") as f:
            ids = {r["设备编号"] for r in csv.DictReader(f)}
        self.assertEqual(ids, {"QS03", "QS06", "QS08"})
        self.assertEqual(rc, 1)

    def test_year_clipped_to_data(self):
        rc, out = self.run_cli("2026", "山东")
        s = rj(os.path.join(out, "summary.json"))
        self.assertEqual((s["from"], s["to"]), ("2026-07-01", "2026-09-30"))
        self.assertIn("收窄", rd(os.path.join(out, "report.md")))
        rc2, out2 = self.run_cli("2026", "标准", ["--no-clip"])
        s2 = rj(os.path.join(out2, "summary.json"))
        self.assertLess(s2["online_rate"], 0.5)
        self.assertEqual(rc2, 1)


if __name__ == "__main__":
    unittest.main()


class TestMetering(Base):
    """计量不规范期间核定水量估算（福建闽水规〔2025〕3号口径）。"""

    def setUp(self):
        super().setUp()
        self.cfg = G.load_config(preset="取水计量")

    def _counter(self, did, days, skip, per_hour=10.0, start=1000.0):
        rows, v = [], start
        for d in days:
            for row in hourly(did, d):
                v += per_hour
                if d not in skip:
                    row[3] = round(v, 1)
                    rows.append(row)
        return rows

    def test_gap_assessed_by_capacity_and_counter_diff(self):
        days = [D + dt.timedelta(days=i) for i in range(10)]
        skip = set(days[3:6])                      # 1-08～1-10 三天没数据
        devs = self.dev([["W1", "某厂", "累计水量", "东乡", 60, 5000]],
                        head=("设备编号", "点位", "设备类型", "区县", "定时间隔", "日最大取水能力"))
        recs, _, _ = self.rec(devs, self._counter("W1", days, skip))
        daily = G.daily_stats(devs, recs, days[0], days[-1], self.cfg)
        self.cfg["tax_rate"] = 0.5
        r = G.metering_assess(devs, recs, daily, days[0], days[-1], self.cfg)[0]
        self.assertEqual(r["counted_days"], 3)
        self.assertAlmostEqual(r["assessed_m3"], 15000.0)
        # 断报 72 小时，每小时 10 m³；读数差跨越 73 个整点（前一条是断报前最后一条）
        self.assertAlmostEqual(r["actual_m3"], 730.0, places=1)
        self.assertAlmostEqual(r["extra_m3"], 15000.0 - 730.0, places=1)
        self.assertAlmostEqual(r["extra_tax"], (15000.0 - 730.0) * 0.5, places=1)
        self.assertIn("2027-01-08～2027-01-10(3天)", r["runs"])

    def test_repair_deadline_excuses_short_gaps(self):
        days = [D + dt.timedelta(days=i) for i in range(10)]
        skip = {days[2], days[6], days[7], days[8]}   # 一段 1 天、一段 3 天
        devs = self.dev([["W1", "某厂", "累计水量", "东乡", 60, 5000]],
                        head=("设备编号", "点位", "设备类型", "区县", "定时间隔", "日最大取水能力"))
        recs, _, _ = self.rec(devs, self._counter("W1", days, skip))
        daily = G.daily_stats(devs, recs, days[0], days[-1], self.cfg)
        self.cfg["repair_deadline_days"] = 2
        r = G.metering_assess(devs, recs, daily, days[0], days[-1], self.cfg)[0]
        self.assertEqual(r["bad_days"], 4)
        self.assertEqual(r["excused_days"], 1)
        self.assertEqual(r["counted_days"], 3)

    def test_rated_flow_defaults_to_12_hours(self):
        days = [D + dt.timedelta(days=i) for i in range(5)]
        devs = self.dev([["W2", "某井", "瞬时流量", "西乡", 60, 40]],
                        head=("设备编号", "点位", "设备类型", "区县", "定时间隔", "额定流量"))
        recs, _, _ = self.rec(devs, [r for d in days if d != days[1] for r in hourly("W2", d, v=30.0)])
        daily = G.daily_stats(devs, recs, days[0], days[-1], self.cfg)
        r = G.metering_assess(devs, recs, daily, days[0], days[-1], self.cfg)[0]
        self.assertAlmostEqual(r["capacity_m3d"], 480.0)
        self.assertIn("12 小时", r["capacity_note"])
        self.assertAlmostEqual(r["assessed_m3"], 480.0)
        self.assertIsNone(r["actual_m3"])            # 不是累计表，不估实际

    def test_water_demo_outputs_assessment(self):
        import make_examples
        wd = make_examples.make_water(os.path.join(self.tmp, "water"))
        out = os.path.join(self.tmp, "out_water")
        G.main(["--devices", os.path.join(wd, "devices.csv"), "--records", os.path.join(wd, "records.csv"),
                "--period", "2026-10", "--preset", "取水计量", "--out", out, "--tax-rate", "0.4"])
        md = rd(os.path.join(out, "report.md"))
        self.assertIn("计量不规范期间核定水量估算", md)
        self.assertIn("闽水规〔2025〕3号", md)
        self.assertTrue(os.path.exists(os.path.join(out, "metering_assess.csv")))
        self.assertIn("metering", rj(os.path.join(out, "summary.json")))

    def test_not_in_standard_preset(self):
        import make_examples
        wd = make_examples.make_water(os.path.join(self.tmp, "water2"))
        out = os.path.join(self.tmp, "out_std")
        G.main(["--devices", os.path.join(wd, "devices.csv"), "--records", os.path.join(wd, "records.csv"),
                "--period", "2026-10", "--out", out])
        self.assertNotIn("核定水量", rd(os.path.join(out, "report.md")))
        self.assertFalse(os.path.exists(os.path.join(out, "metering_assess.csv")))
