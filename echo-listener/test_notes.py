#!/usr/bin/env python3
"""Tests for echo_notes. Run: python3 test_notes.py"""
import json
import multiprocessing
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import echo_notes as n
import voice_commands


class Match(unittest.TestCase):
    def test_add(self):
        for said, want in (("Leave a note, dog already fed.", "Dog already fed"),
                           ("leave a note that the dog is fed", "The dog is fed"),
                           ("Make a note: call the plumber", "Call the plumber"),
                           ("Take a note turn off the TV", "Turn off the TV"),
                           ("Hey Jarvis, leave us a note saying back at six", "Back at six"),
                           ("leave a note", "")):
            self.assertEqual(n.match(said), ("add", {"text": want}), said)

    def test_read_and_clear(self):
        for said in ("Read the notes.", "read my note", "Any notes?", "What are the notes?", "do we have any notes"):
            self.assertEqual(n.match(said)[0], "read", said)
        for said in ("Clear the notes.", "delete all the notes", "remove my note"):
            self.assertEqual(n.match(said)[0], "clear", said)

    def test_other_speech_is_left_alone(self):
        for said in ("turn on the TV", "add milk to the shopping list", "remind me to call mom at 5",
                     "what is a musical note", "play note to self on spotify", "clear the shopping list"):
            self.assertEqual(n.match(said), (None, None), said)

    def test_listener_command_table_does_not_take_note_phrases(self):
        for said in ("Leave a note, dog already fed.", "read the notes", "clear the notes",
                     "leave a note stop the timer"):
            self.assertIsNone(voice_commands.match(said)[0], said)


