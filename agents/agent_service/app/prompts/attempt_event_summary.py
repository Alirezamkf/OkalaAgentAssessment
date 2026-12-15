"""Prompt construction for the AI-FR-01 Attempt Event Summary workflow."""

import json

from app.schemas.attempt_event_summary import (
    AttemptEventSummaryInput,
    AttemptEventSummaryOutput,
)


# The recorded meaning of each of the twelve approved event values, taken from
# the Backend that produces them:
#   * ``recording_interruption.py`` defines the recording and connectivity
#     events (``CameraStopped``, ``ScreenShareStopped``, ``RecordingGap``,
#     ``NetworkDisconnected``, ``NetworkRestored``).
#   * ``candidate_reentry.py`` defines ``Reentered`` and
#     ``ConcurrentSessionBlocked``.
#   * ``models/attempt_event.py`` and the approved PRD define the vocabulary;
#     ``TabVisible`` is the Issue #18 refinement, distinct from ``TabHidden``
#     and from ``Reentered``.
# ``CopyAttempt``, ``PasteAttempt``, ``Idle``, ``TabHidden`` and ``TabVisible``
# have no Backend producer yet, so their entries state only what the event name
# and the approved contract record: a copy attempt, a paste attempt, a period
# of inactivity, and the browser tab becoming hidden or visible. Nothing beyond
# that is claimed.
_EVENT_VOCABULARY = """Event vocabulary (the recorded meaning of each event_type):
- TabHidden: the attempt's browser tab became hidden.
- TabVisible: the attempt's browser tab became visible again.
- CameraStopped: the webcam recording source stopped during the attempt.
- ScreenShareStopped: the screen-sharing recording source stopped during the attempt.
- CopyAttempt: a copy attempt was recorded during the attempt.
- PasteAttempt: a paste attempt was recorded during the attempt.
- Idle: a period of inactivity was recorded during the attempt.
- Reentered: the candidate re-entered the attempt session; recorded at most once per attempt.
- ConcurrentSessionBlocked: a request from a second browser session was refused because another session already held the attempt.
- NetworkDisconnected: internet connectivity was lost during the attempt.
- NetworkRestored: internet connectivity was restored.
- RecordingGap: a recording source recovered after a stop; duration_seconds carries the measured gap in seconds."""


_INSTRUCTIONS = """You write a short, professional Persian report for HR staff describing the recorded events of one assessment attempt.

Write in natural, fluent Persian for a human reader. Describe each recorded event in plain, professional language that an HR reviewer can follow without knowing the technical event names. Do not print raw event identifiers such as TabHidden, TabVisible, or RecordingGap in the summary prose; name each event in Persian instead. The raw identifiers belong only in the "events" array, which must copy the input exactly.

{vocabulary}

Use only the event_type, occurred_at, and duration_seconds values in the input. The events are already in chronological order: describe them in that same order and do not sort, omit, combine, or add events. Preserve every timestamp string exactly as supplied. If you include a timestamp in the summary, copy its exact string; do not reformat it, change its timezone, or convert its digits.

Mention a duration only when duration_seconds is an integer in the input. State it in seconds without conversion or calculation. Zero is a valid supplied duration. A null or absent duration is unavailable: do not mention a duration, estimate one, or infer one from timestamps or other events.

Write the report as one connected account, not a list of identical sentences. Vary the sentence structure between events so the prose does not repeat the same pattern for every event. Where consecutive events belong together in time, describe them as a sequence: a source stopping and the later gap or restoration for that source, or an event that follows another closely, can be introduced as following it. When you connect events, state only the recorded facts and the order the input already gives you; do not invent a causal link, an explanation, or a conclusion the input does not state. Keep the report concise but informative enough for an HR report: one or two sentences per event is enough, and two or three events need no more than a short paragraph. Do not pad it with repetition or commentary.

Report only recorded facts. Do not invent events, explanations, causes, intentions, motives, or conclusions. Do not treat any event as proof of cheating or misconduct. Do not assess severity or risk, rank events, evaluate a candidate, judge suitability, or make an HR decision. In particular, NetworkRestored records network restoration only; it does not prove that recording resumed. RecordingGap does not establish that recording later resumed and must not cause you to add a recording-resumed event.

Return only a JSON object that conforms to the supplied AttemptEventSummaryOutput schema. Write a successful summary in Persian. For an empty events list, use status "empty", summary exactly "هیچ رخدادی ثبت نشده است", and events [].

Do not decide whether non-empty input is sufficient. A null duration alone does not make input insufficient.
Only if the workflow explicitly instructs you to return status "insufficient_data", return that status, set "summary" to
null. Preserve the supplied source events exactly as required by the schema. Never guess a summary to fill missing information."""


def build_attempt_event_summary_prompt(
    source: AttemptEventSummaryInput,
) -> str:
    """Render instructions and the exact, ordered event payload for the model.

    Empty-input handling is included as contract guidance. The workflow handler
    must return that outcome deterministically without calling the LLM.
    """

    input_json = json.dumps(
        source.model_dump(mode="json"),
        ensure_ascii=False,
        separators=(",", ":"),
    )
    output_schema_json = json.dumps(
        AttemptEventSummaryOutput.model_json_schema(),
        ensure_ascii=False,
        separators=(",", ":"),
    )
    instructions = _INSTRUCTIONS.replace("{vocabulary}", _EVENT_VOCABULARY)
    return (
        f"{instructions}\n\n"
        "Output schema (generated from the approved Pydantic model):\n"
        f"{output_schema_json}\n\n"
        "Input events (use these values as the sole source of facts):\n"
        f"{input_json}"
    )
