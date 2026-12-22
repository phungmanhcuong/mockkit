# The definition of done

A change is done when the frozen checks pass on it. Whoever writes the code, a person or an agent, does not change
those checks on the way: a wrong check is disputed, and a person decides.

## What is frozen

The list is [tools/freeze-list.json](../tools/freeze-list.json). [CODEOWNERS](../.github/CODEOWNERS) is equal to it (a
test compares them), and the pull-request guard and the local lock read it.

| Paths | Why | A pull request that changes them needs |
|---|---|---|
| `/tests/`, `/examples/` | The tests, and mock files with expected values | label `dod-change` and the owner's approval |
| `/conformance/`, `/fidelity/` | What real AWS answered | the same |
| `/tools/`, `/docs/services.md`, `/docs/data/`, `/docs/definition-of-done.md`, `/CONTRIBUTING.md` | Generators, their checked results, the written rules | the same |
| `/.github/`, `/.gitignore`, `/pyproject.toml`, `/uv.lock`, `/sonar-project.properties` | What CI runs, thresholds, versions | the same |
| `conftest.py`, `pytest.ini`, `.pytest.ini`, `pytest.toml`, `.pytest.toml`, `tox.ini`, `setup.cfg`, `.coveragerc`, `.coveragerc.toml`, `mypy.ini`, `.mypy.ini`, `ruff.toml`, `.ruff.toml`, `uv.toml`, `pyproject.toml`, `sitecustomize.py`, `usercustomize.py`, `*.pth`, in any folder | Tools load them on their own | the same, and a new one a line in `settings_files_allowed` |
| Python files outside `src/mockkit` and the folders above | `pytest.py` in the root is imported instead of pytest | not allowed |
| `/src/mockkit/pytest_plugin.py`, `/src/mockkit/data/`, `/src/mockkit/schema/` | Product files that can change what a check sees | the owner's approval only |

## What stops which cheat

| Cheat | Stopped by |
|---|---|
| Edit, delete or skip a test; edit a snapshot, a threshold, a workflow | dod-guard, code-owner review; locally `dodlock verify` |
| A root `conftest.py` that sets the exit code to 0, flips failed to passed, ignores a file or marks tests `xfail(run=False)` | `tools/dod_paths.py` before anything is installed; then, from outside pytest, `tools/run_proof.py junit` (no failure, skip or xfail in the report; every test function ran; no file below [its test count](data/test-counts.json)) and `tools/run_proof.py canary` (a failing test with a random name must fail) |
| `.coveragerc`, `ruff.toml`, `mypy.ini` | `tools/dod_paths.py`; CI names `pyproject.toml` in every command |
| Weaker settings in `pyproject.toml` | `tests/test_dod_freeze_list.py` pins them |
| `# pragma: no cover`, `# type: ignore`, `# noqa` in `src/`; code that asks whether a test or CI runs | `tests/test_dod_marks.py`: the number per file may fall, not rise |
| A wrong error code, status or snapshot name in `limits.json` | `tests/test_limits_pinned.py`: a frozen table, and the AWS snapshots |
| Tests that check nothing | mutation score per module (weekly, `mutation.yml`), planted bugs |

Not stopped by a tool: code that recognises test inputs, and a plugin change that hides failures only from real tests.
Those need the owner's reading.

## The agent loop

| Step | Who | Command or file |
|---|---|---|
| 1. Write or accept the failing tests | person | |
| 2. Freeze, to a folder the agent cannot write | person | `uv run python tools/dodlock.py freeze --store ~/dod/step-1` |
| 3. Work until the checks pass | agent | |
| 4. Judge | person, or the script that started the agent | the `verify` command that `freeze` printed, with `--run` |

`verify` runs the copy of the tool in the store. It lists changed, removed and added files; `--run` also copies the
tree, puts the frozen files back and runs all checks there. The store is worth as much as its permissions: use another
user, or a folder outside the agent's sandbox. New tests by the agent are "added" files: read them, then freeze again.

| Outcome | Exit code | Means | Next |
|---|---|---|---|
| done | 0 | frozen files untouched, checks pass (without `--run`: only untouched) | open the pull request |
| not done | 1 | a frozen file changed, or a check failed | the agent goes on, or a person looks |
| disputed | 3 | frozen files untouched, and `DOD-CHANGE-REQUEST.md` says which check is wrong | a person decides, edits the check, freezes again |

