"""
End-to-end tests: run the bot against a fake IRC server.
"""
import asyncio
import os
import shutil
import ssl
import subprocess
import sys
import tempfile
import unittest

from dirtbot import scripts as scripts_module
from dirtbot.bot import DirtBot
from dirtbot.config import DEFAULTS
from dirtbot.scripts import Context

from .fakeirc import FakeIRCServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ADMIN = "admin!admin@trusted.example"
USER = "alice!alice@somewhere.example"

RSS = """<?xml version="1.0"?>
<rss version="2.0"><channel><title>HN</title>
<item><title>First story</title><link>https://example.com/1</link>
<comments>https://news.ycombinator.com/item?id=1</comments></item>
<item><title>Second
  story</title><link>https://example.com/2</link>
<comments>https://news.ycombinator.com/item?id=2</comments></item>
</channel></rss>"""


class BotTestCase(unittest.IsolatedAsyncioTestCase):
    server_ssl = None
    server_options = {}
    flood_lines = 3
    flood_seconds = 0.05    # fast, so the other tests don't crawl

    async def asyncSetUp(self):
        self.tmp = tempfile.mkdtemp()
        self.scripts_dir = os.path.join(self.tmp, "scripts")
        shutil.copytree(os.path.join(ROOT, "scripts"), self.scripts_dir)
        feed = os.path.join(self.tmp, "rss.xml")
        with open(feed, "w") as f:
            f.write(RSS)

        self.server = await FakeIRCServer(ssl=self.server_ssl).start()
        self.config = dict(DEFAULTS)
        self.config.update({
            "scripts": self.scripts_dir,
            "database": os.path.join(self.tmp, "test.db"),
            "admins": ["*!*@trusted.example"],
            "script_max_errors": 3,
            "flood_lines": self.flood_lines,
            "flood_seconds": self.flood_seconds,
            "servers": [dict(host="127.0.0.1", port=self.server.port, name="testnet",
                             channels=["#test"], **self.server_options)],
            "script_config": {"hn": {"feed": "file://" + feed}},
        })
        self._watch_interval = scripts_module.WATCH_INTERVAL
        scripts_module.WATCH_INTERVAL = 0.1
        self.bot = DirtBot(self.config)
        self.bot_task = asyncio.create_task(self.bot.run())
        await self.server.welcome()
        await self.server.expect("JOIN #test")
        self.server.send(":dirtbot!bot@host JOIN #test")
        await asyncio.sleep(0.05)

    async def asyncTearDown(self):
        if not self.bot_task.done():
            self.bot.stop()
            await asyncio.wait_for(self.bot_task, 10)
        await self.server.close()
        scripts_module.WATCH_INTERVAL = self._watch_interval
        shutil.rmtree(self.tmp)

    def say(self, text, who=USER, to="#test"):
        self.server.send(":%s PRIVMSG %s :%s" % (who, to, text))

    async def reply(self, to="#test"):
        line = await self.server.expect("PRIVMSG %s :" % to)
        return line.split(" :", 1)[1]


class ConnectionTests(BotTestCase):
    async def test_pong_echoes_token(self):
        self.server.send("PING :token-123")
        self.assertEqual(await self.server.expect("PONG"), "PONG :token-123")

    async def test_line_split_across_packets(self):
        self.server.send_raw(b":alice!a@h PRIVMSG #test :!ka")
        await asyncio.sleep(0.05)
        self.server.send_raw(b"rma nothing\r\n")
        self.assertEqual(await self.reply(), "nothing has karma of 0.")

    async def test_nick_in_use_before_registration(self):
        conn = self.bot.connections["testnet"]
        conn.registered = False
        self.server.send(":irc.test 433 * dirtbot :Nickname is already in use")
        self.assertEqual(await self.server.expect("NICK"), "NICK dirtbot_")

    async def test_send_strips_newlines(self):
        self.bot.connections["testnet"].msg("#test", "one\r\nQUIT :injected")
        self.assertEqual(await self.reply(), "one")
        self.assertEqual(await self.reply(), "QUIT :injected")

    async def test_clean_shutdown_sends_quit(self):
        self.bot.stop()
        self.assertEqual(await self.server.expect("QUIT"), "QUIT :Leaving")
        await asyncio.wait_for(self.bot_task, 10)


