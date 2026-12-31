import gzip
import io
import json
import os
import re
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

from nixkeeper_versions import releases

NOW = datetime(2026, 10, 8, 4, 10, tzinfo=UTC)
# As nixkeeper.inferred.github_check works them out (2026-10-07's proof).
CHECKS = {
    "whisky": {
        "repo": "Whisky-App/Whisky",
        "tags": r"^v([0-9]+(?:[.][0-9]+)+)$",
        "version": "2.3.5",
    },
    "python313Packages.azure-search-documents": {
        "repo": "Azure/azure-sdk-for-python",
        "tags": r"^azure\-search\-documents_([0-9]+(?:[.][0-9]+)+)$",
        "version": "11.5.2",
    },
    "gone": {
        "repo": "someone/gone",
        "tags": r"^([0-9]+(?:[.][0-9]+)+)$",
        "version": "1.0",
    },
}


class Keys(unittest.TestCase):
    def test_prefix_and_key(self):
        self.assertEqual(releases.prefix(CHECKS["whisky"]["tags"]), "v")
        self.assertEqual(
            releases.key(CHECKS["python313Packages.azure-search-documents"]),
            "Azure/azure-sdk-for-python|azure-search-documents_",
        )
        self.assertEqual(releases.key(CHECKS["gone"]), "someone/gone|")

    def test_query_filters_monorepo_tags(self):
        q = releases.query(
            [
                "Whisky-App/Whisky|v",
                "Azure/azure-sdk-for-python|azure-search-documents_",
            ]
        )
        self.assertIn('r0: repository(owner: "Whisky-App", name: "Whisky")', q)
        self.assertIn('query: "azure-search-documents_"', q)
        self.assertNotIn('query: "v"', q)  # a one-letter prefix filters nothing
        self.assertIn("rateLimit { remaining }", q)

    def test_sets_are_left_to_their_own_sources(self):
        self.assertTrue(releases.in_bulk_set("haskellPackages.aeson"))
        self.assertTrue(releases.in_bulk_set("darwin.foo"))
        self.assertFalse(releases.in_bulk_set("python313Packages.requests"))
        self.assertFalse(releases.in_bulk_set("whisky"))
        # rubyPackages for another Ruby: the same set.
        self.assertTrue(releases.in_bulk_set("rubyPackages_3_4.rails"))
        self.assertEqual(releases.set_of("rubyPackages_4_0.rails"), "rubyPackages")
        self.assertIsNone(releases.set_of("whisky"))

    def test_sources_read_in_the_sets_named_by_them(self):
        # Their sources say which extension or gem each attribute is.
        self.assertTrue(releases.evaluates("gnomeExtensions.dash-to-dock"))
        self.assertTrue(releases.evaluates("rubyPackages_4_0.rails"))
        self.assertTrue(releases.evaluates("whisky"))
        self.assertFalse(releases.evaluates("haskellPackages.aeson"))


class Newest(unittest.TestCase):
    def test_the_newest_matching_tag_and_the_release(self):
        repo = {
            "tags": ["v2.4.0-rc1", "v2.4.0", "nightly", "v2.3.5"],
            "release": "v2.3.5",
        }
        self.assertEqual(
            releases.newest(CHECKS["whisky"], repo),
            {"tag": "2.4.0", "release": "2.3.5"},
        )
        # No release, or one that doesn't match the scheme: tags only.
        self.assertEqual(
            releases.newest(CHECKS["whisky"], {"tags": ["v1.0"]}), {"tag": "1.0"}
        )
        self.assertEqual(
            releases.newest(CHECKS["whisky"], {"tags": [], "release": "nightly"}), {}
        )

    def test_tags_writing_the_version_with_another_separator(self):
        # expat's R_2_11_0 for nixpkgs' 2.11.0 (inferred.separator).
        check = {
            "tags": "^R_([0-9]+(?:[_][0-9]+)+)$",
            "separator": {"tag": "_", "version": "."},
        }
        repo = {"tags": ["R_2_9_9", "R_2_11_0", "R_2_10_0"], "release": "R_2_10_0"}
        self.assertEqual(
            releases.newest(check, repo), {"tag": "2.11.0", "release": "2.10.0"}
        )


