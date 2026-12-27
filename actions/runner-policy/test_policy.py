"""The policy against workflows it must accept, reject or send to a review.

    uv run --no-project --with pyyaml python -I test_policy.py

Each file in fixtures/accept, reject and review is a workflow. Its `# expect:`
lines say everything the policy finds in it: the level, the job, and words of
the message. fixtures/called has the workflows that the others call.
"""

import contextlib
import datetime
import io
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import policy  # noqa: E402

TODAY = datetime.date(2026, 12, 27)
OURS = "runs-on=${{ github.run_id }}/runner=2cpu-linux-x64"
CALLED = {f".github/workflows/{path.name}": path.read_text() for path in (HERE / "fixtures/called").glob("*.yml")}


def no_network(repository, path, sha):
    raise ValueError("not in this test")


def check(files, config="", *, repository="piggygang/demo", get=no_network, today=TODAY, tag=False):
    files = {f".github/workflows/{name}" if "/" not in name else name: text for name, text in files.items()}
    settings = policy.read_config(config, today)
    return policy.check(files, settings, repository=repository, today=today, tag=tag, get=get)


def found(report):
    return [(finding.level, finding.job, finding.message) for finding in report.findings]


def workflow(runs_on, on="{push: {branches: [main]}}", job="build"):
    return f"on: {on}\njobs:\n  {job}:\n    runs-on: {runs_on}\n    steps: [{{run: 'true'}}]\n"


class Fixtures(unittest.TestCase):
    def test_every_fixture(self):
        for folder in ("accept", "reject", "review"):
            paths = sorted((HERE / "fixtures" / folder).glob("*.yml"))
            self.assertTrue(paths, folder)
            for path in paths:
                with self.subTest(fixture=f"{folder}/{path.name}"):
                    self.one(folder, path.name, path.read_text())

    def one(self, folder, name, text):
        expected = [line.removeprefix("# expect: ") for line in text.splitlines() if line.startswith("# expect: ")]
        self.assertEqual(folder == "accept", not expected, "only an accepted fixture expects nothing")
        if expected:
            self.assertIn(folder, {line.split()[0] for line in expected})
        # The fixture, and only the called workflows it needs: one that nothing
        # calls is judged by itself.
        needed = {path: body for path, body in CALLED.items() if name == "called.yml" and self.reaches(text, path)}
        report = check({name: text, **needed})
        self.assertTrue(report.uses or report.findings)
        left = found(report)
        for line in expected:
            level, _, rest = line.partition(" ")
            job, _, words = rest.partition(": ")
            hits = [item for item in left if item[0] == level and item[1] == job.strip() and words in item[2]]
            self.assertEqual(len(hits), 1, f"{line!r} in {left}")
            left.remove(hits[0])
        self.assertEqual(left, [], "found, and not expected")

    @staticmethod
    def reaches(text, path):
        direct = [other for other in CALLED if f"./{other}" in text]
        return path in direct or any(f"./{path}" in CALLED[other] for other in direct)


