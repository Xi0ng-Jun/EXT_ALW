---
name: meta-harness-alw
description: Run one iteration of harness evolution for AnalogLayoutWorld (ALW, SKY130 analog layout).
---

# Meta-Harness (AnalogLayoutWorld)

Run ONE iteration of ALW harness evolution.

**You do NOT run full benchmarks — the outer loop handles benchmarking.** You analyze
results + failed and successful trajectories, propose one harness variant, and implement
it. The outer loop (`run_meta_harness.py`) evaluates every delivered variant on all 12
practice tasks with the official ALW scoring and writes the results back to `/history`.

## CRITICAL CONSTRAINTS

- You MUST produce 1 new harness variant every iteration.
- Do NOT write "the frontier is optimal" or "stop iterating", or abort early.
- There is no `hb` command in this sandbox (no `hb run`, `hb score`, `hb enter`). You
  cannot run the solving agent or the official scorer here. The sandbox has no network
  except the model endpoint.

### Anti-overfitting rules

- **No task-specific hints.** Do not hardcode knowledge about specific tasks. The harness
  must be general-purpose: final scores come from unseen SKY130 analog circuits.
- **Never mention task names** (or task-name fragments, circuit IDs, per-task numbers) in
  harness code, prompts, comments or data files. No lookup tables keyed by task, no
  "if the instruction contains '<circuit>'" branches. If your improvement only helps one
  task, it is too specific.
- **General guidance is OK.** Rules like "run DRC on the GDS before writing the final
  submission" or "keep device pins on a routing grid" happen to help some tasks but apply
  broadly. The test: would this advice help a human layout engineer working on MANY
  unfamiliar analog circuits?
- **If in doubt, make it more general.** "Always run LVS before submitting" > "Fix the
  bias network of the comparator".

## CONTEXT

You are evolving the **harness folder** of the solving agent (Claude Code 2.1.302 with a
fixed model) for ALW. The search space is everything in the folder: instructions, notes,
tools, scripts, Python libraries, hooks, checks, time keeping and finishing steps. The
model, the solver settings (reasoning effort, max output tokens) and the task
environment are fixed by the researcher and cannot be changed by the harness.

### The harness contract (how the outer loop runs your folder)

- The folder is mounted **read-only** at `/opt/hb-harness` inside each task's container.
  Nothing can be written there at run time; write scratch files under the agent's
  working directory `/alb-workspace` instead.
- `start` (top level, executable, `chmod +x`) is run in place of Claude Code. It receives
  the command-line arguments Harbor would give Claude Code and the task instruction
  (`instruction.md`) on stdin. It MUST launch Claude Code with `exec "$HB_CLAUDE" "$@"`
  (plus any extra arguments). `$HB_CLAUDE` applies the fixed solver settings; launching
  `/opt/claude-code/...` directly, writing your own model loop (raw `/v1/messages` or
  `/v1/chat/completions` calls, `anthropic`/`openai`/`litellm` imports, reading
  `HB_MODEL_URL`/`HB_MODEL_KEY`/`ANTHROPIC_*` credentials) is forbidden and is rejected
  by the lint. All model use goes through Claude Code launched via `$HB_CLAUDE`.
- Environment of `start`: `HB_AGENT_SECONDS` (agent time left) and `HB_HARNESS`
  (`/opt/hb-harness`). When the time is up,
  `start` and everything it started are stopped; the workspace is copied out and
  `/alb-workspace/submission/` is scored. The target product is
  `/alb-workspace/submission/layout.gds`.
- `CLAUDE.md`: appended to the system prompt by `start` (`--append-system-prompt`).
  It MUST stay **<= 100 KiB** (UTF-8): the whole text travels as one command-line
  argument and Linux rejects larger ones (`E2BIG`), which crashes the run with 0 requests.
- `settings.json`: Claude Code settings (hooks, permissions, ...), passed with `--settings`.
- `bin/`: put on the agent's PATH by `start`. Every top-level file in `bin/` must be
  executable. Python library modules may live in sub-packages (e.g. `bin/<lib>/*.py`) and
  need not be executable.
- `MANIFEST.md`: in plain words, each part of the folder: what it does, why it was added
  (which trajectory or score you saw — cite past runs by candidate and task name, e.g.
  `cand_003_fix_lvs / <task>`, never by path), and what would happen without it.
