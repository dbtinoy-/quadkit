"""Approval identity, truth values and in-flight plan ownership."""

from __future__ import annotations

import asyncio
from unittest.mock import Mock

import pytest

from quadkit.workflow.approval import (
    ApprovalChain,
    ApprovalPolicy,
    ApprovalStatus,
    ApprovalStep,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [1, "yes", [True], object(), None])
async def test_truthy_or_nonboolean_approver_is_not_approval(value):
    chain = ApprovalChain()
    chain.add_step(ApprovalStep("review", lambda: value))
    approved, results = await chain.execute()
    assert approved is False
    assert results == {"review": ApprovalStatus.REJECTED}


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [None, 0, "", [], 1])
async def test_nonboolean_condition_runs_approver(value):
    approver = Mock(return_value=False)
    chain = ApprovalChain()
    chain.add_step(ApprovalStep("review", approver, lambda: value))
    approved, results = await chain.execute()
    assert not approved
    assert results == {"review": ApprovalStatus.REJECTED}
    approver.assert_called_once_with()


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", list(ApprovalPolicy))
async def test_no_approval_decisions_fail_closed(policy):
    chain = ApprovalChain(policy)
    assert await chain.execute() == (False, {})
    chain.add_step(ApprovalStep("review", lambda: True, lambda: False))
    assert await chain.execute() == (False, {"review": ApprovalStatus.SKIPPED})


def test_duplicate_and_invalid_registration_rejected():
    chain = ApprovalChain()
    chain.add_step(ApprovalStep("review", lambda: False))
    with pytest.raises(ValueError, match="unique"):
        chain.add_step(ApprovalStep("review", lambda: True))
    with pytest.raises(ValueError, match="nonempty"):
        chain.add_step(ApprovalStep(" ", lambda: True))
    with pytest.raises(ValueError, match="callable"):
        chain.add_step(ApprovalStep("other", None))
    with pytest.raises(ValueError, match="policy"):
        ApprovalChain("unsupported")


@pytest.mark.asyncio
async def test_mutations_and_late_registration_cannot_change_active_plan():
    chain = ApprovalChain()
    entered, release = asyncio.Event(), asyncio.Event()

    async def first():
        entered.set()
        await release.wait()
        return True

    step = ApprovalStep("review", lambda: False)
    chain.add_step(ApprovalStep("first", first))
    chain.add_step(step)
    step.name = "mutated"
    step.approver = lambda: True
    task = asyncio.create_task(chain.execute())
    await entered.wait()
    chain.add_step(ApprovalStep("late", lambda: True))
    release.set()
    approved, results = await task
    assert not approved
    assert results == {
        "first": ApprovalStatus.APPROVED,
        "review": ApprovalStatus.REJECTED,
    }
    assert (await chain.execute())[1]["late"] is ApprovalStatus.APPROVED
