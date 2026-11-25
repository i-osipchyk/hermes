"""JSON examples of the artifacts an agent writes, printed by ``hermes pipeline schema <name>``.

The agent reads one, fills it in, and writes the result with the ``Write`` tool into its inbox
(``research/inbox.py``); a hook checks it as it is written. Unknown keys are ignored by the
loaders, so a copied example never breaks on a stray field, but the values here are placeholders:
replace every one.

Rules the examples cannot say (the role prompts do): exactly one plan variant is the
``baseline``; every other variant changes one structural axis; a ``reject`` verdict needs
``failure`` with a ``kind`` from ``ideas.FAILURE_KINDS``; a review either approves with no
objections or objects with at least one.
"""

from __future__ import annotations

import json

_JSON: dict[str, str] = {
    "spec": '''\
{
  "claim": "one falsifiable sentence",
  "mechanism": "why it should work",
  "instruments": [
    "US500"
  ],
  "timeframes": [
    "5m",
    "15m"
  ],
  "sources": {"US500": "pepperstone"},
  "window": {"start": "YYYY-MM-DD first day the test needs", "end": "YYYY-MM-DD, at most the holdout start"},
  "data_needs": [],
  "entry": "buy when ... (every number here must be named below)",
  "exit": "sell at ...",
  "sizing": "risk 1 percent of equity per trade",
  "lookahead": "what information each decision uses, and why none of it is from the future",
  "expected_sign": "long",
  "expected_size": "gross edge per trade of about N points",
  "falsifier": "the result that would kill the idea",
  "infra_needs": [],
  "extra_parameters_justification": "",
  "invented_numbers": [
    {
      "name": "entry time",
      "value": "15:30",
      "why": "30 minutes before the close"
    },
    {
      "name": "risk",
      "value": 1,
      "why": "house risk per trade"
    }
  ],
  "parameters": [
    {
      "name": "hold",
      "value": 6
    }
  ],
  "axes": [
    {"axis": "entry", "reason": "why a different entry mechanism is worth trying, from the mechanism"},
    {"axis": "timeframe", "reason": "why", "options": ["15m"]}
  ],
  "fixed": [
    {"axis": "instrument", "why": "always fixed: the claim names it (another instrument is another idea)"},
    {"axis": "exit", "why": "what in the idea text fixes it"},
    {"axis": "regime_filter", "why": "what in the idea text fixes it"},
    {"axis": "horizon", "why": "what in the idea text fixes it"}
  ]
}
''',
    "plan": '''\
{
  "variants": [
    {
      "id": "v0",
      "axis": "baseline",
      "change": "none: the rule as specified",
      "tests": "whether the rule works at all, and what every other variant is compared with",
      "decision_rule": "reference: a variant must beat this out of sample to be worth keeping"
    },
    {
      "id": "v1",
      "axis": "entry",
      "change": "what differs from the baseline",
      "tests": "what this variant tests",
      "decision_rule": "the result that would change the decision, stated before it runs"
    },
    {
      "id": "v2",
      "axis": "regime_filter",
      "change": "only on days when ...",
      "tests": "volatility dependence",
      "decision_rule": "keep if net Sharpe improves in-sample"
    }
  ],
  "budget": {
    "max_clusters": 5,
    "max_extensions": 3
  }
}
''',
    "validation": '''\
{
  "verdict": "continue",
  "rationale": "your reading of the evidence, in a few sentences",
  "override_reason": "",
  "objections": [
    "what the Quant should change, specifically"
  ],
  "failure": {
    "kind": "no_edge",
    "assumption": "the break continues",
    "detail": ""
  }
}
''',
    "iteration_review": '''\
{
  "verdict": "continue",
  "rationale": "your reading of the numbers, then of the Quant's proposal, in a few sentences",
  "override_reason": "",
  "objections": [
    "what the next variant should answer (optional)"
  ],
  "failure": null
}
''',
    "lessons": '''\
{
  "outcome": "what happened, in a sentence the next iteration can use",
  "would_change_my_mind": "what evidence would reverse the conclusion",
  "infra_gaps": [],
  "surprises": [],
  "tested": {
    "clusters": [
      "abc123"
    ],
    "runs": [
      "abc123",
      "def456"
    ]
  },
  "failure": {
    "kind": "no_edge",
    "assumption": "the break continues",
    "detail": ""
  },
  "next_hypotheses": [
    {
      "title": "short title",
      "hypothesis": "the claim, and the mechanism",
      "informed_by": []
    }
  ]
}
''',
    "plan_review": '''\
{
  "approved": false,
  "objections": [
    "what the Quant should change, specifically (empty when approving)"
  ],
  "reviewer": "validator"
}
''',
    "proposal": '''\
{
  "iteration": 1,
  "recommendation": "propose",
  "reading": "what the last variant's numbers and trades say",
  "axis": "one open axis of the spec",
  "change": "what differs from the last approved variant",
  "variant_name": "<strategy>_v1",
  "would_count_against": "the result that would make this variant a failure"
}
''',
    "spec_review": '''\
{
  "approved": false,
  "objections": [
    "spec field — what the idea says, what the spec says (empty when approving)"
  ],
  "reviewer": "validator"
}
''',
    "lessons_review": '''\
{
  "approved": false,
  "objections": [
    "the claim in lessons.json, and the correct figure (empty when approving)"
  ],
  "children": [
    {"title": "a next_hypotheses title", "decision": "keep", "reason": "why"}
  ],
  "reviewer": "validator"
}
''',
    "code_review": '''\
{
  "strategy": "the strategy file stem (omit for the idea's own)",
  "approved": false,
  "objections": [
    "file:line — what the spec says, what the code does (empty when approving)"
  ],
  "reviewer": "validator"
}
''',
}

TEMPLATES: dict[str, str] = {name: json.dumps(json.loads(text), indent=2, ensure_ascii=False) + "\n"
                             for name, text in _JSON.items()}