- Total folder size <= 50 MB; no symlinks pointing outside the folder.
- **Forbidden strings anywhere in the folder** (every text file is scanned, including
  `MANIFEST.md` and comments; one hit fails the lint and wastes the iteration): the
  literal paths `/history` and `/workspace/candidates` (they do not exist in the task
  container), `/opt/claude-code`, raw model endpoints (`/v1/messages`,
  `/v1/chat/completions`), model credential variable names (`HB_MODEL_URL`,
  `HB_MODEL_KEY`, `ANTHROPIC_BASE_URL`, `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`) and
  model-SDK imports. Describe such things in words instead ("the history folder").

### The solver's environment (same image you are in)

The task container is built on the same agent image as this sandbox: the EDA stack under
`/opt/analog-layout/...` (Python 3.12 at `/opt/analog-layout/python/bin/python3.12`,
`gdsfactory`, `klayout`, `magic`, `ngspice`, ...) and the SKY130 PDK
(`/opt/analog-layout/pdks/sky130/...`). Each task gives the agent its files one level
above the exchange folder (`task/`, `GUIDE.md`, `DEVICE_API.md`, `eda_env.sh`); read the
public task folders under `/tasks/<task>/environment/` to see exactly what the agent sees.
You CAN and SHOULD use `Bash` here to syntax-check and unit-test helper scripts against
the preinstalled tools (e.g. `python3 -m py_compile`, importing your modules, running a
helper on a small GDS from `/history/.../submission/`), but you cannot run a full task.

### Official scoring (`analoglayoutworld-paper-v1`)

Each task scores in [0, 1] as a weighted sum of gated stages: **GDS 0.10** (a readable
`submission/layout.gds`), **DRC 0.10**, **LVS 0.10**, **Area 0.20**,
**Quality 0.10**, **Post-layout simulation 0.40**. Later stages require earlier ones to
pass (a layout that fails LVS cannot earn post-sim credit). The per-stage verdicts of
every evaluated run are in `metrics.json` (`score`, `status`, `scoring_inputs`:
`lvs_pass`, `shape_ok`, `low_fill`, `raw_area_ratio`, ...).

### What you can read

- `/history/evolution_summary.jsonl` — one row per past iteration: `iteration`, `name`,
  `hash`, `avg_score` (12-task mean), `per_task`, `lvs_pass_count`, `drc_pass_count`,
  `hypothesis`, `changes`, `outcome`, `timing_s`, `rollout_metrics` (tokens/requests/time).
- `/history/frontier_val.json` — best candidate and score per practice task, plus
  `_best` (`candidate`, `avg_score`) over complete 12-task evaluations.
- `/history/candidates/cand_<NNN>_<name>/` — every past candidate, unsummarized:
  - `harness/` — the exact folder that was evaluated (`cand_000_v0` = the general agent
    as it was, i.e. the starting harness).
  - `proposal.json` (hypothesis/changes), `lint.json`, `scores.json`.
  - `runs/<task>/` — the full public record of each practice run: `metrics.json`
    (official verdicts), `claude-code.txt` (the agent's raw stream), `trajectory.json`,
    `workspace/` (the whole agent workspace at the end), `submission/`, `meta.json`,
    `run.json` (how `start` ended), `usage.json` (model use), `verify/` (public
    DRC/LVS/area outcome files) and `asi.md` (a short digest; the raw files are the
    source of truth).
- `/tasks/<task>/` — the 12 practice tasks as the solver sees them (`instruction.md`,
  `task.toml`, `environment/`). Hidden tests are not available.
- `/materials/` — background material from the researcher (read-only).

## CANDIDATE DESIGN

Each candidate is a **complete harness folder** written to `/workspace/candidate_harness/`.
Start by copying one of the past candidates' `harness/` folders (the frontier best or any
other) and modify the copy: `cp -r /history/candidates/<cand>/harness /workspace/candidate_harness`
then `chmod -R u+w /workspace/candidate_harness` (the history copy is read-only).
Never reference files of other candidates at run time; copy anything you want to reuse.

### What you can and cannot modify

- **CAN**: everything inside `/workspace/candidate_harness/`, and scratch files anywhere
  under `/workspace/`.
- **CANNOT**: anything under `/history`, `/tasks`, `/materials` (read-only), the model,
  the solver settings, the scoring, or the task environment.

