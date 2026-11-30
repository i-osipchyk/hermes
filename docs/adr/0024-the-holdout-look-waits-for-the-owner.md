# The holdout look waits for the owner

Status: accepted (2026-11-30). Supersedes the "automatic unlock" sentence of ADR-0018. Builds on
ADR-0012 (one look per idea) and ADR-0013 (trial clusters).

## Problem

ADR-0018 made `unlock_holdout` automatic when the Validator rules `ready_for_unlock`: parking it
"would stall every successful idea". Driving idea `bc24e65d` showed what that costs. The look
cannot be taken back, and the decision to spend it rested on four gaps:

- the candidate was the first trial of the best cluster, so the run the owner thought of (v3) was
  not the run the driver would have unlocked (v1, whose gate failed);
- the spec named six instruments and a falsifier ("any instrument with a negative net mean R");
  the loop ran one, and four of the others were negative before the holdout was touched;
- the gate counts clusters, so four variants were two effective trials, and nothing showed what
  the deflated Sharpe would be if each variant counted;
- the axes the Validator asked for before an unlock were not measured, and nothing blocked it.

## Decision

- **The unlock waits for the owner.** On `ready_for_unlock` the driver parks a `holdout_unlock`
  approval with a computed digest. `unlock_holdout` runs only when an approved `holdout_unlock`
  names the same `candidate_run` as `validation.json`; the step itself refuses otherwise. Denying
  parks the idea (`--reject` rejects it); an agent role cannot answer (ADR-0017).
- **The spec's other instruments run first** (`run_instruments`, driver). The frozen candidate
  file is run with `--symbol` on each other instrument the spec names, as diagnostics (not
  trials: nothing is chosen between them), and `instruments.json` holds, per instrument, trades,
  Sharpe, net mean R (profit over the initial risk) and mean R by year. A run that cannot be made
  is a row with its reason; the network or the disk failing stalls the step.
- **The digest** carries: the candidate run and its window; the in-sample gate (evidence, DSR,
  null p, N_eff, costs per trade); the axes measured and **not** measured; one line per
  instrument; the spec's falsifier **verbatim and not evaluated** (it is prose; Hermes computes,
  the owner interprets); and a rule-based recommendation that is a "do not approve yet" when the
  frozen rule loses on, or could not be run on, an instrument.
- **Every variant is counted next to the clusters** (`TrialRegistry.variant_count` and
  `variant_sharpes`; `deflation` data `n_variants`, `dsr_all_variants`). The gate still uses the
  clustered DSR (ADR-0013 is unchanged); the second number is shown to the Validator and the
  owner, so a cluster that hides several variants is visible.
- **The best trial is the candidate** (ADR-0013 amended): a cluster's first member is no longer
  the only one that can be.

## Considered and rejected

- **An LLM judge for the falsifier.** It would read free text and rule on the idea's own kill
  condition, which is the interpretation that belongs to the owner. The numbers are computed; the
  clause is shown beside them.
- **Making the spec's falsifier machine-readable.** A better long-term home, but it changes what
  the Researcher writes, and the first cases are better served by seeing the real numbers.
- **Requiring more axes in the gate** (`params`, `regime`). Not now; the digest names what was not
  measured instead.

## Consequences

- A pipeline run on a good idea now parks twice: on the unlock ask, and later on the forward-test
  ask. Tests drive through the first with `Project.run`.
- A single-instrument spec runs no instrument step.
- The instrument runs use the candidate's strategy file as it is: a strategy with a session
  hard-coded to one market will run on another market at the wrong hours, and the digest shows the
  numbers without saying so. The Researcher's role file now asks for the session (timezone, open
  and close minute) to be written into the spec, and the Validator reviews it.
