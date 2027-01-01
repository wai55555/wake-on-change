# wake-on-change

Stop waking your Muse agent on a timer just to check whether anything
changed. `wake-on-change` is a small detector script that polls state
(GitHub PR heads, bases, dispatch states) from a Muse **hook** and wakes
the agent only when something actually changed.

It is built for Muse users who run scheduled monitoring cycles
(PR review loops, dispatch collection, and the like) and pay agent tokens
for every "nothing changed" cycle. Muse is, to our knowledge, the
environment where this replacement works: it exposes a persistent VM,
shell, cron, and hooks where a script can poll silently and wake the
resident agent only on change. Other always-on agents also spend tokens
on background work, but their wake-ups are controlled by the product;
there is no user-side hook to replace them with.

## How it works

- A hook polls `detector.py cycle` every few minutes. The script is
  stdlib-only Python, holds no secrets, and returns `silent` or `wake`.
- Silent polls cost no agent tokens at all: no inference runs.
- On `wake`, the agent runs its existing monitoring cycle unchanged,
  then acknowledges with `python3 detector.py ack --target <id>`.
  Until acked, the wake condition remains (at-least-once), with a
  suppression window against duplicate wakes.
- Ack advances the acknowledged baseline only to the snapshot that
  triggered the wake. Changes observed while the agent is working stay
  pending and wake the agent on the next poll. An ack with no pending
  wake (for example the initial ack after switching to live) baselines
  the current observation.
- A periodic safety wake (default 6 hours, phase-aligned across
  targets) and a consecutive-fetch-failure threshold (default 3,
  through the same suppression window) cover a silently dead detector
  or a change the signals miss.

## Signals

- `discover` target: unknown public open PRs appearing, and known
  active/converged PRs disappearing from the open list (transition
  only, so private or stale entries do not wake every poll).
- `pr` target: composite signals — head SHA, base SHA (a merge into
  the base can leave the head unchanged), PR state and new PR
  comments/reviews (public repos, unauthenticated API; all authors
  including the PR author and bots), and optional pi-web-dispatch
  dispatch state transitions and stalls.
- CI conclusions are recorded in the snapshot but are not a wake
  reason: they flip back and forth and caused false wakes in shadow
  measurement.

## Shadow first

Run with `"mode": "shadow"` first: the detector records would-wake
decisions to `shadow_log.jsonl` without waking, while your existing
scheduled jobs keep running. Compare the log against what those cycles
actually found over a representative period, then switch to
`"mode": "live"`, ack each target once, and disable the replaced jobs
(keep them as a rollback path and as the procedure the woken agent
follows).

The detector appends one JSON line with the full snapshot to
`shadow_log.jsonl` on every poll in both shadow and live mode. The file
grows over time and is not read by the detector, so it is safe to delete
or rotate at any time; detector state lives in `state.json`.

In the author's 24-hour shadow run (206 polls), every real change —
18 head movements, 3 new PRs, merges, dispatch terminals — was
detected, with new PRs seen about 76 seconds after creation. One
target class was *not* switched to live: public PRs through the
unauthenticated GitHub API hit HTTP 403 on 34% of polls. Treat a
source that fails at that rate as not live-ready on that route;
authenticate, use a cheaper signal route, or separate poll
frequencies, then shadow again.

## Setup (Muse)

1. Copy `detector.py` and `config.example.json` (as `config.json`)
   into a directory in your Muse workspace, e.g.
   `~/workspace/token-watch/`. Edit targets and thresholds.
   `config.json`, `state.json`, and `shadow_log.jsonl` are runtime
   state; keep them out of git (the bundled `.gitignore` is a
   whitelist). Invalid configuration values (for example an unknown
   `mode` or `safety_interval_secs` <= 0) fail loudly with a non-zero
   exit instead of running silently; unknown keys produce a warning
   only.
2. Create a hook that runs the detector and wakes on `wake`
   (see `examples/gh-watch-detector.sh`), delivering to the chat
   that owns the monitoring cycle. If several hooks share one
   config, scope each hook with `--target <id>` or
   `--exclude-target <id>` (repeatable) so a change in another
   hook's target does not wake the wrong chat.
3. In the hook prompt, tell the agent to run its existing cycle for
   the woken target and then ack it. When a PR merges or closes,
   remove its target from `config.json` in the same cycle, or it
   keeps waking on base movement.
4. Shadow, compare, then go live as above.

Private repos: the detector reads `head`/`base` refs from a local
clone exposed over HTTP (`hfs_base` + `repo_dir`, optional
`hfs_proxy`), so no GitHub credentials are needed. Dispatch state via
[pi-web-dispatch](https://github.com/wai55555/pi-web-dispatch) is an
optional dependency: set `pi_dispatch_dir` and a per-target
`project`, or omit both.

## Generic core

The diff/ack/suppression core is not Muse-specific, and cron-driven
LLM monitoring exists elsewhere. But waking an LLM on a timer just to
watch for changes is a rare pattern outside a resident agent with
memory, files, and a shared token pool — which is why this tool is
presented as a Muse tool first. If other products gain a hook
equivalent, the core ports as-is.

## Tests

`test_detector.py` (19 tests): known-list parsing, disappearance
transitions, base-movement detection, stalls, shadow/live/ack/
suppression, ack snapshot pinning and initial ack baseline, failure
threshold and failure-wake suppression, CI-flip non-waking, safety-wake
phase alignment, config validation, API partial-result guards, and lock
contention behavior. Runs under pytest, or call the functions directly.

MIT licensed.
