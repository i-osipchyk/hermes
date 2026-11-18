"""TOML templates for the artifacts a role writes by hand.

Why TOML, and why a template at all. A role has no file-writing tool, only ``hermes``, so it
hands an artifact over on stdin as a heredoc — and Claude Code's shell guard refuses a heredoc
that contains a JSON object (``Contains brace with quote character``), however it is laid out.
TOML has no braces in this use, parses with the standard library, and an LLM writes it well.
``hermes pipeline schema <artifact>`` prints the template, so the role does not have to read the
source to learn the fields (a first attempt did, and spent a session's tokens on it).
"""

from __future__ import annotations

TEMPLATES: dict[str, str] = {
    "spec": '''\
# hermes pipeline write <idea> spec --file - <<'EOF'   ...   EOF
claim = "one falsifiable sentence"
mechanism = "why it should work"
instruments = ["US500"]            # tickers you would pass to `hermes run --symbol`
timeframes = ["5m"]                # the bars the rules need
data_needs = []
entry = "buy when ... (every number here must be named below)"
exit = "sell at ..."
sizing = "risk 1 percent of equity per trade"
lookahead = "what information each decision uses, and why none of it is from the future"
expected_sign = "long"
expected_size = "gross edge per trade of about N points"
falsifier = "the result that would kill the idea"
infra_needs = []
extra_parameters_justification = ""   # only if you declare more than 3 parameters

# Every number you chose goes here. A time of day is one number, written as a string.
[[invented_numbers]]
name = "entry time"
value = "15:30"
why = "30 minutes before the close"

[[invented_numbers]]
name = "risk"
value = 1
why = "house risk per trade"

# Declared tunable Parameters (aim for 0 to 3). Omit if none.
[[parameters]]
name = "hold"
value = 6
''',
    "plan": '''\
# hermes pipeline write <idea> plan --file - <<'EOF'   ...   EOF
# Exactly one variant is the baseline: the rule exactly as specified, nothing changed. Every other
# variant is read against it, and it is run as a planned variant (--variant v0).
# Each other variant changes ONE structural axis: entry, exit, regime_filter, instrument, timeframe
# or horizon. A parameter nudge is not an axis. No more than half of them on one axis.
[[variants]]
id = "v0"
axis = "baseline"
change = "none: the rule as specified"
tests = "whether the rule works at all, and what every other variant is compared with"
decision_rule = "reference: a variant must beat this out of sample to be worth keeping"

[[variants]]
id = "v1"
axis = "entry"
change = "what differs from the baseline"
tests = "what this variant tests"
decision_rule = "the result that would change the decision, stated before it runs"
# strategy = "name_of_a_file_that_implements_this_variant"   # optional; it is code-reviewed too

[[variants]]
id = "v2"
axis = "regime_filter"
change = "only on days when ..."
tests = "volatility dependence"
decision_rule = "keep if net Sharpe improves in-sample"

[budget]
max_clusters = 5
max_extensions = 3
''',
    "validation": '''\
# The Validator's verdict. hermes has already filled the numbers and a computed `recommendation`;
# you write only these, and may be only as cautious as the recommendation or more.
verdict = "continue"               # reject | continue | ready_for_unlock
rationale = "your reading of the evidence, in a few sentences"
override_reason = ""               # required if your verdict differs from the recommendation
objections = ["what the Quant should change, specifically"]

# Required when verdict = "reject": which assumption failed.
[failure]
kind = "no_edge"      # no_edge cost_killed regime_dependent overfit data_limit holdout_failed
                      # duplicate infra other
assumption = "the break continues"
detail = ""
''',
    "lessons": '''\
# hermes pipeline write <idea> lessons --file - <<'EOF'   ...   EOF
outcome = "what happened, in a sentence the next iteration can use"
would_change_my_mind = "what evidence would reverse the conclusion"
infra_gaps = []
surprises = []

[tested]                           # what this reading rests on
clusters = ["abc123"]
runs = ["abc123", "def456"]

# Required when the idea was rejected.
[failure]
kind = "no_edge"
assumption = "the break continues"
detail = ""

# Each becomes a raw child idea (at most 3). informed_by: ids of ideas this draws on, [] if none.
[[next_hypotheses]]
title = "short title"
hypothesis = "the claim, and the mechanism"
informed_by = []
''',
}
