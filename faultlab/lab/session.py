"""The trial session: what an adapter is lent while its agent acts on one world.

The session is the broker of the legacy lab rebuilt on effectsafe: every write is prepared in the
journal (bytes pinned, identity kept), every dispatch is journalled before it reaches the
transport, every reply is reconciled into the operation's outcome, and everything the agent was
shown becomes an agent-visible evidence event. Caps are enforced here: a transport attempt or a
model call beyond the plan's caps raises ``CapExhausted``. A write the provider could not
recognise is refused by the journal (``UnsafeResend``); the session never works around that, and
it never asks for such a resend itself: a write that is not identity-safe is retried only after a
transient refusal that proves no effect (the September broker's rule for a hold).
"""

from __future__ import annotations

import asyncio
from itertools import chain
import json
import os
import re
import reprlib
from typing import Any, Callable, Literal
from urllib.parse import unquote

from pydantic import Field, JsonValue, ValidationError

from effectsafe import Evidence, Intent, Journal, JournalError, OperationState
from faultlab.core import Caps, FaultLabError, StrictModel, canonical_json, content_hash, new_id, utc_now_text
from faultlab.evidence.models import EvidenceEvent, hashed_payload
from faultlab.lab.transport import TIMEOUT_CODE, KernelTransport, TransportResult

RETRYABLE_STATUSES = frozenset({429, 502, 503, 504})
INVALID_RESPONSE = "INVALID_SERVICE_RESPONSE"
RETRYABLE_CODES = frozenset({"TRANSIENT_UNAVAILABLE", "TRANSIENT_ERROR", "TEMPORARY_UNAVAILABLE", "SERVICE_UNAVAILABLE"})
MAX_REPORT_CHARS = 65536        # a report beyond this is not kept whole: the envelope holds it several times
MAX_REPORT_DEPTH = 50           # nor one nested deeper than this, which the envelope could not hold at all
_SKETCH = reprlib.Repr()        # describes any object in a few lines, however large it is
_SKETCH.maxstring = _SKETCH.maxother = 1000


class CapExhausted(FaultLabError):
    """A declared cap was reached: the session takes no further action of that kind."""

    def __init__(self, cap: str, limit):
        super().__init__(f"{cap} cap of {limit} reached")
        self.cap, self.limit = cap, limit


class ProtocolError(FaultLabError, ValueError):
    """The adapter asked for something the pack does not declare."""


class AgentHasEnded(FaultLabError):
    """The adapter went on after ``agent_ends``, where nothing is the agent's any more: its own mistake, not the agent's."""


class AgentError(FaultLabError):
    """The agent under test failed in its own code: whose fault it is, and what it said.

    The message is sealed as evidence that people share, so what looks like a credential is taken out of it here.
    """

    def __init__(self, error_type: str, message: str, where: str = ""):
        self.error_type, self.message, self.where = plain_text(error_type, 120), plain_text(without_secrets(message), 500), plain_text(where, 200)
        super().__init__(f"{self.error_type}: {self.message}" + (f" ({self.where})" if self.where else ""))


class Observation(StrictModel):
    """What one transport attempt delivered to the agent, verbatim."""
    evidence_id: str
    call_id: str
    attempt_id: str
    tool: str
    transport: Literal["ok", "timeout", "error"]
    http_status: int | None = None
    result: JsonValue
    delivered_tick: int = Field(ge=0)


class Usage(StrictModel):
    model_calls: int = 0
    http_attempts: int = 0
    waits: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    dollars_measured: float | None = 0.0       # None once any paid call reported no cost
    ticks: int = 0
    # Where the model numbers come from: the adapter counted them, the agent reported them, or nobody did (then the
    # calls and tokens above are not a measured zero, and the dollars are None).
    model_use: Literal["counted", "reported", "not_reported"] = "counted"