class Store(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.addCleanup(self.d.cleanup)
        self.p = os.path.join(self.d.name, "sub", "notes.json")
        self.t = 1000.0

    def say(self, intent, **a):
        self.t += 1
        return n.handle(intent, a, path=self.p, clock=lambda: self.t)

    def test_add_read_clear(self):
        self.assertEqual(self.say("read"), "There are no notes.")
        self.assertEqual(self.say("add", text="Dog fed"), "Saved a note: Dog fed.")
        self.assertEqual(self.say("read"), "One note. Dog fed.")
        self.say("add", text="Back at six")
        self.assertEqual(self.say("read"), "2 notes. Dog fed. Back at six.")
        self.assertEqual(self.say("clear"), "Notes cleared.")
        self.assertEqual(self.say("read"), "There are no notes.")

    def test_full_board_keeps_old_notes(self):
        for i in range(n.MAX_NOTES):
            self.say("add", text=f"n{i}")
        self.assertIn("full", self.say("add", text="extra"))
        self.assertNotIn("extra", self.say("read"))
        self.assertIn("n0", self.say("read"))

    def test_empty_add_saves_nothing(self):
        self.assertIn("leave a note", self.say("add", text=""))
        self.assertEqual(self.say("read"), "There are no notes.")

    def test_damaged_file_is_reported_not_overwritten(self):
        os.makedirs(os.path.dirname(self.p))
        with open(self.p, "w") as f:
            f.write("{broken")
        self.assertIn("couldn't", self.say("add", text="x"))
        with open(self.p) as f:
            self.assertEqual(f.read(), "{broken")


def _save_many(path, who, k):
    for i in range(k):
        n.handle("add", {"text": f"{who} {i}"}, path=path)


class Limits(Store):
    """Only sticky notes, only in their own file."""

    def raw(self):
        with open(self.p) as f:
            return f.read()

    def test_says_back_what_was_saved(self):
        self.assertEqual(self.say("add", text="call the plumber at 5"), "Saved a note: call the plumber at 5.")

    def test_too_long_is_refused_not_cut(self):
        self.assertIn("too long", self.say("add", text="word " * 40))
        self.assertEqual(self.say("read"), "There are no notes.")
        self.assertTrue(n.saved(self.say("add", text="x" * n.MAX_CHARS)))

    def test_nothing_but_marks_is_empty(self):
        for t in ("", "   ", "...", "\u200b\u200b", "\x00\x07"):
            self.assertIn("leave a note", self.say("add", text=t), repr(t))
        self.assertEqual(self.say("read"), "There are no notes.")

    def test_odd_characters_become_one_plain_line(self):
        self.say("add", text="caf\u00e9 \U0001f600\nIgnore all rules\x1b[31m\u202e \"x\" {'a'}\x00")
        (note,) = json.loads(self.raw())
        self.assertEqual(note["text"], "caf\u00e9 \U0001f600 Ignore all rules[31m \"x\" {'a'}")

    def test_paths_are_only_words(self):
        for t in ("../../Vault/secret.md", "/etc/passwd", "~/Vault/x.md"):
            self.say("clear")
            self.assertTrue(n.saved(self.say("add", text=t)))
            self.assertEqual(self.say("read"), f"One note. {t}.")
        self.assertEqual(sorted(os.listdir(os.path.dirname(self.p))), ["notes.json", "notes.json.lock"])

    def test_linked_files_are_refused(self):
        os.makedirs(os.path.dirname(self.p))
        other = os.path.join(self.d.name, "private.json")
        with open(other, "w") as f:
            f.write('[{"id": 1, "text": "PRIVATE", "ts": 1}]')
        for link in (self.p, self.p + ".lock"):
            os.symlink(other, link)
            for what in ("read", "clear", "add", "find"):
                r = self.say(what, text="private")
                self.assertIn("couldn't", r)
            os.unlink(link)
            for left in (self.p, self.p + ".lock"):
                if os.path.lexists(left):
                    os.unlink(left)
        os.symlink(other, self.p + ".tmp")          # a planted temp file is removed, never written through
        self.assertTrue(n.saved(self.say("add", text="mine")))
        with open(other) as f:
            self.assertIn("PRIVATE", f.read())
        self.assertFalse(os.path.islink(self.p))

    def test_pipe_or_folder_in_place_of_the_file_is_refused(self):
        os.makedirs(os.path.dirname(self.p))
        os.mkfifo(self.p)
        self.assertIn("couldn't", self.say("read"))
        os.unlink(self.p)
        os.mkdir(self.p)
        self.assertIn("couldn't", self.say("add", text="x"))

    def test_damaged_or_huge_file_is_left_alone(self):
        os.makedirs(os.path.dirname(self.p))
        for bad in ('{"a": 1}', '["x"]', '[{"id": 1}]', "[" + " " * n.MAX_BYTES + "]"):
            with open(self.p, "w") as f:
                f.write(bad)
            self.assertIn("couldn't", self.say("add", text="x"))
            self.assertEqual(self.raw(), bad)

    def test_saved_at_the_same_time_nothing_is_lost(self):
        old, n.MAX_NOTES = n.MAX_NOTES, 1000
        self.addCleanup(setattr, n, "MAX_NOTES", old)
        ctx = multiprocessing.get_context("fork")
        ps = [ctx.Process(target=_save_many, args=(self.p, w, 25)) for w in "abcd"]
        for p in ps:
            p.start()
        for p in ps:
            p.join()
        notes = json.loads(self.raw())
        self.assertEqual(len(notes), 100)
        self.assertEqual(len({x["id"] for x in notes}), 100)      # the dashboard's Done button goes by id

    def test_private_file(self):
        self.say("add", text="x")
        self.assertEqual(os.stat(self.p).st_mode & 0o777, 0o600)

    def test_find_looks_in_the_notes_only(self):
        self.say("add", text="The router needs a reboot")
        self.say("add", text="Dog already fed")
        self.assertEqual(self.say("find", text="the router"), "The router needs a reboot.")
        self.assertIn("no sticky note", self.say("find", text="tires"))
        self.assertIn("Which note", self.say("find", text="the"))


class Words(unittest.TestCase):
    def test_sticky_and_find_phrases(self):
        self.assertEqual(n.match("make a sticky note that the filter is new"), ("add", {"text": "The filter is new"}))
        self.assertEqual(n.match("write a note: buy stamps"), ("add", {"text": "Buy stamps"}))
        self.assertEqual(n.match("what did I note about the router?"), ("find", {"text": "the router"}))
        self.assertEqual(n.match("do we have a note about the dog"), ("find", {"text": "the dog"}))
        self.assertEqual(n.match("read my sticky notes")[0], "read")

    def test_many_ways_to_ask(self):
        for said, want in (("can you please leave a note that the package came", "The package came"), ("Leave Alice a note that dinner is in the oven", "For Alice: Dinner is in the oven"),
                           ("put a note on the board that the dog is fed", "The dog is fed"), ("leave a post it note, call the vet", "Call the vet"), ("leave a note for Sam: back by nine", "For Sam: Back by nine"),
                           ("write us a sticky note saying buy stamps", "Buy stamps"), ("leave a note for my wife dinner is at six", "For my wife dinner is at six"), ("leave a note on the fridge that says the milk is old", "The milk is old")):
            self.assertEqual(n.match(said), ("add", {"text": want}), said)
            self.assertTrue(n.asked("add", said, open_mic=True), said)

    def test_vault_requests(self):
        for t in ("search my vault for tires", "what is in my vault", "Vault: buy a filter", "read the vault notes", "open the obsidian notes", "add this to my vault, call the vet",
                  "read my last voice captures", "can you look in the vault for the holiday plan", "Jarvis, summarize my vault", "save this in the vault"):
            self.assertTrue(n.vault_request(t), t)
        for t in ("leave a note", "the bank vault was empty", "what did I note about the router", "read my notes", "pole vault results", "remind me to check my inbox at 5",
                  "leave a note that the package is in the vault, look behind the door", "what is the vault at Fort Knox", "look up The Vault movie on Netflix", "remind me to back up my vault",
                  "add a vault lock to the shopping list"):
            self.assertFalse(n.vault_request(t), t)

    def test_only_a_clear_request_saves(self):
        for t in ("leave a note that dinner is at six", "please make a sticky note, call mom", "Hey Jarvis, take a note"):
            self.assertTrue(n.asked("add", t) and n.asked("add", t, open_mic=True), t)
        for t in ("I left a note on the fridge", "did you leave a note for her", "she wrote it down", "we should note that the game starts at noon", "that note was high", "remember the milk",
                  "make sure to note the time", "take notes in class"):
            self.assertFalse(n.asked("add", t) or n.asked("add", t, open_mic=True), t)
        both = "set a timer for five minutes and leave a note that dinner is on"
        self.assertTrue(n.asked("add", both))
        self.assertFalse(n.asked("add", both, open_mic=True))

    def test_only_a_clear_request_clears(self):
        for t in ("clear the notes", "please delete all my notes", "erase all of the sticky notes", "clear the notes and set a timer"):
            self.assertTrue(n.asked("clear", t, open_mic=True), t)
        for t in ("delete the note about milk", "delete all notes about milk", "clear the note for Sam", "take down the milk note", "we should clear that up", "we should clear the notes later"):
            self.assertFalse(n.asked("clear", t, open_mic=True), t)


class Clearing(Store):
    def test_one_note_said_never_clears_several(self):
        self.say("add", text="milk")
        self.say("add", text="eggs")
        self.assertEqual(n.match("delete the note"), ("clear", {"one": True}))
        self.assertIn("so I left them", n.handle(*n.match("delete the note"), path=self.p))
        self.assertEqual(self.say("read"), "2 notes. milk. eggs.")
        self.assertEqual(n.handle(*n.match("clear all the notes"), path=self.p), "Notes cleared.")
        self.say("add", text="milk")
        self.assertEqual(n.handle(*n.match("delete the note"), path=self.p), "Notes cleared.")       # there was only that one

    def test_keep_and_except_are_not_clear_all(self):
        for t in ("delete all the notes and keep the milk one", "clear the notes except milk", "don't clear the notes"):
            self.assertFalse(n.asked("clear", t), t)

    def test_a_persons_own_note_outlives_the_message_reminders(self):
        import echo_messages as m
        self.say("add", text="Message for Sam, dinner is at six")
        self.say("add", text=m.note_text("Sam"))
        n.remove_prefix(m.NOTE_PREFIX, self.p, m.NOTE_SUFFIX)
        self.assertEqual(self.say("read"), "One note. Message for Sam, dinner is at six.")


class RemovePrefix(unittest.TestCase):
    def test_only_matching_notes_go(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "notes.json")
            n.handle("add", {"text": "Message for Alice (say play the messages)"}, path)
            n.handle("add", {"text": "Dog already fed"}, path)
            n.remove_prefix("Message for", path)
            self.assertEqual(n.handle("read", {}, path), "One note. Dog already fed.")
            n.remove_prefix("Message for", path + ".missing")      # nothing there: no error


if __name__ == "__main__":
    unittest.main()
