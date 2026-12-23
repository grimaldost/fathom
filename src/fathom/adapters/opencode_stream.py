"""Parsing the event stream of ``opencode run --format json`` — pure, no I/O.

The stream, as recorded from opencode 2.2.5 (``tests/fixtures/opencode/``), is one JSON object
per line, each with ``type``, ``timestamp`` (milliseconds) and ``sessionID``. A turn is a series
of steps: ``step_start`` opens one, ``text`` and ``tool_use`` events carry its parts in a ``part``
object, and ``step_finish`` closes it with ``part.reason`` (``tool-calls`` when the model asked
for a tool, ``stop`` when it answered), ``part.cost`` and ``part.tokens``. A failure is an
``error`` event whose ``error`` object carries ``type``, ``message`` and, when an HTTP answer
caused it, ``status``. A subagent's own events are not in the stream.

Lines are split on ``\\n`` alone: ``JSON.stringify`` leaves U+2028 and U+2029 unescaped inside
strings, and :meth:`str.splitlines` would cut an event there. A trailing ``\\r`` (the lines end
with CRLF on Windows) goes with the line's surrounding whitespace.

Stdlib only.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, fields
from typing import Any

# The ``step_finish`` reason of a step in which the model answered rather than called a tool.
_STOP = "stop"


@dataclass(frozen=True)
class Tokens:
    """Token counts summed over the steps of a stream; a count a step does not give is 0."""

    input: int = 0
    output: int = 0
    reasoning: int = 0
    cache_read: int = 0
    cache_write: int = 0


@dataclass(frozen=True)
class OpencodeStream:
    """What one call's stream reported.

    ``prose`` is what a person, or a failure classifier, should read: every text part and every
    error message in stream order, and every line that is not a JSON object; a tool's output is
    not in it. ``result_text`` is the last step's text parts joined by newlines, ``None`` when
    that step wrote none. ``is_error`` is true when the stream holds an ``error`` event, or when
    its last step did not finish with reason ``stop`` (no step at all, a step cut off, or one
    that ended in a tool call), which is what a killed process leaves. ``cost_usd`` sums the
    finite numeric costs of the ``step_finish`` events, ``None`` when there is none.
    ``native_session_id`` is the first non-empty ``sessionID``, and ``session_id_conflict`` says
    the events named more than one. ``step_count`` counts ``step_start`` events. The three
    ``error_*`` fields come from the first ``error`` event. ``tool_names`` is the tool of each
    completed ``tool_use`` part, in order. The timestamps are the first and last in the stream.
    ``anomalies`` says where a cost or a token count was negative, by the number of its
    ``step_finish``; it counts 0 in the sums. ``unpriced_steps`` counts the steps that started or
    finished and gave no cost, which a step cut off and a negative cost are too; 0 is a cost.
    """

    prose: str
    result_text: str | None = None
    is_error: bool = False
    cost_usd: float | None = None
    native_session_id: str | None = None
    session_id_conflict: bool = False
    step_count: int = 0
    error_message: str | None = None
    error_type: str | None = None
    error_status: int | None = None
    tokens: Tokens = Tokens()
    tool_names: tuple[str, ...] = ()
    first_ts_ms: int | None = None
    last_ts_ms: int | None = None
    anomalies: tuple[str, ...] = ()
    unpriced_steps: int = 0


def parse_opencode_stream(text: str) -> OpencodeStream:
    """Summarise the standard output of one ``opencode run --format json``.

    Never raises: a killed process leaves a truncated object behind, and the stream of a failed
    call is the one that most needs reading.
    """
    prose: list[str] = []
    step_texts: list[str] = []
    costs: list[float] = []
    session_ids: list[str] = []
    errors: list[object] = []
    tool_names: list[str] = []
    timestamps: list[int] = []
    totals = {field.name: 0 for field in fields(Tokens)}
    anomalies: list[str] = []
    step_count = finish_count = unpriced = 0
    is_open = False
    # The last step boundary seen: None, "started", or the reason of the step_finish.
    boundary: object = None

    for raw in text.split("\n"):
        line = raw.strip()
        if not line:
            continue
        event = _as_event(line)
        if event is None:
            prose.append(line)
            continue
        session_id = event.get("sessionID")
        if isinstance(session_id, str) and session_id:
            session_ids.append(session_id)
        timestamp = event.get("timestamp")
        if _is_int(timestamp):
            timestamps.append(timestamp)
        kind = event.get("type")
        part = _as_object(event.get("part"))
        if kind == "step_start":
            step_count += 1
            unpriced += is_open
            is_open = True
            step_texts = []
            boundary = "started"
        elif kind == "step_finish":
            boundary = part.get("reason")
            finish_count += 1
            is_open = False
            cost = _finite_number(part.get("cost"))
            if _is_negative(part.get("cost")):
                anomalies.append(f"step {finish_count}: negative cost")
            unpriced += cost is None or cost < 0
            if cost is not None:
                costs.append(max(cost, 0.0))
            for name, given in _given_tokens(part.get("tokens")).items():
                if _is_negative(given):
                    anomalies.append(f"step {finish_count}: negative {name} tokens")
                elif _is_int(given):  # anything but a whole number of tokens counts 0
                    totals[name] += given
        elif kind == "text":
            said = part.get("text")
            if isinstance(said, str) and said:
                prose.append(said)
                step_texts.append(said)
        elif kind == "tool_use":
            tool = part.get("tool")
            if isinstance(tool, str) and _as_object(part.get("state")).get("status") == "completed":
                tool_names.append(tool)
        elif kind == "error":
            errors.append(event.get("error"))
            prose.append(_error_message(event.get("error")))

    first_error = _as_object(errors[0]) if errors else {}
    error_type = first_error.get("type")
    error_status = first_error.get("status")
    cost_sum = sum(costs) if costs else None
    return OpencodeStream(
        prose="\n".join(prose),
        result_text="\n".join(step_texts) if step_texts else None,
        is_error=bool(errors) or boundary != _STOP,
        cost_usd=cost_sum if cost_sum is not None and math.isfinite(cost_sum) else None,
        native_session_id=session_ids[0] if session_ids else None,
        session_id_conflict=len(set(session_ids)) > 1,
        step_count=step_count,
        error_message=_error_message(errors[0]) if errors else None,
        error_type=error_type if isinstance(error_type, str) else None,
        error_status=error_status if _is_int(error_status) else None,
        tokens=Tokens(**totals),
        tool_names=tuple(tool_names),
        first_ts_ms=timestamps[0] if timestamps else None,
        last_ts_ms=timestamps[-1] if timestamps else None,
        anomalies=tuple(anomalies),
        unpriced_steps=unpriced + is_open,
    )


def _as_event(line: str) -> dict[str, Any] | None:
    """The line's JSON object, or None: a bare scalar, a list or a cut-off object is something a
    process printed, not an event."""
    try:
        value = json.loads(line)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _as_object(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _finite_number(value: object) -> float | None:
    """``value`` as a float when it is a finite JSON number (not a boolean), else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _is_negative(value: object) -> bool:
    return isinstance(value, int | float) and value < 0


def _given_tokens(tokens: object) -> dict[str, Any]:
    """What one step gives as its counts, under the names of :class:`Tokens`."""
    tokens = _as_object(tokens)
    cache = _as_object(tokens.get("cache"))
    return {
        "input": tokens.get("input"),
        "output": tokens.get("output"),
        "reasoning": tokens.get("reasoning"),
        "cache_read": cache.get("read"),
        "cache_write": cache.get("write"),
    }


def _error_message(error: object) -> str:
    """The message of an ``error`` event's ``error`` value, never empty: ``error.message``, else
    ``error.data.message``, else the value's JSON text, so that whatever it carries is kept."""
    if isinstance(error, str) and error:
        return error
    error_object = _as_object(error)
    for holder in (error_object, _as_object(error_object.get("data"))):
        message = holder.get("message")
        if isinstance(message, str) and message:
            return message
    try:
        return json.dumps(error, ensure_ascii=False)
    except (ValueError, TypeError, RecursionError):
        return "an error event without a readable message"
