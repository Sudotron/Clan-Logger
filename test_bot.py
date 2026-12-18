import unittest, asyncio, coc, time
from unittest.mock import AsyncMock
from datetime import datetime, timezone, timedelta
import main as b


class Tests(unittest.IsolatedAsyncioTestCase):
    async def test_seen_delivery_and_browse(self):
        b.change_level(["10"], [0, 0, 5])
        for i in range(10):
            b.db.execute(
                "INSERT INTO clans(tag,name,level,grade,fetched,reason) VALUES(?,?,10,2,1,'Manual')",
                ("#G" + str(i), "Clan"),
            )
        first = await b.command("/findclan")
        self.assertEqual(len(first.tags), 8)
        b.send.side_effect = RuntimeError()
        with self.assertRaises(RuntimeError):
            await b.deliver_reply("/findclan", first)
        self.assertEqual(len(b.matching(True)), 10)
        b.send.side_effect = None
        await b.deliver_reply("/findclan", first)
        b.db.execute(
            "INSERT INTO clans(tag,name,level,grade,fetched,reason) VALUES('#NEW','Clan',17,0,1,'old')"
        )
        second = await b.command("/next")
        self.assertEqual(len(second.tags), 2)
        self.assertFalse(set(first.tags) & set(second.tags))
        self.assertIn("Search More", str(b.panel_for("/next", second)))
        await b.deliver_reply("/next", second)
        self.assertEqual((await b.command("/prev")).tags, first.tags)
        fresh = await b.command("/findclan")
        self.assertEqual(fresh.tags, ("#NEW",))
        await b.deliver_reply("/findclan", fresh)
        self.assertIn("seen all", await b.command("/findclan"))
        self.assertEqual(len((await b.command("/results")).tags), 8)

    async def test_background_only(self):
        b.api.search_clans.return_value = [self.c]
        await b.scan(6, foreground=False)
        b.api.get_clan.assert_not_awaited()
        await b.process_batch(1)
        b.api.get_clan.assert_awaited_once()

    async def test_progress_backlog(self):
        b.queue("#G" + str(i) for i in range(3308))
        b.db.execute("UPDATE clans SET grade=3,checked=123 WHERE rowid<=100")
        self.assertIn("3,208 queued", b.progress())
        self.assertIn("3.0%", b.progress())

    async def test_seen_survives_restart(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            with unittest.mock.patch.object(b, "db", b.database(d + "/data")):
                b.change_level(["10"], [0, 0, 5])
                await b.inspect_clan("#PYY")
                await b.deliver_reply("/findclan", await b.command("/findclan"))
                b.db.close()
                b.db = b.database(d + "/data")
                self.assertFalse(b.matching(True))
                self.assertEqual(len(b.matching()), 1)
                b.db.close()

    def test_league_formats(self):
        for name, n in [
            ("P.E.K.K.A League 22", 22),
            ("Electro 31 League", 31),
            ("Legend League III", 34),
            ("Legend II", 35),
            ("Legend I", 36),
            ("Unranked League", 0),
        ]:
            self.assertEqual(b.rank(name), n)
        self.assertEqual(b.rank("Clay League V", True), 6)
        self.assertEqual(
            b.entry_ranks(
                {"requiredLeagueTier": {"id": 105000031}, "requiredTrophies": 0}
            )[0],
            31,
        )
        self.assertEqual(
            b.entry_ranks(
                {"requiredLeagueTier": None, "requiredLeague": {"name": "Skeleton 1"}}
            )[0],
            1,
        )

    async def test_no_guessed_rank(self):
        self.c._raw_data = {
            "requiredTrophies": 2500,
            "requiredBuilderBaseTrophies": 2500,
        }
        result = await b.inspect_clan("#PYY")
        self.assertIn("Verify in-game", result)
        self.assertIn("Brass I", result)
        self.assertIn("Legacy Home value 2500", result)
        self.assertNotIn("League ?", result)
        self.assertIsNone(b.entry_ranks({"requiredTrophies": 0})[0])

    async def test_two_entries(self):
        self.c._raw_data = {"requiredBuilderBaseTrophies": 2500}
        b.change_level(["10"], [0, 1, 9])
        result = await b.command("/entry #2R09U9LV\n/entry #929JLGUR")
        self.assertEqual(result.count("Brass I (2500 trophies)"), 2)
        self.assertIn("Below minimum", result)
        self.assertEqual(b.api.get_clan.await_count, 2)
        await b.inspect_clan("#PYY")
        self.assertNotIn("#PYY", b.find([]))
        b.save("builder", 23)
        self.assertIn("2500 trophies", b.find([]))
        self.assertIn("Verify exact", await b.command("/entry #PYY"))

    async def test_simple_home(self):
        self.assertIn("Settings", await b.command("/start"))
        self.assertEqual(len(b.keyboard(b.HOME)["keyboard"]), 3)
        self.assertNotIn("/entry", await b.command("/menu"))
        for text in ["⚙️ Settings", "10", "31", "Clay V", "8"]:
            result = await b.command(text)
        self.assertIn("Saved", result)
        self.assertIn("Clay V", await b.command("🏠 Home"))
        self.assertIn("No active", await b.command("👑 Leadership"))
        self.assertIn("Discovery stats", await b.command("📊 Stats"))

    async def test_cancel_and_inspect(self):
        self.assertIn("player tag", await b.command("➕ Track ID"))
        self.assertEqual(b.panel_for("➕ Track ID", ""), b.CANCEL)
        await b.command("✖ Cancel")
        self.assertFalse(b.state("tag_prompt"))
        self.assertIn("clan tag", await b.command("🔍 Inspect clan"))
        self.assertIn("incomplete", await b.command("bad tag"))
        self.assertIn("#PYY", await b.command("pyy"))
        self.assertFalse(b.state("tag_prompt"))

    async def test_buttons_paging(self):
        b.change_level(["10"], [31, 6, 8])
        for n in range(9):
            b.db.execute(
                "INSERT INTO clans(tag,name,level,grade,fetched,reason) VALUES(?,?,10,2,1,'Manual')",
                ("#Y" + str(n), "A & B"),
            )
        result = await b.command("🔎 Find clans")
        self.assertIn("Next ➡️", str(b.panel_for("🔎 Find clans", result)))
        self.assertIn("Page 2", await b.command("Next ➡️"))
        self.assertEqual(result, await b.command("⬅️ Previous"))
        self.assertIn("A &amp; B", result)

    async def test_filter_button(self):
        b.change_level(["10"], [31, 6, 8])
        await b.command("🏡 Town Hall")
        await b.command("9")
        self.assertEqual(
            (b.state("home"), b.state("builder"), b.state("th")), (31, 6, 9)
        )

    async def test_legends(self):
        self.raw.update(
            requiredTownhallLevel=18,
            requiredBuilderBaseTrophies=500,
            requiredTrophies=0,
            requiredLeagueTier={"id": 105000031, "name": "Electro League 31"},
        )
        self.profile()
        self.c._raw_data = self.raw
        b.change_level(["10"], [31, 6, 18])
        result = await b.command("/entry #PYY")
        for text in (
            "Electro League 31",
            "Clay V (500 trophies)",
            "Town Hall · 18",
            "meets",
        ):
            self.assertIn(text, result)
        await b.inspect_clan("#PYY")
        self.assertIn("#PYY", b.find([]))
        b.save("builder", 5)
        self.assertNotIn("#PYY", b.find([]))

    def test_floors(self):
        for t, name in [
            (0, "None"),
            (100, "Wood IV"),
            (500, "Clay V"),
            (2000, "Brass III"),
            (6200, "Diamond"),
            (None, "Verify in-game"),
            (555, "Clay V"),
            (2500, "Brass I"),
            (2599, "Brass I"),
            (2600, "Iron III"),
        ]:
            self.assertEqual(
                b.label(
                    "builder", b.entry_ranks({"requiredBuilderBaseTrophies": t})[1]
                ),
                name,
            )

    async def test_entry_unknown(self):
        self.c._raw_data = {
            "requiredTrophies": 1200,
            "requiredBuilderBaseTrophies": 500,
            "memberList": [{"name": "hidden"}],
        }
        result = await b.command("/entry #PYY")
        self.assertIn("Clay V (500 trophies)", result)
        self.assertNotIn("hidden", result)
        self.assertIn("League Verify in-game · BB Clay V", await b.inspect_clan("#PYY"))

    async def test_exact_rejection(self):
        self.raw.update(type="inviteOnly", members=23, clanLevel=29)
        self.profile()
        reason = b.grade_profile(self.c)
        self.assertIn("inviteOnly", reason)
        self.assertIn("23/50", reason)
        self.assertNotIn("below", reason)

    async def test_priority(self):
        b.queue(["#Q" + str(i) for i in range(30)])
        b.api.search_clans.return_value = [self.c]
        await b.scan()
        self.assertEqual(b.api.get_clan.await_args_list[0].args[0], "#PYY")

    async def test_sparse(self):
        raw = {
            **self.raw,
            "memberList": [dict(tag="#PQQ", name="P", role="leader", townHallLevel=14)],
            "clanCapital": {"capitalHallLevel": 1},
        }
        with self.assertRaises(KeyError):
            coc.Clan(data=raw, client=None)
        c = b.MinerClan(data=raw, client=None)
        self.assertIsNone(b.grade_profile(c))
        self.assertIsNone(c.required_builder_base_trophies)
        self.assertNotIn("builderBaseTrophies", raw["memberList"][0])
        raw["memberList"][0]["builderBaseTrophies"] = 75
        self.assertEqual(b.MinerClan(data=raw, client=None).members[0].tag, "#PQQ")

    async def test_skip_missing(self):
        b.queue(["#QQQ", "#PYY"])
        b.api.get_clan.side_effect = [KeyError("missingField"), self.c]
        with self.assertLogs(level="WARNING") as logs:
            msg = await b.scan()
        self.assertIn("missingField", str(logs.output))
        self.assertIn("1 deferred", msg)
        self.assertIn("#PYY", b.find([]))
        await b.scan()
        self.assertEqual(b.api.get_clan.await_count, 2)

    async def test_sparse_warlog(self):
        self.raw["isWarLogPublic"] = True
        self.profile()
        b.api.get_war_log.side_effect = KeyError("items")
        with self.assertLogs(level="WARNING"):
            self.assertIn("Incomplete war log", await b.inspect_clan("#PYY"))

    async def test_binding(self):
        from unittest.mock import patch

        m = {
            "chat": {"id": -123, "type": "supergroup"},
            "from": {"id": 10},
            "text": "/setlog@MinerBot",
        }
        with patch.object(b, "owner", 20, create=True), patch.object(
            b, "telegram", new_callable=AsyncMock
        ) as tg:
            await b.group_message(m, "MinerBot")
            tg.assert_not_awaited()
            m["from"]["id"] = 20
            await b.group_message(m, "MinerBot")
            self.assertEqual(b.state("log_group"), -123)
            m["chat"]["id"] = -234
            await b.group_message(m, "MinerBot")
            self.assertEqual(b.state("log_group"), -123)
            await b.command("/stoplogs")
            self.assertEqual(b.state("log_group"), 0)
            self.assertEqual(
                b.db.execute("SELECT count(*) FROM logqueue").fetchone()[0], 0
            )

    async def test_retry_and_redaction(self):
        from unittest.mock import patch

        b.save("log_group", -123)
        with patch.dict(b.os.environ, {"COC_PASSWORD": "secret-demo"}), patch.object(
            b, "telegram", new_callable=AsyncMock
        ) as tg:
            b.event("warning secret-demo")
            tg.side_effect = RuntimeError()
            with self.assertRaises(RuntimeError):
                await b.flush_logs()
            tg.side_effect = None
            await b.flush_logs()
            self.assertNotIn("secret-demo", tg.await_args.kwargs["text"])
            self.assertIn("[hidden]", tg.await_args.kwargs["text"])
            self.assertEqual(tg.await_args.kwargs["chat_id"], -123)
            self.assertEqual(
                b.db.execute("SELECT count(*) FROM logqueue").fetchone()[0], 0
            )

    async def test_scan_logs(self):
        b.save("log_group", -123)
        b.api.search_clans.return_value = [self.c]
        await b.scan()
        lines = " ".join(r[0] for r in b.db.execute("SELECT line FROM logqueue"))
        self.assertIn("Scan started", lines)
        self.assertIn("Private war log", lines)
        self.assertIn("Scan finished", lines)
        self.assertNotIn("#PQQ", lines)

    async def test_reuse(self):
        self.assertIn("/setting", await b.command("/findclan"))
        for cmd in ["/setting", "10", "0", "1", "5"]:
            await b.command(cmd)
        await b.inspect_clan("#PYY")
        for _ in range(2):
            self.assertIn("#PYY", await b.command("/findclan"))
        await b.command("/setting home")
        await b.command("31")
        await b.command("/setting th")
        await b.command("/cancel")
        self.assertEqual(
            [b.minimum(), b.state("home"), b.state("builder"), b.state("th")],
            [10, 31, 1, 5],
        )
        self.assertIn("League 31", await b.command("/findclan"))

    async def test_discovery(self):
        b.api.search_clans.side_effect = [[], [self.c], [self.c], [], [], []]
        for v in ["/setting all", "10", "0", "1", "5", "/findclan"]:
            result = await b.command(v)
        self.assertIn("1 new", result)
        self.assertIn("#PYY", result)
        self.assertEqual(b.api.get_clan.await_count, 1)

    async def test_why(self):
        self.raw.update(requiredBuilderBaseTrophies=200, requiredTownhallLevel=9)
        self.profile()
        await b.inspect_clan("#PYY")
        for v in ["/setting all", "10", "0", "1", "5", "/findclan"]:
            result = await b.command(v)
        self.assertIn("Town Hall needs 9", result)
        self.assertNotIn("BB trophies", await b.command("/why"))

    async def test_invalid_search(self):
        from types import SimpleNamespace

        b.api.search_clans.side_effect = [
            coc.InvalidArgument(400, {"message": "invalid range"}),
            [self.c, SimpleNamespace(type="open", member_count=2, tag="#YYQ")],
        ]
        with self.assertLogs(level="WARNING") as logs:
            result = await b.scan()
        self.assertIn("invalid range", str(logs.output))
        self.assertIn("1 new", result)
        self.assertNotIn("min_members", b.api.search_clans.await_args_list[0].kwargs)
        self.assertEqual(b.api.search_clans.await_args.kwargs["max_members"], 2)

    async def test_rejected_search_processes_queue(self):
        b.locations = []
        b.api.search_locations.side_effect = coc.InvalidArgument("locations")
        b.api.search_clans.side_effect = coc.InvalidArgument("bad search")
        b.api.http.search_clans.side_effect = coc.InvalidArgument("bad fallback")
        b.queue(["#PYY"])
        with self.assertLogs(level="WARNING"):
            result = await b.scan()
        self.assertIn("400", result)
        b.api.get_clan.assert_awaited_once()
        self.assertEqual(b.state("scan"), 0)

    async def test_settings(self):
        from unittest.mock import patch

        with patch.object(b, "telegram", new_callable=AsyncMock) as tg, patch.object(
            b, "owner", 123, create=True
        ):
            b.save("th", 5)
            b.save("home", 0)
            b.save("builder", 0)
            await b.command("/settings")
            button = tg.await_args.kwargs["reply_markup"]["keyboard"][0][0]["text"]
            await b.command(button)
            await b.command("15")
        self.assertEqual(b.minimum(), 15)
        for x in ["0", "-2", "1.5", "1 4", "100"]:
            await b.command("/settings " + x)
            self.assertEqual(b.minimum(), 15)
        b.api.search_clans.return_value = []
        await b.scan()
        self.assertEqual(b.api.search_clans.await_args.kwargs["min_clan_level"], 15)

    async def test_cached_levels(self):
        await b.command("/settings 12")
        await b.inspect_clan("#PYY")
        self.assertIn("#PYY", b.find(["all"]))
        await b.command("/settings 21")
        self.assertNotIn("#PYY", b.find(["all"]))
        await b.inspect_clan("#PYY")
        await b.command("/settings 20")
        self.assertEqual(b.db.execute("SELECT checked FROM clans").fetchone()[0], 0)
        b.api.search_clans.return_value = []
        await b.scan()
        self.assertIn("#PYY", b.find(["all"]))

    async def test_restart(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            with unittest.mock.patch.object(b, "db", b.database(d + "/db")):
                await b.command("/settings 17")
                b.db.close()
                b.db = b.database(d + "/db")
                self.assertEqual(b.minimum(), 17)
                b.db.close()

    async def test_public_log(self):
        self.raw["isWarLogPublic"] = True
        self.profile()
        b.api.get_war_log.return_value = [
            coc.ClanWarLogEntry(
                data=dict(
                    result="win",
                    endTime="20160101T000000.000Z",
                    opponent=dict(tag="#YYY", name="Y"),
                ),
                client=None,
            ),
            coc.ClanWarLogEntry(data=dict(endTime="20190101T000000.000Z"), client=None),
        ]
        self.assertIn("🟢", await b.inspect_clan("#PYY"))
        self.assertEqual(b.db.execute("SELECT count(*) FROM clans").fetchone()[0], 2)

    async def asyncSetUp(self):
        b.db = b.database(":memory:")
        self.addCleanup(b.db.close)
        b.api = AsyncMock()
        b.api.search_clans.return_value = []
        b.send = AsyncMock()
        b.monitor = asyncio.Lock()
        b.lock = asyncio.Lock()
        b.locations = [1]
        self.raw = dict(
            tag="#PYY",
            name="A&B",
            members=1,
            type="open",
            clanLevel=20,
            isWarLogPublic=False,
            memberList=[dict(tag="#PQQ", name="P", role="leader", townHallLevel=14)],
        )
        self.profile()

    def profile(self):
        for m in self.raw["memberList"]:
            m["builderBaseTrophies"] = 0
        self.c = coc.Clan(data=self.raw, client=None)
        b.api.get_clan.return_value = self.c

    def test_bounds(self):
        now = datetime(2026, 12, 18, tzinfo=timezone.utc)
        old = now.replace(year=2021)
        for days, expected in [(1999, 3), (2000, 1), (2999, 1), (3000, 0)]:
            self.assertEqual(b.classify(now - timedelta(days), old, now)[0], expected)
        self.assertEqual(b.classify(None, old, now)[0], 2)
        self.assertEqual(b.classify(None, old + timedelta(days=1), now)[0], 3)

    def test_cwl_optional_boundaries(self):
        now = datetime(2026, 12, 18, tzinfo=timezone.utc)
        for days, expected in [(1999, 3), (2000, 1), (2999, 1), (3000, 0), (3574, 0)]:
            grade, reason = b.classify(now - timedelta(days=days), None, now)
            self.assertEqual(grade, expected)
            if expected < 2:
                self.assertIn("CWL history unverified", reason)
        self.assertEqual(b.classify(None, None, now)[0], 2)
        self.assertEqual(b.classify(now - timedelta(days=3574), now - timedelta(days=1), now)[0], 3)

    def test_cwl_migration(self):
        # Simulate an existing V1.9 database before the first upgraded startup.
        b.db.execute("DELETE FROM state WHERE k='cwl_optional_v2'")
        fixtures = [
            ("#AAA", 2, "TH4 · War 3574d · CWL unknown · Manual verification required", 1),
            ("#BBB", 2, "TH4 · War 2500d · CWL unknown · Manual verification required", 1),
            ("#CCC", 2, "TH4 · Private war log · Manual verification required", 1),
            ("#DDD", 3, "TH4 · War 3574d · CWL 2026-01-01", 0),
            ("#EEE", 2, "TH4 · War unknown · CWL unknown · Manual verification required", 0),
            ("#FFF", 1, "TH4 · War 2800d · CWL 2019-01-01", 1),
        ]
        b.db.executemany("INSERT INTO clans(tag,grade,reason,shown) VALUES(?,?,?,?)", fixtures)
        b.migrate_cwl_rule(b.db)
        actual = [tuple(r) for r in b.db.execute("SELECT grade,shown,war_days FROM clans ORDER BY tag")]
        self.assertEqual(actual, [(0,0,3574),(1,0,2500),(2,1,None),(3,0,3574),(2,0,None),(1,1,2800)])
        b.db.execute("UPDATE clans SET shown=1 WHERE tag='#AAA'")
        b.migrate_cwl_rule(b.db)
        self.assertEqual(b.db.execute("SELECT shown FROM clans WHERE tag='#AAA'").fetchone()[0], 1)

    async def test_regular_war_without_cwl(self):
        self.raw["isWarLogPublic"] = True
        self.profile()
        b.api.get_war_log.return_value = [
            coc.ClanWarLogEntry(data=dict(result="win", endTime="20160101T000000.000Z",
                                         opponent=dict(tag="#YYY", name="Y")), client=None)
        ]
        reply = await b.inspect_clan("#PYY")
        self.assertIn("🟢", reply)
        self.assertIn("CWL history unverified", reply)
        self.assertGreaterEqual(b.db.execute("SELECT war_days FROM clans WHERE tag='#PYY'").fetchone()[0], 3000)
        b.api.get_war_log.return_value = []
        self.assertIn("🔴", await b.inspect_clan("#PYY"))

    async def test_filters(self):
        self.assertIn("Manual", await b.inspect_clan("#PYY"))
        self.raw["memberList"][0]["townHallLevel"] = 15
        self.profile()
        self.assertIn("⛔", await b.inspect_clan("#PYY"))
        b.api.get_war_log.assert_not_awaited()

    async def test_queue(self):
        b.api.search_clans.return_value = [self.c, self.c]
        await b.scan()
        await b.scan()
        b.api.get_clan.assert_awaited_once()
        self.assertIn("1/4", await b.command("/setting all"))
        for x in ["10", "0", "0", "5", "/findclan"]:
            msg = await b.command(x)
        self.assertIn("A&amp;B", msg)
        self.assertEqual(msg.tags, (await b.command("/results")).tags)

    async def test_limits(self):
        self.raw.update(requiredBuilderBaseTrophies=500, requiredTownhallLevel=8)
        self.profile()
        self.c._raw_data = {
            "requiredLeague": {"name": "Electro 31"},
            "requiredBuilderBaseLeague": {"name": "Clay V"},
        }
        await b.inspect_clan("#PYY")
        for bb, bh, th, ok in [
            (30, "Clay V", 8, False),
            (31, "Wood I", 8, False),
            (31, "Clay V", 7, False),
            (31, "Clay V", 8, True),
        ]:
            for v in ["/setting all", "10", str(bb), str(bh), str(th), "/findclan"]:
                msg = await b.command(v)
            self.assertEqual("#PYY" in msg, ok)
        await b.command("/setting all")
        await b.command("25")
        await b.command("/cancel")
        self.assertEqual(b.minimum(), 10)

    async def test_tracking(self):
        now = int(time.time())
        b.db.execute(
            "INSERT INTO targets VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                "#PQQ",
                "P",
                "#PYY",
                "A",
                now - 10 * b.DAY,
                0,
                0,
                "member",
                "#YYY",
                "active",
            ),
        )
        self.raw.update(members=2)
        self.raw["memberList"][0]["role"] = "member"
        self.raw["memberList"].append(dict(tag="#YYY", name="Y", role="leader"))
        self.profile()
        await b.check()
        self.assertIn("Day 10", b.send.await_args.args[0])
        await b.check()
        b.send.assert_awaited_once()
        self.raw["memberList"][0]["role"] = "leader"
        self.raw["memberList"][1]["role"] = "member"
        self.profile()
        await b.check(True)
        self.assertIn("Congratulations", b.send.await_args.args[0])
        self.assertIn("10 days", await b.command("/success") or str(b.send.await_args))


if __name__ == "__main__":
    unittest.main()
