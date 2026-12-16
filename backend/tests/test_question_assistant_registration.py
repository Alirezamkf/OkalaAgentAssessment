"""Dedicated tests for the Question Assistant registration design.

Covers the two self-registering, feature-neutral mechanisms the HR Question
Assistant plugs into:

* ``app.route_registry``: feature modules declare their own deployed routes
  here; no central module lists features.
* ``agent_client.register_workflow``: a feature module declares its own Agent
  Service workflow with the shared transport.

No transport is used and no network is contacted.
"""

import asyncio

import pytest

from app import route_registry
from app.integrations.agents import agent_client
from app.integrations.agents import question_assistant_registry as qa_registry
from app.main import app
from app.route_registry import RegisteredRoute, register_routes, registered_route_paths, registered_routes


QUESTION_ASSISTANT_ROUTE = "/api/v1/question-assistant/chat"
QUESTION_ASSISTANT_WORKFLOW = "/api/v1/workflows/question-assistant"


@pytest.fixture
def clean_registry(monkeypatch):
    """Isolate the process-wide declaration table per test."""
    monkeypatch.setattr(route_registry, "_DECLARATIONS", {})
    return route_registry._DECLARATIONS


# ---- Question Assistant ownership --------------------------------------------

def test_question_assistant_route_is_registered_by_its_own_module():
    """Importing the app pulls in the feature module, which registers itself."""
    assert QUESTION_ASSISTANT_ROUTE in registered_route_paths()
    declared = [route for route in registered_routes() if route.path == QUESTION_ASSISTANT_ROUTE]
    assert len(declared) == 1
    assert declared[0].justification.strip()


def test_question_assistant_route_is_mounted_on_the_application():
    mounted = {route.path for route in app.routes}
    assert QUESTION_ASSISTANT_ROUTE in mounted
    for route in registered_routes():
        assert route.path in mounted, f"declared route {route.path} is not mounted"


def test_question_assistant_workflow_is_registered_by_its_own_module():
    assert (
        qa_registry.QUESTION_ASSISTANT_CHAT_PATH
        in agent_client.allowed_workflow_endpoints()
    )
    assert (
        agent_client.workflow_operations()[qa_registry.QUESTION_ASSISTANT_CHAT_PATH]
        == "question_assistant"
    )
    assert (
        "app.integrations.agents.question_assistant_registry"
        in agent_client.registered_workflow_modules()
    )


# ---- Shared whitelist is not weakened -----------------------------------------

def test_shared_client_whitelist_contains_no_feature_paths():
    for path in agent_client.WORKFLOW_ENDPOINTS:
        assert "question-assistant" not in path
    for path in agent_client.WORKFLOW_OPERATIONS:
        assert "question-assistant" not in path


def test_core_workflows_keep_their_existing_paths_and_operations():
    assert agent_client.WORKFLOW_ENDPOINTS == frozenset(
        {
            agent_client.ATTEMPT_EVENT_SUMMARY_PATH,
            agent_client.HR_REPORTING_PATH,
            agent_client.ASSISTANT_CHAT_PATH,
        }
    )
    assert agent_client.WORKFLOW_OPERATIONS == {
        agent_client.ATTEMPT_EVENT_SUMMARY_PATH: "attempt_event_summary",
        agent_client.HR_REPORTING_PATH: "hr_reporting",
        agent_client.ASSISTANT_CHAT_PATH: "assistant_chat",
    }
    assert agent_client.allowed_workflow_endpoints() >= agent_client.WORKFLOW_ENDPOINTS


def test_unregistered_workflow_paths_are_still_rejected_before_transport():
    class _Observer:
        def __init__(self):
            self.reached_transport = False

        async def post_workflow(self, path, payload, *, correlation_id=None, _log_operation=True):
            self.reached_transport = True
            return None

    observer = _Observer()
    with pytest.raises(ValueError, match="unsupported Agent Service workflow endpoint"):
        asyncio.run(
            agent_client.AgentServiceClient.post_workflow(
                observer,
                "/api/v1/workflows/some-unregistered-workflow",
                {},
            )
        )
    assert observer.reached_transport is False


# ---- Registration is explicit, validated, and duplicate-proof ------------------

def test_registration_rejects_malformed_declarations(clean_registry):
    bad_inputs = [
        "not-a-tuple",
        ("not-a-route",),
        (RegisteredRoute(path="/health", justification="not an api path"),),
        (RegisteredRoute(path="/api/v1/x", justification="  "),),
    ]
    for bad in bad_inputs:
        with pytest.raises(RuntimeError, match="Invalid route registration"):
            register_routes("app.tests.fake_feature", bad)
    assert clean_registry == {}


def test_registration_rejects_empty_and_duplicate_module_names(clean_registry):
    with pytest.raises(ValueError):
        register_routes("", ())
    good = (RegisteredRoute(path="/api/v1/x", justification="justification"),)
    register_routes("app.tests.fake_feature", good)
    with pytest.raises(ValueError, match="Duplicate"):
        register_routes("app.tests.fake_feature", good)


def test_declared_routes_are_returned_in_registration_order(clean_registry):
    register_routes(
        "app.tests.first",
        (RegisteredRoute(path="/api/v1/first", justification="one"),),
    )
    register_routes(
        "app.tests.second",
        lambda: (RegisteredRoute(path="/api/v1/second", justification="two"),),
    )
    assert [route.path for route in registered_routes()] == ["/api/v1/first", "/api/v1/second"]