"""Unit tests for the action. They use a fake page, so nothing is loaded from GitHub."""

import asyncio
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import fetch_dependents as fd  # noqa: E402


class FakePage:
    """Stands in for a Playwright page. `responses` has the link texts or exceptions per repo, in order."""

    def __init__(self, responses):
        self.responses = {repo: list(items) for repo, items in responses.items()}
        self.visited = []

    async def goto(self, url, **_):
        self.repo = url.removeprefix("https://github.com/").removesuffix("/network/dependents")
        self.visited.append(self.repo)

    def get_by_role(self, role, name):
        self.link_name = name
        return self

    @property
    def first(self):
        return self

    async def text_content(self, **_):
        response = self.responses[self.repo].pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class ActionTestCase(unittest.TestCase):
    """Runs every test in an empty folder, without delays and with the log captured in self.log."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)

        self.log = io.StringIO()
        patches = [
            mock.patch.dict(os.environ, {"GITHUB_WORKSPACE": temp.name}, clear=True),
            mock.patch.object(fd, "PAGE_DELAY_SECONDS", 0),
            mock.patch.object(fd, "RETRY_DELAY_SECONDS", 0),
            contextlib.redirect_stdout(self.log),
        ]
        for patch in patches:
            patch.__enter__()
            self.addCleanup(patch.__exit__, None, None, None)


class ResolveReposTests(ActionTestCase):
    def write_scope(self, included):
        scope = {"github.com": {"org": {"included": included}}}
        (self.folder / "scope.json").write_text(json.dumps(scope), encoding="utf-8")
        os.environ["INPUT_SCOPE_FILE"] = "scope.json"

    def assert_input_error(self, message):
        with self.assertRaises(SystemExit) as error:
            fd.resolve_repos()
        self.assertEqual(error.exception.code, 1)
        self.assertIn("::error::" + message, self.log.getvalue())

    def test_inline_repos(self):
        os.environ["INPUT_REPOS"] = '["org/a", "org/b"]'
        self.assertEqual(fd.resolve_repos(), ["org/a", "org/b"])

    def test_scope_file(self):
        self.write_scope(["a", "b"])
        self.assertEqual(fd.resolve_repos(), ["org/a", "org/b"])

    def test_both_inputs_are_merged_without_duplicates(self):
        os.environ["INPUT_REPOS"] = '["org/b", "org/c", "org/c"]'
        self.write_scope(["a", "b"])
        self.assertEqual(fd.resolve_repos(), ["org/b", "org/c", "org/a"])

    def test_no_input(self):
        self.assert_input_error("No repositories specified")

    def test_invalid_json(self):
        os.environ["INPUT_REPOS"] = "org/a"
        self.assert_input_error("Failed to parse repos input")

    def test_json_that_is_not_an_array(self):
        os.environ["INPUT_REPOS"] = '{"org": "a"}'
        self.assert_input_error("repos input must be a JSON array")

    def test_missing_scope_file(self):
        os.environ["INPUT_SCOPE_FILE"] = "missing.json"
        self.assert_input_error("scope-file not found")


class ParseCountTests(unittest.TestCase):
    def test_counts(self):
        cases = {
            "0 Repositories": 0,
            "1 Repository": 1,
            "426 Repositories": 426,
            "1,048 Repositories": 1048,
            "1,234,567 Repositories": 1234567,
            "\n      1,048\n      Repositories\n    ": 1048,
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(fd.parse_count(text), expected)

    def test_text_without_a_count_is_an_error(self):
        for text in ["Repositories", "", None, "12 Packages"]:
            with self.subTest(text=text), self.assertRaises(ValueError):
                fd.parse_count(text)


class FetchAllTests(ActionTestCase):
    def fetch(self, responses, repos=None):
        self.page = FakePage(responses)
        return asyncio.run(fd.fetch_all(self.page, repos or list(responses)))

    def test_counts(self):
        counts, failures = self.fetch({"org/a": ["1,048 Repositories"], "org/b": ["0 Repositories"]})
        self.assertEqual(counts, {"org/a": 1048, "org/b": 0})
        self.assertEqual(failures, {})

    def test_link_name_matches_counts_with_a_thousands_separator(self):
        self.fetch({"org/a": ["1,048 Repositories"]})
        self.assertRegex("1,048 Repositories", self.page.link_name)
        self.assertNotRegex("12 Packages", self.page.link_name)

    def test_retry_after_an_error(self):
        counts, failures = self.fetch({"org/a": [TimeoutError("slow"), "5 Repositories"]})
        self.assertEqual(counts, {"org/a": 5})
        self.assertEqual(failures, {})

    def test_load_failure_does_not_stop_the_other_repos(self):
        error = TimeoutError("Timeout 10000ms exceeded.\nCall log:\n  - waiting for link")
        counts, failures = self.fetch({"org/a": [error] * 3, "org/b": ["7 Repositories"]})
        self.assertEqual(counts, {"org/b": 7})
        self.assertEqual(failures, {"org/a": "Timeout 10000ms exceeded."})
        self.assertEqual(self.page.visited, ["org/a"] * 3 + ["org/b"])
        self.assertIn("::warning::Could not load the dependents count for org/a", self.log.getvalue())

    def test_text_that_cannot_be_parsed_is_a_failure_and_not_zero(self):
        counts, failures = self.fetch({"org/a": ["Repositories"] * 3})
        self.assertEqual(counts, {})
        self.assertEqual(failures, {"org/a": "could not read a count from 'Repositories'"})

    def test_invalid_repo_format_is_a_failure(self):
        counts, failures = self.fetch({"org/a": ["7 Repositories"]}, ["no-org", "org/a"])
        self.assertEqual(counts, {"org/a": 7})
        self.assertEqual(list(failures), ["no-org"])


class PreviousCountsTests(ActionTestCase):
    def load(self, content):
        path = self.folder / "usage.json"
        path.write_text(content, encoding="utf-8")
        return fd.load_previous_counts(path)

    def test_existing_file(self):
        self.assertEqual(self.load('{"org/a": 5, "org/b": 0}'), {"org/a": 5, "org/b": 0})

    def test_missing_file(self):
        self.assertEqual(fd.load_previous_counts(self.folder / "missing.json"), {})
        self.assertEqual(self.log.getvalue(), "")

    def test_unusable_file_gives_a_warning(self):
        for content in ["", "not json", "[1, 2]"]:
            with self.subTest(content=content):
                self.log.truncate(0)
                self.assertEqual(self.load(content), {})
                self.assertIn("::warning::", self.log.getvalue())

    def test_values_that_are_not_counts_are_ignored(self):
        self.assertEqual(self.load('{"org/a": 5, "org/b": "6", "org/c": null, "org/d": true}'), {"org/a": 5})


class CalculateChangesTests(unittest.TestCase):
    def test_changes(self):
        previous = {"up": 10, "down": 10, "same": 10, "from-zero": 0, "removed": 10}
        current = {"up": 15, "down": 7, "same": 10, "from-zero": 2, "new": 3}
        self.assertEqual(
            fd.calculate_changes(previous, current),
            {"up": 5, "down": -3, "same": 0, "from-zero": 2},
        )

    def test_first_run(self):
        self.assertEqual(fd.calculate_changes({}, {"org/a": 5}), {})


class WriteResultsTests(ActionTestCase):
    def write(self, counts, failures):
        """Write the results and return (output file, outputs, summary)."""
        output = self.folder / "output"
        summary = self.folder / "summary"
        output.unlink(missing_ok=True)
        summary.unlink(missing_ok=True)
        os.environ["GITHUB_OUTPUT"] = str(output)
        os.environ["GITHUB_STEP_SUMMARY"] = str(summary)

        path = self.folder / "reports" / "usage.json"
        fd.write_results(path, "reports/usage.json", counts, failures)

        outputs = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
        return json.loads(path.read_text(encoding="utf-8")), outputs, summary.read_text(encoding="utf-8")

    def test_first_run(self):
        saved, outputs, summary = self.write({"org/a": 1048}, {})
        self.assertEqual(saved, {"org/a": 1048})
        self.assertEqual(json.loads(outputs["results"]), {"org/a": 1048})
        self.assertEqual(outputs["output-file"], "reports/usage.json")
        self.assertEqual(outputs["failed-repos"], "[]")
        self.assertEqual(outputs["changes"], "{}")
        self.assertIn("| [org/a](https://github.com/org/a/network/dependents) | 1048 |\n", summary)
        self.assertIn("No counts from an earlier run", summary)
        self.assertNotIn("Failed repositories", summary)

    def test_second_run_with_changed_new_and_failed_repos(self):
        self.write({"org/up": 10, "org/down": 10, "org/same": 10, "org/failed": 42}, {})
        counts = {"org/up": 15, "org/down": 7, "org/same": 10, "org/new": 3}
        saved, outputs, summary = self.write(counts, {"org/failed": "a | b", "no-org": "invalid"})

        # The file and `results` stay a flat map with only the counts that were loaded
        self.assertEqual(saved, counts)
        self.assertEqual(json.loads(outputs["results"]), counts)
        self.assertEqual(json.loads(outputs["failed-repos"]), ["no-org", "org/failed"])
        self.assertEqual(json.loads(outputs["changes"]), {"org/up": 5, "org/down": -3, "org/same": 0})

        self.assertIn("/org/up/network/dependents) | 15 | 10 | +5 |", summary)
        self.assertIn("/org/down/network/dependents) | 7 | 10 | -3 |", summary)
        self.assertIn("/org/same/network/dependents) | 10 | 10 | 0 |", summary)
        self.assertIn("/org/new/network/dependents) | 3 | - | new |", summary)
        self.assertIn("| org/failed | 42 | a \\| b |", summary)
        self.assertIn("| no-org | - | invalid |", summary)
        self.assertIn("*4 repositories scanned, 2 failed*", summary)

    def test_all_repos_failed(self):
        saved, outputs, _ = self.write({}, {"org/a": "Timeout"})
        self.assertEqual(saved, {})
        self.assertEqual(outputs["results"], "{}")
        self.assertEqual(outputs["failed-repos"], '["org/a"]')


if __name__ == "__main__":
    unittest.main()
