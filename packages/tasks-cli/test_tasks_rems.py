#!/usr/bin/env python3

import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import tasks  # noqa: E402
import tasks_rems  # noqa: E402

BODY = "Tasks/Main.md\nobsidian://open?vault=V&file=Tasks%2FMain"


def task(name, date, status="todo", repeats=False, time=""):
    return {
        "name": name,
        "date": date,
        "time": time,
        "body": BODY,
        "status": status,
        "repeats": repeats,
        "where": "Tasks/Main.md:1",
    }


def rem(name, date, completed=False, body=BODY, time=""):
    return {
        "id": f"{name}-{date}",
        "name": name,
        "date": date,
        "time": time,
        "body": body,
        "completed": completed,
        "done": "2030-01-01" if completed else "",
    }


class PlanTest(unittest.TestCase):
    def check(self, todos, rems, ops=(), deleted=(), by_hand=()):
        changes, deletions, lines = tasks_rems.plan(todos, rems, "Tasks/", "V")
        self.assertEqual([c["op"] for c in changes], list(ops))
        self.assertEqual([d["id"] for d in deletions], list(deleted))
        self.assertEqual(len(lines), len(by_hand), lines)
        for line, part in zip(lines, by_hand):
            self.assertIn(part, line)

    def test_open_tasks_are_copied(self):
        self.check([task("A", "2030-01-01")], [], ops=["add"])
        self.check([task("A", "2030-01-01")], [rem("A", "2030-01-01")])
        self.check([task("A", "2030-01-02")], [rem("A", "2030-01-01")], ops=["update"])
        self.check([task("A", "2030-01-01", "done")], [])

    def test_ticked_rem_waits_for_its_task(self):
        ticked = [rem("A", "2030-01-01", completed=True)]
        self.check([task("A", "2030-01-01")], ticked, by_hand=["mark done"])
        self.check([task("A", "2030-01-01", "done")], ticked, deleted=["A-2030-01-01"])
        self.check([task("A", "2030-02-01")], ticked, by_hand=["no task with its date"])

    def test_repeating_task_moves_to_the_next_date(self):
        self.check(
            [
                task("A", "2030-01-15", repeats=True),
                task("A", "2030-01-01", "done", repeats=True),
            ],
            [rem("A", "2030-01-01", completed=True)],
            ops=["add"],
            deleted=["A-2030-01-01"],
        )

    def test_other_rems_are_left_alone(self):
        other = tasks_rems.rem_body("Planning/Tasks/Main.md", "V")
        self.check(
            [],
            [rem("A", "2030-01-01", completed=True, body=other)],
            by_hand=["another vault"],
        )
        same_path = BODY.replace("vault=V&", "vault=W&")
        self.check(
            [task("A", "2030-01-01", "done")],
            [rem("A", "2030-01-01", completed=True, body=same_path)],
            by_hand=["another vault"],
        )
        self.check(
            [task("A", "2030-01-01")],
            [rem("A", "2030-01-01", body="")],
            by_hand=["made by hand"],
        )

    def test_tick_of_an_open_task_survives_a_finished_namesake(self):
        self.check(
            [task("A", "2030-01-01"), task("A", "2030-01-01", "done")],
            [rem("A", "2030-01-01", completed=True)],
            by_hand=["mark done"],
        )

    def test_old_date_of_a_moved_task_is_not_deleted(self):
        self.check(
            [task("A", "2030-02-01"), task("A", "2030-01-01", "done")],
            [rem("A", "2030-01-01", completed=True)],
            by_hand=["no task with its date"],
        )

    def test_ticked_hand_made_rem_is_not_copied_again(self):
        self.check(
            [task("A", "2030-01-01")],
            [rem("A", "2030-01-01", completed=True, body="")],
            by_hand=["mark done"],
        )

    def test_hand_made_rem_with_a_path_and_a_link_is_not_ours(self):
        body = "Tasks/Main.md see\nobsidian://open?vault=V&file=Other"
        self.check(
            [task("A", "2030-01-01")],
            [rem("A", "2030-01-01", body=body)],
            by_hand=["made by hand"],
        )

    def test_text_added_to_a_rem_stays(self):
        for text in ("\nmy note", " my note\n\nmore"):
            noted = rem("A", "2030-01-01", body=BODY + text)
            self.check([task("A", "2030-01-01")], [noted])
            changes, _, _ = tasks_rems.plan(
                [task("A", "2030-01-02")], [noted], "Tasks/", "V"
            )
            self.assertEqual(changes[0]["body"], BODY + text)

    def test_done_rem_with_own_text_is_not_deleted(self):
        noted = [rem("A", "2030-01-01", completed=True, body=BODY + "\nmy note")]
        self.check([task("A", "2030-01-01", "done")], noted, by_hand=["own text"])
        self.check(
            [
                task("A", "2030-01-15", repeats=True),
                task("A", "2030-01-01", "done", repeats=True),
            ],
            noted,
            ops=["add"],
            by_hand=["own text"],
        )

    def test_hand_made_rem_with_only_a_link_is_not_copied_again(self):
        self.check(
            [task("A", "2030-01-01")],
            [rem("A", "2030-01-01", body="see\nobsidian://open?vault=V&file=Other")],
            by_hand=["made by hand"],
        )

    def test_longer_file_name_in_the_link_is_not_ours(self):
        self.check([], [rem("A", "2030-01-01", body=BODY + "2")], by_hand=["by hand"])

    def test_undated_open_namesake_keeps_the_tick(self):
        self.check(
            [task("A", ""), task("A", "2030-01-01", "done")],
            [rem("A", "2030-01-01", completed=True)],
            by_hand=["no task with its date"],
        )

    def test_repeating_namesake_keeps_the_tick_of_a_moved_task(self):
        self.check(
            [
                task("A", "2030-02-01"),
                task("A", "2030-01-01", "done", repeats=True),
            ],
            [rem("A", "2030-01-01", completed=True)],
            by_hand=["no task with its date"],
        )

    def test_ticked_rem_of_a_double_name_still_waits(self):
        self.check(
            [task("A", "2030-01-01"), task("A", "2030-01-02")],
            [rem("A", "2030-01-01", completed=True)],
            by_hand=["one name", "mark done"],
        )

    def test_removed_time_is_left_to_the_user(self):
        self.check(
            [task("A", "2030-01-01")],
            [rem("A", "2030-01-01", time="10:00")],
            by_hand=["no time now"],
        )

    def test_rem_that_exists_twice_is_skipped(self):
        self.check(
            [task("A", "2030-01-02")],
            [rem("A", "2030-01-01"), rem("A", "2030-01-02")],
            by_hand=["exists twice"],
        )

    def test_same_name_twice_is_skipped(self):
        self.check(
            [task("A", "2030-01-01"), task("A", "2030-01-02")],
            [],
            by_hand=["one name"],
        )


