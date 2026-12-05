#!/usr/bin/env python3
"""Tests of the project registry (ADR-017): pure parse/validate/render logic."""

from __future__ import annotations

import json
import unittest

from groundwork.frontdesk import (
    ProjectInputError,
    add_project,
    find_project,
    make_project,
    parse_registry,
    remove_project,
    render_registry,
)
from groundwork.frontdesk.projects import MAX_PARALLEL_LIMIT


def project(name: str = "alpha", repo: str = "acme/alpha", work: str = "/w/alpha", **kwargs):
    return make_project(name, repo, work, **kwargs)


class MakeProjectTests(unittest.TestCase):
    def test_defaults_follow_the_desktop_binding_convention(self) -> None:
        item = project()
        self.assertEqual(item.controller_clone, "/w/alpha-controller")
        self.assertEqual(item.tickets_dir, "/w/alpha-tickets")
        self.assertEqual(item.trusted_ref, "origin/main")
        self.assertEqual(item.max_parallel, 1)

    def test_paths_are_normalised(self) -> None:
        self.assertEqual(project(work="/w//alpha/./").work_clone, "/w/alpha")

    def test_invalid_values_are_rejected(self) -> None:
        bad = (
            {"name": "Alpha"},
            {"name": "1a"},
            {"name": ""},
            {"name": "a" * 33},
            {"repo": "no-slash"},
            {"repo": "acme/alpha extra"},
            {"work": "relative/alpha"},
            {"work": "/w/../alpha"},
            {"work": "/"},
            {"work": "/w/al\x00pha"},
            {"controller_clone": "/w/alpha"},
            {"controller_clone": "/w/alpha/ctl"},
            {"controller_clone": "ctl"},
            {"tickets_dir": "/w/alpha/tickets"},
            {"tickets_dir": "/w/alpha-controller/t"},
            {"trusted_ref": "main..evil"},
            {"trusted_ref": "-rf"},
            {"trusted_ref": ""},
            {"max_parallel": 0},
            {"max_parallel": MAX_PARALLEL_LIMIT + 1},
            {"max_parallel": True},
            {"max_parallel": "2"},
        )
        for case in bad:
            with self.subTest(case=case):
                kwargs = dict(case)
                name = kwargs.pop("name", "alpha")
                repo = kwargs.pop("repo", "acme/alpha")
                work = kwargs.pop("work", "/w/alpha")
                with self.assertRaises(ProjectInputError):
                    make_project(name, repo, work, **kwargs)


class RegistryTests(unittest.TestCase):
    def test_round_trip(self) -> None:
        items = (project(), project("beta", "acme/beta", "/w/beta", max_parallel=3))
        self.assertEqual(parse_registry(render_registry(items)), items)

    def test_empty_text_is_an_empty_registry(self) -> None:
        self.assertEqual(parse_registry(""), ())
        self.assertEqual(parse_registry("  \n"), ())

    def test_malformed_registries_are_rejected(self) -> None:
        good = json.loads(render_registry([project()]))
        cases = {
            "not json": "{",
            "list": "[]",
            "version": json.dumps({**good, "schema_version": 2}),
            "extra top key": json.dumps({**good, "x": 1}),
            "no projects": json.dumps({"schema_version": 1}),
            "extra project key": json.dumps(
                {**good, "projects": [{**good["projects"][0], "token": "x"}]}
            ),
            "project not object": json.dumps({"schema_version": 1, "projects": ["a"]}),
            "duplicate name": json.dumps(
                {"schema_version": 1, "projects": good["projects"] * 2}
            ),
        }
        for label, text in cases.items():
            with self.subTest(label):
                with self.assertRaises(ProjectInputError):
                    parse_registry(text)

    def test_duplicate_repository_or_controller_is_rejected(self) -> None:
        first = project()
        same_repo = project("beta", "acme/alpha", "/w/beta")
        same_controller = project("gamma", "acme/gamma", "/w/gamma", controller_clone="/w/alpha-controller")
        for other in (same_repo, same_controller):
            with self.assertRaises(ProjectInputError):
                add_project((first,), other)

    def test_add_replace_remove_find(self) -> None:
        first = project()
        with self.assertRaises(ProjectInputError):
            add_project((first,), project(max_parallel=2))
        updated = add_project((first,), project(max_parallel=2), replace=True)
        self.assertEqual(find_project(updated, "alpha").max_parallel, 2)
        both = add_project(updated, project("beta", "acme/beta", "/w/beta"))
        self.assertEqual([item.name for item in both], ["alpha", "beta"])
        self.assertEqual([item.name for item in remove_project(both, "alpha")], ["beta"])
        with self.assertRaises(ProjectInputError):
            remove_project(both, "missing")
        with self.assertRaises(ProjectInputError):
            find_project(both, "missing")


if __name__ == "__main__":
    unittest.main()
