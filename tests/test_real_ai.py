"""真实云端 AI 集成验证（仅在配置了非空 api_key 且网络可达时执行）。"""

import datetime
import re
import socket
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlsplit

from server import config as server_config
from server.ai.reports import generate_analysis_report, summarize_diary


def _live_model():
    return server_config.get_model()


def _has_live_key() -> bool:
    try:
        model = _live_model()
    except Exception:
        return False
    api_key = str(model.get("api_key") or "").strip()
    api_url = str(model.get("api_url") or "").strip()
    if not api_key or not api_url:
        return False
    hostname = urlsplit(api_url).hostname
    if not hostname:
        return False
    try:
        socket.gethostbyname(hostname)
    except socket.gaierror:
        return False
    return True


_LIVE = _has_live_key()


def _report_with_retry(kind, anchor, model, records_dir, analysis_dir):
    msg, ok, path = generate_analysis_report(
        kind, anchor, model, records_dir=records_dir, analysis_dir=analysis_dir
    )
    if ok:
        return msg, ok, path
    import time as _time

    _time.sleep(3)
    return generate_analysis_report(
        kind, anchor, model, records_dir=records_dir, analysis_dir=analysis_dir
    )


def _seed_week_records(diary_dir: Path, start: datetime.date, end: datetime.date) -> None:
    utc8 = datetime.timezone(datetime.timedelta(hours=8))

    def ts_for(date_str, hhmm):
        dt = datetime.datetime.strptime(f"{date_str} {hhmm}", "%Y-%m-%d %H:%M")
        return int(dt.replace(tzinfo=utc8).timestamp() * 1000)

    idx = {"n": 0}

    def eid(ts):
        idx["n"] += 1
        return str(ts + idx["n"])

    scripts = [
        ("09:00", "早上整理了本周的项目计划，明确了三个重点任务。"),
        ("20:30", "晚上阅读了《系统设计》第 3 章，记录了一些心得。"),
        ("21:10", "和朋友讨论了同步协议的取舍，倾向于中心化方案。"),
    ]
    current = start
    while current <= end:
        date_str = current.isoformat()
        lines = [
            f"# {date_str}",
            "",
            "<summary>",
            "暂无今日总结。",
            "</summary>",
            "",
            "---",
            "## 原始记录流",
            "",
        ]
        for hhmm, text in scripts:
            ts = ts_for(date_str, hhmm)
            lines += [
                f"<!-- myrecord-time:{eid(ts)} -->",
                "<!-- myrecord-device:test-host -->",
                f"**{hhmm} [test-host]:** {text}",
                "",
            ]
        (diary_dir / f"{date_str}.md").write_text("\n".join(lines), encoding="utf-8")
        current += datetime.timedelta(days=1)


class RealAIIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.diary_dir = self.root / "Records"
        self.analysis_dir = self.root / "AnalysisReports"
        self.diary_dir.mkdir(parents=True, exist_ok=True)
        self.analysis_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self.tmp.cleanup()

    @unittest.skipUnless(_LIVE, "未配置可用的模型密钥/网络不可达，跳过真实 AI 验证")
    def test_daily_summary_writes_real_summary_region(self):
        day = datetime.date(2026, 9, 6)
        _seed_week_records(self.diary_dir, day, day)
        summary, ok = summarize_diary(day.isoformat(), _live_model(), records_dir=self.diary_dir)
        self.assertTrue(ok, f"真实日总结失败: {summary}")
        self.assertTrue(summary.strip())
        content = (self.diary_dir / f"{day.isoformat()}.md").read_text(encoding="utf-8")
        m = re.search(r"<summary>(.*?)</summary>", content, re.DOTALL)
        self.assertIsNotNone(m)
        written = m.group(1).strip()
        self.assertNotIn("暂无今日总结", written)
        self.assertNotIn("```", written)

    @unittest.skipUnless(_LIVE, "未配置可用的模型密钥/网络不可达，跳过真实 AI 验证")
    def test_weekly_report_has_full_audit_trail_and_sources(self):
        start, end = datetime.date(2026, 8, 31), datetime.date(2026, 9, 6)
        _seed_week_records(self.diary_dir, start, end)
        msg, ok, path = _report_with_retry(
            "weekly", start, _live_model(), self.diary_dir, self.analysis_dir
        )
        self.assertTrue(ok, f"真实周报生成失败: {msg}")
        content = path.read_text(encoding="utf-8")
        self.assertIn("分析周报", content)
        for key in ("生成时间", "使用模型", "生成耗时", "Token 用量", "原始日记范围", "分析运行"):
            self.assertIn(key, content)
        if "## 来源" in content:
            for m in re.finditer(r"R-(\d{8})-\d+(?:-\d+)?", content):
                date = datetime.datetime.strptime(m.group(1), "%Y%m%d").date()
                self.assertTrue(start <= date <= end)

    @unittest.skipUnless(_LIVE, "未配置可用的模型密钥/网络不可达，跳过真实 AI 验证")
    def test_monthly_report_has_full_audit_trail(self):
        start, end = datetime.date(2026, 8, 1), datetime.date(2026, 8, 31)
        _seed_week_records(self.diary_dir, start, end)
        msg, ok, path = _report_with_retry(
            "monthly", end, _live_model(), self.diary_dir, self.analysis_dir
        )
        self.assertTrue(ok, f"真实月报生成失败: {msg}")
        self.assertIn("分析月报", path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