class FloodTests(BotTestCase):
    flood_seconds = 2.5     # the real default

    async def times_of(self, count, prefix="PRIVMSG"):
        loop = asyncio.get_running_loop()
        times = []
        for _ in range(count):
            await self.server.expect(prefix, timeout=10)
            times.append(loop.time())
        return times

    async def test_three_lines_per_window(self):
        conn = self.bot.connections["testnet"]
        loop = asyncio.get_running_loop()
        # Registration, JOIN, MODE and WHO used up the window: wait for it to clear.
        await self.server.expect("WHO #test", timeout=10)
        await asyncio.sleep(conn._sent[-1] + 2.6 - loop.time())
        start = loop.time()
        for i in range(7):
            conn.msg("#test", "line %d" % i)
        times = [t - start for t in await self.times_of(7)]
        self.assertTrue(all(t < 0.5 for t in times[:3]), times)
        self.assertTrue(all(2.4 < t < 3.0 for t in times[3:6]), times)
        self.assertTrue(4.9 < times[6] < 5.5, times)
        # No 3-line window ever holds a 4th line.
        for a, b in zip(times, times[3:]):
            self.assertGreaterEqual(b - a, 2.45)

    async def test_pong_jumps_the_queue(self):
        conn = self.bot.connections["testnet"]
        for i in range(9):
            conn.msg("#test", "line %d" % i)
        # Wait until the window is full and lines are queued behind it.
        await self.server.expect("PRIVMSG #test :line 0", timeout=10)
        await asyncio.sleep(0.2)
        self.assertGreater(len(conn._queue), 3)
        while not self.server.received.empty():     # lines sent before the PING
            self.server.received.get_nowait()
        self.server.send("PING :urgent")
        line = await self.server.expect(lambda l: l.startswith(("PONG", "PRIVMSG")), timeout=10)
        self.assertEqual(line, "PONG :urgent")

    async def test_quit_is_not_held_up(self):
        conn = self.bot.connections["testnet"]
        for i in range(30):
            conn.msg("#test", "line %d" % i)
        self.bot.stop()
        self.assertEqual(await self.server.expect("QUIT", timeout=2), "QUIT :Leaving")
        await asyncio.wait_for(self.bot_task, 10)


