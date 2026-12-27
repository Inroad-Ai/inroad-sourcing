"""The search's model calls: the final check always has some left."""

from __future__ import annotations

import pytest

from app.domain.llm import LLMBudgetExceededError, LLMCallBudget
from app.pipelines.founder_customers.core.policy import CustomerSearchPolicy
from app.pipelines.founder_customers.jobs import find_customers as job
from app.pipelines.founder_customers.shared.model_calls import BudgetShare


def test_early_steps_cannot_spend_the_calls_kept_for_the_final_check():
    whole = LLMCallBudget(8)
    early = BudgetShare(whole, keep=2)

    for _ in range(6):
        early.reserve()
    with pytest.raises(LLMBudgetExceededError):
        early.reserve()

    whole.reserve()
    whole.reserve()
    with pytest.raises(LLMBudgetExceededError):
        whole.reserve()
    assert whole.calls == 8


def test_the_final_check_also_gets_what_the_early_steps_did_not_use():
    whole = LLMCallBudget(8)
    early = BudgetShare(whole, keep=2)
    early.reserve()

    for _ in range(7):
        whole.reserve()

    assert whole.calls == 8


def test_a_call_given_back_returns_to_the_whole_search():
    whole = LLMCallBudget(8)
    early = BudgetShare(whole, keep=2)

    early.reserve()
    early.refund()

    assert whole.calls == 0


def test_busy_replies_given_back_do_not_use_up_the_share():
    whole = LLMCallBudget(8)
    early = BudgetShare(whole, keep=2)

    # Four calls together, refused as busy twice, answered on the third try.
    for _ in range(2):
        for _ in range(4):
            early.reserve()
        for _ in range(4):
            early.refund()
    for _ in range(4):
        early.reserve()

    assert whole.calls == 4


def test_use_and_stops_are_counted_on_the_whole_search():
    whole = LLMCallBudget(8)
    early = BudgetShare(whole, keep=2)

    early.record(10, 20)
    early.stop("too long")

    assert (whole.input_tokens, whole.output_tokens) == (10, 20)
    with pytest.raises(LLMBudgetExceededError):
        whole.reserve()


def test_the_job_gives_early_steps_a_share_and_the_final_check_the_whole(monkeypatch):
    given = []
    monkeypatch.setattr(job, "_llm", lambda budget, **limits: given.append((budget, limits)))
    monkeypatch.setattr(job, "_olostep", lambda *args, **kwargs: None)
    monkeypatch.setattr(job, "_github_fetcher", lambda: None)

    job._pipeline()

    [
        (early, early_limits),
        (plan, plan_limits),
        (final, final_limits),
        (investors, investor_limits),
    ] = given
    policy = CustomerSearchPolicy()
    assert isinstance(early, BudgetShare) and early_limits == {}
    assert isinstance(plan, BudgetShare)
    assert plan_limits == {"max_input_tokens": policy.plan_max_input}
    assert early.max_calls == policy.max_llm_calls - policy.reserved_decide_calls
    assert final.max_calls == policy.max_llm_calls and final_limits
    # The investor call reads many news results, so it has its own input limit,
    # but it spends from the same early share.
    assert isinstance(investors, BudgetShare)
    assert investors.max_calls == early.max_calls
    assert investor_limits == {"max_input_tokens": policy.investor_max_input}
