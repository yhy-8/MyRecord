"""服务端 hub 测试：Store 磁盘权威 CRDT 存储（sync_today）、render、单线程 stdio。"""

import datetime
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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


class StoreCRDTSyncTest(unittest.TestCase):
    def test_sync_today_dedupes_writes_disk_and_is_idempotent(self):
        records_dir = _tmp_records_dir()
        store = Store(records_dir)
        t1, t2 = _today_ts(8), _today_ts(9)
        entries = [
            {"ts": t1, "date": _today(), "text": "hello"},
            {"ts": t2, "date": _today(), "text": "world"},
        ]
        state, expired = store.sync_today("a", date=_today(), entries=entries)
        self.assertFalse(expired)
        self.assertTrue((records_dir / f"{_today()}.md").is_file())
        self.assertEqual([t1, t2], [e["ts"] for e in state["entries"]])
        self.assertNotIn("token", state)

        # 幂等重推：零磁盘重写
        with patch.object(store, "_write_blocks") as writer:
            state2, expired2 = store.sync_today("a", date=_today(), entries=entries)
        self.assertFalse(expired2)
        self.assertEqual(2, len(state2["entries"]))
        writer.assert_not_called()

    def test_sync_today_rejects_expired_date_or_history_entry(self):
        store = Store(_tmp_records_dir())
        _, expired = store.sync_today("a", date="2000-01-01", entries=[])
        self.assertTrue(expired)

        _, expired2 = store.sync_today(
            "a",
            date=_today(),
            entries=[
                {"ts": _today_ts(8), "date": _today(), "text": "ok"},
                {"ts": 946684800000, "date": "2000-01-01", "text": "历史"},
            ],
        )
        self.assertTrue(expired2)
        self.assertEqual([], store.sync_today("a")[0]["entries"])

    def test_tombstone_always_wins_and_moves_body_to_trash(self):
        records_dir = _tmp_records_dir()
        store = Store(records_dir)
        ts = _today_ts(9)
        entry = {"ts": ts, "date": _today(), "text": "将被删"}
        store.sync_today("a", entries=[entry])

        # 同一请求内或后续请求再带该 entry，均不得复活
        state, expired = store.sync_today(
            "b",
            entries=[entry],
            deletes=[{"ts": ts, "date": _today(), "entry": entry}],
        )
        self.assertFalse(expired)
        self.assertEqual([], state["entries"])
        self.assertEqual([{"ts": ts, "date": _today()}], state["tombstones"])
        self.assertIn("将被删", (records_dir / "trash.md").read_text(encoding="utf-8"))

        # 另一台离线客户端随后再同步该条目：仍不得复活且零写盘
        with patch.object(store, "_write_blocks") as writer:
            state2, _ = store.sync_today("a", entries=[entry])
        self.assertEqual([], state2["entries"])
        self.assertEqual(1, len(state2["tombstones"]))
        writer.assert_not_called()

    def test_delete_without_body_writes_tombstone_without_blank_trash_entry(self):
        """缺失被删正文（entry=None）时仅写墓碑占位，不向 trash.md 写入空行。"""
        records_dir = _tmp_records_dir()
        store = Store(records_dir)
        ts = _today_ts(10)
        state, expired = store.sync_today(
            "b",
            date=_today(),
            deletes=[{"ts": ts, "date": _today(), "entry": None}],
        )
        self.assertFalse(expired)
        self.assertEqual([{"ts": ts, "date": _today()}], state["tombstones"])
        self.assertFalse((records_dir / "trash.md").exists())

    def test_sync_today_preserves_original_device_id_and_conflict_keeps_file(self):
        store = Store(_tmp_records_dir())
        store.sync_today(
            "relay-dev",
            entries=[
                {"ts": 1000, "device_id": "MK8", "date": _today(), "text": "原始"}
            ],
        )
        state, _ = store.sync_today(
            "vivo",
            entries=[{"ts": 1000, "device_id": "vivo", "date": _today(), "text": "被改"}],
        )
        self.assertEqual("原始", state["entries"][0]["text"])
        self.assertEqual("MK8", state["entries"][0]["device_id"])

    def test_sync_today_uses_single_today_snapshot_across_midnight(self):
        records_dir = _tmp_records_dir()
        store = Store(records_dir)
        days = iter(["2026-07-14", "2026-07-15", "2026-07-15"])
        with patch("server.hub.store.today_utc8", side_effect=lambda: next(days)):
            state, expired = store.sync_today(
                "MK8",
                date="2026-07-14",
                entries=[{"ts": 100, "date": "2026-07-14", "text": "午夜前"}],
            )
        self.assertFalse(expired)
        self.assertEqual(1, len(state["entries"]))
        self.assertTrue((records_dir / "2026-07-14.md").is_file())
        self.assertFalse((records_dir / "2026-07-15.md").exists())

    def test_store_has_no_memory_cache_or_state_json(self):
        records_dir = _tmp_records_dir()
        store = Store(records_dir)
        self.assertFalse(hasattr(store, "data"))
        store.sync_today("MK8", entries=[{"ts": _today_ts(8), "date": _today(), "text": "hello"}])
        self.assertFalse((records_dir.parent / "state.json").exists())
        restarted = Store(records_dir)
        self.assertEqual(["hello"], [e["text"] for e in restarted.sync_today("MK8")[0]["entries"]])