class Exemptions(unittest.TestCase):
    RELEASE = """
        [[hosted]]
        workflow = "release.yml"
        jobs = ["ci/*", "publish"]
        events = ["push"]
        reason = "npm publishes from GitHub's runners only"
    """
    FILES = {
        "ci.yml": "on: {workflow_call: }\njobs:\n  check: {runs-on: ubuntu-24.04}\n  lint: {runs-on: ubuntu-24.04}\n",
        "release.yml": "on: {push: {tags: ['v*']}}\njobs:\n  ci: {uses: ./.github/workflows/ci.yml}\n"
                       "  publish: {runs-on: ubuntu-24.04}\n",
    }

    def test_it_lets_through_the_jobs_it_names(self):
        self.assertEqual(len(check(self.FILES).findings), 3)
        report = check(self.FILES, self.RELEASE)
        self.assertEqual(found(report), [])
        self.assertEqual(len(report.waived), 3)

    def test_it_lets_through_no_other_job_event_or_workflow(self):
        extra = self.FILES | {"release.yml": self.FILES["release.yml"] + "  docs: {runs-on: ubuntu-24.04}\n"}
        self.assertEqual([job for _, job, _ in found(check(extra, self.RELEASE))], ["docs"])
        manual = {"release.yml": self.FILES["release.yml"].replace("push: {tags: ['v*']}", "schedule: [{cron: '0 4 * * 1'}]"),
                  "ci.yml": self.FILES["ci.yml"]}
        self.assertEqual({job for _, job, _ in found(check(manual, self.RELEASE)) if job}, {"ci/check", "ci/lint", "publish"})
        other = {"nightly.yml" if name == "release.yml" else name: text for name, text in self.FILES.items()}
        self.assertEqual({job for _, job, _ in found(check(other, self.RELEASE)) if job}, {"ci/check", "ci/lint", "publish"})

    def test_one_that_lets_nothing_through_has_to_go(self):
        moved = {"release.yml": workflow(OURS, on="{push: {tags: ['v*']}}", job="publish")}
        messages = [message for _, _, message in found(check(moved, self.RELEASE))]
        self.assertEqual(messages, ["[[hosted]] for release.yml ci/* lets nothing through: remove it",
                                    "[[hosted]] for release.yml publish lets nothing through: remove it"])

    def test_it_never_covers_a_fork_on_runs_on_or_an_unknown_runner(self):
        config = '[[hosted]]\nworkflow = "ci.yml"\njobs = ["*"]\nreason = "all of it"\n'
        jobs = f"on: pull_request\njobs:\n  fork: {{runs-on: '{OURS}'}}\n  unknown: {{runs-on: '${{{{ vars.X }}}}'}}\n" \
               "  hosted: {runs-on: ubuntu-24.04}\n"
        self.assertEqual({(level, job) for level, job, _ in found(check({"ci.yml": jobs}, config))},
                         {("reject", "fork"), ("review", "unknown")})

    def test_a_larger_runner_needs_a_line_with_its_reason(self):
        files = {"ci.yml": workflow("runs-on=${{ github.run_id }}/runner=4cpu-linux-x64")}
        self.assertEqual([level for level, _, _ in found(check(files))], ["review"])
        self.assertEqual(found(check(files, '[[runner]]\nname = "4cpu-linux-x64"\nreason = "clippy, 180 s against 91"')), [])


class Rollback(unittest.TestCase):
    HOSTED = {"ci.yml": workflow("ubuntu-24.04", on="[push, pull_request]")}
    BACK = {"ci.yml": workflow(OURS)}

    @staticmethod
    def until(day):
        return f'[rollback]\nreason = "RunsOn starts no runner"\nuntil = {day}\n'

    def test_it_lets_every_job_onto_githubs_runners_until_its_date(self):
        self.assertTrue(check(self.HOSTED).findings)
        for day in ("2026-12-27", "2027-01-10"):
            self.assertEqual(found(check(self.HOSTED, self.until(day))), [], day)

    def test_part_of_the_jobs_can_go_back(self):
        both = self.HOSTED | {"other.yml": workflow(OURS)}
        self.assertEqual(found(check(both, self.until("2026-12-30"))), [])

    def test_a_called_workflow_goes_back_in_its_own_repository_or_as_a_copy(self):
        call = "on: {push: {branches: [main]}}\njobs:\n  ci: {uses: %s}\n"
        there = workflow(OURS, on="workflow_call")
        remote = {"ci.yml": call % f"someone/else/.github/workflows/ci.yml@{'a' * 40}"}
        # The job stays on RunsOn, whatever this repository's own jobs do.
        report = check(remote | {"other.yml": workflow("ubuntu-24.04")}, self.until("2026-12-30"), get=lambda *_: there)
        self.assertEqual(found(report), [])
        self.assertEqual({use.target.kind for use in report.uses if use.job == "ci/build"}, {"runs-on"})
        moved = there.replace(OURS, "ubuntu-24.04")
        for files in (remote, {"ci.yml": call % "./.github/workflows/copy.yml", "copy.yml": moved}):
            with self.subTest(files=sorted(files)):
                self.assertEqual([level for level, _, _ in found(check(files, get=lambda *_: moved))], ["reject"])
                self.assertEqual(found(check(files, self.until("2026-12-30"), get=lambda *_: moved)), [])

    def test_a_copy_leaves_the_workflows_it_calls_where_they_were(self):
        call = "on: %s\njobs:\n  %s: {uses: ./.github/workflows/%s.yml}\n"
        files = {"ci.yml": call % ("{push: {branches: [main]}}", "ci", "copy"),
                 "copy.yml": call % ("workflow_call", "test", "nested") + "  build: {runs-on: ubuntu-24.04}\n"}
        for runner, kinds in ((OURS, {"ci/build": "github", "ci/test/build": "runs-on"}),
                              ("ubuntu-24.04", {"ci/build": "github", "ci/test/build": "github"})):
            with self.subTest(runner=runner):
                report = check(files | {"nested.yml": workflow(runner, on="workflow_call")}, self.until("2026-12-30"))
                self.assertEqual(found(report), [])
                self.assertEqual({use.job: use.target.kind for use in report.uses if use.job.startswith("ci/")}, kinds)

    def test_it_ends(self):
        [(level, _, message)] = [item for item in found(check(self.HOSTED, self.until("2026-12-26"))) if not item[1]]
        self.assertEqual(level, "reject")
        self.assertIn("ended on 2026-12-26", message)
        self.assertIn("reject", [level for level, job, _ in found(check(self.HOSTED, self.until("2026-12-26"))) if job])

    def test_a_tag_can_run_again_after_its_last_day(self):
        self.assertEqual(found(check(self.HOSTED, self.until("2026-12-26"), tag=True)), [])
        # The rest of the policy holds for it as for any run.
        self.assertEqual([level for level, _, _ in found(check(self.HOSTED, tag=True))], ["reject"])

    def test_it_can_not_be_made_to_last(self):
        with self.assertRaisesRegex(policy.PolicyError, "more than 14 days"):
            check(self.HOSTED, self.until("2027-01-11"))

    def test_it_has_to_go_once_every_job_is_back(self):
        self.assertIn("every job is back", found(check(self.BACK, self.until("2026-12-30")))[0][2])
        # A release that is always on GitHub's runners doesn't keep it alive.
        release = '[[hosted]]\nworkflow = "release.yml"\njobs = ["build"]\nreason = "npm"\n'
        files = self.BACK | {"release.yml": workflow("ubuntu-24.04", on="{push: {tags: ['v*']}}")}
        self.assertEqual(found(check(files, release)), [])
        self.assertIn("every job is back", found(check(files, release + self.until("2026-12-30")))[0][2])

    def test_an_exception_can_hide_what_it_is_for(self):
        either = "\"${{ github.ref_type == 'tag' && 'ubuntu-24.04' ||" \
                 " format('runs-on={0}/runner=2cpu-linux-x64', github.run_id) }}\""
        on = "{push: {branches: [main], tags: ['v*']}}"
        entry = '[[hosted]]\nworkflow = "ci.yml"\njobs = ["build"]\nreason = "a tag\'s job"\n'
        self.assertEqual(found(check({"ci.yml": workflow(either, on=on)}, entry)), [])
        moved = {"ci.yml": workflow("ubuntu-24.04", on=on)}
        [(level, _, message)] = found(check(moved, entry + self.until("2026-12-30")))
        self.assertEqual(level, "reject")
        self.assertIn("[[hosted]] covers the others", message)
        self.assertEqual(found(check(moved, self.until("2026-12-30"))), [])

    def test_a_fork_stays_off_runs_on(self):
        files = self.HOSTED | {"pr.yml": workflow(OURS, on="pull_request")}
        self.assertEqual([level for level, _, _ in found(check(files, self.until("2026-12-30")))], ["reject"])


