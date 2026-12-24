"""服务端 hub 测试：Store 文件权威存储、tombstone/trash、render、SSH stdio 同步会话。

**唯一可写窗口 = “今天”（UTC+8 自然日）**。历史日只读、以整文件为准；
客户端只能推送 date == 今天的条目，服务端拒绝历史日（code 422）。
"""

import datetime
import io
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

from server.hub import render
from server.hub.stdio import StdioSession, serve_stdio
from server.hub.store import Store, today_utc8


def _tmp_records_dir() -> Path:
    return Path(tempfile.mkdtemp(prefix="myrecord-hub-")) / "Records"


def _today() -> str:
    return today_utc8()


def _today_ts(hour=12, minute=0, second=0) -> int:
    dt = datetime.datetime.fromisoformat(
        f"{today_utc8()}T{hour:02d}:{minute:02d}:{second:02d}+08:00"
    )
    return int(dt.timestamp() * 1000)


class StoreTest(unittest.TestCase):
    def test_append_dedupe(self):
        store = Store(_tmp_records_dir())
        entries = [
            {"entry_id": "a-1", "date": _today(), "ts": _today_ts(8), "tag": "", "text": "hello"},
            {"entry_id": "b-1", "date": _today(), "ts": _today_ts(9), "tag": "", "text": "world"},
        ]
        accepted, rejected = store.append_entries("a", entries)
        self.assertEqual(accepted, ["a-1", "b-1"])
        self.assertEqual(rejected, [])
        self.assertEqual(len(store.data["entries"]), 2)
        accepted2, _ = store.append_entries("a", [entries[0]])
        self.assertEqual(accepted2, ["a-1"])
        self.assertEqual(len(store.data["entries"]), 2)

    def test_append_rejects_history_date(self):
        store = Store(_tmp_records_dir())
        accepted, rejected = store.append_entries(
            "a",
            [{"entry_id": "old-1", "date": "2000-01-01", "ts": 946684800000, "tag": "", "text": "历史"}],
        )
        self.assertEqual(accepted, [])
        self.assertEqual(rejected, ["old-1"])
        self.assertEqual(store.data["entries"], {})

    def test_append_rejects_whole_batch_when_any_expired(self):
        store = Store(_tmp_records_dir())
        accepted, rejected = store.append_entries(
            "a",
            [
                {"entry_id": "today-1", "date": _today(), "ts": _today_ts(8), "tag": "", "text": "ok"},
                {"entry_id": "old-1", "date": "2000-01-01", "ts": 946684800000, "tag": "", "text": "历史"},
            ],
        )
        self.assertEqual(accepted, [])
        self.assertEqual(rejected, ["old-1"])
        self.assertEqual(store.data["entries"], {})

    def test_pull_returns_full_today_regardless_of_token(self):
        store = Store(_tmp_records_dir())
        store.append_entries(
            "a", [{"entry_id": "a-1", "date": _today(), "ts": _today_ts(8), "tag": "", "text": "x"}]
        )
        first = store.pull("")
        self.assertEqual([e["entry_id"] for e in first["entries"]], ["a-1"])
        again = store.pull("any-token")
        self.assertEqual([e["entry_id"] for e in again["entries"]], ["a-1"])

    def test_wait_for_change_timeout_returns_empty_delta(self):
        store = Store(_tmp_records_dir())
        store.append_entries(
            "a", [{"entry_id": "a-1", "date": _today(), "ts": _today_ts(8), "tag": "", "text": "x"}]
        )
        token = store.today_state()["token"]
        delta = store.wait_for_change(token, timeout=0.05)
        self.assertEqual(delta["entries"], [])
        self.assertEqual(delta["tombstones"], [])
        delta = store.wait_for_change("", timeout=0.05)
        self.assertEqual([e["entry_id"] for e in delta["entries"]], ["a-1"])

    def test_tombstone_moves_to_trash(self):
        records_dir = _tmp_records_dir()
        store = Store(records_dir)
        store.append_entries(
            "a", [{"entry_id": "a-1", "date": _today(), "ts": _today_ts(8), "tag": "", "text": "secret"}]
        )
        ok = store.tombstone("a-1", "a")
        self.assertTrue(ok)
        self.assertNotIn("a-1", store.data["entries"])
        self.assertIn("a-1", store.data["tombstones"])
        trash = (records_dir / "trash.md").read_text(encoding="utf-8")
        self.assertIn("myrecord-time:a-1", trash)
        self.assertIn("secret", trash)

    def test_tombstone_rejects_missing_or_history(self):
        store = Store(_tmp_records_dir())
        self.assertFalse(store.tombstone("old-1", "a"))

    def test_tombstone_preserves_original_entry_ts(self):
        store = Store(_tmp_records_dir())
        ts = _today_ts(9)
        store.append_entries("a", [{"entry_id": str(ts), "date": _today(), "ts": ts, "tag": "", "text": "x"}])
        store.tombstone(str(ts), "a")
        tomb = store.data["tombstones"][str(ts)]
        self.assertEqual(ts, tomb["entry_ts"])

    def test_append_entries_does_not_resurrect_tombstoned(self):
        store = Store(_tmp_records_dir())
        store.append_entries(
            "a", [{"entry_id": "x-1", "date": _today(), "ts": _today_ts(8), "tag": "", "text": "将被删"}]
        )
        store.tombstone("x-1", "a")
        accepted, _ = store.append_entries(
            "a", [{"entry_id": "x-1", "date": _today(), "ts": _today_ts(8), "tag": "", "text": "将被删"}]
        )
        self.assertIn("x-1", accepted)
        self.assertNotIn("x-1", store.data["entries"])
        self.assertIn("x-1", store.data["tombstones"])

    def test_store_creates_no_state_json(self):
        records_dir = _tmp_records_dir()
        store = Store(records_dir)
        store.append_entries(
            "MK8", [{"entry_id": "a-1", "date": _today(), "ts": _today_ts(8), "tag": "", "text": "hello"}]
        )
        self.assertFalse((records_dir.parent / "state.json").exists())
        restarted = Store(records_dir)
        self.assertEqual(["hello"], [e["text"] for e in restarted.today_state()["entries"]])

    def test_same_id_conflict_keeps_file_content(self):
        store = Store(_tmp_records_dir())
        store.append_entries(
            "MK8", [{"entry_id": "1000", "date": _today(), "ts": 1000, "tag": "", "text": "原始"}]
        )
        accepted, _ = store.append_entries(
            "vivo", [{"entry_id": "1000", "date": _today(), "ts": 1000, "tag": "", "text": "被改"}]
        )
        self.assertIn("1000", accepted)
        self.assertEqual("原始", store.data["entries"]["1000"]["text"])

    def test_append_normalizes_path_traversal_date(self):
        store = Store(_tmp_records_dir())
        accepted, _ = store.append_entries(
            "a",
            [{"entry_id": "x-1", "date": "../../escape", "ts": _today_ts(8), "tag": "", "text": "hi"}],
        )
        self.assertIn("x-1", accepted)
        self.assertEqual(_today(), store.data["entries"]["x-1"]["date"])
        self.assertFalse((store.records_dir.parent / "escape.md").exists())


