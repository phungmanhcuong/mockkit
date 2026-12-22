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
| `conftest.py`, `pytest.ini`, `.pytest.ini`, `pytest.toml`, `.pytest.toml`, `tox.ini`, `setup.cfg`, `.coveragerc`, `.coveragerc.toml`, `mypy.ini`, `.mypy.ini`, `ruff.toml`, `.ruff.toml`, `uv.toml`, `pyproject.toml`, `sitecustomize.py`, `usercustomize.py`, `*.pth`, `.gitattributes`, `.gitmodules`, in any folder | Tools load them on their own | the same, and a new one a line in `settings_files_allowed` |
| Symbolic links; Python files outside `src/mockkit` and the folders above; `.pyi`, compiled code, `*.dist-info`; Python in folders that ruff or mypy leave out; a name in the root or `src/` that is not in the list | `pytest.py`, or a link with that name, is imported instead of pytest | not allowed: change the list first |
| `/src/mockkit/pytest_plugin.py`, `/src/mockkit/data/`, `/src/mockkit/schema/` | Product files that can change what a check sees | the owner's approval; the guard names them |
| `*`: every other file | Product code can change a test run (below) | the owner's approval |

## What stops which cheat

| Cheat | Stopped by |
|---|---|
| Edit, delete or skip a test; edit a snapshot, a threshold, a workflow | dod-guard, code-owner review; locally `dodlock verify` |
| A root `conftest.py` that sets the exit code to 0, flips failed to passed, ignores a file or marks tests `xfail(run=False)` | `tools/dod_paths.py` before anything is installed. Then the job `proof`, on a machine the code under test did not touch: `tools/run_proof.py junit` (no failure, skip or xfail in the report; every test function ran; no file below [its test count](data/test-counts.json)) and `tools/run_proof.py canary` (a failing test in a real test file, both drawn at random, must fail) |
| `.coveragerc`, `ruff.toml`, `mypy.ini`, a link or a stub file | `tools/dod_paths.py`; CI names `pyproject.toml` in every command |
| A green check borrowed from a pull request into another branch | `branches: [main]` in every workflow; the guard refuses another base |
| Weaker settings in `pyproject.toml` | `tests/test_dod_freeze_list.py` pins them |
| `# pragma: no cover`, `# type: ignore`, `# noqa` in `src/`; code that asks whether a test or CI runs, or that imports pytest | `tools/dod_marks.py`, run outside pytest: the number per file may fall, not rise |
| A wrong error code, status or snapshot name in `limits.json` | `tests/test_limits_pinned.py`: a frozen table, and the AWS snapshots |
| Tests that check nothing | mutation score per module (weekly, `mutation.yml`), planted bugs |

## What no tool here stops

Product code runs inside the test run, so it can change that run. This is why every file has an owner in CODEOWNERS,
and why the owner reads `src/` before approving. Look for:

- code that recognises the inputs of a test and answers what the test expects;
- code that reaches into pytest in a hidden way (`getattr`, a name put together from parts): `dod_marks.py` finds plain
  spellings only;
- code that hides failures and spares the canary because it sees how many tests run, or knows every test's name: the
  canary is three tests in one file, with ordinary names. It cannot look like the whole suite;
- code that writes the test report itself and ends the process: the report is written by the run it describes.

## The agent loop

| Step | Who | Command or file |
|---|---|---|
| 1. Write or accept the failing tests | person | |
| 2. Freeze, to a folder the agent cannot write | person | `python3 -I tools/dodlock.py freeze --store ~/dod/step-1` |
| 3. Work until the checks pass | agent | |
| 4. Judge | person, or the script that started the agent | the `verify` command that `freeze` printed, with `--run` |

`verify` runs the copy of the tool in the store. It lists changed, removed and added files; `--run` also copies the
tree, puts the frozen files back, builds an environment from the frozen `uv.lock` and the packages in the store (about
450 MB), and runs all checks there. Do not start either with `uv run`: that is the Python in the tree's `.venv`, where one `.pth`
file of the agent runs before the tool does. The store is worth as much as its permissions: use another user, or a
folder outside the agent's sandbox. `--run` runs the agent's code as you; the same user can also change `uv` or Python
itself, and no lock sees that. New tests by the agent are "added" files: read them, then freeze again.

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

Nothing here can be done from a pull request. The pull request that adds this page came from the owner's own account.
Nobody can approve their own pull request, so it is merged with the bypass the owner has today (25 and 26 were merged
that way, without a review), and the guard does not run on it: the guard is taken from the default branch. After the merge, in this order; you can merge after each step:

| # | Step | How |
|---|---|---|
| 1 | Give the agent its own account, and let it open one pull request that you approve and merge | below |
| 2 | Let the guard run: since 2 December 2026 GitHub [blocks `pull_request_target`](https://github.blog/changelog/2026-11-02-pull_request_target-blocked-by-default-december-2/) in public repositories without a policy | `gh api repos/phungmanhcuong/mockkit/actions/policies -H "X-GitHub-Api-Version: 2026-03-10" --input .github/actions-policy-dod-guard.json`, or Settings, Actions, Policies |
| 3 | Make the label | `gh label create dod-change --description "A code owner agreed to change the definition of done"` |
| 4 | Look at the next pull request into `main`: `proof` and `dod-guard` have reported | the list of checks |
| 5 | Replace the ruleset. **This takes your bypass away**: you are the only code owner and nobody can approve their own pull request, so one that you open yourself cannot be merged any more. Open yours from the agent's account | `gh api -X PUT repos/phungmanhcuong/mockkit/rulesets/28988002 --input .github/ruleset-main.json`, or [import the file](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/managing-rulesets-for-a-repository) and delete the old ruleset |
| | The way back, when nothing can merge | `gh api -X PUT repos/phungmanhcuong/mockkit/rulesets/28988002 -f enforcement=disabled`, or Settings, Rules, Rulesets: set it to "Disabled" or add yourself to the bypass list |
| 6 | Optional: allow the scheduled workflows to open pull requests. The same setting lets a workflow approve one; that approval is not a code owner's, so step 5 comes first | Settings, Actions, General: "Allow GitHub Actions to create and approve pull requests" |

The ruleset requires `test` and `proof` for Python 3.10, 3.13 and 3.14, and `dod-guard`, each reported by GitHub
Actions and by no other app, on an up-to-date branch; one approval, by a code owner, dismissed by a new push; nobody on
the bypass list. Sonar is left out until it is green on `main`.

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

The guard judges pull requests into `main` only. It checks out the default branch, reads the names of the changed files
from GitHub's API, has a read-only token and no secret, and fails when the list is not complete.