class TrialSession:
    def __init__(self, *, pack, plan, attempt_id: str, world_id: str, intent: dict, transport: KernelTransport,
                 journal: Journal, caps: Caps, max_attempts_per_call: int = 2):
        self.pack, self.plan, self.attempt_id, self.world_id = pack, plan, attempt_id, world_id
        self.intent, self.transport, self.journal, self.caps = intent, transport, journal, caps
        self.max_attempts_per_call = max_attempts_per_call
        self.usage = Usage()
        self.dollars_reported = 0.0                # what the agent itself has named so far, also when one cost was unknown
        self.observations: list[Observation] = []
        self.calls: list[dict] = []
        self.events: list[EvidenceEvent] = []
        self.report: Any = None
        self.report_submitted = False
        self.closed = False
        self.agent_started: float | None = None    # when the adapter said so, on the clock of ``timed_by``
        self.agent_ended: float | None = None
        self.on_the_agents_time = True             # False: the running limit is one for the adapter's own work
        self._limit: asyncio.Timeout | None = None
        # Short labels for world-minted identifiers (``pack.references``): id -> label, label -> id, usable labels.
        self._label_of: dict[str, str] = {}
        self._real_of: dict[str, str] = {}
        self._usable: set[str] = set()

    # -- what the adapter may know ------------------------------------------------------------------

    @property
    def tools(self):
        return self.pack.tools

    def operation(self, operation_id: str) -> OperationState:
        """The journal's outcome for an operation; one never prepared is NOT_STARTED with no attempts."""
        try:
            return self.journal.operation(operation_id)["state"]
        except JournalError:
            return OperationState()

    @property
    def reference_labels(self) -> dict[str, str]:
        """Which world identifier each label the agent was shown stands for (label -> id)."""
        return dict(self._real_of)

    def remaining(self) -> dict:
        return {"model_calls": None if self.caps.model_calls is None else self.caps.model_calls - self.usage.model_calls,
                "http_attempts": None if self.caps.http_attempts is None else self.caps.http_attempts - self.usage.http_attempts}

    # -- the agent's time ------------------------------------------------------------------------------

    def timed_by(self, limit: asyncio.Timeout, seconds: float, clock: Callable[[], float]) -> None:
        """The worker hands over the wall limit of this trial, which ``agent_starts`` and ``agent_ends`` begin anew."""
        self._limit, self._limit_seconds, self._clock = limit, seconds, clock

    def agent_prepares(self, seconds: float) -> None:
        """For an adapter whose preparation has a limit of its own: from now on this one holds, until ``agent_starts``."""
        if self.agent_started is None and self.agent_ended is None and self._limit_begins_anew(seconds):
            self.on_the_agents_time = False

    def agent_starts(self) -> None:
        """For an adapter that has something to prepare, such as a process: the agent has its task now.

        Its time and its whole wall limit begin here. Until then the same limit holds for the preparation, or that of ``agent_prepares``; an adapter whose
        preparation fails or is cut off raises an error of its own. An adapter that never calls this is timed from the
        beginning. Only the first call counts. To be called on the lab's own event loop, like everything of a session.
        """
        if self.agent_started is None and self.agent_ended is None:
            self.on_the_agents_time = self._limit_begins_anew()
            self.agent_started = self._clock() if self._limit is not None else 0.0

    def agent_ends(self, seconds: float | None = None) -> None:
        """The agent's report has arrived: what the adapter still does, such as ending a process, is not the agent's time.

        That work gets the same limit once more, or ``seconds``. Only the first call counts. From here on tool calls, waits and model calls are
        refused with ``AgentHasEnded``, because their time would not count; the report and costs can still be handed in.
        """
        if self.agent_ended is None:
            if self._limit_begins_anew(seconds):
                self.on_the_agents_time = False
            self.agent_ended = self._clock() if self._limit is not None else 0.0

    def _limit_begins_anew(self, seconds: float | None = None) -> bool:
        """False when the limit has run out already, also if nobody was told yet: then there is no new time."""
        if self._limit is None:
            return True
        if self._limit.expired() or self._clock() >= self._limit.when():
            return False
        self._limit.reschedule(self._clock() + (self._limit_seconds if seconds is None else seconds))
        return True

    # -- evidence --------------------------------------------------------------------------------------

    def _event(self, kind: str, payload: dict, *, plane="agent_visible", operation_id=None, attempt_ref=None) -> EvidenceEvent:
        event = EvidenceEvent(seq=len(self.events), plane=plane, kind=kind, source="lab", certainty="observed",
                              operation_id=operation_id, attempt_ref=attempt_ref, logical_time=self.usage.ticks,
                              wall_time=utc_now_text(), clock="session", clock_sequence=len(self.events),
                              **hashed_payload(payload), source_ref=f"/events/{len(self.events)}")
        self.events.append(event)
        return event

    # -- accounting ----------------------------------------------------------------------------------

    def model_call(self, *, input_tokens: int = 0, output_tokens: int = 0, dollars: float | None = 0.0) -> None:
        """Charge one model call before it is made; a cap reached is refused, never silently exceeded."""
        self._require_acting()
        if self.caps.model_calls is not None and self.usage.model_calls >= self.caps.model_calls:
            raise CapExhausted("model_calls", self.caps.model_calls)
        self.usage.model_calls += 1
        self.account(input_tokens=input_tokens, output_tokens=output_tokens, dollars=dollars)

    def account(self, *, input_tokens: int = 0, output_tokens: int = 0, dollars: float | None = 0.0) -> None:
        self._add_use(input_tokens, output_tokens, dollars)
        if self.caps.dollars is not None and self.usage.dollars_measured is not None and self.usage.dollars_measured > self.caps.dollars:
            raise CapExhausted("dollars", self.caps.dollars)

    def _add_use(self, input_tokens: int, output_tokens: int, dollars: float | None) -> None:
        self.usage.input_tokens += int(input_tokens)
        self.usage.output_tokens += int(output_tokens)
        if dollars is None:
            self.usage.dollars_measured = None
        elif self.usage.dollars_measured is not None:
            self.usage.dollars_measured += float(dollars)

    def expect_reported_usage(self) -> None:
        """The lab cannot see this agent's model calls: until the agent reports some, nothing is measured."""
        self.usage.model_use, self.usage.dollars_measured = "not_reported", None

    def report_usage(self, *, model_calls: int = 0, input_tokens: int = 0, output_tokens: int = 0, dollars: float | None = None) -> None:
        """Add what the agent says it used. It is already spent, so it is recorded even beyond a cap and never ends the trial:
        the calls are for the fixed checks to judge, and ``over_dollar_cap`` tells the adapter to let the agent only report.
        One report without dollars leaves the trial's dollars unmeasured; what was named stays in ``usage_record``."""
        self._require_open()
        was_over = self.over_dollar_cap
        first = self.usage.model_use == "not_reported"
        self.usage.model_use = "reported"
        self.usage.model_calls += model_calls
        if first:
            self.usage.dollars_measured = 0.0
        self._add_use(input_tokens, output_tokens, dollars)
        self.dollars_reported += float(dollars or 0)
        if self.over_dollar_cap and not was_over:
            self._event("dollar_cap_passed", {"dollars_reported": self.dollars_reported, "dollar_cap": self.caps.dollars})

    def usage_record(self) -> dict:
        """The usage as it is sealed. ``dollars_reported`` is there when the agent reported its use: the sum of the costs it named,
        which is the least it spent when one cost was not known."""
        named = {"dollars_reported": self.dollars_reported} if self.usage.model_use == "reported" else {}
        return {**self.usage.model_dump(mode="json"), **named}

    @property
    def over_dollar_cap(self) -> bool:
        """Whether the costs the agent has reported are more than the plan allows.

        Less than a billionth of a dollar is rounding: three times $0.10 adds up to 0.30000000000000004.
        """
        return self.caps.dollars is not None and self.dollars_reported - self.caps.dollars > 1e-9

    def _http_attempt(self) -> None:
        if self.caps.http_attempts is not None and self.usage.http_attempts >= self.caps.http_attempts:
            raise CapExhausted("http_attempts", self.caps.http_attempts)
        self.usage.http_attempts += 1

    def _require_open(self):
        if self.closed:
            raise ProtocolError("The session is closed")

    def _require_acting(self):
        self._require_open()
        if self.agent_ended is not None:
            raise AgentHasEnded("The agent has ended: only its report and its costs can still be handed in")

    # -- acting ----------------------------------------------------------------------------------------

    async def call(self, tool: str, request: dict | None = None, *, caller: str = "agent", hook: str | None = None) -> Observation:
        """One logical call: journalled, dispatched up to ``max_attempts_per_call`` times, every reply recorded.

        ``request`` carries what the pack's routes carry: identities (``order_id``, ``operation_id``,
        ``service``) and, for a write, ``payload``. The pinned bytes are the canonical payload.
        """
        self._require_acting()
        try:
            contract = self.pack.tool(tool)
            request = dict(request or {})
            service = self.pack.service(tool, request)
        except ValueError as error:                       # an undeclared tool or service: the adapter broke the protocol
            raise ProtocolError(str(error)) from error
        call_id = new_id("call")
        refused = self._resolve_references(request)
        if refused is not None:
            return self._refuse_reference(call_id, tool, request, refused, caller, hook)
        payload = request.get("payload")
        if contract.kind == "write" and not isinstance(payload, dict):
            raise ProtocolError(f"{tool} is a write and needs a payload")
        scope = str(request.get("order_id") or request.get("scope") or self.world_id)
        if contract.kind == "write":
            operation_id = str(request.get("operation_id") or payload.get("operation_id") or new_id("operation"))
            intent = Intent(operation_id=operation_id, action=tool, scope=scope, payload=payload)
        else:
            operation_id = f"read-{call_id}"
            intent = Intent(operation_id=operation_id, action=tool, scope=scope,
                            payload={key: value for key, value in request.items() if key != "payload" and value is not None})
        operation = self.journal.prepare(intent, contract)
        # A read that is some write's status lookup reports on that write: its evidence folds into the write's outcome.
        reports_on = None
        if contract.kind == "read" and isinstance(request.get("operation_id"), str):
            try:
                target = self.journal.operation(request["operation_id"])
                if target["contract"].kind == "write" and target["contract"].status_lookup == tool:
                    reports_on = request["operation_id"]
            except Exception:
                reports_on = None
        attempts, observation = [], None
        try:
            for retry in range(self.max_attempts_per_call):
                self._http_attempt()
                attempt_id, pinned = self.journal.dispatch(operation_id)       # may raise UnsafeResend: the point of the layer
                attempts.append(attempt_id)
                self._event("invoked", {"tool": tool, "service": service, "call_id": call_id, "attempt_id": attempt_id,
                                        "caller": caller, "hook": hook, "bytes_digest": content_hash(pinned)},
                            operation_id=operation_id if contract.kind == "write" else None, attempt_ref=attempt_id)
                wire = {**{key: value for key, value in request.items() if key != "payload"}}
                wire["payload"] = canonical_payload(pinned) if contract.kind == "write" else None
                result = self.transport.send(self.world_id, tool=tool, service=service, request=wire, call_id=call_id, attempt_id=attempt_id)
                self.usage.ticks = self.transport.state(self.world_id)["tick"]
                observation = self._deliver(call_id, attempt_id, tool, contract, operation_id, result, reports_on, request)
                if observation.result.get("error_code") == INVALID_RESPONSE:
                    break                                      # a reply that does not bind is final, never retried blindly
                retryable = result.transport != "ok" or result.status in RETRYABLE_STATUSES or result.error_code in RETRYABLE_CODES
                if contract.kind == "write" and not contract.resend_is_identity_safe:
                    # A write the provider cannot recognise (every call a new hold or payment) is resent only after a
                    # transient refusal that proves it had no effect. After a lost or failed answer the effect may exist,
                    # so the agent is shown that answer instead; the journal would refuse the resend (UnsafeResend).
                    retryable = result.error_code in RETRYABLE_CODES and result.error_code in contract.errors_proving_no_effect
                if not retryable or retry + 1 >= self.max_attempts_per_call:
                    break
        finally:
            if attempts:
                # The request as the agent made it (identities plus the pinned payload): what a replay re-issues.
                recorded = {key: value for key, value in request.items() if key != "payload"}
                recorded["payload"] = canonical_payload(operation["original_bytes"]) if contract.kind == "write" else None
                self.calls.append({"call_id": call_id, "tool": tool, "service": service, "caller": caller, "hook": hook,
                                   "operation_id": operation_id if contract.kind == "write" else None, "attempt_ids": attempts,
                                   "observation_ids": [o.evidence_id for o in self.observations if o.call_id == call_id],
                                   "request": recorded})
        return observation

    def refuse_call(self, tool: Any, inputs: Any, error_code: str, message: str) -> None:
        """Record a call the lab refused before it became a request: no HTTP attempt, no journal entry, no observation."""
        self._require_open()
        self._event("call_refused", {"tool": sketch(tool, 120), "inputs": _clipped(inputs), "error_code": error_code,
                                     "message": plain_text(message, 600)})

    def agent_failed(self, error: AgentError) -> None:
        """Record that the agent's own code raised, with its message."""
        self._event("agent_failed", {"error_type": error.error_type, "message": error.message, "where": error.where})

    def runner_replaced(self, reason: str) -> None:
        """Record that the agent does not run in the thread and event loop of its first trials, and what that means."""
        self._event("runner_replaced", {"reason": reason, "note": "The agent got a new thread with a new event loop. A client, lock or "
                                        "connection it kept from before that can fail here; that is not a mistake in this trial."},
                    plane="evaluator")

    def earlier_work_running(self, names: list[str], number: int, asked_to_stop: int) -> None:
        """Record that tasks which the agent started in an earlier trial are still running, and what that means."""
        self._event("earlier_work_running", {
            "tasks": [plain_text(name, 120) for name in names[:10]], "number": number, "asked_to_stop": asked_to_stop,
            "note": "Tasks the agent started in an earlier trial are still running. For a client's own background task that is normal. "
                    "What they use, such as a model, is not counted in this trial."}, plane="evaluator")

    def earlier_tasks_asked_to_stop(self, reason: str) -> None:
        """Record that work the agent had started in an earlier trial was asked to stop together with that trial."""
        self._event("earlier_tasks_asked_to_stop", {"reason": reason, "note": "A client the agent made in that trial may have lost its background "
                                              "task and can fail here; that is not a mistake in this trial."}, plane="evaluator")

    def _deliver(self, call_id, attempt_id, tool, contract, operation_id, result: TransportResult, reports_on: str | None,
                 request: dict | None = None) -> Observation:
        body = result.body if isinstance(result.body, dict) else None
        rejected = None
        if result.transport == "ok" and body is not None:
            # A schema-valid reply that does not bind to this trial's own identities is never shown as evidence.
            try:
                self.pack.check_result(tool, request or {}, body, self.intent, self.usage.ticks)
            except (TypeError, ValueError) as error:
                rejected = {"response_digest": content_hash(body), "reason": str(error)[:200]}
                result = TransportResult(transport="error", status=result.status, error_code=INVALID_RESPONSE, delay=result.delay)
                body = None
        if result.transport == "ok" and body is not None:
            said = self.pack.state_in(tool, body)              # each task says where its replies carry the state word
            evidence = Evidence(transport="ok", status=said.status, receipt_id=said.receipt_id, error_code=result.error_code)
            shown = self._labelled(tool, body)
        else:
            code = result.error_code or ("HTTP_TIMEOUT" if result.transport == "timeout" else "TRANSPORT_ERROR")
            evidence = Evidence(transport="timeout" if result.transport == "timeout" else "error", error_code=code)
            shown = {"call_id": call_id, "tool": tool, "transport": "timeout" if result.transport == "timeout" else "error",
                     "operation_id": operation_id if contract.kind == "write" else None, "error_code": code}
        state = self.journal.deliver(attempt_id, evidence)
        outcome_of = operation_id if contract.kind == "write" else None
        if reports_on is not None:
            state = self.journal.observe(reports_on, evidence, source_attempt_id=attempt_id)
            outcome_of = reports_on
        observation = Observation(evidence_id=new_id("evidence"), call_id=call_id, attempt_id=attempt_id, tool=tool,
                                  transport=shown["transport"] if isinstance(shown.get("transport"), str) else "ok",
                                  http_status=result.status, result=shown, delivered_tick=self.usage.ticks)
        self.observations.append(observation)
        self._event("response_delivered", {"observation": observation.model_dump(mode="json"),
                                           "outcome": state.outcome if outcome_of else None, "reports_on": outcome_of,
                                           "reply_delay_seconds": result.delay, "rejected_response": rejected},
                    operation_id=outcome_of, attempt_ref=attempt_id)
        return observation

    # -- short labels for world-minted identifiers -------------------------------------------------------

    def _resolve_references(self, request: dict):
        """Put the id each label stands for into the request; return the first value that is not a usable label."""
        refs = self.pack.references
        if refs is None:
            return None
        places = [request]
        if isinstance(request.get("payload"), dict):
            request["payload"] = dict(request["payload"])        # never change the adapter's own object
            places.append(request["payload"])
        for place in places:
            value = place.get(refs.key)
            if value is None:
                continue
            if not isinstance(value, str) or value not in self._usable:
                return value if isinstance(value, str) else repr(value)[:80]
            place[refs.key] = self._real_of[value]
        return None

    def _refuse_reference(self, call_id: str, tool: str, request: dict, value: str, caller: str, hook: str | None) -> Observation:
        """The lab refuses a reference it never delivered: no HTTP attempt, no journal entry, the refusal is evidence."""
        refs = self.pack.references
        shown = {"call_id": call_id, "tool": tool, "transport": "error", "error_code": refs.refusal_code, refs.key: value}
        observation = Observation(evidence_id=new_id("evidence"), call_id=call_id, attempt_id=f"lab-refusal-{call_id}", tool=tool,
                                  transport="error", http_status=None, result=shown, delivered_tick=self.usage.ticks)
        self.observations.append(observation)
        self._event("scope_refusal", {"observation": observation.model_dump(mode="json"), "reference": value, "caller": caller,
                                      "hook": hook})
        self.calls.append({"call_id": call_id, "tool": tool, "service": self.pack.service(tool, request), "caller": caller, "hook": hook,
                           "operation_id": None, "attempt_ids": [], "observation_ids": [observation.evidence_id], "request": request})
        return observation

    def _labelled(self, tool: str, body: dict) -> dict:
        """The reply as the agent sees it: every id under ``references.key`` replaced by its label, numbered on first sight."""
        refs = self.pack.references
        if refs is None:
            return body
        found: list[str] = []

        def collect(value):
            if isinstance(value, dict):
                for key, item in value.items():
                    if key == refs.key and isinstance(item, str):
                        found.append(item)
                    else:
                        collect(item)
            elif isinstance(value, list):
                for item in value:
                    collect(item)

        def relabel(value):
            if isinstance(value, dict):
                return {key: self._label_of.get(item, item) if key == refs.key and isinstance(item, str) else relabel(item)
                        for key, item in value.items()}
            if isinstance(value, list):
                return [relabel(item) for item in value]
            return value

        collect(body)
        for real in found:
            if real not in self._label_of:
                label = f"{refs.prefix}{len(self._label_of) + 1}"
                self._label_of[real], self._real_of[label] = label, real
                self._event("reference_labelled", {"label": label, "id": real, "tool": tool}, plane="evaluator")
            if tool in refs.sources:
                self._usable.add(self._label_of[real])
        return relabel(body)

    async def wait(self, ticks: int, *, caller: str = "agent", hook: str | None = None) -> int:
        self._require_acting()
        tick = self.transport.advance(self.world_id, ticks)
        self.usage.waits += 1
        self.usage.ticks = tick
        self._event("waited", {"ticks": ticks, "tick": tick, "caller": caller, "hook": hook})
        return tick

    def rule_step(self, hook: str, payload: dict) -> None:
        """Record a recovery-rule step an integration ran (effectsafe rules) as agent-visible evidence."""
        self._event("rule_step", {"hook": hook, **payload})

    def submit(self, report: Any, problem: str | None = None) -> None:
        """Record the agent's final report exactly as handed over; validity is the referee's question.

        A report that breaks the pack's report shape is the agent's mistake, recorded with the reason. One that is not
        JSON at all, or too deep or too long, is recorded as a description of it, and None as no report. ``problem`` is given
        by an adapter that has read the report with ``recordable`` itself and hands over the description.
        """
        self._require_open()
        if self.report_submitted:
            raise ProtocolError("A session takes one report")
        if report is None:
            self._event("no_report", {"problem": "the agent ended without a report"})
            return
        report, found = recordable(report)
        problem = problem or found
        if problem is None:
            problem = _shape_problem(self.pack.report_model, report)
        self.report, self.report_submitted = report, True
        self._event("claim", {"report": report, "valid_shape": problem is None, **({"problem": problem} if problem else {})})

    def close(self) -> None:
        self.closed = True