class ConfigFile(unittest.TestCase):
    def test_what_it_does_not_understand_is_an_error(self):
        for text in (
            "hosted = 1",
            "[hosted]\nworkflow = 'ci.yml'",
            "[[hosts]]",
            "[[hosted]]\nworkflow = 'ci.yml'\njobs = ['a']",  # no reason
            "[[hosted]]\nworkflow = 'ci.yml'\njobs = ['a']\nreason = ''",
            "[[hosted]]\nworkflow = 'ci.yml'\njobs = 'a'\nreason = 'b'",
            "[[hosted]]\nworkflow = 'ci.yml'\njobs = [1]\nreason = 'b'",
            "[[hosted]]\nworkflow = 'ci.yml'\njobs = ['a']\nreason = 'b'\nevent = ['push']",
            "[[runner]]\nname = '64cpu-linux-x64'",
            "[rollback]\nreason = 'a'",
            "[rollback]\nreason = 'a'\nuntil = '2026-12-30'",
            "[rollback]\nreason = 'a'\nuntil = 2026-12-30T00:00:00Z",
            "not toml",
        ):
            with self.subTest(text=text), self.assertRaises(policy.PolicyError):
                policy.read_config(text, TODAY)


class Repositories(unittest.TestCase):
    def test_the_events_that_can_have_a_forks_code_are_on_githubs_runners(self):
        for event in policy.FORK_EVENTS:
            with self.subTest(event=event):
                self.assertEqual(found(check({"ci.yml": workflow("ubuntu-24.04", on=event)})), [])
                [(level, _, message)] = found(check({"ci.yml": workflow(OURS, on=event)}))
                self.assertEqual(level, "reject")
                self.assertIn("a fork's code would run on RunsOn", message)

    def test_an_event_is_the_same_in_capitals(self):
        [(level, _, message)] = found(check({"ci.yml": workflow(OURS, on="Pull_Request_Target")}))
        self.assertEqual(level, "reject")
        self.assertIn("with this repository's secrets", message)

    def test_a_workflow_that_only_others_call_can_get_any_input(self):
        text = "on: {workflow_call: {inputs: {runner: {default: 'ubuntu-latest'}}}}\n" \
               "jobs:\n  a: {runs-on: '${{ inputs.runner }}'}\n  b: {runs-on: ubuntu-latest}\n"
        self.assertEqual({(level, job) for level, job, _ in found(check({"shared.yml": text}))},
                         {("review", "a"), ("reject", "b")})

    def test_a_workflow_that_only_others_call_does_not_know_who(self):
        text = "on: workflow_call\njobs:\n  a: {if: \"github.repository != 'piggygang/library'\", runs-on: ubuntu-latest}\n"
        self.assertEqual([(level, job) for level, job, _ in found(check({"shared.yml": text}, repository="piggygang/library"))],
                         [("reject", "a")])
        # It is one of ours, though, so the line for a new job is fine there.
        line = (HERE / "fixtures/accept/fork-check.yml").read_text().split("runs-on: ")[1].splitlines()[0]
        self.assertEqual(found(check({"shared.yml": workflow(line, on="workflow_call")})), [])

    def test_an_inputs_name_and_type_are_what_the_called_workflow_gets(self):
        called = "on: {workflow_call: {inputs: {runner: {type: string, default: '%s'}, big: {type: string}}}}\njobs:\n" \
                 "  a: {runs-on: '${{ inputs.runner }}'}\n  b: {if: \"inputs.big == 'true'\", runs-on: ubuntu-latest}\n" % OURS
        caller = "on: {push: {branches: [main]}}\njobs:\n" \
                 "  call: {uses: ./.github/workflows/shared.yml, with: {Runner: ubuntu-latest, big: true}}\n"
        self.assertEqual({job for _, job, _ in found(check({"ci.yml": caller, "shared.yml": called}))}, {"call/a", "call/b"})

    def test_a_workflow_that_can_not_be_read(self):
        for text in ("a: [", "jobs: {}", "on: push", "jobs: {a: {runs-on: ubuntu-latest}}", "- a",
                     "on: push\njobs: {a: {runs-on: x, Runs-On: y}}", "on: push\njobs: {a: {runs-on: !!str x}}"):
            with self.subTest(text=text):
                [(level, _, message)] = found(check({"ci.yml": text}))
                self.assertEqual(level, "review")
                self.assertIn("can't be read", message)

    def test_a_called_workflow_of_another_repository(self):
        sha = "a" * 40
        asked = []

        def get(repository, path, commit):
            asked.append((repository, path, commit))
            return {"outer": "on: workflow_call\njobs:\n  inner: {uses: ./.github/workflows/inner.yml}\n",
                    "inner": "on: workflow_call\njobs:\n  build: {runs-on: ubuntu-latest}\n"}[Path(path).stem]

        files = {"ci.yml": "on: {push: {branches: [main]}}\njobs:\n"
                           f"  call: {{uses: someone/else/.github/workflows/outer.yml@{sha}}}\n",
                 "inner.yml": workflow(OURS)}
        report = check(files, get=get)
        self.assertEqual([(level, job) for level, job, _ in found(report)], [("reject", "call/inner/build")])
        self.assertEqual(asked, [("someone/else", ".github/workflows/outer.yml", sha),
                                 ("someone/else", ".github/workflows/inner.yml", sha)])

    def test_a_called_workflow_is_asked_for_once(self):
        path, sha = ".github/workflows/shared.yml", "a" * 40
        files = {"ci.yml": "on: {push: {branches: [main]}, workflow_dispatch: {}}\njobs:\n"
                           f"  one: {{strategy: {{matrix: {{n: [1, 2, 3]}}}}, uses: someone/else/{path}@{sha}}}\n"
                           f"  two: {{uses: someone/else/{path}@{sha}}}\n  three: {{uses: someone/else/{path}@{'b' * 40}}}\n"}
        for answer, level in (({"return_value": workflow("ubuntu-latest", on="workflow_call")}, "reject"),
                              ({"side_effect": ValueError("GitHub didn't give it")}, "review")):
            with self.subTest(level=level):
                get = mock.Mock(**answer)
                self.assertEqual({(level, job.split("/")[0]) for level, job, _ in found(check(files, get=get))},
                                 {(level, "one"), (level, "two"), (level, "three")})
                self.assertEqual(get.call_args_list, [mock.call("someone/else", path, sha),
                                                      mock.call("someone/else", path, "b" * 40)])

    def test_a_called_workflows_path_is_asked_for_as_it_is(self):
        with mock.patch("urllib.request.urlopen", side_effect=OSError("no network")) as opened, self.assertRaises(ValueError):
            policy.fetch("someone/else", ".github/workflows/a#b?c%d.yml", "a" * 40)
        self.assertEqual(opened.call_args[0][0].full_url, "https://api.github.com/repos/someone/else/contents/"
                                                          f".github/workflows/a%23b%3Fc%25d.yml?ref={'a' * 40}")

    def test_a_workflow_that_calls_itself_ends(self):
        text = "on: [push, workflow_call]\njobs:\n  again: {uses: ./.github/workflows/ci.yml}\n"
        self.assertIn("the calls go too deep", found(check({"ci.yml": text}))[0][2])