class Due(unittest.TestCase):
    def test_all_never_read_then_outdated_then_the_longest_unread(self):
        keys = {f"r{i}|" for i in range(6)}
        repos = {k: {"read": "2026-10-10"} for k in keys if k != "r5|"}
        # r1 and r3 weren't reached by the last run, cut short.
        repos["r1|"] = repos["r3|"] = {"read": "2026-10-09"}
        self.assertEqual(
            releases.due(keys, repos, {"r4|"}),
            # r5 never read, r4 outdated, then the oldest read, by name.
            ["r5|", "r4|", "r1|", "r3|", "r0|", "r2|"],
        )

    def test_elsewhere_the_longest_since_read_or_tried_first(self):
        repos = {
            "a|": {"read": "2026-10-10"},
            "b|": {"read": "2026-10-09"},
            "c|": {"read": "2026-10-01"},
        }
        # c and e always fail, e never read: tried in the day's first run, so
        # after a, which it read.
        tried = {"c|": "2026-10-10", "e|": "2026-10-10"}
        self.assertEqual(
            releases.elsewhere_order(["e|", "d|", "c|", "a|", "b|"], repos, tried),
            ["d|", "b|", "a|", "e|", "c|"],  # d never read nor tried
        )


class Update(unittest.TestCase):
    def setUp(self):
        for patcher in (
            mock.patch("sys.stderr", io.StringIO()),
            mock.patch.object(releases.time, "sleep"),
            mock.patch.object(releases, "MIN_CHECKS", 1),
            mock.patch.dict(os.environ, {"GITHUB_TOKEN": "token"}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_update(self, d, answers, now=NOW, outdated=(), checks=CHECKS):
        def graphql(token, query, variables):
            self.assertEqual(token, "token")
            data = {"rateLimit": {"remaining": 900}}
            for i in range(len(answers)):
                if f"r{i}:" in query:
                    data[f"r{i}"] = answers[i]
            return data

        with (
            mock.patch.object(releases.nixpkgs, "channel_revision", return_value="abc"),
            mock.patch.object(
                releases.nixpkgs, "load_index", return_value={a: {} for a in CHECKS}
            ),
            mock.patch.object(releases, "evaluate", return_value=checks) as evaluated,
            mock.patch.object(releases.github, "graphql", side_effect=graphql),
        ):
            meta = releases.update(d, now, outdated)
        return meta, evaluated.called

    def test_evaluated_read_and_written(self):
        answers = [
            # Sorted keys: Azure..., Whisky..., someone/gone.
            {
                # Only cased differently: the same repository.
                "nameWithOwner": "azure/azure-sdk-for-python",
                "refs": {"nodes": [{"name": "azure-search-documents_11.6.0"}]},
            },
            {
                "nameWithOwner": "Whisky-App/Whisky",
                "refs": {"nodes": [{"name": "v2.4.0"}]},
                "latestRelease": {"tagName": "v2.4.0"},
            },
            None,  # gone
        ]
        with tempfile.TemporaryDirectory() as d:
            meta, evaluated = self.run_update(d, answers)
            self.assertTrue(evaluated)
            self.assertEqual((meta["packages"], meta["read"]), (3, 3))
            with gzip.open(os.path.join(d, releases.FILE), "rt") as f:
                found = json.load(f)
        self.assertEqual(
            found["packages"]["whisky"],
            {
                "repo": "Whisky-App/Whisky",
                "version": "2.3.5",
                "tag": "2.4.0",
                "release": "2.4.0",
                "read": "2026-10-08",
            },
        )
        self.assertEqual(
            found["packages"]["python313Packages.azure-search-documents"]["tag"],
            "11.6.0",
        )
        self.assertNotIn(
            "movedTo", found["packages"]["python313Packages.azure-search-documents"]
        )
        # Not found once: not gone yet.
        self.assertNotIn("gone", found["packages"]["gone"])
        self.assertEqual(found["gone"], [])
        self.assertEqual(
            (found["revision"], found["evaluatedAt"]), ("abc", NOW.isoformat())
        )

    def test_gone_when_not_found_twice_in_a_row(self):
        answers = [{"refs": {"nodes": []}}, {"refs": {"nodes": []}}, None]
        later = NOW + timedelta(hours=12)
        with tempfile.TemporaryDirectory() as d:
            self.run_update(d, answers)
            self.run_update(d, answers, later)
            with gzip.open(os.path.join(d, releases.FILE), "rt") as f:
                found = json.load(f)
        self.assertEqual(
            found["packages"]["gone"],
            {
                "repo": "someone/gone",
                "version": "1.0",
                "gone": True,
                "read": "2026-10-08",
            },
        )
        self.assertEqual(found["gone"], ["someone/gone"])

    def test_a_query_github_fails_makes_nothing_gone(self):
        # 2026-10-27: "Something went wrong while executing your query", and
        # every repository of that query null, or left out.
        tagged = {"refs": {"nodes": [{"name": "v2.4.0"}]}}
        later = NOW + timedelta(hours=12)
        with tempfile.TemporaryDirectory() as d:
            self.run_update(d, [tagged, tagged, tagged])
            self.run_update(d, [None, None, None], later)
            with gzip.open(os.path.join(d, releases.FILE), "rt") as f:
                found = json.load(f)
            self.assertEqual(found["gone"], [])
            self.assertEqual(found["packages"]["whisky"]["tag"], "2.4.0")
            with mock.patch.object(releases.github, "graphql", return_value={}):
                releases.update(d, later + timedelta(hours=12))
            with gzip.open(os.path.join(d, releases.FILE), "rt") as f:
                found = json.load(f)
        self.assertEqual(found["gone"], [])

    def test_archived_and_moved(self):
        answers = [
            {"nameWithOwner": "Azure/azure-sdk-for-python", "isArchived": True},
            # GitHub answers for the old name with where it redirects.
            {"nameWithOwner": "Whisky-Org/Whisky", "refs": {"nodes": []}},
            {"nameWithOwner": "someone/gone", "isArchived": False},
        ]
        with tempfile.TemporaryDirectory() as d:
            self.run_update(d, answers)
            with gzip.open(os.path.join(d, releases.FILE), "rt") as f:
                packages = json.load(f)["packages"]
        azure = packages["python313Packages.azure-search-documents"]
        self.assertEqual((azure.get("archived"), azure.get("movedTo")), (True, None))
        whisky = packages["whisky"]
        self.assertEqual(
            (whisky.get("archived"), whisky.get("movedTo")), (None, "Whisky-Org/Whisky")
        )
        self.assertNotIn("archived", packages["gone"])
        self.assertNotIn("gone", packages["gone"])

    def test_query_asks_name_and_archived(self):
        q = releases.query(["Whisky-App/Whisky|v"])
        self.assertIn("nameWithOwner isArchived", q)

    def test_evaluated_weekly(self):
        answers = [{"refs": {"nodes": []}}] * 3
        with tempfile.TemporaryDirectory() as d:
            self.run_update(d, answers)
            _, evaluated = self.run_update(d, answers, NOW + timedelta(days=1))
            self.assertFalse(evaluated)
            _, evaluated = self.run_update(d, answers, NOW + timedelta(days=7))
            self.assertTrue(evaluated)

    def test_no_evaluation_yet_nothing_read(self):
        """The channel's answer cut short on the very first run."""
        with (
            tempfile.TemporaryDirectory() as d,
            mock.patch.object(
                releases.nixpkgs, "channel_revision", side_effect=EOFError("cut short")
            ),
        ):
            self.assertIsNone(releases.update(d, NOW))
            self.assertEqual(os.listdir(d), [])

    def test_no_token_nothing_read(self):
        with (
            tempfile.TemporaryDirectory() as d,
            mock.patch.dict(os.environ, clear=True),
        ):
            meta, _ = self.run_update(d, [])
            self.assertIsNone(meta)
            self.assertIsNone(releases.read(d))

    def test_github_down_keeps_what_it_had(self):
        with tempfile.TemporaryDirectory() as d:
            self.run_update(d, [{"refs": {"nodes": [{"name": "v2.4.0"}]}}] * 3)
            with (
                mock.patch.object(
                    releases.github, "graphql", side_effect=OSError("down")
                ),
                mock.patch.object(releases, "evaluate", return_value=CHECKS),
            ):
                meta = releases.update(d, NOW + timedelta(days=1))
            self.assertEqual(meta["read"], 0)
            self.assertEqual(
                releases.read(d)["packages"]["whisky"]["read"], "2026-10-08"
            )

    def test_other_forges_written_apart_and_gone_after_two_runs(self):
        # Packages from GitLab instances and Codeberg: read through
        # forges.py, written apart from GitHub's ("elsewhere").
        lab = {
            "forge": "gitlab",
            "repo": "gitlab.com/expliot_framework/expliot",
            "tags": r"^([0-9]+(?:[.][0-9]+)+)$",
            "version": "0.11.0",
        }
        berg = {
            "forge": "forgejo",
            "repo": "codeberg.org/o/gone",
            "tags": r"^([0-9]+(?:[.][0-9]+)+)$",
            "version": "1.0",
        }
        checks = {**CHECKS, "expliot": lab, "gone-berg": berg}
        answers = {
            "gitlab:gitlab.com/expliot_framework/expliot|": {
                "tags": ["0.11.1"],
                "archived": True,
                "read": "2026-10-08",
            },
            "forgejo:codeberg.org/o/gone|": None,
        }
        github = [{"refs": {"nodes": []}}] * 3
        with (
            tempfile.TemporaryDirectory() as d,
            mock.patch.object(releases.forges, "read", return_value=answers),
        ):
            self.run_update(d, github, checks=checks)
            first = releases.read(d)
            self.run_update(d, github, NOW + timedelta(hours=12), checks=checks)
            second = releases.read(d)
        self.assertEqual(
            first["elsewhere"]["expliot"],
            {
                "forge": "gitlab",
                "repo": "gitlab.com/expliot_framework/expliot",
                "version": "0.11.0",
                "tag": "0.11.1",
                "archived": True,
                "read": "2026-10-08",
            },
        )
        self.assertNotIn("expliot", first["packages"])  # GitHub's only
        self.assertNotIn("gone", first["elsewhere"]["gone-berg"])  # not found once
        self.assertTrue(second["elsewhere"]["gone-berg"]["gone"])  # twice
        self.assertNotIn("codeberg.org/o/gone", second["gone"])  # GitHub's list

    def test_a_failed_read_elsewhere_is_remembered_until_read(self):
        berg = {
            "forge": "forgejo",
            "repo": "codeberg.org/o/slow",
            "tags": r"^([0-9]+(?:[.][0-9]+)+)$",
            "version": "1.0",
        }
        k = "forgejo:codeberg.org/o/slow|"
        github = [{"refs": {"nodes": []}}] * 3

        def fails(keys, today, failed):
            failed.update(keys)
            return {}

        def answers(keys, today, failed):
            return {k: {"tags": ["1.1"], "read": today}}

        with tempfile.TemporaryDirectory() as d:
            for reader, tried in ((fails, {k: "2026-10-08"}), (answers, {})):
                with mock.patch.object(releases.forges, "read", side_effect=reader):
                    self.run_update(d, github, checks={**CHECKS, "slow": berg})
                self.assertEqual(releases.read_state(d)["tried"], tried)
            self.assertEqual(releases.read(d)["elsewhere"]["slow"]["tag"], "1.1")

    def test_a_stale_release_elsewhere_is_left_out(self):
        # KDE's tellico, 2026-10-28: its latest release v3.5.5, its tags v4.3.
        kde = {
            "forge": "gitlab",
            "repo": "invent.kde.org/office/tellico",
            "tags": r"^v([0-9]+(?:[.][0-9]+)+)$",
            "version": "4.2.2",
        }
        answers = {
            "gitlab:invent.kde.org/office/tellico|v": {
                "tags": ["v4.3", "v4.2.2"],
                "release": "v3.5.5",
                "read": "2026-10-08",
            }
        }
        with (
            tempfile.TemporaryDirectory() as d,
            mock.patch.object(releases.forges, "read", return_value=answers),
        ):
            self.run_update(
                d, [{"refs": {"nodes": []}}] * 3, checks={**CHECKS, "tellico": kde}
            )
            entry = releases.read(d)["elsewhere"]["tellico"]
        self.assertEqual((entry["tag"], entry.get("release")), ("4.3", None))

    def test_state_from_before_evaluated_again(self):
        # Checks made before other forges counted: evaluated at once.
        with tempfile.TemporaryDirectory() as d:
            releases.write_json(
                d,
                releases.STATE,
                {"format": 1, "checks": CHECKS, "evaluatedAt": NOW.isoformat()},
            )
            _, evaluated = self.run_update(d, [{"refs": {"nodes": []}}] * 3)
        self.assertTrue(evaluated)


# As nixkeeper.inferred.pin_check works it out (2026-10-30's measurement).
PIN = {
    "repo": "alewmoose/2048-in-terminal",
    "tags": r"^(?:v)?([0-9]+(?:[.][0-9]+)+)$",
    "version": "0-unstable-2022-06-13",
    "commit": "b" * 40,
    "date": "2022-06-13",
}
PIN_KEY = "alewmoose/2048-in-terminal||" + "b" * 40


class Pins(unittest.TestCase):
    def setUp(self):
        for patcher in (
            mock.patch("sys.stderr", io.StringIO()),
            mock.patch.object(releases.time, "sleep"),
            mock.patch.object(releases, "MIN_CHECKS", 1),
            mock.patch.dict(os.environ, {"GITHUB_TOKEN": "token"}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_key_and_query(self):
        self.assertEqual(releases.key(PIN), PIN_KEY)
        self.assertTrue(releases.is_pin(PIN_KEY))
        self.assertFalse(releases.is_pin("Whisky-App/Whisky|v"))
        q = releases.query([PIN_KEY, "Whisky-App/Whisky|v"])
        self.assertIn('r0: repository(owner: "alewmoose", name: "2048-in-terminal")', q)
        self.assertIn(f'compare(headRef: "{"b" * 40}")', q)
        self.assertIn("latestRelease { tagName publishedAt }", q)
        self.assertEqual(q.count("compare("), 1)  # only the pin's
        self.assertNotIn("compare(", releases.query([PIN_KEY], compare=False))
        self.assertIn("committedDate", releases.query([PIN_KEY], compare=False))

    def test_evaluated_with_nixkeepers_pin_check(self):
        src = {
            "gitRepoUrl": "https://github.com/alewmoose/2048-in-terminal.git",
            "rev": "b" * 40,
            "version": "0-unstable-2022-06-13",
        }
        with mock.patch.object(
            releases.nixpkgs, "sources", return_value={"_2048-in-terminal": src}
        ):
            found = releases.evaluate("abc", ["_2048-in-terminal"])
        self.assertEqual(found, {"_2048-in-terminal": PIN})

    def test_evaluated_with_a_tags_separator(self):
        # expat's R_2_10_0 for 2.10.0: nixkeeper's check says the tags'
        # separator, kept, and its versions found are written as nixpkgs'.
        src = {
            "gitRepoUrl": "https://github.com/libexpat/libexpat.git",
            "tag": "R_2_10_0",
            "version": "2.10.0",
        }
        with mock.patch.object(
            releases.nixpkgs, "sources", return_value={"expat": src}
        ):
            found = releases.evaluate("abc", ["expat"])
        self.assertEqual(found["expat"]["separator"], {"tag": "_", "version": "."})
        self.assertEqual(
            releases.newest(found["expat"], {"tags": ["R_2_11_0", "R_2_10_0"]}),
            {"tag": "2.11.0"},
        )

    def test_set_sources_kept_but_not_checked(self):
        src = {
            "gitRepoUrl": "https://github.com/micheleg/dash-to-dock.git",
            "tag": "extensions.gnome.org-v102",
            "version": "102",
        }
        sources = {}
        with mock.patch.object(
            releases.nixpkgs,
            "sources",
            return_value={"gnomeExtensions.dash-to-dock": src},
        ):
            found = releases.evaluate("abc", ["gnomeExtensions.dash-to-dock"], sources)
        self.assertEqual(found, {})
        self.assertEqual(sources, {"gnomeExtensions.dash-to-dock": src})

    def test_a_missing_commit_fails_only_its_own(self):
        # GitHub answers nothing for a query with a commit not in its
        # repository: each asked alone, the missing one without comparing.
        other = "Whisky-App/Whisky|v"

        def graphql(token, query, variables):
            if "r1:" in query or ("b" * 40 in query and "compare(" in query):
                return {}
            return {"rateLimit": {"remaining": 900}, "r0": {"nameWithOwner": "x"}}

        with mock.patch.object(releases.github, "graphql", side_effect=graphql) as g:
            found = releases.ask("token", [PIN_KEY, other])
        self.assertEqual(set(found), {"r0", "r1", "rateLimit"})
        self.assertEqual(g.call_count, 4)  # both, each, the pin without comparing
        self.assertEqual(releases.branch({}), {"status": "unknown"})

    def test_written_in_a_section_of_their_own(self):
        checks = {"whisky": CHECKS["whisky"], "_2048-in-terminal": PIN}
        answers = {
            "Whisky-App/Whisky": {"refs": {"nodes": [{"name": "v2.4.0"}]}},
            "alewmoose/2048-in-terminal": {
                "nameWithOwner": "alewmoose/2048-in-terminal",
                "refs": {"nodes": [{"name": "v1.1"}]},
                "latestRelease": {
                    "tagName": "v1.1",
                    "publishedAt": "2021-01-02T03:04:05Z",
                },
                "defaultBranchRef": {
                    "target": {"committedDate": "2022-07-01T16:57:08Z"},
                    "compare": {"status": "BEHIND", "aheadBy": 0, "behindBy": 3},
                },
            },
        }

        def graphql(token, query, variables):
            asked = re.findall(
                r'(r[0-9]+): repository\(owner: "([^"]+)", name: "([^"]+)"', query
            )
            return {
                "rateLimit": {"remaining": 900},
                **{field: answers[f"{owner}/{name}"] for field, owner, name in asked},
            }

        with (
            tempfile.TemporaryDirectory() as d,
            mock.patch.object(releases.nixpkgs, "channel_revision", return_value="abc"),
            mock.patch.object(releases.nixpkgs, "load_index", return_value=checks),
            mock.patch.object(releases, "evaluate", return_value=checks),
            mock.patch.object(releases.github, "graphql", side_effect=graphql),
        ):
            meta = releases.update(d, NOW)
            found = releases.read(d)
        self.assertEqual((meta["packages"], meta["pins"]), (1, 1))
        self.assertEqual(set(found["packages"]), {"whisky"})
        self.assertEqual(
            found["pins"]["_2048-in-terminal"],
            {
                "repo": "alewmoose/2048-in-terminal",
                "version": "0-unstable-2022-06-13",
                "commit": "b" * 40,
                "tag": "1.1",
                "release": "1.1",
                "releasedAt": "2021-01-02",
                "branch": {
                    "status": "behind",
                    "ahead": 0,
                    "behind": 3,
                    "lastCommit": "2022-07-01",
                },
                "read": "2026-10-08",
            },
        )

    def test_no_release_date_without_its_release(self):
        # A latest release that doesn't match the tags (SDL 3's
        # release-3.2.2 for SDL 1.2's pin): neither it nor its date.
        repo = {
            "nameWithOwner": "alewmoose/2048-in-terminal",
            "refs": {"nodes": []},
            "latestRelease": {
                "tagName": "release-3.2.2",
                "publishedAt": "2026-10-25T00:00:00Z",
            },
            "defaultBranchRef": {"target": {"committedDate": "2026-10-25T00:00:00Z"}},
        }
        with (
            tempfile.TemporaryDirectory() as d,
            mock.patch.object(releases.nixpkgs, "channel_revision", return_value="abc"),
            mock.patch.object(releases.nixpkgs, "load_index", return_value={}),
            mock.patch.object(releases, "evaluate", return_value={"p": PIN}),
            mock.patch.object(releases.github, "graphql", return_value={"r0": repo}),
        ):
            releases.update(d, NOW)
            entry = releases.read(d)["pins"]["p"]
        self.assertNotIn("release", entry)
        self.assertNotIn("releasedAt", entry)


if __name__ == "__main__":
    unittest.main()