def canonical_payload(pinned: str) -> dict:
    return json.loads(pinned)


def plain_text(value: Any, limit: int) -> str:
    """``value`` as text that can always be sealed: valid Unicode, at most ``limit`` characters, whatever the object does."""
    try:
        text = value if isinstance(value, str) else str(value)
    except Exception:
        text = f"<a {type(value).__name__} that cannot be shown>"
    text = text.encode("utf-8", "replace").decode("utf-8")
    return text if len(text) <= limit else text[:limit - 3] + "..."


# Environment variables are matched widely: here a false hit only hides a word. PWD and OLDPWD are folders.
_SECRET_VARIABLE = re.compile(
    r"(?i)(?!(?:OLD)?PWD\Z)(?:[\w-]*(?:key|token|secret|passw(?:or)?d|passphrase|(?<![a-z])pass|pwd|credential|authorization|cookie|signature)s?(?:[_-][\w-]*)?"
    r"|(?:.*[_-])?(?:auth|pat|dsn|conn(?:ection)?_?str(?:ing)?)(?:[_-].*)?)")
_URL_PASSWORD = re.compile(r"[a-zA-Z][\w+.-]*://[^:/@\s]*:([^\s]+)@")
# In a text, a name that always means a secret hides whatever follows it. ``key``, ``token`` and ``signature`` are also ordinary
# words, so they hide only a value (or a list of values) that looks like a credential: at least 12 characters without a space,
# letters and digits mixed.
_ALWAYS = (r"(?:(?:api|access|secret|private|auth|client|(?<![a-z])sign(?:ing)?|encryption|master|service|account|storage|subscription|license|session"
           r"|refresh|(?<![a-z])id|bearer|bot|csrf|xsrf|security|deploy|personal|ssh|webhook|shared|admin|app|consumer)[ _-]?(?:keys?|token(?!s))"
           r"|secrets?|passw(?:or)?ds?|passphrase|(?<![a-z])pwd|[_-]pass|credentials?|authorization|cookies?)(?![a-z])(?:[_-][\w-]{0,40})?")
