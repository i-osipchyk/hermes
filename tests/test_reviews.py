"""The shared shape of a review log: an append-only list of {<hash_key>, approved, objections}."""

from __future__ import annotations

import pytest

from hermes.research.reviews import add_review, latest_for_hash, objection_rounds


def test_the_latest_review_for_a_hash_wins_and_other_hashes_are_ignored():
    log: list[dict] = []
    add_review(log, "spec_hash", "h1", approved=False, objections=["claim drifts"], reviewer="v")
    add_review(log, "spec_hash", "h2", approved=True, objections=[], reviewer="v")
    add_review(log, "spec_hash", "h1", approved=True, objections=[], reviewer="v")
    assert latest_for_hash(log, "spec_hash", "h1")["approved"] is True
    assert latest_for_hash(log, "spec_hash", "h3") is None


def test_rounds_count_objections_only():
    log: list[dict] = []
    add_review(log, "spec_hash", "h1", approved=False, objections=["a"], reviewer="v")
    add_review(log, "spec_hash", "h2", approved=False, objections=["b"], reviewer="v")
    add_review(log, "spec_hash", "h3", approved=True, objections=[], reviewer="v")
    assert objection_rounds(log) == 2


def test_an_approval_with_objections_or_a_rejection_without_is_refused():
    with pytest.raises(ValueError):
        add_review([], "spec_hash", "h", approved=True, objections=["x"], reviewer="v")
    with pytest.raises(ValueError):
        add_review([], "spec_hash", "h", approved=False, objections=[], reviewer="v")
