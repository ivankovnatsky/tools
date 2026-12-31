#!/usr/bin/env python3

import json
import os
import pathlib
import sys
import tempfile
import time
import unicodedata
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from click.testing import CliRunner  # noqa: E402

import tasks  # noqa: E402


class InlineMetaTest(unittest.TestCase):
    def check(self, text, title, **extras):
        cleaned, got, _ = tasks.parse_inline_meta(text)
        self.assertEqual((cleaned, got), (title, extras))

    def test_times_leave_the_title(self):
        self.check(
            "Call ⏰ 10:00 📅 2030-01-02", "Call", dueTime="10:00", due="2030-01-02"
        )
        self.check("Call 🎯 9:05", "Call", scheduledTime="09:05")
        self.check("Call ⏱️ 12:00", "Call", startTime="12:00")
        self.check("Call ⏱ 12:00", "Call", startTime="12:00")

    def test_am_pm_becomes_24h(self):
        for raw, want in (
            ("10:00AM", "10:00"),
            ("10:00 pm", "22:00"),
            ("12:00PM", "12:00"),
            ("12:30AM", "00:30"),
            ("10:00 p.m.", "22:00"),
        ):
            with self.subTest(raw):
                self.check(f"Call ⏰ {raw}", "Call", dueTime=want)

    def test_ordinary_times_stay(self):
        self.check("14:30: Огляд 🎯 14:30", "14:30: Огляд", scheduledTime="14:30")
        self.check("Meeting 15:00–16:00", "Meeting 15:00–16:00")

    def test_recurrence_stops_at_the_next_metadata(self):
        self.check(
            "Play ⏱️ 11:00 🔁 every 3 days 🛫 2030-01-06",
            "Play",
            startTime="11:00",
            recurrence="every 3 days",
            start="2030-01-06",
        )
        self.check(
            "Play 🔁 every week ⏰ 10:00",
            "Play",
            recurrence="every week",
            dueTime="10:00",
        )
        self.check("Play 🔁 every week", "Play", recurrence="every week")
        self.check(
            "Play 🔁 every week — bring a ball",
            "Play — bring a ball",
            recurrence="every week",
        )

    def test_seconds_are_dropped(self):
        self.check("Call ⏰ 10:00:30", "Call", dueTime="10:00")

    def test_time_next_to_other_metadata(self):
        self.check("Call ⏰ 10:00⏫", "Call", dueTime="10:00", priority="high")
        self.check("Call ⏰ 10:00   PM", "Call", dueTime="22:00")

    def test_recurrence_rules(self):
        for rule in (
            "every day",
            "Every weekday",
            "every 10 days when done",
            "every Tuesday",
            "every week on Monday, Friday",
            "every 2 weeks on Tue, Thu and Sat",
            "every month on the 1st",
            "every month on the last Friday",
            "every month on the 2nd last Friday",
            "every January on the 15th",
            "every April and December on the 1st and 24th when done",
            "every week until January 1, 2031",
            "every week on Monday and Fridays",
            "Every Wednesday at 9",
            "every 3 hours",
            "every 2nd week",
            "every weekend",
            "everyday",
            "every week (not in July)",
        ):
            for end in ("", " ⏫", " #tag", " ⏰ 9:00", " 🆔 abc", " ^id-1", " — note"):
                with self.subTest(rule + end):
                    title, extras, _ = tasks.parse_inline_meta(f"Play 🔁 {rule}{end}")
                    self.assertEqual(extras["recurrence"], rule)
                    self.assertTrue(title.startswith("Play"))
                    self.assertNotIn("every", title.lower())

    def test_tag_ends_a_recurrence_rule(self):
        self.check(
            "Play 🔁 every week #a on Monday", "Play on Monday", recurrence="every week"
        )

    def test_repeat_emoji_without_a_rule_stays(self):
        self.check("Fix 🔁 icon in the player", "Fix 🔁 icon in the player")
        self.check("🔁 Sync the repos", "🔁 Sync the repos")

    def test_text_after_a_recurrence_rule_stays(self):
        self.check(
            "Play 🔁 every week [[Ball club]]",
            "Play [[Ball club]]",
            recurrence="every week",
        )
        self.check(
            "🔁 every day 📅 2030-01-01 Water the plants",
            "Water the plants",
            recurrence="every day",
            due="2030-01-01",
        )


class VaultTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)

    def write(self, text, name="List.md"):
        (self.root / name).write_text(text)

    def run_cli(self, *args, columns=100):
        env = {"COLUMNS": str(columns), "LINES": "24"}
        with mock.patch.dict(os.environ, env):
            result = CliRunner().invoke(tasks.main, [*args, "--root", str(self.root)])
        self.assertEqual(result.exit_code, 0, result.output)
        return result.output

    def titles(self, *args):
        out = self.run_cli(*args, "--format", "json")
        return [t["title"] for t in json.loads(out)]


class ParseFileTest(VaultTest):
    def parse(self, text, name="List.md"):
        self.write(text, name)
        return tasks.parse_file(self.root / name, self.root)

    def test_recurrence_keeps_paren_dates_and_notes(self):
        paid, play, see = self.parse(
            "- [ ] Pay rent 🔁 every month (created: 2025-01-01, due: 2030-01-02)\n"
            "- [ ] Play 🔁 — bring a ball\n"
            "- [ ] Task — see 🔁 retry button\n"
        )
        self.assertEqual(paid.title, "Pay rent")
        self.assertEqual(
            paid.extra,
            {"recurrence": "every month", "created": "2025-01-01", "due": "2030-01-02"},
        )
        self.assertEqual((play.title, play.notes), ("Play 🔁", "bring a ball"))
        self.assertEqual((see.title, see.notes), ("Task", "see 🔁 retry button"))

    def test_tasknote_without_title_uses_the_file_name(self):
        for fm in ("title:\n", 'title: ""\n', "status:\n"):
            with self.subTest(fm):
                text = f"---\n{fm}taskSourceType: taskNotes\n---\n"
                [task] = self.parse(text, "BuyMilk.md")
                self.assertEqual((task.title, task.status), ("BuyMilk", "todo"))
                self.assertIn("BuyMilk", self.run_cli())


class FenceTest(VaultTest):
    def test_fenced_tasks_are_skipped(self):
        self.write(
            "- [ ] one\n"
            "```example\n- [ ] no\n```\n"
            "~~~\n- [ ] no\n```\n- [ ] no\n~~~\n"
            "````markdown\n```\n- [ ] no\n```\n````\n"
            "- [ ] two\n"
        )
        self.assertEqual(self.titles(), ["one", "two"])

    def test_unclosed_fence_hides_nothing(self):
        self.write("- [ ] one\n```\n- [ ] two\n")
        self.assertEqual(self.titles(), ["one", "two"])

    def test_fence_with_a_blank_line_in_notes_keeps_later_tasks(self):
        self.write(
            "- [ ] one\n  ```\n  a\n\n  b\n  ```\n- [ ] two\n- [ ] three\n  ```\n  c\n  ```\n"
        )
        self.assertEqual(self.titles(), ["one", "two", "three"])

    def test_malformed_fences_hide_no_task(self):
        for text, want in (
            (
                "- [ ] one\n  ```\n  code\n- [ ] two\n  ```\n  code\n  ```\n- [ ] three",
                ["one", "two", "three"],
            ),
            ("~~~\n- [ ] real\n\n```\n- [ ] no\n```", ["real"]),
            (
                "```\n    ```\n```\n- [ ] real 1\n```\nx\n```\n- [ ] real 2",
                ["real 1", "real 2"],
            ),
            ("- [ ] a\nlazy\n  ```\n- [ ] b\n  ```\n- [ ] c", ["a", "b", "c"]),
            ("- a\n\ntext\n  ```\n- [ ] no\n```\n- [ ] b\n```\nx\n```", ["b"]),
        ):
            with self.subTest(text):
                self.write(text)
                self.assertEqual(self.titles(), want)