class RenderTest(unittest.TestCase):
    def test_render_parse_roundtrip_and_utc8_time(self):
        content = (
            render.day_header("2024-01-01", "今日总结")
            + render.entry_block({"ts": 1717200000123, "device_id": "MK8", "text": "first"})
            + "\n"
            + render.tombstone_block(1717200030000)
            + "\n"
            + render.entry_block({"ts": 1717200060000, "device_id": "", "text": "third"})
            + "\n"
        )
        self.assertIn("<summary>\n今日总结\n</summary>", content)
        self.assertEqual("08:00", render._fmt_hhmm(1717200000123))

        _header, blocks = render.split_day_blocks(content)
        entries = [
            parsed
            for _ts, text in blocks
            if (parsed := render.parse_entry_block(text, "2024-01-01")) is not None
        ]
        tombstone_ts = [ts for ts, text in blocks if not render.is_entry_block(text)]
        self.assertEqual([1717200000123, 1717200060000], [e["ts"] for e in entries])
        self.assertEqual("MK8", entries[0]["device_id"])
        self.assertEqual("", entries[1]["device_id"])
        self.assertEqual([1717200030000], tombstone_ts)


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

    def test_ping_sync_today_and_status(self):
        self.assertTrue(self.session.handle_request({"id": 1, "op": "ping"})["ok"])
        ts = _today_ts(8)
        resp = self.session.handle_request(
            {
                "id": 2,
                "op": "sync_today",
                "device": "MK8",
                "date": _today(),
                "entries": [{"ts": ts, "date": _today(), "text": "x"}],
                "deletes": [],
            }
        )
        self.assertTrue(resp["ok"])
        self.assertEqual([ts], [e["ts"] for e in resp["data"]["entries"]])
        self.assertNotIn("token", resp["data"])

        status = self.session.handle_request({"id": 3, "op": "status", "device": "MK8"})
        self.assertTrue(status["ok"])
        self.assertEqual(1, status["data"]["entry_count"])
        self.assertEqual("deepseek-chat", status["data"]["ai"]["model"])

    def test_sync_today_rejects_expired_with_422_and_unknown_ops_with_404(self):
        resp = self.session.handle_request(
            {"id": 1, "op": "sync_today", "device": "MK8", "date": "2000-01-01", "entries": []}
        )
        self.assertFalse(resp["ok"])
        self.assertEqual(422, resp["code"])

        for unknown in ("push", "pull", "admin_retry", "admin_model"):
            r = self.session.handle_request({"id": 1, "op": unknown})
            self.assertFalse(r["ok"])
            self.assertEqual(404, r["code"])

    def test_records_list_and_file_with_traversal_guard(self):
        self.records_dir.mkdir(parents=True, exist_ok=True)
        (self.records_dir / "2024-01-01.md").write_text("# 2024-01-01\n历史日记\n", encoding="utf-8")
        (self.records_dir / "notes.md").write_text("杂项文件不应进清单\n", encoding="utf-8")
        (self.records_dir / "trash.md").write_text("<!-- myrecord-time:1 -->\n**08:00:** 已删\n", encoding="utf-8")

        listing = self.session.handle_request({"id": 1, "op": "records_list"})
        self.assertTrue(listing["ok"])
        self.assertEqual(["2024-01-01"], [f["date"] for f in listing["data"]["files"]])
        self.assertEqual(64, len(listing["data"]["trash"]))

        day = self.session.handle_request({"id": 2, "op": "records_file", "name": "2024-01-01"})
        self.assertTrue(day["ok"])
        self.assertIn("历史日记", day["data"]["content"])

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