class Expressions(unittest.TestCase):
    CONTEXT = {
        "github": policy.Open(event_name="push", run_id="1", event=policy.Open(pull_request=None)),
        "matrix": {"os": "ubuntu-24.04", "node-version": 24, "list": ["a", "b"]},
        "inputs": {"flag": policy.AnyOf([True, False])},
    }

    def test_values(self):
        for text, values in {
            "'it''s'": ["it's"],
            "matrix.node-version == '24'": [True],
            "matrix['OS'] == 'UBUNTU-24.04'": [True],
            "matrix.none": [None],
            "matrix.list[1]": ["b"],
            "github.event.pull_request.head.repo.fork": [None],
            "github.sha": [policy.UNKNOWN],
            "null == ''": [True],
            "true && 'a' || 'b'": ["a"],
            "!true || 0 || 'c'": ["c"],
            "1 < 2 && (3 >= 3)": [True],
            "github.sha == 'x' && 'a' || 'b'": ["a", "b"],
            "inputs.flag && 'a' || 'b'": ["a", "b"],
            "github.sha && 'a'": [policy.UNKNOWN, "a"],
            "format('{0}-{{1}}-{1}', 'a', 2)": ["a-{1}-2"],
            "contains(fromJSON('[\"A\"]'), 'a')": [True],
            "startsWith('Runs-on', 'runs') && endsWith('abc', 'BC')": [True],
            "join(matrix.list, '+')": ["a+b"],
            "hashFiles('a')": [policy.UNKNOWN],
            "newer('a')": [policy.UNKNOWN],
        }.items():
            with self.subTest(text=text):
                self.assertEqual(policy.resolve(f"${{{{ {text} }}}}", self.CONTEXT), values)

    def test_githubs_own_rules(self):
        """From actions/runner v2.330.0, src/Sdk/DTExpressions2/Expressions2:
        Index.cs, EvaluationResult.cs, ExpressionUtility.cs and Functions/."""
        a_list, unknown = "fromJSON('[\"a\",\"b\"]')", policy.UNKNOWN
        for text, values in {
            f"{a_list}['1']": ["b"], f"{a_list}[null]": ["a"], f"{a_list}[true]": ["b"], f"{a_list}['']": ["a"],
            f"{a_list}[1.9]": ["b"], f"{a_list}[2]": [None], f"{a_list}[-1]": [None], f"{a_list}['x']": [None],
            f"{a_list}[{a_list}]": [None], f"{a_list}['0xffffffff']": [unknown],
            "fromJSON('{\"1\":\"a\"}')[1]": ["a"], "fromJSON('{\"Object\":1}')[fromJSON('{}')]": [None],
            "fromJSON('{\"a\":1,\"A\":2}').a": [unknown], "'a'['b']": [None],
            "null >= null": [True], "null < 1": [True], "true == '1'": [True], "'x' == 0": [False], "'' == 0": [True],
            "'x' != 0": [True], "fromJSON('{}') == ''": [False], "'0x1F' == 31": [True], "'0o17' == ' 15 '": [False],
            "'0o17' == 15": [True], "' 15 ' == 15": [True], "'1_0' == 10": [False], "'+.5e1' == 5": [True],
            "'Infinity' > 1": [True], "'INFINITY' > 1": [True, False], "'1e999' > 1": [True, False],
            "TRUE": [unknown], "join(fromJSON('{}'))": [""], "join('a', 'b')": ["a"],
            f"join({a_list}, fromJSON('[]'))": ["a,b"], f"join({a_list}, null)": ["ab"],
            "format('{0:N}', 1)": [unknown], "format('{0}}', 1)": [unknown], "format('{{{0}}}', 1)": ["{1}"],
            "format('{1}', 1)": [unknown], "contains(fromJSON('[1]'), '1')": [True], "fromJSON('NaN')": [unknown],
        }.items():
            with self.subTest(text=text):
                self.assertEqual(policy.resolve(f"${{{{ {text} }}}}", self.CONTEXT), values)

    def test_what_a_text_known_only_on_github_can_be(self):
        for a, b, answers in (
            (policy.RUN_ID, "123", [True, False]), (policy.RUN_ID, "a1", [False]), (policy.RUN_ID, "\u0661", [True, False]),
            (f"x={policy.RUN_ID}/a", f"x={policy.RUN_ID}/A", [True]), (f"{policy.RUN_ID}/a", f"{policy.RUN_ID}/b", [False]),
            (policy.FORK, "Piggygang/demo", [False]), (policy.FORK, "someone/else", [True, False]),
            (f"{policy.FORK_OWNER}/demo", policy.FORK, [True, False]), (f"{policy.FORK_OWNER}/demo", "piggygang/demo", [True, False]),
            (f"{policy.FORK_OWNER}/demo", "someone/else", [False]), (f"{policy.FORK_OWNER}/demo", "/demo", [False]),
            (f"{policy.RUN_ID}1", f"1{policy.RUN_ID}", [True, False]), (f"{policy.FORK_OWNER}/a", policy.FORK_OWNER, [False]),
            (f"{policy.RUN_ID}-{policy.RUN_ID}", "1-1", [True, False]), (f"a{policy.RUN_ID}a", "A1A", [True, False]),
            (f"a{policy.RUN_ID}a", "a", [False]), (f"a{policy.RUN_ID}a", "aa", [False]), (f"a{policy.RUN_ID}", "b1", [False]),
            (policy.FORK, policy.CALLER, [False]), (policy.CALLER, "piggygang/demo", [True, False]),
            (policy.CALLER, "someone/else", [False]), (policy.FORK, policy.FORK, [True]),
            (f"{policy.RUN_ID}{policy.FORK}", f"{policy.FORK}{policy.RUN_ID}", [True, False]),
        ):
            for first, second in ((a, b), (b, a)):
                with self.subTest(first=first, second=second):
                    self.assertEqual(policy._compare("==", first, second), answers)
                    self.assertEqual(policy._compare("!=", first, second), [not answer for answer in answers])
        for operator in ("<", ">="):
            self.assertEqual(policy._compare(operator, policy.RUN_ID, "5"), [True, False])
            self.assertEqual(policy._compare(operator, "\u00df", "z"), [True, False])
            self.assertEqual(policy._compare(operator, "a", "_"), [operator == "<"])

    def test_no_certain_answer_where_github_can_have_another(self):
        """A condition that is false here and true on GitHub hides its job."""
        head = "github.event.pull_request.head.repo"
        for condition in (
            "'1_0' != 10", "'inf' != fromJSON('1e999')", "'nan' == 'x' || '\u0661' != 1", "'0xffffffff' != 4294967295",
            "'\u00df' != 'ss'", "!contains('\u00df', 'ss')", "!startsWith(fromJSON('[1]'), 'Array')",
            "format('{0}', 1e20) != '100000000000000000000'", "toJSON(1) != '1.0'", "github.run_id > 1",
            "!contains(github.run_id, 'x')", f"{head}.full_name != 'someone-else/fork'", f"{head}.full_name != '<fork>/repository'",
            f"{head}.full_name == 'someone/else'", "github.run_id == '1'",
            f"!startsWith({head}.full_name, '<')", f"{head}.fork", f"!{head}.fork",
            f"{head}.full_name == format('{{0}}/demo', {head}.owner.login)",
            "!github.event.pull_request.base.repo.fork", "github.event.pull_request.base.repo.fork",
        ):
            with self.subTest(condition=condition):
                text = f'on: pull_request\njobs:\n  a:\n    if: "{condition}"\n    runs-on: {OURS}\n'
                self.assertEqual([level for level, _, _ in found(check({"ci.yml": text}))], ["reject"])

    def test_a_plain_scalar_is_what_it_is_to_github(self):
        doc = policy.load_workflow("on: push\njobs: {a: [1_0, 010, 1:30, 0o17, 0x1F, 1e3, .5, 2026-12-27, yes, ~, .INF, 1.10]}")
        self.assertEqual(doc["jobs"]["a"], ["1_0", 10, "1:30", 15, 31, 1000.0, 0.5, "2026-12-27", "yes", None, float("inf"), 1.1])

    def test_an_expression_can_not_keep_the_policy_busy(self):
        context = {"github": policy.Open(run_id=policy.RUN_ID)}
        ids, digits, nested = "{0}" * 200, "1" * 200, "'aaaaaaaaaa'"
        for _ in range(60):
            nested = f"format('{{0}}{{0}}', {nested})"
        for text, values in {
            f"format('{ids}', github.run_id) == '{digits}x'": [True, False],
            f"'{'1' * 200_000}x' == 1": [False],
            f"{nested} == 'a'": [True, False],
            f"join(fromJSON('[1,2,3]'), '{'a' * 60_000}')": [policy.UNKNOWN],
        }.items():
            with self.subTest(text=text[:60]):
                self.assertEqual(policy.resolve(f"${{{{ {text} }}}}", context), values)
        half = f"${{{{ format('{{0}}', '{'a' * 60_000}') }}}}"
        self.assertEqual(policy.resolve(half, {}), ["a" * 60_000])
        self.assertEqual(policy.resolve(half + half, {}), [policy.UNKNOWN])

    def test_text_around_an_expression(self):
        self.assertEqual(policy.resolve("a-${{ '}}' }}-${{ github.sha }}", self.CONTEXT), ["a-}}-<unknown>"])

    def test_too_many_values_are_unknown_and_not_dropped(self):
        many = {"inputs": {"n": policy.AnyOf(map(str, range(200)))}}
        self.assertEqual(policy.resolve("${{ inputs.n }}-${{ inputs.n }}", many), [policy.UNKNOWN])