class TrackingTests(BotTestCase):
    async def setup_channel(self):
        self.conn = self.bot.connections["testnet"]
        self.server.send(":irc.test 005 dirtbot PREFIX=(qaohv)~&@%+ CHANMODES=beI,k,l,imnst :are supported")
        self.server.send(":irc.test 353 dirtbot = #test :dirtbot ~boss @alice %helper +bob carol!c@carol.host")
        self.server.send(":irc.test 366 dirtbot #test :End of /NAMES list.")
        self.server.send(":irc.test 352 dirtbot #test al alice.host irc.test alice G :0 Alice Real")
        self.server.send(":irc.test 324 dirtbot #test +ntlk 50 sekrit")
        self.server.send(":irc.test 332 dirtbot #test :The topic")
        self.server.send(":irc.test 333 dirtbot #test boss!b@h 1700000000")
        await asyncio.sleep(0.1)
        return self.conn.get_channel("#TEST")

    async def test_names_who_modes_topic(self):
        await self.server.expect("MODE #test")
        await self.server.expect("WHO #test")
        channel = await self.setup_channel()
        self.assertEqual(channel.nicks, ["alice", "bob", "boss", "carol", "dirtbot", "helper"])
        self.assertTrue(channel.is_op("boss") and channel.is_op("ALICE"))
        self.assertTrue(channel.is_halfop("helper") and not channel.is_op("helper"))
        self.assertTrue(channel.is_voiced("bob") and not channel.is_op("bob"))
        self.assertEqual(channel.modes, {"n": True, "t": True, "l": "50", "k": "sekrit"})
        self.assertEqual((channel.topic, channel.topic_by, channel.topic_time),
                         ("The topic", "boss!b@h", 1700000000))
        alice = self.conn.get_user("alice")
        self.assertEqual((alice.hostmask, alice.realname, alice.away),
                         ("alice!al@alice.host", "Alice Real", True))
        self.assertEqual(self.conn.get_user("carol").hostmask, "carol!c@carol.host")

    async def test_joins_parts_quits_nicks_kicks_modes(self):
        channel = await self.setup_channel()
        self.server.send(":dave!d@dave.host JOIN #test")
        self.server.send(":boss!b@h MODE #test +o-o+v+b-l dave alice bob *!*@spam")
        self.server.send(":bob!b@h NICK robert")
        self.server.send(":carol!c@carol.host PART #test :bye")
        self.server.send(":boss!b@h KICK #test helper :out")
        self.server.send(":dave!d@dave.host QUIT :gone")
        self.server.send(":boss!b@h TOPIC #test :New topic")
        await asyncio.sleep(0.1)
        self.assertEqual(channel.nicks, ["alice", "boss", "dirtbot", "robert"])
        self.assertFalse(channel.is_op("alice"))
        self.assertTrue(channel.is_voiced("robert"))
        self.assertNotIn("l", channel.modes)
        self.assertEqual((channel.topic, channel.topic_by), ("New topic", "boss!b@h"))
        for gone in ("carol", "helper", "dave", "bob"):
            self.assertIsNone(self.conn.get_user(gone), gone)
        self.assertEqual(self.conn.get_user("robert").channels, {"#test"})

    async def test_own_nick_change_and_part(self):
        channel = await self.setup_channel()
        self.server.send(":dirtbot!bot@host NICK newbot")
        await asyncio.sleep(0.05)
        self.assertEqual(self.conn.nick, "newbot")
        self.assertIn("newbot", channel)
        self.server.send(":newbot!bot@host PART #test")
        await asyncio.sleep(0.05)
        self.assertEqual(self.conn.channels, {})
        self.assertEqual(self.conn.users, {})     # nobody left in a shared channel

    async def test_context_channel_and_user(self):
        await self.setup_channel()
        script = self.bot.scripts["karma"]
        from dirtbot.irc import Line
        ctx = Context(self.bot, script, self.conn, Line(":alice!al@alice.host PRIVMSG #test :hi"))
        self.assertEqual(ctx.channel.name, "#test")
        self.assertEqual(ctx.user.realname, "Alice Real")


class RejoinTests(BotTestCase):
    async def test_rejoins_after_kick_with_backoff(self):
        conn = self.bot.connections["testnet"]
        conn.rejoin_delay = 0.2
        loop = asyncio.get_running_loop()
        for expected in (0.2, 0.4, 0.8):
            start = loop.time()
            self.server.send(":op!o@h KICK #test dirtbot :bye")
            await self.server.expect("JOIN #test")
            self.assertAlmostEqual(loop.time() - start, expected, delta=0.15)
            self.server.send(":dirtbot!bot@host JOIN #test")
            await asyncio.sleep(0.05)
        self.assertIn("#test", conn.channels)

    async def test_rejoin_uses_channel_key(self):
        conn = self.bot.connections["testnet"]
        conn.rejoin_delay = 0.1
        conn.join("#locked", "hunter2")
        await self.server.expect("JOIN #locked")
        self.server.send(":dirtbot!bot@host JOIN #locked")
        await asyncio.sleep(0.05)
        self.server.send(":op!o@h KICK #locked dirtbot :bye")
        self.assertEqual(await self.server.expect("JOIN #locked"), "JOIN #locked hunter2")

    async def test_no_rejoin_when_disabled(self):
        conn = self.bot.connections["testnet"]
        conn.rejoin_on_kick = False
        self.server.send(":op!o@h KICK #test dirtbot :bye")
        with self.assertRaises(asyncio.TimeoutError):
            await self.server.expect("JOIN", timeout=0.5)


