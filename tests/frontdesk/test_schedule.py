#!/usr/bin/env python3
"""Tests of the goal-level scheduler (ADR-017): pure logic, no process, no network."""

from __future__ import annotations

import unittest

from groundwork.frontdesk import ScheduleInputError, parse_units, plan_waves


def plan(items: list[dict], **kwargs):
    kwargs.setdefault("max_parallel", 4)
    return plan_waves(parse_units(items), **kwargs)


class ParallelismTests(unittest.TestCase):
    def test_independent_issues_share_one_wave(self) -> None:
        result = plan(
            [
                {"id": 1, "paths": ["docs"]},
                {"id": 2, "paths": ["src/a"]},
                {"id": 3, "paths": ["tests"]},
            ]
        )
        self.assertEqual(result.waves, (("1", "2", "3"),))
        self.assertEqual(result.decision, "PLANNED")
        self.assertEqual(result.exit_code, 0)

    def test_wave_never_exceeds_max_parallel(self) -> None:
        items = [{"id": n, "paths": [f"d{n}"]} for n in range(1, 6)]
        result = plan(items, max_parallel=2)
        self.assertEqual(result.waves, (("1", "2"), ("3", "4"), ("5",)))

    def test_a_dependency_is_satisfied_only_by_an_earlier_wave(self) -> None:
        result = plan(
            [
                {"id": 1, "paths": ["a"]},
                {"id": 2, "paths": ["b"], "depends_on": [1]},
                {"id": 3, "paths": ["c"], "depends_on": [2]},
            ]
        )
        self.assertEqual(result.waves, (("1",), ("2",), ("3",)))

    def test_overlapping_paths_are_never_in_the_same_wave(self) -> None:
        for left, right in (
            ("src", "src"),
            ("src", "src/a.py"),
            ("src/a/b", "src/a"),
            ("SRC/A", "src/a/b"),  # case-insensitive filesystems
            ("./src//a", "src/a/c"),
        ):
            with self.subTest(left=left, right=right):
                result = plan([{"id": 1, "paths": [left]}, {"id": 2, "paths": [right]}])
                self.assertEqual(result.waves, (("1",), ("2",)))

    def test_prefix_without_a_separator_is_not_an_overlap(self) -> None:
        result = plan([{"id": 1, "paths": ["src/app"]}, {"id": 2, "paths": ["src/apple"]}])
        self.assertEqual(result.waves, (("1", "2"),))

    def test_an_issue_without_declared_paths_runs_alone(self) -> None:
        result = plan(
            [
                {"id": 1, "paths": ["a"]},
                {"id": 2},
                {"id": 3, "paths": ["c"]},
            ]
        )
        self.assertEqual(result.waves, (("1", "3"), ("2",)))

    def test_a_root_path_conflicts_with_everything(self) -> None:
        result = plan([{"id": 1, "paths": ["."]}, {"id": 2, "paths": ["docs"]}])
        self.assertEqual(result.waves, (("1",), ("2",)))

    def test_order_is_deterministic_and_follows_the_input(self) -> None:
        items = [{"id": 9, "paths": ["x"]}, {"id": 2, "paths": ["y"]}]
        self.assertEqual(plan(items).waves, (("9", "2"),))


class HumanBoundaryTests(unittest.TestCase):
    def test_risk_above_the_front_desk_ceiling_needs_a_person(self) -> None:
        result = plan([{"id": 1, "paths": ["a"], "risk": "R2"}, {"id": 2, "paths": ["b"]}])
        self.assertEqual(result.waves, (("2",),))
        self.assertEqual([unit for unit, _ in result.needs_human], ["1"])
        self.assertEqual(result.decision, "NEEDS_HUMAN")
        self.assertEqual(result.exit_code, 3)

    def test_r0_and_r1_are_schedulable(self) -> None:
        result = plan([{"id": 1, "paths": ["a"], "risk": "R0"}, {"id": 2, "paths": ["b"], "risk": "R1"}])
        self.assertEqual(result.waves, (("1", "2"),))

    def test_verification_surface_paths_need_a_person(self) -> None:
        for path in (
            ".agents/verification/manifest.json",
            ".agents/skills/deliver-change/scripts/verify_repo.py",
            "AGENTS.md",
            ".Agents/Verification",
        ):
            with self.subTest(path=path):
                result = plan([{"id": 1, "paths": [path]}])
                self.assertEqual(result.waves, ())
                self.assertEqual([unit for unit, _ in result.needs_human], ["1"])

    def test_dependents_of_a_human_item_are_blocked_transitively(self) -> None:
        result = plan(
            [
                {"id": 1, "paths": ["a"], "risk": "R3"},
                {"id": 2, "paths": ["b"], "depends_on": [1]},
                {"id": 3, "paths": ["c"], "depends_on": [2]},
                {"id": 4, "paths": ["d"]},
            ]
        )
        self.assertEqual(result.waves, (("4",),))
        self.assertEqual([unit for unit, _ in result.blocked], ["2", "3"])
        self.assertEqual(result.exit_code, 3)

    def test_a_ceiling_can_be_lowered_but_the_input_cannot_raise_it(self) -> None:
        result = plan([{"id": 1, "paths": ["a"], "risk": "R1"}], risk_ceiling="R0")
        self.assertEqual(result.waves, ())
        self.assertEqual([unit for unit, _ in result.needs_human], ["1"])


class InputErrorTests(unittest.TestCase):
    def assertRejected(self, items, **kwargs) -> None:
        with self.assertRaises(ScheduleInputError):
            plan(items, **kwargs)

    def test_cycle_self_and_unknown_dependencies(self) -> None:
        self.assertRejected(
            [{"id": 1, "depends_on": [2]}, {"id": 2, "depends_on": [1]}]
        )
        self.assertRejected([{"id": 1, "depends_on": [1]}])
        self.assertRejected([{"id": 1, "depends_on": [7]}])

    def test_malformed_items(self) -> None:
        self.assertRejected([])
        self.assertRejected("not a list")
        self.assertRejected([{"paths": ["a"]}])
        self.assertRejected([{"id": "../x"}])
        self.assertRejected([{"id": 1}, {"id": 1}])
        self.assertRejected([{"id": 1, "risk": "R9"}])
        self.assertRejected([{"id": 1, "surprise": True}])
        self.assertRejected([{"id": 1, "paths": "docs"}])
        self.assertRejected([{"id": True}])

    def test_unsafe_or_uncomparable_paths(self) -> None:
        for path in ("/etc/passwd", "../outside", "a/../b", "src/*.py", "docs/**", "", " ", "C:\\x"):
            with self.subTest(path=path):
                self.assertRejected([{"id": 1, "paths": [path]}])

    def test_max_parallel_bounds(self) -> None:
        for value in (0, 5, -1, True, "2"):
            with self.subTest(value=value):
                self.assertRejected([{"id": 1, "paths": ["a"]}], max_parallel=value)

    def test_too_many_items(self) -> None:
        self.assertRejected([{"id": n, "paths": [f"d{n}"]} for n in range(65)])

    def test_items_may_be_wrapped_in_an_object(self) -> None:
        self.assertEqual(len(parse_units({"items": [{"id": 1}]})), 1)


if __name__ == "__main__":
    unittest.main()
