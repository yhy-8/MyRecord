"""服务端 hub 测试：Store 磁盘权威存储（无内存缓存）、apply_deletes/trash、render、单线程 stdio。

**唯一可写窗口 = “今天”（UTC+8 自然日）**。历史日只读、以整文件为准；
客户端只能推送 date == 今天的条目与删除，服务端拒绝历史日（code 422）。
"""

import datetime
import io
import json
import tempfile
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
    def test_append_dedupe_and_immediate_disk_write(self):
        records_dir = _tmp_records_dir()
        store = Store(records_dir)
        entries = [
            {"entry_id": "a-1", "date": _today(), "ts": _today_ts(8), "tag": "", "text": "hello"},
            {"entry_id": "b-1", "date": _today(), "ts": _today_ts(9), "tag": "", "text": "world"},
        ]
        accepted, rejected = store.append_entries("a", entries)
        self.assertEqual(accepted, ["a-1", "b-1"])
        self.assertEqual(rejected, [])
        self.assertTrue((records_dir / f"{_today()}.md").is_file())
        self.assertEqual(2, len(store.today_state()["entries"]))
        accepted2, _ = store.append_entries("a", [entries[0]])
        self.assertEqual(accepted2, ["a-1"])
        self.assertEqual(2, len(store.today_state()["entries"]))

    def test_append_rejects_history_date(self):
        store = Store(_tmp_records_dir())
        accepted, rejected = store.append_entries(
            "a",
            [{"entry_id": "old-1", "date": "2000-01-01", "ts": 946684800000, "tag": "", "text": "历史"}],
        )
        self.assertEqual(accepted, [])
        self.assertEqual(rejected, ["old-1"])
        self.assertEqual([], store.today_state()["entries"])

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
        self.assertEqual([], store.today_state()["entries"])

    def test_today_state_returns_full_today_without_token(self):
        store = Store(_tmp_records_dir())
        store.append_entries(
            "a", [{"entry_id": "a-1", "date": _today(), "ts": _today_ts(8), "tag": "", "text": "x"}]
        )
        first = store.today_state()
        self.assertEqual(["a-1"], [e["entry_id"] for e in first["entries"]])
        self.assertNotIn("token", first)
        self.assertFalse(hasattr(store, "pull"))
        self.assertFalse(hasattr(store, "snapshot"))
        again = store.today_state()
        self.assertEqual(["a-1"], [e["entry_id"] for e in again["entries"]])

    def test_append_entries_does_not_resurrect_tombstoned(self):
        store = Store(_tmp_records_dir())
        entry = {"entry_id": "x-1", "date": _today(), "ts": _today_ts(8), "tag": "", "text": "将被删"}
        store.append_entries("a", [entry])
        store.apply_deletes("a", [{"entry_id": "x-1", "date": _today(), "entry": entry}])
        accepted, _ = store.append_entries("a", [entry])
        self.assertIn("x-1", accepted)
        state = store.today_state()
        self.assertNotIn("x-1", [e["entry_id"] for e in state["entries"]])
        self.assertIn("x-1", [t["entry_id"] for t in state["tombstones"]])

    def test_store_has_no_memory_cache_or_state_json(self):
        records_dir = _tmp_records_dir()
        store = Store(records_dir)
        self.assertFalse(hasattr(store, "data"))
        self.assertFalse(hasattr(store, "wait_for_change"))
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
        by_id = {e["entry_id"]: e for e in store.today_state()["entries"]}
        self.assertEqual("原始", by_id["1000"]["text"])

    def test_append_normalizes_path_traversal_date(self):
        store = Store(_tmp_records_dir())
        accepted, _ = store.append_entries(
            "a",
            [{"entry_id": "x-1", "date": "../../escape", "ts": _today_ts(8), "tag": "", "text": "hi"}],
        )
        self.assertIn("x-1", accepted)
        by_id = {e["entry_id"]: e for e in store.today_state()["entries"]}
        self.assertEqual(_today(), by_id["x-1"]["date"])
        self.assertFalse((store.records_dir.parent / "escape.md").exists())


class StoreDeleteTest(unittest.TestCase):
    def test_apply_deletes_tombstones_preserves_ts_and_trashes_body(self):
        records_dir = _tmp_records_dir()
        store = Store(records_dir)
        ts = _today_ts(9)
        entry = {"entry_id": str(ts), "date": _today(), "ts": ts, "tag": "", "text": "将被删"}
        store.append_entries("a", [entry])
        accepted, rejected = store.apply_deletes(
            "b", [{"entry_id": str(ts), "date": _today(), "entry": entry}]
        )
        self.assertEqual(accepted, [str(ts)])
        self.assertEqual(rejected, [])
        state = store.today_state()
        self.assertNotIn(str(ts), [e["entry_id"] for e in state["entries"]])
        tombs = {t["entry_id"]: t for t in state["tombstones"]}
        self.assertEqual(ts, tombs[str(ts)]["entry_ts"])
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
        self.assertNotIn("token", resp["data"])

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
        rc = serve_stdio(self.store, in_stream=inp, out_stream=out)
        self.assertEqual(0, rc)
        lines = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
        self.assertEqual("ready", lines[0]["event"])
        self.assertEqual(1, lines[1]["id"])
        self.assertTrue(lines[1]["ok"])
        self.assertEqual(400, lines[2]["code"])
        self.assertEqual(2, lines[3]["id"])


if __name__ == "__main__":
    unittest.main()