class PendingOrderTest(VaultTest):
    def setUp(self):
        super().setUp()
        self.write(
            "- [ ] plain a\n"
            "- [ ] start 🛫 2030-03-01\n"
            "- [/] plain b\n"
            "- [ ] due wins 📅 2030-02-01 ⏳ 2029-01-01\n"
            "- [ ] later ⏰ 18:00 📅 2030-01-05\n"
            "- [ ] earlier ⏰ 9:00 📅 2030-01-05\n"
            "- [x] finished 📅 2020-01-01\n"
        )
        self.write(
            "---\ntitle: note\nstatus: todo\ndue: 2030-01-05T12:00\n---\n", "Note.md"
        )

    def test_dated_first_in_simple_and_json(self):
        want = ["earlier", "note", "later", "due wins", "start", "plain a", "plain b"]
        self.assertEqual(self.titles(), want)
        self.assertEqual(self.titles("pending", "--limit", "2"), want[:2])
        self.assertEqual(
            self.run_cli("pending", "--limit", "6").splitlines()[:6],
            want[:6],
        )

    def test_all_keeps_file_order(self):
        self.assertLess(
            self.titles("all").index("plain a"), self.titles("all").index("earlier")
        )

    def test_listing_is_titles_only(self):
        for command in ("pending", "all"):
            out = self.run_cli(command)
            self.assertNotIn("2030", out)
            self.assertNotIn("in-progress", out)
        self.assertIn("\nplain b\n", self.run_cli())

    def test_alias_dates_and_sub_bullet_times(self):
        self.write(
            "- [ ] ten 📅 2029-01-01\n  - dueTime: 10:00\n"
            "- [ ] nine 📅 2029-01-01\n  - dueTime: 9:00\n"
            "- [ ] begun (started: 2029-01-03)\n"
        )
        self.write(
            "---\ntitle: at\nstatus: todo\ndueAt: 2029-01-02T08:00\n---\n", "Note.md"
        )
        self.assertEqual(
            self.run_cli().splitlines()[:4],
            ["nine", "ten", "at", "begun"],
        )


