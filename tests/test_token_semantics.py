"""stdio 同步变更令牌语义测试（令牌 = 今天文件 sha256）。

设计基线 §4：变更令牌不筛选数据：
- pull 始终返回「今天」全量；
- push 直接返回今天全量与最新 sha256 令牌；
- entries / deletes 非列表返回 400。
"""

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


class StdioTokenSemanticsTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self._tmp.name) / "Records")
        self.session = StdioSession(self.store, watch_interval=0)

    def tearDown(self):
        self._tmp.cleanup()

    def _push(self, entry):
        return self.session.handle_request(
            {"id": 1, "op": "push", "device": "ver-test", "entries": [entry]}
        )

    def test_pull_always_returns_full_today(self):
        self._push({"entry_id": "a-1", "date": today_utc8(), "ts": _ts(8), "text": "x"})
        r1 = self.session.handle_request({"id": 2, "op": "pull", "device": "ver-test"})
        self.assertTrue(r1["ok"])
        self.assertEqual(["a-1"], [e["entry_id"] for e in r1["data"]["entries"]])
        self.assertEqual(self.store.today_state()["token"], r1["data"]["token"])
        self.assertEqual(64, len(r1["data"]["token"]))

    def test_push_returns_full_gap_free_today_state(self):
        self._push({"entry_id": "a-1", "date": today_utc8(), "ts": _ts(8), "text": "x"})
        r = self._push({"entry_id": "b-1", "date": today_utc8(), "ts": _ts(9), "text": "y"})
        self.assertTrue(r["ok"])
        appeared = {e["entry_id"] for e in r["data"]["entries"]}
        self.assertEqual({"a-1", "b-1"}, appeared)

    def test_push_bad_request_when_entries_not_a_list(self):
        r = self.session.handle_request(
            {"id": 1, "op": "push", "device": "ver-test", "entries": "not-a-list"}
        )
        self.assertFalse(r["ok"])
        self.assertEqual(400, r["code"])
        self.assertEqual("bad request", r["error"])


if __name__ == "__main__":
    unittest.main()
