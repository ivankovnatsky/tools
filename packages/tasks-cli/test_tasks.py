#!/usr/bin/env python3

import json
import os
import pathlib
import sys
import tempfile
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
        ):
            with self.subTest(rule):
                self.check(f"Play 🔁 {rule} now", "Play now", recurrence=rule)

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
            "🔁 every day Water the plants 📅 2030-01-01",
            "Water the plants",
            recurrence="every day",
            due="2030-01-01",
        )
        self.check(
            "Read 🔁 every week on the road",
            "Read on the road",
            recurrence="every week",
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
            [
                "2030-01-05 09:00  earlier",
                "2030-01-05 12:00  note",
                "2030-01-05 18:00  later",
                "2030-02-01        due wins",
                "2030-03-01        start",
                "                  plain a",
            ],
        )

    def test_all_keeps_file_order_without_dates(self):
        self.assertLess(
            self.titles("all").index("plain a"), self.titles("all").index("earlier")
        )
        self.assertNotIn("2030", self.run_cli("all"))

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
            [
                "2029-01-01 09:00  nine",
                "2029-01-01 10:00  ten",
                "2029-01-02 08:00  at",
                "2029-01-03        begun",
            ],
        )


class WidthTest(VaultTest):
    def test_long_titles_fit_the_terminal(self):
        title = "Дуже довга назва " * 10
        self.write(f"- [ ] {title}📅 2030-01-05\n- [/] {title}\n")
        for line in self.run_cli(columns=60).splitlines()[:2]:
            self.assertTrue(line.endswith(".."))
            self.assertLessEqual(len(line), 60)
            self.assertEqual(line.index("Дуже"), 25)

    def test_width_counts_cells(self):
        decomposed = unicodedata.normalize("NFD", "йй")
        self.assertEqual(tasks._truncate(decomposed, 2), decomposed)
        self.assertEqual(tasks._truncate("🎁🎁🎁", 5), "🎁..")
        self.assertEqual(tasks._truncate("⚙️⚙️", 3), "..")
        self.assertEqual(tasks._truncate("⚙️⚙️", 4), "⚙️⚙️")
        self.assertEqual(tasks._truncate("a👩‍💻bcd", 5), "a👩‍💻..")
        self.assertEqual(tasks._truncate("a👩‍💻bcd", 4), "a..")

    def test_narrow_terminal_drops_the_date_column(self):
        self.write(f"- [ ] {'word ' * 10}📅 2030-01-05\n")
        self.assertEqual(len(self.run_cli(columns=25).splitlines()[0]), 25)


if __name__ == "__main__":
    unittest.main()