class StoreDeleteTest(unittest.TestCase):
    def test_apply_deletes_tombstones_and_trashes_body(self):
        records_dir = _tmp_records_dir()
        store = Store(records_dir)
        store.append_entries(
            "a", [{"entry_id": "a-1", "date": _today(), "ts": _today_ts(8), "tag": "", "text": "将被删"}]
        )
        accepted, rejected = store.apply_deletes(
            "b", [{"entry_id": "a-1", "date": _today(), "entry": {"ts": _today_ts(8)}}]
        )
        self.assertEqual(accepted, ["a-1"])
        self.assertEqual(rejected, [])
        self.assertIn("a-1", store.data["tombstones"])
        self.assertIn("将被删", (records_dir / "trash.md").read_text(encoding="utf-8"))

    def test_apply_deletes_unknown_id_with_body(self):
        records_dir = _tmp_records_dir()
        store = Store(records_dir)
        entry = {"entry_id": "ghost-1", "date": _today(), "ts": _today_ts(8), "tag": "", "text": "幽灵"}
        accepted, rejected = store.apply_deletes(
            "b", [{"entry_id": "ghost-1", "date": _today(), "entry": entry}]
        )
        self.assertEqual(accepted, ["ghost-1"])
        self.assertEqual(rejected, [])
        self.assertIn("幽灵", (records_dir / "trash.md").read_text(encoding="utf-8"))

    def test_apply_deletes_rejects_history_date(self):
        store = Store(_tmp_records_dir())
        accepted, rejected = store.apply_deletes(
            "b", [{"entry_id": "old-1", "date": "2000-01-01", "entry": {"ts": 1}}]
        )
        self.assertEqual(accepted, [])
        self.assertEqual(rejected, ["old-1"])