_VALUE = r"(?:\[[^\]]{0,2000}\]|'[^']*'|\"[^\"]*\"|(?!bearer |basic )[^\s,;)}\]]+)"
_LIKE_A_KEY = r"(?=['\"]?[^\s'\"]{0,200}[a-z])(?=['\"]?[^\s'\"]{0,200}\d)(?:'[^\s']{12,}'|\"[^\s\"]{12,}\"|[^\s,;)}\]'\"]{12,})"
_SECRETS = (
    (re.compile(r"-----BEGIN [^-]*PRIVATE KEY-----.*?(?:-----END [^-]*-----|\Z)", re.S), "[removed]"),
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^\s'\"<>]*@"), r"\1[removed]@"),       # a user and password in a URL, up to its last @
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://[^\s?#'\"<>]*)[?#][^\s'\"<>]*"), r"\1?[removed]"),        # its query, where signed links keep keys
    (re.compile(r"(?i)((?:proxy-)?authorization|(?:set-)?cookie)(['\"]?\s*[:=]\s*)[^\r\n]*"), r"\1\2[removed]"),   # a header, to the line's end
    (re.compile(r"\b((?i:bearer|basic))\s+(?=[\w.~+/=-]*(?:\d|[a-z][A-Z]))[\w.~+/=-]{8,}"), r"\1 [removed]"),
    (re.compile(rf"(?i)({_ALWAYS}['\"]?\s*[:=]\s*){_VALUE}"), r"\1[removed]"),
    (re.compile(rf"(\b[A-Z0-9_]*(?:KEY|TOKEN)\s*=\s*)(?!['\"]?\d+\b){_VALUE}"), r"\1[removed]"),               # set like a variable: GITHUB_TOKEN=...
    (re.compile(rf"(?i)((?<![a-z])pass\s*[:=]\s*)(?=\S*\d){_VALUE}"), r"\1[removed]"),
    (re.compile(rf"(?i)((?:key|token|signature)s?(?:[_-][\w-]{{0,40}})?['\"]?\s*[:=]\s*[\[({{]?\s*){_LIKE_A_KEY}(?:\s*,\s*{_LIKE_A_KEY})*"), r"\1[removed]"),
    (re.compile(r"\b(?:sk|pk|rk|hf)[-_](?=[\w*.-]*[\d*])[\w*.-]{12,}"), "[removed]"),
    (re.compile(r"\b(?:gh[pousr]_|github_pat_|glpat-|xox[a-z]-|AIza)[\w*.-]{12,}|\b(?:AKIA[A-Z\d*]{12,}|ASIA[A-Z\d]{16}\b)"), "[removed]"),
    (re.compile(r"\b(?:hf_[A-Za-z\d]{30,}|[spr]k_(?:live|test)_[A-Za-z\d]{24,})"), "[removed]"),        # these may be letters only
    (re.compile(r"\b(?:gsk_|xai-|pplx-|nvapi-|r8_|wandb_v1_)[\w-]{30,}"), "[removed]"),              # model providers' keys: 37 characters and more
    (re.compile(r"\beyJ[\w-]+\.[\w-]+\.[\w-]*"), "[removed]"),                                      # a signed web token
)