class StatsTests(BotTestCase):
    async def test_stats(self):
        lines = ["The council voted on Tuesday to approve a new budget for the city's "
                 "public transport network, which has struggled with delays.",
                 "Officials said the changes would take effect next spring!",
                 "Is that right?",
                 "\x01ACTION reads https://example.com/news\x01",
                 "THIS IS SHOUTING"] * 4
        for text in lines:
            self.say(text)
        await asyncio.sleep(0.2)
        self.server.send(":irc.test 353 dirtbot = #test :dirtbot @alice")
        await asyncio.sleep(0.05)
        self.say("!stats alice", who="bob!b@h")
        first = await self.reply()
        self.assertTrue(first.startswith("alice: 20 lines and 148 words since "), first)
        self.assertIn("20% questions, 20% exclamations, 20% shouting, 4 actions, 4 links.", first)
        self.assertIn("mostly in #test", first)
        self.assertTrue(first.endswith("Here now as op."), first)
        self.assertRegex(await self.reply(),
                         r"^Reading level: Flesch-Kincaid grade \d+\.\d, reading ease \d+ \(\w[\w ]*\)\.$")

    async def test_stats_not_enough_text_and_unknown(self):
        self.say("hi there")
        await asyncio.sleep(0.1)
        self.say("!stats")
        self.assertIn("alice: 1 lines and 2 words", await self.reply())
        self.assertEqual(await self.reply(), "Reading level: not enough text yet (2 of 100 words).")
        self.say("!stats nobody")
        self.assertEqual(await self.reply(), "No stats for nobody yet.")


class TLSTests(BotTestCase):
    server_options = {"ssl": True, "ssl_verify": False}

    @classmethod
    def setUpClass(cls):
        cls.certdir = tempfile.mkdtemp()
        cert = os.path.join(cls.certdir, "cert.pem")
        key = os.path.join(cls.certdir, "key.pem")
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
             "-subj", "/CN=127.0.0.1", "-keyout", key, "-out", cert],
            check=True, capture_output=True)
        cls.server_ssl = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        cls.server_ssl.load_cert_chain(cert, key)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.certdir)

    async def test_tls_connection_works(self):
        conn = self.bot.connections["testnet"]
        self.assertIsNotNone(conn.writer.get_extra_info("ssl_object"))
        self.say("!karma tls")
        self.assertEqual(await self.reply(), "tls has karma of 0.")


class CommandTests(BotTestCase):
    async def test_help_hides_admin_commands(self):
        self.say("!help")
        text = await self.reply()
        self.assertIn("!seen", text)
        self.assertIn("!karma", text)
        self.assertNotIn("!run", text)
        self.say("!help", who=ADMIN)
        self.assertIn("!run", await self.reply())

    async def test_help_for_one_command(self):
        self.say("!help seen")
        self.assertIn("last active", await self.reply())

    async def test_addressed_and_private_commands(self):
        self.say("dirtbot: karma x")
        self.assertEqual(await self.reply(), "x has karma of 0.")
        self.say("karma y", to="dirtbot")
        self.assertEqual(await self.reply("alice"), "y has karma of 0.")

    async def test_run_needs_admin(self):
        self.say("!run echo hi")
        self.assertEqual(await self.server.expect("NOTICE"), "NOTICE alice :Permission denied.")
        # A nick on its own isn't enough: admins are matched by hostmask.
        self.say("!run echo hi", who="admin!admin@elsewhere.example")
        self.assertEqual(await self.server.expect("NOTICE"), "NOTICE admin :Permission denied.")

    async def test_run_as_admin(self):
        self.say("!run echo hello world", who=ADMIN)
        self.assertEqual(await self.reply(), "hello world")

    async def test_disabled_command_ignored_even_for_admins(self):
        self.bot.scripts.disabled_commands = {"run"}
        self.say("!run echo hi", who=ADMIN)
        self.say("!help", who=ADMIN)
        text = await self.reply()       # the first reply is !help's, not !run's
        self.assertTrue(text.startswith("Commands:"), text)
        self.assertNotIn("!run", text)

    async def test_run_replies_privately_to_private_command(self):
        self.say("run echo hi", who=ADMIN, to="dirtbot")
        self.assertEqual(await self.reply("admin"), "hi")