class RemTest(VaultTest):
    LINK = "obsidian://open?vault=My%20Vault&file=Tasks%2FHome%2FMain"

    def setUp(self):
        super().setUp()
        self.vault = self.root.resolve() / "My Vault"
        self.root = self.vault / "Tasks"
        (self.root / "Home").mkdir(parents=True)
        (self.vault / ".obsidian").mkdir()

    def rems(self, text, *args):
        self.write(text, "Home/Main.md")
        env = {"TASKS_ROOT": str(self.root)}
        result = CliRunner().invoke(
            tasks.main, ["all", "--format", "json", *args], env=env
        )
        self.assertEqual(result.exit_code, 0, result.output)
        self.stderr = result.stderr
        return [t.get("rem") for t in json.loads(result.stdout)]

    def test_all_fields(self):
        [rem] = self.rems(
            "- [ ] Gift: Книга — red one #tag ⏰ 9:00 🔁 every other week"
            " 📅 2030-01-02 🆔 abc12\n  - a detail\n"
        )
        self.assertEqual(
            rem,
            {
                "title": "Gift: Книга — red one",
                "date": "2030-01-02",
                "time": "09:00",
                "notes": f"Tasks/Home/Main.md\n{self.LINK}",
                "repeat": "every 2 weeks",
            },
        )

    def test_due_then_scheduled_then_start(self):
        rems = self.rems(
            "- [ ] a 🛫 2030-01-01 ⏳ 2030-01-02 🎯 10:00 📅 2030-01-03\n"
            "- [ ] b 🛫 2030-01-01 ⏳ 2030-01-02 🎯 10:00\n"
            "- [ ] c 🛫 2030-01-01 ⏱️ 00:00\n"
        )
        self.assertEqual(
            [(r["date"], r["time"]) for r in rems],
            [("2030-01-03", None), ("2030-01-02", "10:00"), ("2030-01-01", None)],
        )

    def test_each_date_can_have_its_time(self):
        [rem] = self.rems("- [ ] a 🎯 10:00 ⏳ 2030-01-01 ⏰ 12:00 📅 2030-01-02\n")
        self.assertEqual((rem["date"], rem["time"]), ("2030-01-02", "12:00"))

    def test_title_drops_fields_but_no_words(self):
        for text, want in (
            ("A 🆔 abc12", "A"),
            ("A ⛔ id1, id2 🆔 abc", "A"),
            ("A 🏁 delete", "A"),
            ("A 🆔 abc — note", "A — note"),
            ("⛔ Stop smoking", "⛔ Stop smoking"),
            ("Paint ⛔ Stop sign", "Paint ⛔ Stop sign"),
            ("🏁 Keep going", "🏁 Keep going"),
            ("Solve x^2", "Solve x^2"),
        ):
            with self.subTest(text):
                [rem] = self.rems(f"- [ ] {text} 📅 2030-01-02 ^block-1\n")
                self.assertEqual(rem["title"], want)

    def test_no_rem_without_a_date_or_when_finished(self):
        text = "- [ ] a\n- [x] b 📅 2030-01-02\n- [-] c 📅 2030-01-02\n"
        self.assertEqual(self.rems(text), [None] * 3)
        self.assertEqual(self.stderr, "")

    def test_no_rem_when_metadata_would_be_lost(self):
        for text, problem in (
            ("a 📅 2030-02-31", "2030-02-31"),
            ("a 📅 0030-01-02", "0030-01-02"),
            ("a 📅 2030-1-2", "📅 2030-1-2"),
            ("a 📅 2030-01-02T10:00", "📅 2030-01-02T10:00"),
            ("a 📅 2030-1-2 ⏳ 2030-01-01", "📅 2030-1-2"),
            ("a (due: 2030-1-2) ⏳ 2030-01-01", "2030-1-2"),
            ("a 📅 2030-01-02 ⏳ 2030-02-31", "2030-02-31"),
            ("a ⏰ 10:00 ⏳ 2030-01-02", "dueTime 10:00"),
            ("a 🎯 10:00 📅 2030-01-02", "scheduledTime 10:00"),
            ("a ⏰ 10:00", "dueTime 10:00"),
            ("a ⏰ 25:00 📅 2030-01-02", "⏰ 25:00"),
            ("a ⏰ 10:00+02:00 📅 2030-01-02", "⏰ 10:00+02:00"),
            ("a ⏱️ noon 🛫 2030-01-02", "⏱️ noon"),
            ("a 🔁 weekly 📅 2030-01-02", "🔁 weekly"),
            ("📅 2030-01-02", "no title"),
            ("🆔 abc12 📅 2030-01-02", "no title"),
            ("🔁 every day 📅 2030-01-02 ^id", "no title"),
        ):
            with self.subTest(text):
                self.assertEqual(self.rems(f"- [ ] {text}\n"), [None])
                self.assertEqual(
                    self.stderr, f"no rem: {problem} (Tasks/Home/Main.md:1)\n"
                )

    def test_tasknote_does_not_fall_back_to_the_next_date(self):
        self.write(
            "---\ntitle: a\nstatus: todo\ndue: 2030-1-05\nscheduled: 2030-01-02\n---\n",
            "Note.md",
        )
        self.assertEqual(self.rems(""), [None])
        self.assertEqual(self.stderr, "no rem: 2030-1-05 (Tasks/Note.md:1)\n")

    def when(self, due):
        [rem] = self.rems(f"- [ ] a\n  - due: {due}\n")
        return rem and (rem["date"], rem["time"])

    def test_seconds_and_offsets(self):
        self.addCleanup(time.tzset)
        env = mock.patch.dict(os.environ, {"TZ": "UTC-2"})  # POSIX for +02:00
        env.start()
        self.addCleanup(env.stop)
        time.tzset()
        for due, want in (
            ("2030-01-05T12:00:00", ("2030-01-05", "12:00")),
            ("2030-01-05 12:00:00.000", ("2030-01-05", "12:00")),
            ("2030-01-05T12:00:00.000+02:00", ("2030-01-05", "12:00")),
            ("2030-01-05T12:00+0500", ("2030-01-05", "09:00")),
            ("2030-01-05T12:00-05:00", ("2030-01-05", "19:00")),
            ("2030-01-05T23:30:00Z", ("2030-01-06", "01:30")),
            ("2030-01-05T22:00:00Z", ("2030-01-06", "00:00")),
            ("2030-01-05T00:00:00", ("2030-01-05", None)),
            ("2030-01-05\n  - dueTime: 9:00", ("2030-01-05", "09:00")),
        ):
            with self.subTest(due):
                self.assertEqual(self.when(due), want)
                self.assertEqual(self.stderr, "")

    def test_unreadable_time_is_reported(self):
        for clock in (
            "12:00 UTC",
            "15:00-16:00",
            "12:00+02:00",
            "evening",
            "12:00\n  - dueTime: 9:00",
        ):
            with self.subTest(clock):
                self.assertIsNone(self.when(f"2030-01-05 {clock}"))
                self.assertIn("no rem: 2030-01-05 ", self.stderr)

    def test_outside_a_vault(self):
        (self.vault / ".obsidian").rmdir()
        self.assertEqual(self.rems("- [ ] a 📅 2030-01-02\n"), [None])

    def test_open_task_of_an_archive_has_none(self):
        archive = self.vault / "Archive"
        archive.mkdir()
        (archive / "Old.md").write_text("- [ ] old 📅 2030-01-02\n")
        rems = self.rems("- [ ] a 📅 2030-01-02\n", "--archive-root", str(archive))
        self.assertEqual(sorted(r["title"] if r else "" for r in rems), ["", "a"])

    def test_tasknote(self):
        self.write(
            "---\ntitle: note\nstatus: todo\ndue: 2030-01-05T12:00\n"
            "recurrence: [FREQ=DAILY]\n---\n",
            "Note.md",
        )
        [rem] = self.rems("")
        self.assertEqual((rem["title"], rem["time"]), ("note", "12:00"))
        self.assertEqual(rem["repeatUnsupported"], ["FREQ=DAILY"])

    def test_repeat(self):
        # 2030-01-02 is a Wednesday.
        for rule, want in (
            ("every day", "every day"),
            ("Every 1 day", "every day"),
            ("every 999 days", "every 999 days"),
            ("every other month", "every 2 months"),
            ("every year", "every year"),
            ("every weekday", "every weekday"),
            ("every Wed", "every week on wednesday"),
            ("every Thurs, Wednesday", "every week on wednesday, thursday"),
            (
                "every 2 weeks on Tues, Wed and Sat",
                "every 2 weeks on tuesday, wednesday, saturday",
            ),
        ):
            with self.subTest(rule):
                [rem] = self.rems(f"- [ ] a 🔁 {rule} 📅 2030-01-02\n")
                self.assertEqual(rem["repeat"], want)
                self.assertNotIn("repeatUnsupported", rem)

    def test_unsupported_repeat(self):
        for rule, date in (
            ("every day when done", "2030-01-02"),
            ("every 0 days", "2030-01-02"),
            ("every 1000 days", "2030-01-02"),
            ("every 2 weekdays", "2030-01-02"),
            ("every other Wednesday", "2030-01-02"),
            ("every day on Wednesday", "2030-01-02"),
            ("every month on the 2nd", "2030-01-02"),
            ("every month on the last Friday", "2030-01-25"),
            ("every January", "2030-01-02"),
            ("every week on Monday", "2030-01-02"),
            ("every Monday, Friday", "2030-01-02"),
            ("every weekday", "2030-01-05"),
            ("every month", "2030-01-31"),
            ("every year", "2032-02-29"),
            ("every week until January 1, 2031", "2030-01-02"),
            ("every week for 3 times", "2030-01-02"),
            ("every week on weekdays", "2030-01-02"),
            ("every month on the first Monday", "2030-01-07"),
            ("every week on Wednesday and Fridays", "2030-01-02"),
            ("Every Wednesday at 9", "2030-01-02"),
            ("every 3 hours", "2030-01-02"),
            ("every second week", "2030-01-02"),
            ("every 2nd week", "2030-01-02"),
            ("every weekend", "2030-01-05"),
        ):
            with self.subTest(rule):
                [rem] = self.rems(f"- [ ] a 🔁 {rule} 📅 {date}\n")
                self.assertEqual(rem["title"], "a")
                self.assertIsNone(rem["repeat"])
                self.assertEqual(rem["repeatUnsupported"], rule)


class WidthTest(VaultTest):
    def test_long_titles_fit_the_terminal(self):
        title = "Дуже довга назва " * 10
        self.write(f"- [ ] {title}📅 2030-01-05\n- [/] {title}\n")
        for line in self.run_cli(columns=60).splitlines()[:2]:
            self.assertTrue(line.endswith(".."))
            self.assertLessEqual(len(line), 60)
            self.assertTrue(line.startswith("Дуже"))

    def test_width_counts_cells(self):
        decomposed = unicodedata.normalize("NFD", "йй")
        self.assertEqual(tasks._truncate(decomposed, 2), decomposed)
        self.assertEqual(tasks._truncate("🎁🎁🎁", 5), "🎁..")
        self.assertEqual(tasks._truncate("⚙️⚙️", 3), "..")
        self.assertEqual(tasks._truncate("⚙️⚙️", 4), "⚙️⚙️")
        self.assertEqual(tasks._truncate("a👩‍💻bcd", 5), "a👩‍💻..")
        self.assertEqual(tasks._truncate("a👩‍💻bcd", 4), "a..")


if __name__ == "__main__":
    unittest.main()
