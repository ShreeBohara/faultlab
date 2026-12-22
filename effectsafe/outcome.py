"""The outcome lattice and reconciliation (architecture section 8.3).

Per operation: ``NOT_STARTED`` until a dispatch is journalled; ``UNKNOWN`` from the moment bytes
may have reached the provider until evidence settles it; ``PENDING`` when an acceptance was
delivered; ``SUCCEEDED`` or ``FAILED`` with a terminal receipt; ``CONFLICT`` when two terminal
receipts disagree. Two rules are never broken: ``UNKNOWN`` and ``PENDING`` never decay back to
``NOT_STARTED``, and a terminal state never reverts.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

NOT_STARTED, UNKNOWN, PENDING, SUCCEEDED, FAILED, CONFLICT = "NOT_STARTED", "UNKNOWN", "PENDING", "SUCCEEDED", "FAILED", "CONFLICT"
Outcome = Literal["NOT_STARTED", "UNKNOWN", "PENDING", "SUCCEEDED", "FAILED", "CONFLICT"]
RANK = {NOT_STARTED: 0, UNKNOWN: 1, PENDING: 2, SUCCEEDED: 3, FAILED: 3, CONFLICT: 4}
HISTORY_LIMIT = 256


class Evidence(BaseModel):
    """What one attempt delivered, in the provider's terms."""
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    transport: Literal["ok", "timeout", "error"]
    status: str | None = None                      # the provider's state word, if any
    receipt_id: str | None = None                  # a terminal receipt's identity, if delivered
    error_code: str | None = None
    # This attempt provably did nothing: the contract lists its error code (``errors_proving_no_effect``), or the caller knows,
    # for example because the connection was refused. It counts however the answer travelled.
    proves_no_effect: bool = False


class OperationState(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    outcome: Outcome = NOT_STARTED
    attempts: int = Field(default=0, ge=0)        # dispatches journalled
    in_flight: int = Field(default=0, ge=0)       # dispatched, nothing delivered yet
    unresolved: int = Field(default=0, ge=0)      # delivered, but the attempt's effect is still unknown
    receipt_id: str | None = None
    last_status: str | None = None
    # The most recent events only, a summary for people. Nothing is decided from it, and nothing is lost when an old
    # entry leaves it: the journal's append-only tables hold every attempt, delivery and observation.
    history: list[str] = Field(default_factory=list, max_length=HISTORY_LIMIT)

    @field_validator("history", mode="before")
    @classmethod
    def _most_recent(cls, value):
        # An earlier version could store one entry too many and then never read the operation again.
        return value[-HISTORY_LIMIT:] if isinstance(value, list) else value

    def note(self, event: str) -> None:
        """Add one event to ``history``, dropping the oldest beyond ``HISTORY_LIMIT``."""
        self.history.append(event)
        del self.history[:-HISTORY_LIMIT]

    @property
    def effect_possibly_pending(self) -> bool:
        """True while any attempt may have taken effect without evidence saying so."""
        return self.in_flight > 0 or self.unresolved > 0 or self.outcome in (UNKNOWN, PENDING)


def reconcile(state: OperationState, evidence: Evidence, *, terminal_states: frozenset[str] = frozenset({"SUCCEEDED", "FAILED"}),
              pending_states: frozenset[str] = frozenset({"PENDING"}), success_states: frozenset[str] = frozenset({"SUCCEEDED"}),
              failure_states: frozenset[str] = frozenset({"FAILED"})) -> OperationState:
    """Fold one attempt's evidence into the operation's outcome; monotonic on the lattice.

    A terminal word settles the operation only as what it was declared to mean (``success_states``, ``failure_states``);
    one without a meaning is an unknown word, never a guess, and one that is also a pending word settles nothing.
    """
    if state.outcome == CONFLICT:
        state.note(f"ignored:{evidence.transport}:{evidence.status}")
        return state
    answered = evidence.transport == "ok"
    if not answered and not evidence.proves_no_effect:
        # Lost reply or transport error: nothing is known about this attempt's effect.
        state.unresolved += 1
        if RANK[state.outcome] < RANK[UNKNOWN]:
            state.outcome = UNKNOWN
        state.note(f"{evidence.transport}:{evidence.error_code or ''}")
        return state
    if answered and evidence.status in terminal_states - pending_states and evidence.status in success_states | failure_states:
        terminal = SUCCEEDED if evidence.status in success_states else FAILED
        if state.outcome in (SUCCEEDED, FAILED) and state.outcome != terminal:
            state.outcome = CONFLICT
            state.note(f"conflict:{terminal}:{evidence.receipt_id}")
            return state
        if state.receipt_id and evidence.receipt_id and state.receipt_id != evidence.receipt_id:
            state.outcome = CONFLICT
            state.note(f"conflict:receipt:{evidence.receipt_id}")
            return state
        state.outcome = terminal
        state.receipt_id = evidence.receipt_id or state.receipt_id
        state.last_status = evidence.status
        state.unresolved = 0
        state.note(f"terminal:{terminal}")
        return state
    if answered and evidence.status in pending_states:
        if RANK[state.outcome] < RANK[PENDING]:
            state.outcome = PENDING
        state.last_status = evidence.status
        state.note("pending")
        return state
    if evidence.proves_no_effect:
        # This attempt provably did nothing. If no other attempt is in doubt, the operation is back
        # to not started; otherwise its standing is whatever the earlier attempts left.
        state.note(f"no_effect:{evidence.error_code or ''}")
        if state.outcome == UNKNOWN and state.in_flight == 0 and state.unresolved == 0:
            state.outcome = NOT_STARTED
        return state
    # An acknowledged but uninformative reply (an error after admission, an unknown status word).
    state.unresolved += 1
    if RANK[state.outcome] < RANK[UNKNOWN]:
        state.outcome = UNKNOWN
    state.last_status = evidence.status
    state.note(f"unsettled:{evidence.status or evidence.error_code or ''}")
    return state