class KarmaTests(BotTestCase):
    async def test_karma(self):
        self.say("python++ python++ (free software)++ rust--")
        await asyncio.sleep(0.1)
        self.say("python++")
        await asyncio.sleep(0.1)
        self.say("!karma python")
        self.assertEqual(await self.reply(), "python has karma of 2.")
        self.say("!karma free software")
        self.assertEqual(await self.reply(), "free software has karma of 1.")
        self.say("!karma")
        self.assertEqual(await self.reply(), "Best: python (2), free software (1)")
        self.assertEqual(await self.reply(), "Worst: rust (-1)")

    async def test_no_self_karma(self):
        self.say("Alice++")
        self.assertEqual(await self.reply(), "alice: no self-karma.")

    async def test_ignores_non_karma(self):
        self.say("a -- b, x++y, ++")
        await asyncio.sleep(0.1)
        self.say("!karma")
        self.assertEqual(await self.reply(), "Nobody has any karma yet.")


class SeenTests(BotTestCase):
    async def test_seen(self):
        self.say("hello everyone")
        await asyncio.sleep(0.1)
        self.say("!seen ALICE", who="bob!b@h")
        text = await self.reply()
        self.assertRegex(text, r'^alice was last seen \d+s ago, in #test saying "hello everyone"\.$')

    async def test_seen_events(self):
        self.server.send(":carol!c@h PART #test :bye")
        self.server.send(":dave!d@h NICK dave2")
        await asyncio.sleep(0.1)
        self.say("!seen carol")
        self.assertIn("leaving #test (bye)", await self.reply())
        self.say("!seen dave")
        self.assertIn("changing nick to dave2", await self.reply())
        self.say("!seen nobody")
        self.assertEqual(await self.reply(), "I haven't seen nobody.")

    async def test_private_messages_not_recorded(self):
        self.say("secret", to="dirtbot", who="eve!e@h")
        await asyncio.sleep(0.1)
        self.say("!seen eve")
        self.assertEqual(await self.reply(), "I haven't seen eve.")


class HNTests(BotTestCase):
    async def test_hourly_cron_registered(self):
        crons = self.bot.scripts["hn"].crons
        self.assertEqual([c.spec for c in crons], ["0 * * * *"])

    async def test_posts_each_story_once(self):
        script = self.bot.scripts["hn"]
        ctx = Context(self.bot, script)
        await script.module.post_next(ctx)
        self.assertEqual(await self.reply(), "[HN] First story - https://example.com/1"
                         " (comments: https://news.ycombinator.com/item?id=1)")
        await script.module.post_next(ctx)
        self.assertIn("[HN] Second story - https://example.com/2", await self.reply())
        await script.module.post_next(ctx)      # nothing new: says nothing
        self.say("!hn")
        self.assertIn("First story", await self.reply())


