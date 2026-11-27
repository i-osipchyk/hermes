# The raw agent stream is the record; the narration is a view of it

Status: accepted (2026-11-27). Builds on ADR-0018 (the driver launches fresh role sessions and
verifies what they write) and ADR-0010 (the workflow is driven by an agent).

## Problem

A role step runs for minutes inside `claude -p`. What the repo kept of it was the artifacts, a
thin `run.jsonl` row (step, outcome, tokens, `session_id`) and `pipeline.log`, a narration cut to
one line per event that left out the agent's reasoning and every tool result. The per-step prompt
was built in memory and never stored; the only full transcript was in `~/.claude`, outside the
repo, where it can be cleaned up and is not tied to the idea. So the question "what was it asked,
and what did it do?" could not be answered from the repo, and a person watching from Claude Code
saw nothing until the command exited.

## Decision

- **One lossless record per attempt.** `research/ideas/<id>/transcripts/<NNN>-<step>-a<attempt>.jsonl`.
  Line 1 is a `hermes_header`: the exact prompt, role, model, tool allow/deny lists, a hash of the
  role file, the git sha, the `HERMES_*` environment. Then every stream-json event, unmodified
  except for masking (`research/transcripts.py`). Thinking blocks are stored: they are the
  reasoning the owner asked to see.
- **Narration is a view over the same events.** `describe_event(ev, detail)` renders them at
  `brief` (tool calls, one-line says, refusals), `normal` (plus thinking, full text, the head of
  each tool result; the default) or `full` (uncut). `pipeline run|step --detail` sets it for both
  the console and `pipeline.log`. `hermes pipeline trace <idea> [--step N]` renders a stored
  transcript with the same function, so there is one formatter.
- **`run.jsonl` links to it:** each step row carries `transcript`, `turns`, `denials`.
- **Redaction is by value.** Credential-named environment variables and everything in `.env` are
  replaced wherever they appear, plus token shapes (`sk-…`, `Bearer …`, `AKIA…`). A net, not a
  guarantee: an agent can print a secret it derived another way.
- **Not committed.** `research/ideas/*/transcripts/` is gitignored: bulky, and may hold data. The
  artifacts and `run.jsonl` stay the committed trail.
- **Best effort.** A sink that cannot write warns once and the step goes on. Observability never
  fails a step.

## Consequences

- Every step is auditable and reproducible from the repo checkout (on the machine that ran it).
- Not adopted: `--include-partial-messages`. The log is line-oriented, and complete thinking and
  text blocks already arrive as each block finishes; token deltas would be noise in `tail -f`.
- Transcripts are per machine. Sharing one is a deliberate act (`trace --json`), after reading it.