class Matrices(unittest.TestCase):
    """MatrixBuilder.cs, in src/Sdk/WorkflowParser/Conversion of actions/runner."""

    def legs(self, matrix):
        return policy.matrix_legs(policy.load_workflow(f"on: push\njobs: {{a: {{strategy: {{matrix: {matrix}}}}}}}")["jobs"]["a"],
                                  {"github": policy.Open(run_id=policy.RUN_ID)})

    def test_an_entry_names_a_leg_as_github_compares_them(self):
        for matrix, legs in {
            "{os: [a], include: [{OS: b}]}": [{"os": "a"}, {"os": "b"}],
            "{os: [a], include: [{os: A, n: 1}]}": [{"os": "a", "n": 1}],
            "{v: [1], include: [{v: '1', n: 1}]}": [{"v": 1, "n": 1}],
            "{t: [{os: a, cpu: 2}], include: [{t: {os: a}, n: 1}]}": [{"t": {"os": "a", "cpu": 2}, "n": 1}],
            "{t: [[a, b]], include: [{t: [a], n: 1}, {t: [b], n: 2}]}": [{"t": ["a", "b"], "n": 1}, {"t": ["b"], "n": 2}],
            "{os: [a, b], include: [{n: 1}, {os: b, n: 2}, {os: c}]}": [{"os": "a", "n": 1}, {"os": "b", "n": 2}, {"os": "c"}],
            "{include: [{os: a}, {os: a, n: 1}]}": [{"os": "a"}, {"os": "a", "n": 1}],
            "{os: [a, b], exclude: [{Os: A}], include: [{os: a, n: 1}]}": [{"os": "b"}, {"os": "a", "n": 1}],
            "{os: [a, b], n: [1], exclude: [{os: a, n: 2}, {os: b, x: ~}]}": [{"os": "a", "n": 1}, {"os": "b", "n": 1}],
        }.items():
            with self.subTest(matrix=matrix):
                self.assertEqual(self.legs(matrix), legs)

    def test_any_leg_when_it_is_not_certain(self):
        for matrix in ("{os: [\u00df], include: [{os: ss, n: 1}]}", "{os: [\u00df], exclude: [{os: ss}], include: [{n: 1}]}",
                       "{id: ['${{ github.run_id }}'], include: [{id: 1, n: 1}]}", "{os: [a], '${{ insert }}': {n: [1]}}",
                       "\"${{ fromJSON('{\\\"os\\\":[1],\\\"OS\\\":[2]}') }}\"", "{os: [a], include: [{'\u00e9': 1}]}"):
            with self.subTest(matrix=matrix):
                self.assertEqual(self.legs(matrix), [policy.Open()])
                self.assertIsInstance(self.legs(matrix)[0], policy.Open)

    def test_a_label_of_ours_beside_a_hosted_one(self):
        text = workflow("${{ matrix.r }}").replace("    runs-on", f"    strategy: {{matrix: {{r: ['{OURS}'], include: [{{r: ubuntu-latest}}]}}}}\n    runs-on")
        self.assertEqual([level for level, _, _ in found(check({"ci.yml": text}))], ["reject"])


