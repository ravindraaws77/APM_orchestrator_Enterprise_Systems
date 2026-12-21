"""Unit tests for the Order-Renewal case graph's routing/policy logic --
mocked ConnectorsClient (httpx.MockTransport), MemorySaver checkpointer,
no live credentials, no Postgres, no running apm_connectors server.
Complements test_case_graph_mechanics.py, which proves the real
interrupt/Postgres/poller mechanism against live infra.
"""

from __future__ import annotations

import logging

import httpx
import pytest
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

import apm_orchestrator.tools as tools_module
from apm_orchestrator.agents.order_renewal.case_graph import build_case_graph
from apm_orchestrator.agents.order_renewal.policy import load_policy
from apm_orchestrator.config import Settings
from apm_orchestrator.connectors_client import ConnectorsClient


def _install_fake_client(monkeypatch, handler):
    settings = Settings(
        connectors_base_url="http://testserver",
        connectors_api_key="test-key",
        anthropic_api_key=None,
        order_renewal_policy_path=None,
        database_url=None,
    )
    client = ConnectorsClient(settings=settings, transport=httpx.MockTransport(handler))
    monkeypatch.setattr(tools_module, "_client", client)
    return client


def _config(case_id: str) -> dict:
    return {"configurable": {"thread_id": case_id}}


