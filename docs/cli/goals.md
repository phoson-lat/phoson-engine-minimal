# Long-running goals (`/goal`)

`/goal` gives the agent an objective to pursue over many turns — hours, days
or weeks — and has an **independent reviewer** decide when it is really done.

```
/goal migrate the test suite to pytest and get CI green --hours 48 --criteria "ci passes, no unittest left"
```

## How it works

1. The agent works autonomously. After each turn the goal queues the next one,
   which runs as soon as the agent is idle (same mechanism as monitor wakes).
2. The agent ends its reply with `GOAL_COMPLETE: <summary + evidence>` when it
   believes the goal is met, or `GOAL_BLOCKED: <what it needs>` when it needs
   a human. Anything else means "keep going".
3. On a completion claim — and as a checkpoint every `--review-every` turns
   (default 10) — a **fresh sub-agent** that did not do the work verifies the
   real state of the project (read, search and `bash` tools; it has no file-edit tools and is instructed not to modify anything, but shell commands are only limited by your permissions, not sandboxed) and answers
   `VERDICT: APPROVED` or `VERDICT: REJECTED` with concrete feedback.
   Approved → the goal is *achieved*. Rejected → the feedback goes back to
   the agent. After 5 rejected claims the goal pauses for a human.

The reviewer uses `subagent_model` (falls back to the main model).

## Commands

| Command | Effect |
|---|---|
| `/goal <objective> [flags]` | start a goal in this session |
| `/goal` / `/goal status [id]` | details: turns, rejections, recent reviews |
| `/goal list` | all goals of this directory |
| `/goal pause [id]` / `resume [id]` / `stop [id]` | control it; `resume` also rebinds a goal to the current session |

Flags: `--hours N` (wall-clock budget), `--turns N` (default 500),
`--cost USD`, `--review-every N` (0 = only on claims), `--criteria TEXT`.

## Safety

- Budgets (turns, hours, cost) end the goal as *exhausted*; the reviewer's spend counts against `--cost`.
- Interrupting a turn (Esc/Ctrl+C) pauses the goal; repeated turn errors back
  off exponentially and pause after 5 in a row.
- State lives in `~/.phoson/goals/goals.json`, so an unfinished goal
  continues after a restart of the same session (`/goal resume` from a new
  one). The goal only runs while a Phoson session is open.
- Unattended runs stall on permission prompts: pre-approve tools or use
  `/yolo` in a sandbox you trust.
