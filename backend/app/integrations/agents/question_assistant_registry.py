"""Question Assistant workflow registration for the shared Agent client.

This module owns the HR Question Assistant's Agent Service workflow approval.
It registers the workflow with the shared client here at import, so the
feature never edits the shared whitelist and no central module lists features.
The registration takes effect whenever this module is imported; importing the
Question Assistant client (which the API route does) is what pulls it in.

Nothing else in this module is feature logic: transport, shared-secret
authentication, correlation IDs, timeouts, and error mapping stay in the shared
``AgentServiceClient``.
"""

from app.integrations.agents.agent_client import register_workflow

QUESTION_ASSISTANT_CHAT_PATH = "/api/v1/workflows/question-assistant"
QUESTION_ASSISTANT_OPERATION = "question_assistant"

register_workflow(
    "app.integrations.agents.question_assistant_registry",
    frozenset({QUESTION_ASSISTANT_CHAT_PATH}),
    {QUESTION_ASSISTANT_CHAT_PATH: QUESTION_ASSISTANT_OPERATION},
)