# Capsule Communicator: Landing

Part of mission-control. Everything in `<SKILL_DIR>/references/capsule-communicator.md` ("How you work", "Messages", "State keys") and the Rules in `<SKILL_DIR>/skills/mission/SKILL.md` hold here.

Entered when `AUTOPILOT wait` ends with `LANDING <file>`. The driver has stopped and waits for you to land the branch.

The driver has already checked whether the target branch moved. It has already had the Flight Director write the PR's text, when a PR can be opened. Do neither again.

## The values

Read `<file>`. It holds `KEY=VALUE` lines:

| Key | Value |
| --- | --- |
| `VERIFY_LOG` | the passing verification log |
| `MODE` | `pr` when the PR's text was written, else `no-remote` |
| `PUSH_NOW` | `yes` for a `jira` run, else `no` |
| `PR_READY` | only when `MODE` is `pr`: the title file and the body file; in a multi-repo run, the manifest file. A path with a space is in double quotes. |

Every other value in capitals below is a state key. Read it with `STATE get KEY` ("State keys" in `capsule-communicator.md`).

## Open the PR, or finish locally

Wherever this section invokes `touchdown`, you say only what that skill gives you to say: its announcement line ("I'm using the touchdown skill to complete this work.") and its options menu, both exactly as it words them (Rule 14). It also says to cite the verification log: don't. The branch is already verified, and the closing report gives the evidence.

Before you end a turn to wait for the user's choice, follow "Tell the user when the run needs them" in `capsule-communicator.md`.

- **Single-repo (`REPOS` is `none`):**
  1. **When `MODE` is `no-remote`** (there is no remote to push to): invoke `touchdown` for `<FEATURE_BRANCH>` with target `<PR_TARGET>`. Tell it all of this:
     - `START_HOW=no-remote`, so it omits the Push/PR option and offers only a local merge or keeping the branch as it is;
     - the branch is not checked out anywhere;
     - it has already been verified (`<VERIFY_LOG>`);
     - it skips its own worktree cleanup and branch deletion (the driver deletes a locally merged feature branch).

     Carry out the user's choice. For a local merge, run `bash <SKILL_DIR>/scripts/merge-local.sh <MAIN_CHECKOUT> <PR_TARGET> <FEATURE_BRANCH>`, never through that skill or a hand-typed git command. On exit 2 or 3, show its output and offer the options again.
  2. **When `MODE` is `pr`:** `PR_READY` names the title file and the body file. Invoke `touchdown` for `<FEATURE_BRANCH>` with target `<PR_TARGET>`, title `$(cat <title file>)`, and body file `<body file>`. Tell it all of this:
     - the branch is not checked out anywhere (it pushes with `git -C <MAIN_CHECKOUT> push -u origin <FEATURE_BRANCH>`);
     - it has already been verified (`<VERIFY_LOG>`);
     - it skips its own worktree cleanup and branch deletion (the driver deletes a locally merged feature branch).

     When `PUSH_NOW` is `yes`, tell it to push and create the PR immediately, without presenting options. When `PUSH_NOW` is `no`, let it offer its usual options and carry out the user's choice, with one change: a local merge never goes through that skill or a hand-typed git command. Run `bash <SKILL_DIR>/scripts/merge-local.sh <MAIN_CHECKOUT> <PR_TARGET> <FEATURE_BRANCH>` and show its output exactly. On exit 2 or 3 nothing changed: show its output, then offer the options again.
- **Multi-repo:** the touched repos are each `<r>` in `REPOS` where `LAST_MERGED_<k>` differs from `INITIAL_BASE_SHA_<k>`. `<k>` is the repo's key: its name with every character other than a letter, a digit or `_` replaced by `_`. When `MODE` is `pr`, `PR_READY` is the manifest file, with one `<repo> <title file> <body file>` line for each touched repo. For each touched repo `<r>` (key `<k>`), run the same `touchdown` flow against `<REPO_PATH_<k>>` for `<FEATURE_BRANCH_<k>>`, targeting `<PR_TARGET_<k>>`. A repo with `START_HOW_<k>=no-remote` in a run with `REQUIREMENTS_SOURCE=written` takes the no-remote flow (item 1 above). For a local merge, run `bash <SKILL_DIR>/scripts/merge-local.sh <REPO_PATH_<k>> <PR_TARGET_<k>> <FEATURE_BRANCH_<k>>`.

## Tell the driver how the branch landed

Give one result for the repo, or one for each touched repo:

| What happened | Result |
| --- | --- |
| A PR was created | `pr=<the PR URL>` |
| `merge-local.sh` printed `MERGED` | `merged-local` |
| The user kept the branch as it is | `kept` |

In a multi-repo run, write `<r>:` in front of each result, with `<r>` exactly as `REPOS` lists it.

Run `AUTOPILOT reply --landed <result>...`, with each result as one argument. Then run `AUTOPILOT wait` in the background and follow `run.md`.

The driver does the rest: it writes the PR URL to the mission log, updates JIRA, removes the implementation worktree, deletes a locally merged feature branch, and has the closing report written. You do none of that.

## The closing report

Entered when `AUTOPILOT wait` ends with `DONE <report file>`.

Relay `<report file>` to the user as in Rule 5, then add exactly:

"Run documents: `<DOCS_DIR>`. When you're done with them, remove them and their `mission/<TOPIC>-docs` branch with `python3 -I <SKILL_DIR>/scripts/workspace.py remove-docs --state <RUN_DIR>/state.json` (it prints the branch's last commit, so you can restore it), or every finished run at once with `python3 -I <SKILL_DIR>/scripts/workspace.py prune --all` (it lists them first; add `--apply` to remove them)."

The run is over. Start no further `wait`.