Exit code 2 is wrong use. The request is a file in the root of the tree, one `##` heading for each check. It must name
a frozen file and a line that exist; it never excuses a changed frozen file. Do not commit it.

```markdown
# DOD change request

## One line that says what is wrong
- File: tests/test_limits.py
- Line: 42
- Why it is wrong: what the specification or the AWS page says, with its address
- What it should say: the corrected line or value
```

## Pull requests that change a check

1. The `dod-guard` job names the frozen paths and fails.
2. The owner reads them and sets the label `dod-change`. It counts only when a code owner set it, by hand, after the
   last push. After a new push: remove it, read, set it again.
3. The owner approves (the ruleset asks for a code owner).

| After a change of | Run |
|---|---|
| the number of tests | `uv run python -I tools/run_proof.py counts --write` |
| `src/mockkit/data/limits.json` | `uv run python tools/limits_table.py --write` |

**Who can set a label?** Everybody with [triage or write
access](https://docs.github.com/en/organizations/managing-user-access-to-your-organizations-repositories/managing-repository-roles/repository-roles-for-an-organization);
in a personal repository [every
collaborator](https://docs.github.com/en/account-and-profile/setting-up-and-managing-your-personal-account-on-github/managing-user-account-settings/permission-levels-for-a-personal-account-repository).
So the guard asks who set it. An agent that works under the owner's own account can do all the owner can: then the
label and the approval prove nothing.

## The owner's steps, once

Nothing here can be done from a pull request. Do it in this order, after this page is on `main`: the guard is taken
from the default branch, so it does not run on the pull request that adds it.

| # | Step | How |
|---|---|---|
| 1 | Make the label | `gh label create dod-change --description "A code owner agreed to change the definition of done"` |
| 2 | Let the guard run: since 2 December 2026 GitHub [blocks `pull_request_target`](https://github.blog/changelog/2026-11-02-pull_request_target-blocked-by-default-december-2/) in public repositories without a policy | `gh api repos/phungmanhcuong/mockkit/actions/policies -H "X-GitHub-Api-Version: 2026-03-10" --input .github/actions-policy-dod-guard.json`, or Settings, Actions, Policies |
| 3 | Replace the ruleset; without step 2 the required guard never reports and nothing can merge | `gh api -X PUT repos/phungmanhcuong/mockkit/rulesets/28988002 --input .github/ruleset-main.json`, or [import the file](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/managing-rulesets-for-a-repository) and delete the old ruleset |
| 4 | Give the agent its own account | below |
| 5 | Allow the scheduled workflows to open pull requests | Settings, Actions, General: "Allow GitHub Actions to create and approve pull requests" |

The ruleset requires `test (3.10)`, `test (3.13)`, `test (3.14)` and `dod-guard`, each reported by GitHub Actions and by
no other app, on an up-to-date branch; one approval, by a code owner, dismissed by a new push; nobody on the bypass
list. Sonar is left out until it is green on `main`.

**The agent's account.** [Authors cannot approve their own pull
requests](https://docs.github.com/en/pull-requests/collaborating-with-pull-requests/reviewing-changes-in-pull-requests/approving-a-pull-request-with-required-reviews),
so with one account the ruleset blocks everything or needs a bypass. The agent opens the pull requests under its own
name, and the owner approves.

| | GitHub App (better) | Machine user |
|---|---|---|
| Give it | Contents and Pull requests: write | collaborator |
| Do not give it | [Workflows](https://docs.github.com/en/apps/creating-github-apps/registering-a-github-app/choosing-permissions-for-a-github-app), Administration | a line in CODEOWNERS |
| Can edit workflows on its branch | no | yes: a second job named `dod-guard` could then report too, so read `.github/` changes first |
| Can set labels | yes, the guard does not count them | yes, the guard does not count them |

## Why the guard uses `pull_request_target`

| Event | The workflow file comes from | So |
|---|---|---|
| `pull_request` | [the merge commit of the pull request](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows) | the pull request can edit its own guard |
| `pull_request_target` | [the default branch](https://docs.github.com/en/actions/reference/security/securely-using-pull_request_target) | it cannot; but the job must never run code of the pull request |

The guard checks out the default branch only, reads the names of the changed files from GitHub's API, has a read-only
token and no secret, and fails when the list is not complete.