class LLMTests(BotTestCase):
    def fake_chat(self, answer="hello\nthere \x01ACTION"):
        self.calls = []
        def chat(url, payload, timeout):
            self.calls.append((url, payload, timeout))
            if isinstance(answer, Exception):
                raise answer
            return answer
        self.bot.scripts["llm"].module._chat = chat

    async def test_context_prompt_and_reply(self):
        import time
        self.fake_chat()
        self.say("first line")
        self.say("\x01ACTION waves\x01", who="bob!b@h")
        self.say("!karma x")                    # commands aren't conversation
        await self.reply()
        self.say("!llm what is up", who=ADMIN)
        self.assertEqual(await self.reply(), "admin: hello there ACTION")
        (url, payload, timeout), = self.calls
        self.assertEqual(payload["model"], "ministral-3-abl")
        self.assertFalse(payload["stream"])
        system, user = payload["messages"]
        self.assertIn("The date is %s." % time.strftime("%d-%m-%Y"), system["content"])
        self.assertEqual(user["content"], "what is up")
        self.assertIn("\n<alice> first line\n<*> bob waves\n\nThe user's nick is admin.",
                      system["content"])
        self.assertNotIn("karma", system["content"])
        # Its own answer joins the context for next time.
        self.say("!llm again", who=ADMIN)
        await self.reply()
        self.assertTrue(self.calls[1][1]["messages"][0]["content"]
                        .count("<dirtbot> admin: hello there ACTION") == 1)

    async def test_history_keeps_100_lines(self):
        self.fake_chat("ok")
        for i in range(120):
            self.say("line %d" % i)
        await asyncio.sleep(0.3)
        self.say("!llm hi", who=ADMIN)
        await self.reply()
        lines = [l for l in self.calls[0][1]["messages"][0]["content"].split("\n")
                 if l.startswith("<alice>")]
        self.assertEqual(lines[0], "<alice> line 20")
        self.assertEqual(lines[-1], "<alice> line 119")
        self.assertEqual(len(lines), 100)

    async def test_reply_is_one_line(self):
        self.fake_chat("word " * 300)
        self.say("!llm go on", who=ADMIN)
        reply = await self.reply()
        self.assertTrue(reply.startswith("admin: word word") and reply.endswith("word..."), reply)
        self.assertLess(len(reply.encode()), 510 - 100 - len("#test"))
        with self.assertRaises(asyncio.TimeoutError):   # and nothing after it
            await self.server.expect("PRIVMSG #test :", timeout=0.5)

    async def test_markdown_becomes_plain_text(self):
        strip = self.bot.scripts["llm"].module.strip_markdown
        cases = {
            "TCP uses **reliable** and __fast__ links": "TCP uses reliable and fast links",
            "an *italic* and _italic_ word": "an italic and italic word",
            "keep snake_case, 2*3*4 and a * b": "keep snake_case, 2*3*4 and a * b",
            "use `s[::-1]` here": "use s[::-1] here",
            "# Title\nbody": "Title.\nbody",
            "- one\n* two\n+ three": "one.\ntwo.\nthree.",
            "1. first\n2. second": "1. first\n2. second",
            "```python\nx = 1\nprint(x)\n```": "x = 1\nprint(x)",
            "> quoted ~~gone~~": "quoted gone",
            "see [docs](https://e.com/a) and ![pic](https://e.com/p.png)":
                "see docs (https://e.com/a) and https://e.com/p.png",
            "Planet | Moons\n--- | ---\nMars | 2": "Planet, Moons.\nMars, 2.",
            "a\n\n---\n\nb": "a\nb",
        }
        for source, expected in cases.items():
            self.assertEqual(strip(source), expected, source)
        self.fake_chat("Python is **great**:\n```python\nprint(1)\n```\n- fast\n- easy")
        self.say("!llm hi", who=ADMIN)
        self.assertEqual(await self.reply(), "admin: Python is great: print(1) fast. easy.")
        self.assertIn("no markdown", self.calls[0][1]["messages"][0]["content"].lower())

    async def test_echoed_log_format_is_stripped(self):
        self.fake_chat("<bopqod> admin: Pretty good.")
        self.say("!llm hi", who=ADMIN)
        self.assertEqual(await self.reply(), "admin: Pretty good.")

    async def test_llm_needs_admin(self):
        self.fake_chat()
        self.say("!llm hi")
        self.assertEqual(await self.server.expect("NOTICE"), "NOTICE alice :Permission denied.")
        self.assertEqual(self.calls, [])

    async def test_llm_errors_are_reported(self):
        self.fake_chat(OSError("down"))
        self.say("!llm hi", who=ADMIN)
        self.assertEqual(await self.reply(), "LLM unavailable (OSError).")
        self.say("!llm", who=ADMIN)
        self.assertEqual(await self.reply(), "Usage: !llm <prompt>")