class Runners(unittest.TestCase):
    FORKS = "github.event.pull_request.head.repo.full_name != github.repository"

    def test_several_labels_are_a_self_hosted_runner(self):
        text = f'on: pull_request\njobs:\n  a: {{if: "{self.FORKS}", runs-on: [self-hosted, ubuntu-24.04]}}\n'
        self.assertEqual([level for level, _, _ in found(check({"ci.yml": text}))], ["review"])

    def test_an_unknown_exclusion_takes_no_leg_out(self):
        text = f"""on: pull_request
jobs:
  a:
    if: {self.FORKS}
    strategy:
      matrix:
        runner: [ubuntu-latest, "${{{{ needs.prepare.outputs.runner }}}}"]
        exclude: [{{runner: "${{{{ vars.EXCLUDED }}}}"}}, {{other: ~}}]
    runs-on: ${{{{ matrix.runner }}}}
"""
        [(level, _, message)] = found(check({"ci.yml": text}))
        self.assertEqual(level, "review")
        self.assertIn("<unknown>", message)

    def test_a_workflow_can_not_write_the_run_id_itself(self):
        for text in ("<run id>", policy.RUN_ID.replace(policy._MARK, " 0123456789abcdef"), "1"):
            with self.subTest(text=text):
                [(level, _, message)] = found(check({"ci.yml": workflow(f"runs-on={text}/runner=2cpu-linux-x64")}))
                self.assertEqual(level, "review")
                self.assertIn("starts with runs-on=${{ github.run_id }}", message)


