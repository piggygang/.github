# Runner policy

Fails a pull request when a job in the repository's workflows can get a runner it shouldn't have. It works out every job's `runs-on` for each event that starts it, through expressions, matrices, `if:`, called workflows and the defaults of their inputs.

| Whose code runs | Runner |
| --- | --- |
| Ours: a push, a tag, a schedule, a manual run, a pull request from a branch of the repository | [RunsOn](https://runs-on.com), on a runner the policy names. A GitHub-hosted label is **rejected**. |
| A fork's: its pull request, and any `merge_group`, `pull_request_review` or `pull_request_review_comment`. In a private repository too, so that nothing depends on its settings | GitHub's. A RunsOn label is **rejected**. |
| Either, on `pull_request_target` or `workflow_run` | None. The events are **rejected**: they give a fork's code the repository's secrets. |
| Not known: a job's output, a `vars` variable, a runner group, `self-hosted`, any other label, a called workflow at a branch or a tag | It **needs a review**, and fails until the workflow says what it means. |

## A new job

Give it this line and a `timeout-minutes`:

```yaml
runs-on: ${{ (github.repository_owner != 'piggygang' || github.event_name == 'pull_request' && github.event.pull_request.head.repo.full_name != github.repository) && 'ubuntu-24.04' || format('runs-on={0}/runner=2cpu-linux-x64', github.run_id) }}
```

A pull request from a fork gets GitHub's runner, and so does a copy of the repository under another owner, which has no RunsOn runner to wait for. The label may also set `volume` and `spot`.

Compare the names, as the line does. `head.repo.fork` says that a repository is a fork of any other, so the policy takes it for unknown.

The line covers no `merge_group`, `pull_request_review` or `pull_request_review_comment`. In a workflow with one of these events, give every job `ubuntu-24.04` alone.

## Exceptions

They are in the repository's `.github/runner-policy.toml`, each with its reason. Without the file there are none. A pull request can change its own exceptions, so read what it does under `.github/` before you approve it.

```toml
# Jobs that stay on GitHub's runners. `workflow` is the file that starts the
# run, and `ci/check` is the job `check` of the workflow that the job `ci` calls.
# `*` stands for any text. Without `events` it holds for all of them.
[[hosted]]
workflow = "release.yml"
jobs = ["ci/*", "publish"]
events = ["push"]
reason = "npm's trusted publishing works only from GitHub's runners"

# A runner besides 2cpu-linux-x64.
[[runner]]
name = "4cpu-linux-x64"
reason = "the build takes 91 s on it, and 180 s on two vCPUs"
```

An exception that lets nothing through fails too, so it goes in the pull request that moves its job. No exception puts a fork's code on RunsOn, or covers a runner that isn't known.

## Rollback

When RunsOn gives no runner, one pull request puts the jobs back on GitHub's:

1. Set each job's `runs-on` to `ubuntu-24.04`. Change no job's name: branch protection knows the required checks by it.
2. Say so in `.github/runner-policy.toml`, with a last day (UTC) at most 14 days away:

   ```toml
   [rollback]
   reason = "RunsOn starts no runner"
   until = 2027-01-10
   ```

The pull request's own checks run its own workflows, so they are on GitHub's runners already and don't wait for RunsOn. Every run warns while the rollback lasts, and fails once its last day has passed. A tag's run doesn't fail then: nobody can change the date in a tag, and a release has to be able to run again. To end it, revert the pull request: the policy also fails when every job is back and `[rollback]` is still there.

A `[[hosted]]` exception comes before the `[rollback]`. Where exceptions already cover every job you moved, the policy says that the `[rollback]` lets nothing through. Take those jobs out of the exceptions until they are back: an exception has no last day, so nothing would remind you of them.

### Workflows of other repositories

A job of a workflow in another repository has its `runs-on` there. Nothing in this repository moves it, `[rollback]` included: that only allows GitHub's runners. The same is true for each workflow that one calls, at every level. All of them have to move, each in one of two ways, and each call has to name the moved one, up to the call in this repository:

- **Change it in its own repository**, as above. Its calls need the new commit SHA.
- **Call a copy, where you can't change it.** Put it into the `.github/workflows/` of the repository that calls it, and into this one when its caller is a copy itself. Set each `runs-on` in it to `ubuntu-24.04`, and keep its jobs' names, which are part of the checks' names. A `./` call in a copy means the repository the copy is in.

This repository needs its own `[rollback]` either way, because the policy follows each call. It doesn't point out a workflow you missed: its jobs ask for RunsOn, which is right on any other day, and they wait.

## Add it to a repository

As a step of a job that already runs on every pull request, right after its checkout. A job of its own would start one more runner for a second of work. Make that job a required check on `main`, or a failed policy stops nothing. GitHub then requires the job, not this step in it: a pull request that takes the step out still passes, so its changes under `.github/` need a reader ([what it can't do](#what-it-cant-do)).

```yaml
- uses: actions/checkout@v7
- uses: piggygang/.github/actions/runner-policy@<full commit SHA>
```

The job's image needs Python 3.11 or later with PyYAML as `/usr/bin/python3`. Ubuntu 24.04 has it, GitHub's and RunsOn's. Ubuntu 22.04 doesn't, and the step fails there.

It reads only the checkout, follows no symbolic link in it, and asks GitHub for a called workflow of another repository when there is one. In a copy of the repository under another owner it does nothing.

## What it can't do

**It stops a merge, not a job.** The other jobs of a run start next to it, on whatever runner they name. So the job it's a step of has to be a required check on `main`.

**It finds a mistake, not a pull request that takes it out.** A pull request runs its own workflows, so one that removes the step, or gives itself an exception, still passes. Read every change under `.github/` before you approve it. That review is also what keeps a fork off RunsOn: a fork can rewrite its `runs-on`.

**It covers the calls that a repository makes, not those that others make to it.** It follows a called workflow with the caller's event and inputs, so each caller needs the policy too. For a workflow that nothing in its own repository calls, it tries a push and a pull request of a caller it doesn't know, to find a mistake early.

**It can't read a workflow in another private repository.** GitHub lets a job call one that is shared, but the job's token can't read the file. The call needs a review, and fails until the workflow is in a repository the token can read.

**It needs GitHub's API for a workflow in another repository**, a public one too. When that doesn't answer, the check fails and says so. Run the job again.

CodeQL's default setup and Dependabot's updates have no workflow file. Their runners are repository settings.

## Change it

Where GitHub's answer depends on something the files don't have, or on a rule this evaluator doesn't follow exactly, it takes every answer. Keep it so: an answer that is certain and wrong hides a job. The rules are in the source of [actions/runner](https://github.com/actions/runner): `src/Sdk/DTExpressions2/Expressions2` has the expressions, and `src/Sdk/WorkflowParser/Conversion` the matrices and the YAML.

```sh
cd actions/runner-policy
uv run --no-project --with pyyaml python -I test_policy.py
uv run --no-project --with pyyaml python -I policy.py --repository piggygang/<name> --root <checkout>
```

Every workflow in `fixtures/accept`, `reject` and `review` says in its `# expect:` lines what the policy finds in it. The action runs these tests before each check, on the runner that is about to trust the answer. This repository's own pull requests run them too, in `codeql.yml`'s `Analyze (actions)`, where the policy checks that one workflow. The repositories that use it have far more, so take a change to one of them, by its commit, before you merge it here.