class ScriptSystemTests(BotTestCase):
    def write_script(self, name, source):
        path = os.path.join(self.scripts_dir, name + ".py")
        with open(path, "w") as f:
            f.write(source)
        # Make sure the mtime changes even within the same second.
        st = os.stat(path)
        os.utime(path, (st.st_atime, st.st_mtime + 1 + len(source) % 7))

    async def wait_for(self, condition, timeout=3):
        for _ in range(int(timeout / 0.05)):
            if condition():
                return
            await asyncio.sleep(0.05)
        self.fail("condition never became true")

    async def test_new_and_changed_scripts_load_automatically(self):
        self.write_script("hello", 'from dirtbot import command\n'
                          '@command("hello")\ndef hello(ctx): ctx.reply("hi 1")\n')
        await self.wait_for(lambda: "hello" in self.bot.scripts)
        self.say("!hello")
        self.assertEqual(await self.reply(), "hi 1")

        self.write_script("hello", 'from dirtbot import command\n'
                          '@command("hello")\ndef hello(ctx): ctx.reply("hi 2!")\n')
        await asyncio.sleep(0.4)
        self.say("!hello")
        self.assertEqual(await self.reply(), "hi 2!")

        os.remove(os.path.join(self.scripts_dir, "hello.py"))
        await self.wait_for(lambda: "hello" not in self.bot.scripts)

    async def test_broken_script_keeps_old_version(self):
        self.write_script("hello", 'from dirtbot import command\n'
                          '@command("hello")\ndef hello(ctx): ctx.reply("works")\n')
        await self.wait_for(lambda: "hello" in self.bot.scripts)
        self.write_script("hello", "this is not python")
        await asyncio.sleep(0.4)
        self.say("!hello")
        self.assertEqual(await self.reply(), "works")

    async def test_failing_script_is_disabled_and_others_still_work(self):
        self.write_script("broken", 'from dirtbot import on\n'
                          '@on("privmsg")\ndef boom(ctx): raise RuntimeError("boom")\n')
        await self.wait_for(lambda: "broken" in self.bot.scripts)
        with self.assertLogs("dirtbot.scripts.broken", "ERROR"):
            for i in range(3):
                self.say("!karma thing%d" % i)
                self.assertEqual(await self.reply(), "thing%d has karma of 0." % i)
        self.assertTrue(self.bot.scripts["broken"].disabled)
        self.say("!reload broken", who=ADMIN)
        self.assertEqual(await self.reply(), "Reloaded broken.")
        self.assertFalse(self.bot.scripts["broken"].disabled)

    async def test_slow_handler_times_out(self):
        self.bot.scripts.timeout = 0.2
        self.write_script("slow", 'import asyncio\nfrom dirtbot import command\n'
                          '@command("slow")\nasync def slow(ctx): await asyncio.sleep(10)\n')
        await self.wait_for(lambda: "slow" in self.bot.scripts)
        with self.assertLogs("dirtbot.scripts.slow", "ERROR") as logs:
            self.say("!slow")
            await asyncio.sleep(0.5)
        self.assertIn("timed out", logs.output[0])

    async def test_unload_and_load_commands(self):
        self.say("!unload karma", who=ADMIN)
        self.assertEqual(await self.reply(), "Unloaded karma.")
        await asyncio.sleep(0.3)        # the watcher mustn't bring it back
        self.assertNotIn("karma", self.bot.scripts)
        self.say("!scripts", who=ADMIN)
        self.assertNotIn("karma", await self.reply())
        self.assertEqual(await self.reply(), "Not loaded: karma")
        self.say("!load karma", who=ADMIN)
        self.assertEqual(await self.reply(), "Loaded karma.")
        self.say("!load ../etc/passwd", who=ADMIN)
        self.assertEqual(await self.reply(), "Invalid script name.")

    async def test_store_persists_across_reload(self):
        self.say("persist++")
        await asyncio.sleep(0.1)
        self.say("!reload", who=ADMIN)
        self.assertEqual(await self.reply(), "Reloaded all scripts.")
        self.say("!karma persist")
        self.assertEqual(await self.reply(), "persist has karma of 1.")


class SignalTests(unittest.IsolatedAsyncioTestCase):
    async def test_sigterm_quits_cleanly(self):
        server = await FakeIRCServer().start()
        tmp = tempfile.mkdtemp()
        try:
            config = os.path.join(tmp, "config.json")
            with open(config, "w") as f:
                f.write('{"scripts": "%s", "database": "%s/t.db", "servers": '
                        '[{"host": "127.0.0.1", "port": %d}]}'
                        % (os.path.join(ROOT, "scripts"), tmp, server.port))
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "dirtbot", config, cwd=ROOT,
                stderr=asyncio.subprocess.PIPE)
            await server.welcome()
            await asyncio.sleep(0.3)
            proc.terminate()
            self.assertEqual(await server.expect("QUIT"), "QUIT :Leaving")
            _, stderr = await asyncio.wait_for(proc.communicate(), 10)
            self.assertEqual(proc.returncode, 0, stderr.decode())
            self.assertIn("Received SIGTERM", stderr.decode())
        finally:
            await server.close()
            shutil.rmtree(tmp)


if __name__ == "__main__":
    unittest.main()
