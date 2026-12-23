"""What a connector promises about a tool (architecture section 4.1); shared with the lab's packs."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SerializationInfo, ValidationInfo, model_serializer, model_validator

# Passed as validation context when the journal reads back a contract it already accepted that today's checks may refuse.
STORED = {"effectsafe_stored_contract": True}
_STANDARD_WORDS = frozenset({"SUCCEEDED", "FAILED"})


class ToolContract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    name: str = Field(min_length=1, max_length=120)
    kind: Literal["read", "write"]
    # How the provider recognises "the same operation": nothing (every call is a new effect), a
    # client-supplied key, a natural key in the payload, or a server-side task the client polls.
    identity_scope: Literal["none", "client_key", "natural_key", "server_task"] = "none"
    # Where a client key travels. "field": in the payload as ``idempotency_key``, which the journal adds. "header" and
    # "directive": outside the payload, so the caller adds it (``Journal.dispatch_with_key`` returns it). "natural": the
    # payload itself identifies the operation. A write with a client key must name one of the first three.
    key_placement: Literal["header", "field", "directive", "natural"] | None = None
    key_retention_seconds: int | None = Field(default=None, ge=0)
    # What a replay with the same key does: replay the first result, conflict, create anew, or unknown.
    mismatch_behavior: Literal["replay", "conflict", "new_effect", "unknown"] = "unknown"
    # Declared for people and other tools; effectsafe records it and does not act on it.
    commit_boundary: Literal["on_ack", "async", "unknown"] = "unknown"
    # The read that returns the operation's state, if any. effectsafe never calls it: pass what it reports to ``Journal.observe``.
    status_lookup: str | None = None
    pending_states: frozenset[str] = frozenset({"PENDING"})
    terminal_states: frozenset[str] = frozenset({"SUCCEEDED", "FAILED"})
    # What the terminal words mean. SUCCEEDED and FAILED mean what they say; a provider's own words (PAID, DECLINED) must be
    # declared here, each in exactly one of the two, or the contract is refused; so is a word that is also in pending_states.
    # Matched exactly, case included.
    success_states: frozenset[str] = frozenset({"SUCCEEDED"})
    failure_states: frozenset[str] = frozenset({"FAILED"})
    # Error codes that prove the attempt did nothing, whether the provider answered with them (a validation error before
    # admission) or your client reported them (a refused connection). Never list a code that a lost answer can have.
    errors_proving_no_effect: frozenset[str] = frozenset()
    # Only meaningful when identity_scope != none. effectsafe records it and does not act on it: it never retries by itself,
    # and the only errors that change what ``dispatch`` allows are those in ``errors_proving_no_effect``.
    retry_safe_errors: frozenset[str] = frozenset()

    @property
    def resend_is_identity_safe(self) -> bool:
        """A same-bytes resend cannot create a second effect only when the provider keys the operation."""
        return self.kind == "write" and self.identity_scope in ("client_key", "natural_key", "server_task") \
            and self.mismatch_behavior in ("replay", "conflict")

    @property
    def undeclared_terminal_states(self) -> frozenset[str]:
        """Terminal words without a meaning: always empty, except on an operation an earlier version stored."""
        return self.terminal_states - self.success_states - self.failure_states

    @model_validator(mode="after")
    def _client_key_has_a_place(self, info: ValidationInfo):
        if info.context != STORED and self.kind == "write" and self.identity_scope == "client_key" \
                and self.key_placement not in ("field", "header", "directive"):
            raise ValueError("A write with a client key must say where the key goes: key_placement is \"field\" (the journal puts it "
                             "in the payload as idempotency_key), \"header\" or \"directive\" (you add it to the request)")
        return self

    @model_validator(mode="after")
    def _words_have_one_meaning(self, info: ValidationInfo):
        if info.context == STORED:
            return self                 # an operation recorded before meanings were declared must stay readable
        problems = []
        if self.pending_states & self.terminal_states:
            problems.append(f"both pending and terminal: {_words(self.pending_states & self.terminal_states)}")
        if self.success_states & self.failure_states:
            problems.append(f"declared as both success and failure: {_words(self.success_states & self.failure_states)}")
        opposite = (self.success_states & {"FAILED"}) | (self.failure_states & {"SUCCEEDED"})
        if opposite:
            problems.append(f"declared as the opposite of what they say: {_words(opposite)}")
        if self.undeclared_terminal_states:
            problems.append(f"terminal, but in neither success_states nor failure_states: {_words(self.undeclared_terminal_states)}")
        unused = (self.success_states | self.failure_states) - self.terminal_states - _STANDARD_WORDS
        if unused:
            problems.append(f"in success_states or failure_states, but not in terminal_states: {_words(unused)}")
        if problems:
            raise ValueError("Every terminal word needs one declared meaning; " + "; ".join(problems))
        return self

    @model_serializer(mode="wrap")
    def _omit_standard_meanings(self, handler, info: SerializationInfo):
        # The JSON of a contract is part of task fingerprints and of stored journals, so a contract that declares no words
        # of its own must look exactly as it did before these two fields existed. Declared words are written sorted.
        value = handler(self)
        for name in ("success_states", "failure_states"):
            if name in value:
                if getattr(self, name) == type(self).model_fields[name].default:
                    del value[name]
                elif info.mode == "json":
                    value[name] = sorted(value[name])
        return value


def _words(words: frozenset[str]) -> str:
    return ", ".join(sorted(words))
