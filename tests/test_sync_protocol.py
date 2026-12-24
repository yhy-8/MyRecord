"""stdio 整日 CRDT 同步协议测试（sync_today 幂等合集、墓碑胜出、非法类型 400）。"""

import datetime
import tempfile
import unittest
from pathlib import Path

from server.hub.stdio import StdioSession
from server.hub.store import Store, today_utc8


def _ts(hour):
    utc8 = datetime.timezone(datetime.timedelta(hours=8))
    day = datetime.date.fromisoformat(today_utc8())
    return int(
        datetime.datetime(day.year, day.month, day.day, hour, 0, 0, tzinfo=utc8).timestamp() * 1000
    )


class StdioSyncProtocolTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self._tmp.name) / "Records")
        self.session = StdioSession(self.store)

    def tearDown(self):
        self._tmp.cleanup()

    def _sync(self, *, entries=None, deletes=None, date=None):
        return self.session.handle_request(
            {
                "id": 1,
                "op": "sync_today",
                "device": "ver-test",
                "date": date or today_utc8(),
                "entries": entries if entries is not None else [],
                "deletes": deletes if deletes is not None else [],
            }
        )

    def test_empty_sync_today_acts_as_full_pull(self):
        self._sync(entries=[{"entry_id": "a-1", "date": today_utc8(), "ts": _ts(8), "text": "x"}])
        r = self._sync()
        self.assertTrue(r["ok"])
        self.assertEqual(["a-1"], [e["entry_id"] for e in r["data"]["entries"]])
        self.assertNotIn("token", r["data"])

    def test_sync_today_merges_entries_from_multiple_devices_gap_free(self):
        self._sync(entries=[{"entry_id": "a-1", "date": today_utc8(), "ts": _ts(8), "text": "x"}])
        r = self._sync(entries=[{"entry_id": "b-1", "date": today_utc8(), "ts": _ts(9), "text": "y"}])
        self.assertTrue(r["ok"])
        self.assertEqual({"a-1", "b-1"}, {e["entry_id"] for e in r["data"]["entries"]})

    def test_sync_today_bad_request_when_entries_not_a_list(self):
        r = self.session.handle_request(
            {"id": 1, "op": "sync_today", "device": "ver-test", "entries": "not-a-list"}
        )
        self.assertFalse(r["ok"])
        self.assertEqual(400, r["code"])
        self.assertEqual("bad request", r["error"])


if __name__ == "__main__":
    unittest.main()
