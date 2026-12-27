# Runner policy

Fails a pull request when a job in the repository's workflows can get a runner it shouldn't have. It works out every job's `runs-on` for each event that starts it, through expressions, matrices, `if:`, called workflows and the defaults of their inputs.

| Whose code runs | Runner |
| --- | --- |
| Ours: a push, a tag, a schedule, a manual run, a pull request from a branch of the repository | [RunsOn](https://runs-on.com), on a runner the policy names. A GitHub-hosted label is **rejected**. |
| A fork's: its pull request in a public repository, and `merge_group`, `pull_request_review` and `pull_request_review_comment` in any | GitHub's. A RunsOn label is **rejected**. |
| Either, on `pull_request_target` or `workflow_run` | None. The events are **rejected**: they give a fork's code the repository's secrets. |
| Not known: a job's output, a `vars` variable, a runner group, `self-hosted`, any other label, a called workflow at a branch or a tag | It **needs a review**, and fails until the workflow says what it means. |

## A new job

Give it this line and a `timeout-minutes`:

```yaml
runs-on: ${{ (github.repository_owner != 'piggygang' || github.event_name == 'pull_request' && github.event.pull_request.head.repo.full_name != github.repository) && 'ubuntu-24.04' || format('runs-on={0}/runner=2cpu-linux-x64', github.run_id) }}
```

A pull request from a fork gets GitHub's runner, and so does a copy of the repository under another owner, which has no RunsOn runner to wait for. The label may also set `volume` and `spot`.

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

## Add it to a repository

As a step of a job that already runs on every pull request, right after its checkout. A job of its own would start one more runner for a second of work. Where branch protection requires that job, it requires the policy.

```yaml
- uses: actions/checkout@v7
- uses: piggygang/.github/actions/runner-policy@<full commit SHA>
```

It reads only the checkout, and asks GitHub for a called workflow of another repository when there is one. In a copy of the repository under another owner it does nothing.

## What it can't do

**It stops a merge, not a job.** The other jobs of a run start next to it, on whatever runner they name. So the job it's a step of has to be a required check on `main`.

CodeQL's default setup and Dependabot's updates have no workflow file. Their runners are repository settings.

## Change it

```sh
cd actions/runner-policy
uv run --no-project --with pyyaml python -I test_policy.py
uv run --no-project --with pyyaml python -I policy.py --repository piggygang/<name> --root <checkout>
```

Every workflow in `fixtures/accept`, `reject` and `review` says in its `# expect:` lines what the policy finds in it. The action runs these tests before each check, on the runner that is about to trust the answer. That is also the only CI this directory has, so take a change to a repository that uses it, by its commit, before you merge it here.