class RenderTest(unittest.TestCase):
    def test_render_blocks_and_summary(self):
        entries = [
            {"entry_id": "a-1", "date": "2024-01-01", "ts": 1704067200, "tag": "", "text": "hello"},
            {"entry_id": "b-1", "date": "2024-01-01", "ts": 1704067260, "tag": "[引用]", "text": "world"},
        ]
        tombstones = [{"entry_id": "c-1", "date": "2024-01-01", "v": 3, "ts": 1}]
        text = render.render_day_file("2024-01-01", entries, tombstones, summary="今日总结")
        self.assertIn("<summary>\n今日总结\n</summary>", text)
        self.assertIn("hello", text)
        self.assertIn("myrecord-tombstone-time:c-1", text)

    def test_render_interleaves_tombstone_in_original_position(self):
        entries = [
            {"entry_id": "a-1", "date": "2024-01-01", "ts": 1704067200, "tag": "", "text": "first"},
            {"entry_id": "c-1", "date": "2024-01-01", "ts": 1704067260, "tag": "", "text": "third"},
        ]
        tombstones = [
            {"entry_id": "b-1", "date": "2024-01-01", "v": 4, "ts": 1704068000, "entry_ts": 1704067230},
        ]
        text = render.render_day_file("2024-01-01", entries, tombstones)
        self.assertLess(text.index("first"), text.index("myrecord-tombstone-time:b-1"))
        self.assertLess(text.index("myrecord-tombstone-time:b-1"), text.index("third"))

    def test_fmt_hhmm_uses_utc8(self):
        self.assertEqual(render._fmt_hhmm(1717200000000), "08:00")
        self.assertEqual(render._fmt_hhmm(1717200000123), "08:00")


class StdioSessionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.records_dir = self.root / "Records"
        self.store = Store(self.records_dir)
        self.session = StdioSession(
            self.store,
            status_ai=lambda: {"model": "deepseek-chat"},
            automation_status=lambda: {"tasks": {"daily_summary": {"status": "ok"}}},
            watch_interval=0,
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_ping_push_pull_status(self):
        self.assertTrue(self.session.handle_request({"id": 1, "op": "ping"})["ok"])
        resp = self.session.handle_request(
            {
                "id": 2,
                "op": "push",
                "device": "MK8",
                "entries": [
                    {"entry_id": "a-1", "date": _today(), "ts": _today_ts(8), "tag": "", "text": "x"}
                ],
                "deletes": [],
            }
        )
        self.assertTrue(resp["ok"])
        self.assertEqual(["a-1"], resp["data"]["accepted"])
        self.assertEqual(64, len(resp["data"]["token"]))

        pull = self.session.handle_request({"id": 3, "op": "pull", "device": "MK8"})
        self.assertTrue(pull["ok"])
        self.assertEqual(["a-1"], [e["entry_id"] for e in pull["data"]["entries"]])

        status = self.session.handle_request({"id": 4, "op": "status", "device": "MK8"})
        self.assertTrue(status["ok"])
        self.assertEqual(1, status["data"]["entry_count"])
        self.assertEqual("deepseek-chat", status["data"]["ai"]["model"])

    def test_push_rejects_expired_with_422(self):
        resp = self.session.handle_request(
            {
                "id": 1,
                "op": "push",
                "device": "MK8",
                "entries": [
                    {"entry_id": "old-1", "date": "2000-01-01", "ts": 946684800000, "tag": "", "text": "old"}
                ],
            }
        )
        self.assertFalse(resp["ok"])
        self.assertEqual(422, resp["code"])
        self.assertEqual(["old-1"], resp["data"]["rejected"])

    def test_no_admin_ops_exposed(self):
        for op in ("admin_retry", "admin_model"):
            resp = self.session.handle_request({"id": 1, "op": op})
            self.assertFalse(resp["ok"])
            self.assertEqual(404, resp["code"])

    def test_records_list_and_file_with_traversal_guard(self):
        self.records_dir.mkdir(parents=True, exist_ok=True)
        (self.records_dir / "2024-01-01.md").write_text("# 2024-01-01\n旧日记\n", encoding="utf-8")
        (self.records_dir / "trash.md").write_text("<!-- myrecord-time:1 -->\n**08:00:** 已删\n", encoding="utf-8")

        listing = self.session.handle_request({"id": 1, "op": "records_list"})
        self.assertTrue(listing["ok"])
        self.assertEqual(["2024-01-01"], [f["date"] for f in listing["data"]["files"]])
        self.assertEqual(64, len(listing["data"]["trash"]))

        day = self.session.handle_request({"id": 2, "op": "records_file", "name": "2024-01-01"})
        self.assertTrue(day["ok"])
        self.assertIn("旧日记", day["data"]["content"])

        trash = self.session.handle_request({"id": 3, "op": "records_file", "name": "trash"})
        self.assertTrue(trash["ok"])
        self.assertIn("已删", trash["data"]["content"])

        bad = self.session.handle_request({"id": 4, "op": "records_file", "name": "../secret"})
        self.assertFalse(bad["ok"])
        self.assertEqual(400, bad["code"])

    def test_serve_stdio_emits_ready_and_handles_stream(self):
        inp = io.StringIO(
            json.dumps({"id": 1, "op": "ping"}) + "\n"
            + "not-json\n"
            + json.dumps({"id": 2, "op": "status"}) + "\n"
        )
        out = io.StringIO()
        rc = serve_stdio(self.store, watch_interval=0, in_stream=inp, out_stream=out)
        self.assertEqual(0, rc)
        lines = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
        self.assertEqual("ready", lines[0]["event"])
        self.assertEqual(1, lines[1]["id"])
        self.assertTrue(lines[1]["ok"])
        self.assertEqual(400, lines[2]["code"])
        self.assertEqual(2, lines[3]["id"])

    def test_watch_loop_pushes_today_and_reports_changed_events(self):
        import os

        r_in, w_in = os.pipe()
        r_out, w_out = os.pipe()
        auto_state = self.root / "AnalysisReports" / ".automation-state.json"
        auto_state.parent.mkdir(parents=True, exist_ok=True)
        auto_state.write_text("{}", encoding="utf-8")

        session = StdioSession(
            self.store,
            automation_state_path=auto_state,
            watch_interval=0.05,
        )
        in_f = os.fdopen(r_in, "r", encoding="utf-8")
        out_f = os.fdopen(w_out, "w", encoding="utf-8")
        reader = os.fdopen(r_out, "r", encoding="utf-8")
        writer = os.fdopen(w_in, "w", encoding="utf-8")

        t = threading.Thread(target=session.serve, args=(in_f, out_f), daemon=True)
        t.start()
        try:
            ready = json.loads(reader.readline())
            self.assertEqual("ready", ready["event"])

            # 外部写入（模拟另一台设备）→ 监测线程应推送 today_changed
            self.store.append_entries(
                "other", [{"entry_id": "ext-1", "date": _today(), "ts": _today_ts(9), "tag": "", "text": "跨进程"}]
            )
            evt1 = json.loads(reader.readline())
            self.assertEqual("today_changed", evt1["event"])
            self.assertEqual(["ext-1"], [e["entry_id"] for e in evt1["data"]["entries"]])

            # 后台 AI 更新 .automation-state.json → 监测线程推送 reports_changed
            time.sleep(0.06)
            auto_state.write_text('{"updated": true}', encoding="utf-8")
            evt2 = json.loads(reader.readline())
            self.assertEqual("reports_changed", evt2["event"])
        finally:
            writer.close()
            t.join(timeout=2.0)
            reader.close()
            in_f.close()
            out_f.close()


if __name__ == "__main__":
    unittest.main()
