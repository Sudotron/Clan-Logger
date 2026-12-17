import json
import unittest
import tempfile
from unittest.mock import patch
import miner as m


class Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = tmp.name + "/test.db"
        self.db = m.connect(self.path)
        self.addCleanup(lambda: self.db.close())
        self.t = 1800000000
        self.data = {
            "tag": "#DEMO123",
            "timestamp": self.t - 100,
            "obstacles": [{"data": 8000021, "cnt": 10}, {"data": 8000028, "cnt": 9}],
        }
        self.tag = self.data["tag"]
        tag, stamp, _ = m.stage(self.db, json.dumps(self.data))
        m.sync(self.db, tag, stamp, self.t)
        m.init(self.db, self.t)

    def a(self):
        return m.account(self.db, self.tag)

    def test_sync(self):
        self.assertEqual(json.loads(self.a()["counts"]), [0, 19, 0, 0])
        with self.assertRaises(ValueError):
            m.stage(self.db, json.dumps(self.data))
        self.data["timestamp"] += 1
        self.data["obstacles2"] = [{"data": 8000000, "cnt": 500}]
        self.data["obstacles"][0]["cnt"] += 1
        tag, s, n = m.stage(self.db, json.dumps(self.data))
        self.assertEqual(n, 20)
        m.change(self.db, self.a(), self.t, "zero")
        with self.assertRaises(ValueError):
            m.sync(self.db, tag, s, self.t)
        m.stage(self.db, json.dumps(self.data))
        m.sync(self.db, tag, s, self.t)
        self.assertIn("Total | 0/0/0", m.stats(self.db, tag, self.t))

    def test_restart(self):
        self.db.commit()
        self.db.close()
        self.db = m.connect(self.path)
        t = self.t + 3 * m.STEP + 10
        self.assertEqual(m.tick(self.db, self.a(), t), 3)
        self.assertEqual(m.tick(self.db, self.a(), t), 0)
        self.assertEqual(self.a()["due"], self.t + 4 * m.STEP)
        self.assertIn("Total | 0/0/0 | 0 | 0 | 0 | 2", m.stats(self.db, self.tag, t))
        m.change(self.db, self.a(), t + 1, "zero")
        m.tick(self.db, self.a(), t + m.STEP)
        self.assertIn("0 | 1 | 2", m.stats(self.db, self.tag, t + m.STEP))

    def test_buttons(self):
        self.data["tag"] = "#TEST"
        tag, s, n = m.stage(self.db, json.dumps(self.data))
        m.sync(self.db, tag, s, self.t)
        with patch.object(m, "OWNER", 123, create=True), patch.object(m, "api") as api:
            cb = {
                "id": "1",
                "from": {"id": 123},
                "message": {"chat": {"type": "private", "id": 123}},
                "data": self.tag + " 1 spawn 2",
            }
            for i in range(2):
                m.handle(self.db, {"callback_query": cb}, self.t)
            self.assertEqual(json.loads(self.a()["counts"])[2], 1)
            self.assertEqual(m.account(self.db, tag)["rev"], 1)
            cb["data"] = self.tag + " 2 remove 2 25"
            cb["from"]["id"] = 456
            m.handle(self.db, {"callback_query": cb}, self.t)
            self.assertEqual(self.a()["rev"], 2)
            cb["from"]["id"] = 123
            m.handle(self.db, {"callback_query": cb}, self.t)
            self.assertIn("Total | 0/0/1 | 1 | 25", m.stats(self.db, self.tag, self.t))
            m.change(self.db, self.a(), self.t + 10, "layout")
            self.assertTrue(
                m.chart(self.db, self.a(), self.t + 50).startswith(b"\x89PNG")
            )

    def test_no_manual_sorting(self):
        self.assertNotIn("/split", m.COMMANDS)
        self.assertNotIn("Sort my existing", str(m.menu(dict(self.a(), counts="[0,0,0,19]"))))
        with self.assertRaises(ValueError):
            m.change(self.db, self.a(), self.t, "remove", 2, 25)
        self.assertEqual(json.loads(self.a()["counts"]), [0, 19, 0, 0])

    def test_guided_panel(self):
        with patch.object(m, "OWNER", 123, create=True), patch.object(m, "api") as api:
            msg = {
                "message_id": 10,
                "chat": {"type": "private", "id": 123},
                "from": {"id": 123},
                "text": "/start",
            }
            m.handle(self.db, {"message": msg}, self.t)
            self.assertIn("Something new", str(api.call_args))
            for action in [
                "settings",
                "new",
                "spawn 0",
                "pick",
                "gems 0",
                "remove 0 4",
                "results",
                "chart",
                "photo",
                "zero",
            ]:
                cb = {
                    "from": msg["from"],
                    "message": msg,
                    "id": "1",
                    "data": f"{self.tag} {self.a()['rev']} {action}",
                }
                m.handle(self.db, {"callback_query": cb}, self.t + 60)
            self.assertEqual(json.loads(self.a()["counts"]), [0, 19, 0, 0])
            self.assertIn(
                "Total | 1/0/0 | 1 | 4 | 1", m.stats(self.db, self.tag, self.t + 61)
            )

    def test_inventory(self):
        self.db.execute("INSERT INTO labels VALUES('8000128','Custom label')")
        png = m.inventory(self.db, self.a())
        self.assertEqual(m.Image.open(m.io.BytesIO(png)).size, (1080, 472))

    def test_help_and_clock(self):
        with patch.object(m, "OWNER", 123, create=True), patch.object(m, "api") as api:
            msg = {
                "message_id": 10,
                "chat": {"type": "private", "id": 123},
                "from": {"id": 123},
                "text": "/help",
            }
            m.handle(self.db, {"message": msg}, self.t)
            self.assertIn("Quick guide", str(api.call_args))
            due = self.a()["due"]
            for op in ["clock", "commands", "help", "open"]:
                cb = {
                    "from": msg["from"],
                    "message": msg,
                    "id": "1",
                    "data": f"{self.tag} 1 {op}",
                }
                m.handle(self.db, {"callback_query": cb}, self.t + 20)
                self.assertIn("editMessageText", str(api.call_args))
            self.assertEqual(due, self.a()["due"])

    def test_catalog(self):
        names = json.loads((m.ROOT / "obstacle_names.json").read_text())
        self.assertEqual(names["8000140"], "2026 Clashmas Tree")
        for key in names:
            with m.Image.open(m.ROOT / "artwork" / (key + ".webp")) as image:
                image.load()
        self.assertEqual(
            m.classify({"8000000": 2, "8000140": 1, "8000030": 1, "8999999": 3}),
            [2, 1, 1, 3],
        )

    def test_normal_schedule(self):
        due = self.a()["due"]
        with self.db:
            m.tick(self.db, self.a(), due)
            m.change(self.db, self.a(), due + 60, "spawn", 0)
            self.assertEqual(self.a()["due"], due + m.STEP)
            m.tick(self.db, self.a(), due + m.STEP)
            m.tick(self.db, self.a(), due + 2 * m.STEP)
            self.assertEqual(
                self.db.execute(
                    "SELECT count(*) FROM log WHERE action='miss'"
                ).fetchone()[0],
                1,
            )

    def test_check_and_remove(self):
        with patch.object(m, "OWNER", 123, create=True), patch.object(m, "api") as api:
            msg = {
                "message_id": 10,
                "chat": {"type": "private", "id": 123},
                "from": {"id": 123},
            }

            def tap(op, rev):
                cb = {
                    "from": msg["from"],
                    "message": msg,
                    "id": "1",
                    "data": f"{self.tag} {rev} {op}",
                }
                m.handle(self.db, {"callback_query": cb}, self.t + 20)

            tap("zero", 1)
            self.assertIn(
                m.dt.datetime.fromtimestamp(self.t + m.STEP, m.IST).strftime(
                    "%I:%M %p IST"
                ),
                str(api.call_args),
            )
            tap("toggle", 2)
            tap("zero", 3)
            self.assertIn("paused", str(api.call_args))
            tap("untrack", 4)
            self.assertIsNotNone(self.a())
            tap("erase", 4)
            m.init(self.db, self.t + 50)
            self.assertIsNone(self.a())
            for table in ("log", "pending", "exports"):
                self.assertEqual(
                    self.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0
                )
            for command in ("/start", "/accounts", "/help"):
                m.handle(self.db, {"message": dict(msg, text=command)}, self.t + 50)
            tag, stamp, _ = m.stage(self.db, json.dumps(self.data))
            m.sync(self.db, tag, stamp, self.t + 80)
            tap("erase", 4)
            self.assertIsNotNone(self.a())

    def test_start_lists_commands(self):
        with patch.object(m, "OWNER", 123, create=True), patch.object(m, "api") as api:
            msg = {
                "chat": {"type": "private", "id": 123},
                "from": {"id": 123},
                "text": "/start",
            }
            for count in (1, 2, 0):
                if count == 2:
                    data = dict(self.data, tag="#TEST")
                    tag, stamp, _ = m.stage(self.db, json.dumps(data))
                    m.sync(self.db, tag, stamp, self.t)
                elif count == 0:
                    self.db.execute("DELETE FROM village")
                api.reset_mock()
                m.handle(self.db, {"message": msg}, self.t)
                self.assertEqual(api.call_count, 2)
                for command in (
                    "start",
                    "miner",
                    "accounts",
                    "help",
                    "remove",
                    "label",
                ):
                    self.assertIn("/" + command, api.call_args_list[0].kwargs["text"])
                self.assertIn(
                    {0: "No villages", 1: "Home Village", 2: "My villages"}[count],
                    api.call_args.kwargs["text"],
                )