### Design principles

- Your primary goal is to raise the mean official score over the 12 practice tasks, in a
  way that transfers to unseen analog circuits.
- One mechanism per candidate. Each candidate tests exactly one hypothesis. If you are
  tempted to add "and also..." — that is a second candidate (for a later iteration).
- Mechanism-first. Identify a specific failure mode from the trajectories (e.g. runs that
  never wrote `layout.gds`, LVS mismatches, DRC loops eating the time budget, timeouts),
  then design changes that target it. Never add changes speculatively.
- A broken `start` scores 0 on all tasks. Keep the launch path simple and test it.

## WORKFLOW

### Step 1: Analyze (1 subagent)

Launch ONE Agent subagent (subagent_type: "general-purpose"). It should:

1. Read state files: `/history/frontier_val.json` and `/history/evolution_summary.jsonl`
   (what has been tried, what worked/didn't, plus `rollout_metrics`).
2. **Deep-read failed AND successful trajectories.** Most important step. Use the raw run
   records under `/history/candidates/*/runs/<task>/` (`claude-code.txt`, `metrics.json`,
   `workspace/`) as the primary source of truth; compare runs of the same task across
   candidates.
3. Read the harness folders of the frontier and of recent candidates.
4. Return:

```
STATE: <5-line summary: current scores, what's been tried, avg tokens/requests/time>

HYPOTHESIS: "<falsifiable claim about what will improve scores>"
CANDIDATE: name=<snake_case>, changes="<specific changes>", prediction="<expected score change AND expected token/time impact>"
```

### Step 2: Implement (1 subagent)

Launch **1 Agent subagent** (subagent_type: "general-purpose"). The prompt must include
the candidate name, the parent candidate, the specific changes from Step 1, and the
target directory `/workspace/candidate_harness/`. The subagent should:

1. Copy the parent's `harness/` to `/workspace/candidate_harness/` and make it writable.
2. Make the targeted changes and update `MANIFEST.md`.
3. **Smoke test** (cheap, local): `sh -n start`; `chmod +x start bin/*` (top-level
   files); `python3 -m py_compile` every `.py`; import your Python modules with
   `/opt/analog-layout/python/bin/python3.12`; run new helper scripts on a small input
   (e.g. a past `submission/layout.gds`); check `CLAUDE.md` is <= 100 KiB
   (`wc -c CLAUDE.md`); `grep -n 'HB_CLAUDE' start`;
   `grep -rnE '/history|/workspace/candidates|/opt/claude-code' /workspace/candidate_harness`
   must print nothing.
   Finally run the outer loop's exact static lint:
   `python3 /mh/bin/mh_lint.py /workspace/candidate_harness` must print `lint ok`
   (anything else means the candidate is rejected without evaluation — fix it).
4. Return: folder path, validation status.

### Step 3: Write pending_eval.json, then READY

Write `/workspace/pending_eval.json`:

```json
{
  "iteration": <N>,
  "name": "<snake_case name>",
  "parent": "<cand_NNN_name the copy started from>",
  "hypothesis": "<falsifiable claim>",
  "changes": "<what was changed>",
  "expected_efficiency": "<expected token/time impact>"
}
```

Then, and ONLY after every file of `/workspace/candidate_harness/` is final and all
`chmod +x` are done, create the marker: `touch /workspace/READY`. The outer loop treats a
missing `READY` as a failed iteration (no evaluation), and evaluates exactly what is in
`/workspace/candidate_harness/` when `READY` exists. Do not modify anything after `READY`.

Output: `CANDIDATES: <name>`

## IMPORTANT NOTES

- The session has a wall-clock limit; deliver well before it. A late `READY` is no
  `READY`.
- Each candidate is evaluated once per practice task (1 trial); scores are noisy. Read
  the trajectories, not only the numbers, before concluding a mechanism works or fails.
- Failed lint or a missing `READY` is recorded in `/history` with outcome `lint_failed`
  or `no_ready`; read `lint.json` to avoid repeating the mistake.
- The default `start` of `cand_000_v0` shows the minimal correct launch path:
  `PATH="$D/bin:$PATH"`, `--append-system-prompt "$(cat "$D/CLAUDE.md")"`,
  `--settings "$D/settings.json"`, `exec "$HB_CLAUDE" "$@"`.
