import unittest

from dirtbot.connection import split_message
from dirtbot.irc import IRCError, Line, irc_lower, mask_match


class LineTests(unittest.TestCase):
    def test_privmsg(self):
        line = Line(":nick!user@host.example PRIVMSG #chan :hello there :)")
        self.assertEqual(line.command, "privmsg")
        self.assertEqual((line.nick, line.user, line.host), ("nick", "user", "host.example"))
        self.assertEqual(line.prefix, "nick!user@host.example")
        self.assertEqual(line.params, ["#chan", "hello there :)"])
        self.assertEqual(line.channel, "#chan")
        self.assertEqual(line.text, "hello there :)")

    def test_private_message_has_no_channel(self):
        line = Line(":nick!u@h PRIVMSG dirtbot :hi")
        self.assertEqual(line.channel, "")
        self.assertEqual(line.target, "dirtbot")

    def test_ping_and_numerics(self):
        self.assertEqual(Line("PING :abc123").text, "abc123")
        line = Line(":irc.test 001 dirtbot :Welcome")
        self.assertEqual((line.command, line.nick, line.params), ("001", "irc.test", ["dirtbot", "Welcome"]))

    def test_tags_and_action(self):
        line = Line("@time=2020-01-01T00:00:00Z;msgid=x :n!u@h PRIVMSG #c :\x01ACTION waves\x01")
        self.assertEqual(line.tags["time"], "2020-01-01T00:00:00Z")
        self.assertEqual(line.action, "waves")

    def test_empty(self):
        with self.assertRaises(IRCError):
            Line("")

    def test_case_mapping_and_masks(self):
        self.assertEqual(irc_lower("Foo[]\\~"), "foo{}|^")
        self.assertTrue(mask_match("*!*@*.example.com", "Nick!user@a.example.com"))
        self.assertTrue(mask_match("ni[k]!*@*", "NI{K}!u@h"))
        self.assertFalse(mask_match("*!*@example.com", "n!u@evil.com"))
        self.assertFalse(mask_match("nick!*@*", "nickname!u@h"))

    def test_split_message(self):
        chunks = list(split_message("word " * 100, 50))
        self.assertTrue(all(len(c.encode()) <= 50 for c in chunks))
        self.assertEqual(" ".join(chunks).split(), ["word"] * 100)
        chunks = list(split_message("é" * 100, 15))   # never split a character
        self.assertEqual("".join(chunks), "é" * 100)
        self.assertEqual(list(split_message("a\nb", 50)), ["a", "b"])


if __name__ == "__main__":
    unittest.main()