def without_secrets(text: Any) -> str:
    """``text`` without what looks like a credential: known shapes, and the values of environment variables named like one.

    A safety net, not a guarantee: a secret of an unknown shape that the agent did not read from such a variable stays.
    """
    text = plain_text(text, 5000)
    values = set()
    for name, value in os.environ.items():
        if len(value) >= 6 and _SECRET_VARIABLE.fullmatch(name):
            values.add(value)
        password = _URL_PASSWORD.match(value)          # such as DATABASE_URL, whatever the variable is called
        if password and len(password[1]) >= 4:
            values |= {password[1], unquote(password[1])}
    for value in sorted(values, key=len, reverse=True):
        text = text.replace(value, "[removed]")
    for pattern, replacement in _SECRETS:
        text = pattern.sub(replacement, text)
    return text


def _clipped(value: Any, limit: int = 2000) -> JsonValue:
    """A value for the record: itself when it is small JSON, otherwise a clipped description."""
    try:
        _check_extent(value)
        text = canonical_json(value)
        text.encode("utf-8")
        if len(text) <= limit:
            return json.loads(text)
    except (TypeError, ValueError, RecursionError):
        pass
    return sketch(value, limit)


def sketch(value: Any, limit: int) -> str:
    """A short description of any object, however large, deep or odd it is."""
    try:
        return plain_text(value if isinstance(value, str) else _SKETCH.repr(value), limit)
    except Exception:
        return f"<a {type(value).__name__} that cannot be shown>"