class RemTasksTest(unittest.TestCase):
    def test_name_and_body(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = pathlib.Path(tmp).resolve() / "V"
            root = vault / "Tasks"
            root.mkdir(parents=True)
            (root / "Main.md").write_text(
                "- [ ] Gift: Книга — red one #tag ⏰ 10:00 📅 2030-01-02 🆔 abc12\n"
                "  - a detail\n"
                "- [ ] No date\n"
            )
            got, undated = tasks.rem_tasks([root], vault)
        self.assertEqual((undated["name"], undated["date"]), ("No date", ""))
        self.assertEqual(got["name"], "Gift: Книга — red one")
        self.assertEqual((got["date"], got["time"]), ("2030-01-02", "10:00"))
        self.assertEqual(got["body"], BODY)

    def read(self, text):
        with tempfile.TemporaryDirectory() as tmp:
            vault = pathlib.Path(tmp).resolve()
            (vault / "Main.md").write_text(text)
            return [(t["name"], t["date"]) for t in tasks.rem_tasks([vault], vault)]

    def test_task_ids_leave_the_name(self):
        self.assertEqual(
            self.read("- [ ] A 🆔 abc12📅 2030-01-02\n"), [("A", "2030-01-02")]
        )
        self.assertEqual(
            self.read("- [ ] A ⛔ id1, id2 📅 2030-01-02\n"), [("A", "2030-01-02")]
        )

    def test_impossible_date_counts_as_none(self):
        for date in ("2030-02-31", "0030-01-02"):
            self.assertEqual(self.read(f"- [ ] A 📅 {date}\n"), [("A", "")])
            self.assertEqual(self.read(f"- [x] A 📅 {date}\n"), [])

    def test_archives_give_only_finished_tasks_of_the_vault(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp).resolve()
            roots = [tmp / "V" / "Tasks", tmp / "V" / "Archive", tmp / "Other"]
            for root in roots:
                root.mkdir(parents=True)
            for root in roots[1:]:
                (root / "Main.md").write_text(
                    f"- [ ] Open 📅 2030-01-02\n- [x] {root.name} 📅 2030-01-02\n"
                )
            got = tasks.rem_tasks(roots, tmp / "V")
        self.assertEqual([t["name"] for t in got], ["Archive"])


if __name__ == "__main__":
    unittest.main()
