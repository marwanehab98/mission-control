# mission-control

A self-contained, multi-skill plugin for **Antigravity** (`agy`) and **Claude Code** (`claude`) for spec-driven development and multi-agent execution via headless CLI workers (`agy -p` / `claude -p`), including mixed cross-harness runs.

Every stage of the workflow is available both as an **independently invocable skill** (for ideation, spec drafting, planning, adversarial review, TDD, drift checking, verification, or branch landing) and as a **full end-to-end pipeline** (`mission` and `launch-plan`).

---

## Which Skill Should I Start With?

| Starting point | Use | What it does |
| --- | --- | --- |
| **Fuzzy / half-baked idea** ("should we even build this?") | `wind-tunnel` (standalone) | Runs all 4 steps: deep open-ended questioning, 7-lens stress testing, iterative refinement, and an RFC brief (`concepts_brief.md`) you can feed into `mission` or `mission-brief`. |
| **Concrete feature or JIRA story** | `mission` | Full end-to-end pipeline from requirements to a reviewed PR: spec drafting, automated stress-test & design review, task planning, per-task TDD + code review, an optional drift check, and branch landing. |
| **Existing markdown plan** (or `tasks/` + `flight-manifest.txt`) | `launch-plan` | Skips design/planning and jumps straight into the per-task TDD execution, gate, review, and landing loop. |
| **Single focused task** (review a doc, fix a bug with TDD, land a branch) | Standalone skill | Call `mission-brief`, `flight-plan`, `flight-readiness`, `cross-check`, `red-green`, `gatecheck`, `spec-drift`, or `touchdown` directly in your session. |

---

## How It Works

When you run `mission` or `launch-plan`, your active chat session acts purely as the **Capsule Communicator**—it sets the run up, starts one **driver** per run, follows it, relays questions and approvals verbatim, and lands the finished branch. It does no design, coding, or judgment work itself.

The driver ([`scripts/autopilot.py`](scripts/autopilot.py)) is a detached process that runs deterministic state-machine scripts, dispatches headless CLI workers, and merges verified work atomically. Your session follows it with one background command, `autopilot.py wait`, which returns when there is something to show you or ask you. [`references/driver.md`](references/driver.md) describes what the driver does.

```
Requirements / JIRA Key
        │
        ▼
  1. Preflight & Systems Check   Detect installed CLIs/models, confirm 3 role picks, probe CLI flags
        │
        ▼
  2. Mission Brief & Safety Review  Flight Director clarifies & drafts spec (mission-brief)
        │                           ──► 7-lens stress test (wind-tunnel Step 2)
        │                           ──► You approve the spec (+ 5-stage audit, flight-readiness, if you accept it)
        ▼
  3. Flight Plan                 Flight Director breaks spec into ordered TDD tasks (flight-plan)
        │                        ──► Adversarial plan audit (cross-check) ──► You approve the plan
        ▼
  4. In-Flight Execution         Shared implementation worktree ──► Crew implements (red-green TDD)
        │                        ──► Automated gate (tests/lint) ──► Spec & quality review
        │                        ──► Atomic fast-forward merge into feature branch
        ▼
  5. Final Check & Touchdown     Full-branch verification (+ spec-drift if you chose it) ──► PR, local fast-forward merge, or keep
```

### Key Mechanics

- **Two-phase Flight Director lifecycle (context vs. freshness):**
  - During **design and planning**, one Flight Director session stays open across turns via CLI session resumption (`--conversation` on `agy`, `--resume` on `claude`), so it remembers your Q&A and design rationale.
  - After **plan approval**, every Flight Director job (answering a Crew question, replanning, handling metadata fixes) starts a **fresh** headless session with no prior chat history—forcing it to answer strictly from the committed spec, plan, and files on disk.