@pytest.mark.asyncio
async def test_detect_stops_when_no_gmail_signal(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/tools/gmail/search":
            return httpx.Response(200, json=[])
        raise AssertionError(f"unexpected call: {request.url.path}")

    _install_fake_client(monkeypatch, handler)
    graph = build_case_graph(MemorySaver())

    result = await graph.ainvoke(
        {"case_id": "c1", "account_name": "Acme", "steps_completed": []}, config=_config("c1")
    )

    assert result["done"] is True
    # detect_node records policy_version even when it stops immediately --
    # the policy still governed the (non-)decision. See "Item 8: Agent &
    # policy drift", stage 2.
    assert result["policy_version"] == load_policy().policy_version
    assert "No renewal signal found" in result["final_summary"]


@pytest.mark.asyncio
async def test_verify_account_stops_outside_renewal_window(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/tools/gmail/search":
            return httpx.Response(200, json=[{"message_id": "m1"}])
        if request.url.path == "/tools/gmail/read":
            return httpx.Response(200, json={"message_id": "m1", "sender": "buyer@acme.com"})
        if request.url.path == "/tools/salesforce/query":
            return httpx.Response(
                200,
                json=[
                    {
                        "record_id": "opp1",
                        "object_type": "Opportunity",
                        "fields": {"CloseDate": "2099-01-01"},
                    }
                ],
            )
        raise AssertionError(f"unexpected call: {request.url.path}")

    _install_fake_client(monkeypatch, handler)
    graph = build_case_graph(MemorySaver())

    result = await graph.ainvoke(
        {"case_id": "c2", "account_name": "Acme", "steps_completed": []}, config=_config("c2")
    )

    assert result["done"] is True
    assert "outside the" in result["final_summary"]


@pytest.mark.asyncio
async def test_check_blockers_stops_on_matching_issue_type(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/tools/gmail/search":
            return httpx.Response(200, json=[{"message_id": "m1"}])
        if request.url.path == "/tools/gmail/read":
            return httpx.Response(200, json={"message_id": "m1", "sender": "buyer@acme.com"})
        if request.url.path == "/tools/salesforce/query":
            return httpx.Response(
                200, json=[{"record_id": "opp1", "object_type": "Opportunity", "fields": {}}]
            )
        if request.url.path == "/tools/jira/search":
            return httpx.Response(
                200,
                json=[
                    # "Task", not "Escalation" -- policy.yaml's
                    # blocking_issue_types only lists "Task", the one
                    # issue type live-checked to actually exist in a
                    # real Jira site's configured work types.
                    {
                        "issue_key": "SUP-1",
                        "issue_type": "Task",
                        "fields": {"labels": []},
                    }
                ],
            )
        raise AssertionError(f"unexpected call: {request.url.path}")

    _install_fake_client(monkeypatch, handler)
    graph = build_case_graph(MemorySaver())

    result = await graph.ainvoke(
        {"case_id": "c3", "account_name": "Acme", "steps_completed": []}, config=_config("c3")
    )

    assert result["done"] is True
    assert "Blocked by open ticket SUP-1" in result["final_summary"]


@pytest.mark.asyncio
async def test_full_happy_path_pauses_at_propose_call_then_rejection_stops_chain(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/tools/gmail/search":
            return httpx.Response(200, json=[{"message_id": "m1"}])
        if path == "/tools/gmail/read":
            return httpx.Response(200, json={"message_id": "m1", "sender": "buyer@acme.com"})
        if path == "/tools/salesforce/query":
            return httpx.Response(
                200, json=[{"record_id": "opp1", "object_type": "Opportunity", "fields": {}}]
            )
        if path == "/tools/jira/search":
            return httpx.Response(200, json=[])
        if path == "/tools/drive/list":
            return httpx.Response(200, json=[])
        if path == "/tools/calendar/create-event":
            return httpx.Response(
                200,
                json={
                    "action_id": "real-action-1",
                    "summary": None,
                    "pending_action": {
                        "type": "approval_request",
                        "action_id": "internal-record-id-999",  # deliberately different
                        "tool": "google_calendar",
                        "method": "create_event",
                        "description": "Create event",
                        "payload": {},
                        "category": "manual",
                        "proposed_by": None,
                    },
                    "final_result": None,
                },
            )
        raise AssertionError(f"unexpected call: {path}")

    _install_fake_client(monkeypatch, handler)
    graph = build_case_graph(MemorySaver())
    config = _config("c4")

    result = await graph.ainvoke(
        {"case_id": "c4", "account_name": "Acme", "steps_completed": []}, config=config
    )

    assert "__interrupt__" in result
    payload = result["__interrupt__"][0].value
    assert payload["step"] == "call"
    # The critical regression this guards: the id to resume with is the
    # top-level action_id, never pending_action's own (different) id.
    assert payload["action_id"] == "real-action-1"
    assert payload["pending_action"]["action_id"] == "internal-record-id-999"

    snapshot = await graph.aget_state(config)
    assert snapshot.interrupts
    assert snapshot.values["action_id"] == "real-action-1"

    # A human rejects the call -> the chain stops, no further proposals.
    resumed = await graph.ainvoke(
        Command(resume={"approved": False, "final_result": {"executed": False, "reason": "rejected"}}),
        config=config,
    )
    assert resumed["done"] is True
    assert "call" in resumed["final_summary"]
    assert "rejected" in resumed["final_summary"]


@pytest.mark.asyncio
async def test_connector_failure_is_logged_and_still_sets_stop_reason(monkeypatch, caplog):
    """_guarded used to swallow a real apm_connectors failure into
    stop_reason state with no log line at all -- a stalled case was
    invisible unless someone manually ran show_case.py. See
    case_graph.py's _guarded and its module-level `logger`.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/tools/gmail/search":
            return httpx.Response(500, text="upstream error")
        raise AssertionError(f"unexpected call: {request.url.path}")

    _install_fake_client(monkeypatch, handler)
    graph = build_case_graph(MemorySaver())

    with caplog.at_level(logging.ERROR, logger="apm_orchestrator.case_graph"):
        result = await graph.ainvoke(
            {"case_id": "c-fail", "account_name": "Acme", "steps_completed": []}, config=_config("c-fail")
        )

    assert result["done"] is True
    assert "detect failed" in result["final_summary"]
    assert any(
        getattr(r, "case_id", None) == "c-fail" and getattr(r, "step", None) == "detect"
        for r in caplog.records
    )


class _OneCaseRegistry:
    def __init__(self, case_id: str) -> None:
        self.case_id = case_id

    async def list_case_ids(self, agent: str) -> list[str]:
        return [self.case_id]


class _StatusClient:
    def __init__(self, status: dict | None) -> None:
        self.status = status
        self.polled: list[str] = []

    async def get_action_status(self, action_id: str) -> dict | None:
        self.polled.append(action_id)
        return self.status


def _happy_path_handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path == "/tools/gmail/search":
        return httpx.Response(200, json=[{"message_id": "m1"}])
    if path == "/tools/gmail/read":
        return httpx.Response(200, json={"message_id": "m1", "sender": "buyer@acme.com"})
    if path == "/tools/salesforce/query":
        return httpx.Response(200, json=[{"record_id": "opp1", "object_type": "Opportunity", "fields": {}}])
    if path in ("/tools/jira/search", "/tools/drive/list"):
        return httpx.Response(200, json=[])
    if path == "/tools/calendar/create-event":
        return httpx.Response(
            200,
            json={"action_id": "c5", "summary": None, "pending_action": {"tool": "google_calendar"}, "final_result": None},
        )
    raise AssertionError(f"unexpected call: {path}")


@pytest.mark.parametrize(
    ("final_result", "expected", "not_expected"),
    [
        (
            {"executed": False, "reason": "failed", "description": "Create event", "error": "503 from Google"},
            "approved but failed when it ran (503 from Google)",
            "rejected",
        ),
        (
            {"executed": False, "description": "Refused to send to x@example.com"},
            "approved but not carried out (Refused to send to x@example.com)",
            "rejected",
        ),
        ({"executed": False, "reason": "rejected"}, "step was rejected", "approved"),
    ],
)
async def test_unexecuted_write_is_summarised_by_what_actually_happened(
    monkeypatch, final_result, expected, not_expected
):
    _install_fake_client(monkeypatch, _happy_path_handler)
    graph = build_case_graph(MemorySaver())
    config = _config("c5")
    await graph.ainvoke({"case_id": "c5", "account_name": "Acme", "steps_completed": []}, config=config)

    resumed = await graph.ainvoke(
        Command(resume={"approved": False, "final_result": final_result}), config=config
    )

    assert resumed["done"] is True
    assert expected in resumed["final_summary"]
    assert not_expected not in resumed["final_summary"]


async def test_poller_ends_a_case_whose_approved_write_failed(monkeypatch):
    """Before apm_connectors recorded failures, a failed write left no
    status, the poller read that as "still waiting", and the case never
    moved again. Now the failure status resumes it to a clear stop."""
    from apm_orchestrator.agents.order_renewal import case_graph as order_renewal_case_graph
    from apm_orchestrator.poller import _sweep_agent

    _install_fake_client(monkeypatch, _happy_path_handler)
    checkpointer = MemorySaver()
    await build_case_graph(checkpointer).ainvoke(
        {"case_id": "c5", "account_name": "Acme", "steps_completed": []}, config=_config("c5")
    )
    client = _StatusClient(
        {"process_id": "c5", "stage": "failed",
         "result": {"executed": False, "reason": "failed", "description": "Create event", "error": "timeout"}}
    )

    resumed = await _sweep_agent(
        "order_renewal", order_renewal_case_graph, _OneCaseRegistry("c5"), checkpointer, client
    )

    assert resumed == 1
    assert client.polled == ["c5"]
    final = await build_case_graph(checkpointer).aget_state(_config("c5"))
    assert final.values["done"] is True
    assert "failed when it ran (timeout)" in final.values["final_summary"]