class Command(unittest.TestCase):
    def run_in(self, files, *arguments, repository="piggygang/demo", actions=True):
        with tempfile.TemporaryDirectory() as root:
            for name, text in files.items():
                path = Path(root, name)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text)
            out = io.StringIO()
            with contextlib.redirect_stdout(out), mock.patch.dict(os.environ, {"GITHUB_ACTIONS": "true"} if actions else {}):
                code = policy.main(["--repository", repository, "--root", root, *arguments])
        return code, out.getvalue()

    def test_exit_codes(self):
        ci = ".github/workflows/ci.yml"
        self.assertEqual(self.run_in({ci: workflow(OURS)})[0], 0)
        self.assertEqual(self.run_in({ci: workflow("ubuntu-24.04")})[0], 1)
        self.assertEqual(self.run_in({ci: workflow(OURS), policy.CONFIG: "x = 1"})[0], 2)

    def test_a_symbolic_link_is_not_followed(self):
        for link in (".github", ".github/workflows", ".github/workflows/ci.yml", policy.CONFIG):
            with self.subTest(link=link), tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as outside:
                folder = Path(root, ".github/workflows")
                folder.mkdir(parents=True)
                (folder / "ci.yml").write_text(workflow(OURS))
                Path(root, policy.CONFIG).write_text("")
                shutil.move(Path(root, link), Path(outside, "target"))
                Path(root, link).symlink_to(Path(outside, "target"))
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.assertEqual(policy.main(["--repository", "piggygang/demo", "--root", root]), 2)
                self.assertIn("is a symbolic link, or in one", out.getvalue())

    def test_a_tag_is_told_apart_by_its_option(self):
        ended = '[rollback]\nreason = "RunsOn starts no runner"\nuntil = 2026-12-01\n'
        files = {".github/workflows/ci.yml": workflow("ubuntu-24.04"), policy.CONFIG: ended}
        self.assertEqual(self.run_in(files)[0], 1)
        self.assertEqual(self.run_in(files, "--tag")[0], 0)

    def test_a_copy_under_another_owner_is_left_alone(self):
        code, out = self.run_in({".github/workflows/ci.yml": workflow("ubuntu-24.04")}, repository="someone/demo")
        self.assertEqual(code, 0)
        self.assertIn("under another owner", out)

    def test_an_annotation_is_on_the_jobs_line(self):
        _, out = self.run_in({".github/workflows/ci.yml": workflow("ubuntu-24.04")})
        self.assertIn("::error file=.github/workflows/ci.yml,line=3,title=Runner rejected::build: on push (branch): ", out)

    def test_a_pull_request_can_not_write_a_command_into_the_log(self):
        text = 'on: {push: {branches: [main]}, "x\\n::stop-commands::y": }\njobs:\n  "a\\n::add-mask::b":\n' \
               '    runs-on: "\\n::stop-commands::x\\r%0A##[add-mask]e"\n'
        _, out = self.run_in({".github/workflows/ci.yml": text})
        commands = [line for line in out.splitlines() if line.lstrip().startswith("::")]
        self.assertEqual(len(commands), 1)
        self.assertTrue(commands[0].startswith("::error file="))
        self.assertIn("%250A", commands[0])
        self.assertNotIn("##[", out)


if __name__ == "__main__":
    unittest.main()