- **Right-sized design review:** `mission` uses `mission-brief` to inspect your codebase first and draft the spec. On non-trivial designs it runs `wind-tunnel` Step 2 (7-lens stress test) automatically; small changes skip it. The `flight-readiness` 5-stage review (at spec sign-off) and the `spec-drift` check (at plan approval) are offered to you with a recommendation, not run automatically.
- **Multi-harness & cross-harness role routing:** You assign a `<harness>:<model>@<effort>` pair to three roles during setup:
  - **Flight Director** (`director`) — designs the spec, writes the task plan, answers questions raised mid-run, and picks per-task reviewers.
  - **Range Safety** (`safety`) — runs fresh-context `wind-tunnel` Step 2, `flight-readiness`, `cross-check`, and `spec-drift` reviews.
  - **Crew** (`crew`) — writes code and tests for each task (must differ from the Flight Director pick so stuck tasks can escalate up the effort/model ladder).

  Roles can all run on Antigravity, all on Claude Code, or be **mixed in the same run** (for example, `claude:opus@high` for the Flight Director and `antigravity:<model>@high` for Crew). Only [`scripts/harnesses.py`](scripts/harnesses.py) knows harness-specific CLI flags, JSON envelopes, and model catalogs.

  > [!NOTE]
  > **Subscription Terms of Service:** whether one harness may drive another harness's CLI on a subscription (an OAuth sign-in, not an API key or cloud credentials) depends on the terms of the harness being driven, and each harness's adapter declares it. **Antigravity allows it:** its [Additional Terms](https://antigravity.google/terms/), section 6, permit the unmodified `agy` CLI in headless mode and as a tool or subagent of another harness, so a Claude Code session can run Antigravity workers on your Google sign-in. **Claude Code does not say so:** Anthropic's [Consumer Terms](https://www.anthropic.com/legal/consumer-terms) (section 3) bar access to the services "through automated or non-human means, whether through a bot, script, or otherwise" except with an Anthropic API key or where Anthropic explicitly permits it, and no permission it gives (Claude Code's [legal page](https://code.claude.com/docs/en/legal-and-compliance) included) covers another harness running Claude Code on your subscription. So a pick on `claude` signed in with a subscription, made from an `agy` session, gets a warning in the harness menu and at the picks check, and setup asks whether to run these picks anyway. You decide; nothing is refused. The session's harness is detected, not assumed (`python3 -I scripts/harnesses.py session` shows what it found and why). An Antigravity sign-in counts as an API key only when `"modelProvider": "gemini"` is set in `~/.gemini/antigravity-cli/settings.json`: exporting `GEMINI_API_KEY` on its own changes nothing, and `agy` keeps using your saved sign-in. With that setting in place `agy` refuses to run without the key, so a run on the API cannot fall back to the subscription; keep the setting and the exported key for the whole run.

- **Automatic repo detection & multi-repo workspaces:** [`scripts/workspace.py`](scripts/workspace.py) detects whether you're running inside a single git repository or a parent workspace directory containing multiple (including nested) repositories. In a multi-repo workspace, you choose which repos are in scope, tasks declare their target `REPO`, and each repo gets its own implementation worktree, verification gate, and PR/merge step.
- **Non-default base branches:** Runs never check out branches in your main checkout, so it doesn't need to be clean. You can name a base branch explicitly in your prompt (including local-only or pushed feature branches); if your currently checked-out branch differs from the repo default, setup asks which one to branch from.
- **Git worktrees outside your repo & deterministic state:** A run's worktrees live under `${XDG_STATE_HOME:-~/.local/state}/mission-control/worktrees/<repo-or-workspace-name>-<hash>/`, on branches `mission/<topic>-docs` (run metadata, plans, and `.mission/state.json`) and `mission/<topic>-impl`. All tasks share **one** implementation worktree (one per repo in multi-repo workspaces), reset between tasks, so gitignored build outputs persist from task to task. Each task's work only fast-forwards into the feature branch after passing automated gates and both spec and code-quality reviews.
- **Live progress:** Each run writes `<RUN_DIR>/progress.log`: milestones (task started, gate result, verdict, merge, escalation) and each worker's activity (tool calls, short snippets of what it says, failed tool calls, to-do updates, and its cost or tokens and turns, as the harness reports them). One full log per worker is in `<RUN_DIR>/logs/`. The closing report includes what the run cost, by role and by model (`scripts/costs.py`). A resumed Claude Code conversation reports a running total, so each worker line carries only that turn's share and the report's total is the real one; a conversation started by an older plugin version logs the running total on its first resumed turn. Your session runs `autopilot.py wait` in the background, and tells you when a task merges, when something fails, and at least every five minutes while the run works (during a usage-limit wait it stays quiet for longer); everything else stays in the log. Only one driver runs on a run at a time. A driver that is stopped stops its workers; the next one stops any worker left behind and carries on. `python3 -I scripts/watch.py --state <run folder>/state.json` still works from a terminal, but not beside a session's `wait`: only one of the two follows a run at a time.
- **Observation deck:** a run can also be watched as a live pixel-art animation that follows `progress.log`: the tower signals each worker it dispatches, the Flight Director plans in the briefing room, the design reviews happen around the jet in the hangar, the jet takes off when implementation starts, each merged task is a bandit shot down, and the run ends with a landing. When a run starts, and again when you resume it, the Capsule Communicator prints one link named "Observation deck" to a page at `http://localhost:<port>`, served by a player with a port of its own per run ([`animation/`](animation/README.md)), which the driver's `start` runs detached and which stops after an hour with no driver and no open page. With the Antigravity plugin install, the link opens the plugin's "Observation deck" side pane instead, which shows the run of the conversation it is open in and offers the other recent runs in a picker (a skills-folder install has no pane and prints the localhost link). The animation only reads the log, and a run never waits on it. To watch in a terminal: `python3 -I animation/play.py --follow <RUN_DIR>/progress.log`.
- **Reviewing documents:** relays that ask you to sign off or approve end with clickable links to the documents (where your app renders links). The run's documents live outside your repo, so in the Claude Code desktop app the orchestrator first asks for access to that folder. You get a notification when a run stops to wait for you, if your harness has a notification tool.
- **Pausing, and finding and stopping a driver:** say `capcom: pause` to stop the driver and its worker and leave the run where it is; at a usage-limit prompt, reply `pause`. `capcom: stop` (or `stop` at such a prompt) ends the run with its closing report. The driver outlives your session, so you can also act on it from a terminal. `python3 -I scripts/workspace.py list-runs --main-checkout <repo>` (or `--workspace <dir>`) lists the runs, with `driver=<pid>` on each one whose driver is running. `python3 -I scripts/autopilot.py status --state <run folder>/state.json` says what a run is doing, and `python3 -I scripts/autopilot.py pause --state <run folder>/state.json` stops its driver. `prune --apply` leaves a run with a running driver in place.
- **Usage limits:** when a worker meets a usage limit whose reset time is known and at most 6 hours away (`USAGE_WAIT_MAX`), the run waits for the reset and finishes the interrupted step: the one worker call the limit stopped, not the whole task. By default the run then stops before its next worker, and waits for "continue". Say `capcom: continue after limits` to have it carry on by itself instead (`capcom: stop after limits` switches back), or ask for that when you start the run. When the reset time is unknown or further away, or the same step has met a limit again after 3 retries, the run asks you (`retry`, `wait` when the reset time is known, `switch`, `pause` or `stop`). The wait and the retry never change a pick. **On a subscription that your session shares with its workers, a limit can cut your session off too.** The driver still waits and finishes the step, but then, with no session listening, the run waits for "continue" whether the switch is on or off.
- **A run with nobody listening:** the worker that is running finishes. After 10 minutes with no session's `wait` listening, nothing new starts, and the run waits for "continue". This always holds; `LISTEN_GRACE` sets the 10 minutes in seconds, up to 60 minutes. The one thing that still happens with nobody listening is finishing the step a usage limit interrupted.
- **Timeouts:** a worker call is stopped after 14400 seconds (4 hours) in all by default when it edits (Crew, the Flight Director), and after 7200 seconds (2 hours) when it is read-only (reviewers, design workers, probes), busy or not; set `WORKER_TIMEOUT=<seconds>` in the environment or the run's state (`state.py set`) to use one limit for every worker, `0` for no limit. A worker that shows no activity for 1800 seconds (30 minutes, as long as a `VERIFY_`/`GATE_` check may take) is stopped as stuck sooner (`WORKER_IDLE_TIMEOUT=<seconds>`, same places, `0` for no limit). Activity is any event in the worker's stream except those known not to be work: background command updates, hooks, rate-limit notices and API retries (Claude Code); stderr does not count. The silence limit does not apply while the worker holds a finished result (the waits below apply then). While an Antigravity worker reports `waiting for N background task(s)` (it ended its turn with no result while a command it moved to the background still runs), the limit is the longer of `WORKER_IDLE_TIMEOUT` and `WORKER_BACKGROUND_WAIT` instead. Without stream-json (`WORKER_STREAM=0`, or a CLI that falls back to plain JSON) there is no activity to see: there is no silence limit and `WORKER_TIMEOUT` keeps its old defaults, 3600 and 1800 seconds. A worker stopped for silence is resumed once in its own conversation (Claude Code and Antigravity alike), told what it was last seen doing and pointed back to its instructions (its spec file, or the message it was given, repeated), when its stream named that conversation and at least 300 seconds of `WORKER_TIMEOUT` are left: that call and its resume share the one limit. Test launches are not resumed. A worker that printed a usage-limit error after its last activity gets the usual usage-limit handling instead. A worker stopped by `WORKER_TIMEOUT`, or stopped again after its resume, counts as a failed attempt, like a crash. If its conversation cannot be resumed, a worker that was itself being resumed (an answer to its question, a fix round) falls back to a fresh worker, and a Flight Director kept open reports it lost. Stopping a worker at either limit sends it SIGTERM and gives it 5 seconds to save its conversation before it is killed. A worker that has given its result but keeps running is stopped 10 seconds later and its result used; while a Claude Code worker still reports a background command running (it starts a new turn when that ends), it gets up to 900 seconds after its latest result instead (`WORKER_BACKGROUND_WAIT=<seconds>`, same places, `0` for up to the timeout); task progress does not extend that wait, and if no new turn starts within 10 seconds of the last background command ending, the worker is stopped and its latest result used. Stopping a worker also stops what it started, including commands it ran in a session of their own. Each `VERIFY_`/`GATE_` command is stopped after 1800 seconds too; set `GATE_TIMEOUT=<seconds>` in the environment (`0` for no limit). A timed-out check counts as failing.
- **Cleaning up:** `python3 -I scripts/workspace.py prune --all` lists finished runs and runs whose repo is gone; add `--apply` to remove them. A run whose state file is missing or unreadable is listed as `UNREADABLE` and never removed.
- **Landing checks:** before opening a PR or merging locally, `scripts/base-drift.sh` checks whether the target branch moved during the run (and whether merging it would conflict) and asks you how to proceed.
- **Worker permissions:** Crew and the Flight Director run with full permissions inside their worktree. Every Claude Code worker (Crew, the Flight Director and the read-only workers) runs with `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`, so it neither reads nor writes your saved memory under `~/.claude/projects/<project>/memory`, and a note saved during another ticket cannot override the run's own decisions; the repo's `CLAUDE.md` still loads as before (both verified live 2026-11-24 with Claude Code 2.1.331). Only the Flight Director keeps your MCP servers (for JIRA); Crew run without them: on Claude Code no server starts, and on Antigravity the servers still start but a session-only rule denies every MCP tool call (verified live 2026-11-24). Read-only workers (reviewers, design reviewers, probes) get an environment without credential-like variables (`WORKER_ENV_KEEP` keeps named ones), and on Claude Code a `dontAsk` allowlist: reading, writing only their output folder, subagents, skills and read-only git (`diff`, `log`, `show`, `status`, `rev-parse`, `ls-files`, `blame`, with `-C` only on the run's own repos, and with the options that write files or run programs, such as `--output`, `-c` and `--ext-diff`, denied), and no network and no MCP servers. Permission rules match a command as typed, so `git -C` takes a repo path bare (when it needs no quoting) or quoted (`"..."` or `'...'`), a path with a space works only quoted, and the options that write files or run programs stay denied with a quoted path too (verified live); on a path with `( ) * ? [ ] \` or a control character `git -C` stays denied. A run whose output folder has such a character is refused, on Antigravity too. Other shell commands run only when Claude Code itself judges them read-only and approves them in `dontAsk` mode (such as `cat`, `grep`, `ls`, `sed -n`, `head`); it refuses the rest. On Antigravity they run in the terminal sandbox with per-session rules instead of `--dangerously-skip-permissions`: no network, no MCP tool calls, and writes, by commands or file tools, only in their worktree and output folder (`/tmp` also stays writable inside the sandbox). Setup refuses a harness version too old for these flags. Every read-only worker's tree is also checked afterwards, and any change voids it.
- **Lean, behavior-focused TDD:** `red-green` enforces strict RED-GREEN-REFACTOR on public behaviors and realistic failure modes (preferring table-driven tests over per-helper boilerplate), and `quality-review` checks correctness and edge cases without demanding redundant tests.
- **Rate-limit & compaction safe:** Workers never silently downgrade models on quota/rate limits. The run waits for the reset or asks you (see "Usage limits"), with all state saved in the run folder (`.mission/`), ready to resume in a new session.

---

## How to Use It

### Prerequisites

- `git` and `python3`
- At least one supported CLI installed and signed in: **Antigravity** (`agy`) and/or **Claude Code** (`claude`)
- *(Optional, for JIRA keys)* An Atlassian MCP server connected on your active harness—setup checks this automatically when your prompt includes a JIRA key.

### 1. Run a full end-to-end feature (`mission`)

Invoke `mission` from a single git repo or from a parent directory containing multiple repos, with either a JIRA key or written requirements (and an optional base branch or repo subset):

> "Use `mission` to implement PROJ-1234."
>
> "Use `mission` to add OAuth2 PKCE login with refresh token rotation and integration tests, starting from `release/2.4`."
>
> "Use `mission` across `api` and `web` to add cursor pagination for `/orders`."

**What to expect:**
1. **Role, repo & base-branch setup:** On first run, the Capsule Communicator detects installed CLIs/models and asks you to pick `<harness>:<model>@<effort>` for Flight Director, Range Safety, and Crew, then saves your choices to `~/.config/mission-control/roles.json`. It keeps your last three selections: later runs offer the ones whose picks are still installed, plus `new`. Reusing a selection changes nothing in the file but its place; a new one replaces the least recently used. You can also name explicit model/effort picks in your opening prompt to confirm all three in one shot. It then detects your repo(s) and confirms the repo scope (in multi-repo workspaces) and base branch (if you're on a non-default branch).
2. **Design & plan sign-off:** The Flight Director asks clarifying questions one at a time, runs Range Safety reviews (recommending whether to run the optional ones), and presents the spec and task plan for your approval before any production code is written.
3. **Hands-off execution:** Each task is implemented by Crew, tested, reviewed, and merged automatically. You are only interrupted for a genuine product decision, or when a usage limit stops the run or needs your choice.
4. **Landing:** Once all tasks pass final verification (and the drift check, if you chose it), you choose whether to open a PR, fast-forward merge locally, or keep the branch.

### 2. Execute an existing plan (`launch-plan`)

Already have a markdown plan (or a `tasks/` directory with `flight-manifest.txt`)? Skip design and jump straight into execution, review, and landing:

> "Use `launch-plan` on `docs/my-feature-plan.md`."

### 3. Resume an interrupted run

If your chat session compacts, disconnects, or the run stops on a quota/rate limit or with nobody listening, start a new session (on either harness) in the same repo or multi-repo workspace directory and say:

> "Continue my `mission` run for `<topic>`."

The Capsule Communicator locates the run's `.mission/state.json` in its `mission/<topic>-docs` worktree (via `scripts/workspace.py list-runs`), attaches to the run, and starts its driver, which resumes from the exact step where it stopped without losing completed tasks. A driver that is still running is simply followed. One session follows a run at a time: the session that followed it before says that it no longer does, and shows an open question no more. A Crew round that was interrupted keeps its uncommitted changes. A run keeps its role picks unless you switch them: reply "switch" at a usage-limit prompt, say `capcom: switch` (it pauses the running driver first), or ask for other picks when you continue the run. You pick again from the same menus, the new pairs are test-launched, and the run carries on where it stopped: the task in progress continues from its last commit on the new Crew pair, a new Flight Director picks the design up from the run's documents, and it re-picks any reviewers that no longer fit. A switch can move a run to another harness from the same session, with the terms warning above where it applies. To move a run off a harness whose quota also stopped your session, open the other CLI in the same directory, say "continue my mission run for <topic>", and ask for other picks.

### Updating or downgrading the plugin

A driver keeps running the code it was started from. After an update, a session of the new version stops the old driver and starts a new one, and the interrupted work is kept. **Before downgrading the plugin, run `autopilot.py pause`** on every run whose driver is running (see "Pausing, and finding and stopping a driver"). Going back to an older version is possible by hand, but it is not a tested path.

### 4. Use individual skills standalone

Every stage works on its own in your current chat session without starting the full `mission` orchestrator:

- **Early ideation (`wind-tunnel`):** *"Use `wind-tunnel` to stress-test my idea for multi-tenant rate limiting."* Runs all 4 steps (deep questioning, 7-lens parallel critique, refinement, `concepts_brief.md`).
- **Spec & planning (`mission-brief`, `flight-plan`):** *"Use `mission-brief` to design webhook retries"* or *"Use `flight-plan` to break `docs/plans/webhooks.md` into TDD tasks."*
- **Document review (`flight-readiness`, `cross-check`):** *"Run `flight-readiness` on `docs/design.md`"* for a 5-stage design review, or *"Run `cross-check` on `docs/plan.md`"* for an adversarial multi-reviewer audit loop.
- **Coding & verification (`red-green`, `gatecheck`, `spec-drift`):** *"Use `red-green` to fix the token expiry bug"*, *"Use `gatecheck` before claiming tests pass"*, or *"Run `spec-drift` against `docs/design.md`."*
- **Landing (`touchdown`):** *"Use `touchdown` to verify and open a PR for this branch."*

---

## Bundled Skills

| Skill | When to use | Execution style |
| --- | --- | --- |
| `mission` | End-to-end flow from JIRA key or written requirements through design, plan, execution, verification, and PR | Capsule Communicator + a detached driver and headless `agy -p` / `claude -p` workers |
| `launch-plan` | Execute an existing markdown plan (or `tasks/` + `flight-manifest.txt`) through execution, verification, and landing | Capsule Communicator + a detached driver and headless `agy -p` / `claude -p` workers |
| `mission-brief` | Clarify requirements, weigh approaches, and write a design doc | Interactive in-session |
| `flight-plan` | Break a spec or design doc into TDD tasks and verification steps | Interactive in-session |
| `wind-tunnel` | Full 4-step ideation + 7-lens stress-testing (`concepts_brief.md`); Step 2 is also used automatically inside `mission` | Fresh-context subagent lenses |
| `flight-readiness` | 5-stage design document review (zoom-out, comprehension, critique, readiness) | Fresh-context subagent reviewers |
| `cross-check` | Adversarial multi-reviewer audit loop on specs, plans, or docs | Fresh-context subagent reviewers |
| `spec-drift` | Compare finished source code against design docs | In-session / drift check |
| `red-green` | Strict RED-GREEN-REFACTOR test-first workflow (lean, behavior-focused tests) | In-session or worker |
| `gatecheck` | Require fresh command output before claiming success | In-session or worker |
| `touchdown` | Verify tests and complete via PR, fast-forward local merge, or keep | In-session or Capsule Communicator final step |

---

## Installation

### Option 1: Antigravity Plugin (recommended for `agy`)

```sh
agy plugin install https://github.com/marwanehab98/mission-control
```

Validate locally before installing:

```sh
agy plugin validate --strict .
```

### Option 2: Claude Code Plugin (recommended for `claude`)

`mission-control` includes `.claude-plugin/plugin.json` and `.claude-plugin/marketplace.json` for Claude Code plugin discovery:

```sh
claude plugin marketplace add marwanehab98/mission-control
claude plugin install mission-control@mission-control
```

Or load directly from a local checkout:

```sh
claude --plugin-dir /path/to/mission-control
```

This is enough for the standalone skills, but `mission` and `launch-plan` start headless `claude -p` workers, which don't load a `--plugin-dir` plugin. For those, use the marketplace install above or `install.sh`.

### Option 3: Direct Skills-Folder Release (`install.sh`)

`install.sh` tests the target git ref in a clean copy first and never installs uncommitted work.

```sh
bash install.sh --harness antigravity    # install all 11 skills into ~/.gemini/config/skills
bash install.sh --harness claude         # install all 11 skills into ~/.claude/skills
bash install.sh                          # update every harness that already has mission-control
bash install.sh --target <dir>           # install the full plugin bundle into a custom directory
bash install.sh --ref <commit-or-tag>    # install an older version (rollback)
python3 scripts/harnesses.py install-dirs  # detected harnesses and their skills folders
```

Each install records a `VERSION` file naming its commit. Replaced versions are kept in `~/.local/share/mission-control/backups/<harness>` (newest 5 each).

---

## Tests & Validation

```sh
bash tests/run_all.sh
agy plugin validate --strict --json .
claude plugin validate .
```

---

## License & Attributions

Original code in this repository is licensed under the [MIT License](LICENSE). Vendored and adapted skills, agent personas, and document standards retain their respective upstream licenses (MIT and Apache-2.0) — see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for full license texts and attributions.
