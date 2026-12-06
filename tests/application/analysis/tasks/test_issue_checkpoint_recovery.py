"""Local failures must remain visible even if a later global error ends the pool."""

import asyncio

import pytest

from app.adapters.outbound.persistence.store import ProjectStore
from app.application.analysis.tasks.structured_tasks import StructuredTaskRunner
from app.application.analysis.tasks.task_failures import ProviderTaskError, TaskValidationError
from app.domain.processing_issues import issue_key, note_issue
from app.infrastructure.budgeting import BudgetExceededError
from tests.application.evaluation.test_scoring import Client, project_fixture


def invalid_response():
    error = TaskValidationError("Rejected model output")
    error.recoverable_for_item = True
    error.response_failure_reason = "json_invalid"
    error.response_attempts = 2
    error.validation_feedback = [
        {"field": [], "rule": "json_invalid", "reason": "Trailing content"}
    ]
    return error


def quota_error():
    return ProviderTaskError("Usage limit reached", provider_failure_reason="quota")


@pytest.mark.parametrize("failure", ["response", "budget", "temporary_provider"])
def test_local_issue_is_durable_before_later_quota_stop(tmp_path, failure):
    async def scenario():
        project = project_fixture()
        project.run.text_concurrency = 1
        store = ProjectStore(tmp_path)
        store.save(project)
        runner = StructuredTaskRunner(project, Client(), store)

        async def operation(item):
            if item == "bad":
                if failure == "response":
                    raise invalid_response()
                if failure == "budget":
                    raise BudgetExceededError("Input does not fit")
                raise ProviderTaskError(
                    "Request timed out",
                    recoverable_for_item=True,
                    provider_failure_reason="request_timeout",
                    retry_exhaustion="application_attempt_limit",
                )
            raise quota_error()

        with pytest.raises(ProviderTaskError, match="Usage limit reached"):
            await runner.collect(
                ["bad", "quota"],
                operation,
                phase="comparison",
                key=str,
                target=lambda item: {"requirement_id": item},
            )
        reopened = ProjectStore(tmp_path).get(project.id)
        issue = reopened.analysis.processing_issues[issue_key("comparison", "bad")]
        assert issue.status == "failed"
        assert issue.requirement_id == "bad"
        assert issue_key("comparison", "quota") not in reopened.analysis.processing_issues
        if failure == "response":
            assert issue.attempts == 2
            assert issue.validation_feedback[0]["rule"] == "json_invalid"

    asyncio.run(scenario())


def test_resolved_issue_is_durable_before_later_quota_stop(tmp_path):
    async def scenario():
        project = project_fixture()
        project.run.text_concurrency = 1
        note_issue(project, "comparison", "repaired", error=invalid_response())
        store = ProjectStore(tmp_path)
        store.save(project)
        runner = StructuredTaskRunner(project, Client(), store)

        async def operation(item):
            if item == "repaired":
                return "valid result"
            raise quota_error()

        with pytest.raises(ProviderTaskError, match="Usage limit reached"):
            await runner.collect(["repaired", "quota"], operation, phase="comparison", key=str)
        reopened = ProjectStore(tmp_path).get(project.id)
        assert (
            reopened.analysis.processing_issues[issue_key("comparison", "repaired")].status
            == "resolved"
        )

    asyncio.run(scenario())


def test_normally_completed_partial_pool_counts_failure_once(tmp_path):
    async def scenario():
        project = project_fixture()
        store = ProjectStore(tmp_path)
        store.save(project)
        runner = StructuredTaskRunner(project, Client(), store)

        async def operation(item):
            if item == "bad":
                raise invalid_response()
            return "valid result"

        valid = await runner.collect(["bad", "good"], operation, phase="comparison", key=str)
        assert valid == [("good", "valid result")]
        reopened = ProjectStore(tmp_path).get(project.id)
        assert reopened.analysis.processing_issues[issue_key("comparison", "bad")].attempts == 2

    asyncio.run(scenario())