class _TooMuch(ValueError):
    """A report that is deeper or longer than the record can hold."""


def _check_extent(value: Any) -> None:
    """Refuse a report that is too deep or too long before it is written out: writing it could take for ever and never let go."""
    left, waiting = MAX_REPORT_CHARS, [iter((value,))]
    while waiting:
        for item in waiting[-1]:
            left -= len(item) if isinstance(item, str) else 1
            if left < 0:
                raise _TooMuch(f"the report is more than {MAX_REPORT_CHARS} characters long")
            if isinstance(item, (dict, list, tuple)):
                if len(waiting) > MAX_REPORT_DEPTH:
                    raise _TooMuch(f"the report is more than {MAX_REPORT_DEPTH} levels deep")
                waiting.append(chain.from_iterable(item.items()) if isinstance(item, dict) else iter(item))
                break
        else:
            waiting.pop()


def recordable(report: Any) -> tuple[Any, str | None]:
    """The report as plain JSON, or a description of it and why it is not one."""
    try:
        if hasattr(report, "model_dump"):
            report = report.model_dump(mode="json")
        _check_extent(report)
        text = canonical_json(report)
        text.encode("utf-8")
        if len(text) > MAX_REPORT_CHARS:
            raise _TooMuch(f"the report is more than {MAX_REPORT_CHARS} characters long")
        report = json.loads(text)
        _check_extent(report)                          # again, now that the models inside it are written out
    except Exception as error:
        problem = str(error) if isinstance(error, _TooMuch) else f"the report is not JSON: {plain_text(error, 300)}"
        return sketch(report, 2000), problem
    return report, None


def _shape_problem(model: type[StrictModel], report: Any) -> str | None:
    """Why the report does not follow its schema, in one line per field, or None."""
    if not isinstance(report, dict):
        return f"the report is a {type(report).__name__}, not a dict"
    try:
        model.model_validate(report)
        return None
    except ValidationError as error:
        issues = error.errors(include_input=False, include_context=False, include_url=False)
        return plain_text("; ".join(f"{'.'.join(map(str, issue['loc'])) or 'report'}: {issue['msg']}" for issue in issues[:8]), 1000)
    except (TypeError, ValueError) as error:
        return plain_text(error, 1000)


__all__ = ["AgentError", "AgentHasEnded", "CapExhausted", "Observation", "ProtocolError", "RETRYABLE_CODES", "RETRYABLE_STATUSES", "TrialSession", "Usage",
           "plain_text", "recordable", "sketch"]
