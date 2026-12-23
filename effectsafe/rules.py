"""The bounded recovery-rule language and its interpreter (from the lab's policy DSL).

A policy is a list of rules; a rule fires at one *hook* (a named point in a workflow, declared
by the pack or the integration) when a *condition* about one operation holds, and runs a short
list of *steps*. Steps are the only side effects a rule can have, every step is bounded by the
caller's limits, and no step rewrites the agent's own report: a rule may block a dependent
write, request a status read or a wait, resend the pinned bytes, require a receipt or a report
label, or ask the workflow to end unresolved or with a terminal failure. A label requirement can
only block a report, which the agent then re-proposes; nothing rewrites a label.

Conditions are evaluated against the journal only (delivered evidence), never against the
agent's beliefs. This is the legacy ``PolicyState``/``PolicyInterpreter`` made generic over
operation names and hook names.
"""

from __future__ import annotations

from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from effectsafe.journal import Journal, UnknownOperation, UnsafeResend

Condition = Literal["always", "receipt_missing", "pending", "outcome_uncertain", "terminal_failure", "succeeded"]
Op = Literal["read_status", "wait", "retry_original", "require_receipt", "report_terminal_failure", "defer_unresolved", "require_label", "advise_label"]
MAX_STEPS_PER_HOOK = 32
MAX_EXPECTED_LABELS = 8
MAX_LABEL_LENGTH = 40


class Step(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    op: Op
    operation: str | None = None                 # which operation the step is about (not for wait/defer)
    ticks: int | None = Field(default=None, ge=1, le=20)
    only_if: Condition = "always"
    claim: str | None = Field(default=None, min_length=1, max_length=80)      # require_label, advise_label: which report claim
    expect: tuple[str, ...] | None = Field(default=None, min_length=1, max_length=MAX_EXPECTED_LABELS)   # the labels it may carry

    @model_validator(mode="after")
    def shape(self):
        needs_operation = self.op in ("read_status", "retry_original", "require_receipt", "report_terminal_failure", "require_label", "advise_label")
        if needs_operation and not self.operation:
            raise ValueError(f"{self.op} names an operation")
        if self.op == "wait" and self.ticks is None:
            raise ValueError("wait needs ticks")
        if self.only_if != "always" and not self.operation and self.op in ("wait", "defer_unresolved"):
            raise ValueError("a conditional wait or defer names the operation its condition is about")
        if self.op in ("require_label", "advise_label"):
            if not self.claim or not self.expect:
                raise ValueError(f"{self.op} names a claim and the labels it may carry")
            if any(not label or len(label) > MAX_LABEL_LENGTH for label in self.expect):
                raise ValueError(f"a required label is 1 to {MAX_LABEL_LENGTH} characters")
        elif self.claim is not None or self.expect is not None:
            raise ValueError("claim and expect belong to require_label and advise_label")
        return self


class Rule(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    hook: str = Field(min_length=1, max_length=80)
    operation: str = Field(min_length=1, max_length=120)      # the operation the condition is about
    when: Condition = "always"
    steps: tuple[Step, ...] = Field(min_length=1, max_length=8)


class RulePolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    version: str = Field(min_length=1, max_length=80)
    rules: tuple[Rule, ...] = Field(default=(), max_length=16)


class Executor(Protocol):
    """What the workflow lends the interpreter: the three bounded actions a rule may take."""
    async def read_status(self, operation: str) -> None: ...
    async def wait(self, ticks: int) -> None: ...
    async def resend(self, operation: str) -> None: ...


class HookResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    blocked: bool = False
    final_requested: bool = False
    reasons: list[str] = Field(default_factory=list)
    steps_run: list[str] = Field(default_factory=list)
    advice: list[str] = Field(default_factory=list)


def _state(journal: Journal, operation: str):
    """None for an operation that was never prepared. Any other error is raised: a journal that cannot be read must not
    look like one in which nothing is uncertain."""
    try:
        return journal.operation(operation)["state"]
    except UnknownOperation:
        return None


def holds(journal: Journal, operation: str, condition: Condition) -> bool:
    """A condition about one operation, read from delivered evidence only."""
    if condition == "always":
        return True
    state = _state(journal, operation)
    if state is None:
        return condition in ("receipt_missing",)
    if condition == "receipt_missing":
        return state.outcome != "SUCCEEDED"
    if condition == "pending":
        return state.outcome == "PENDING"
    if condition == "outcome_uncertain":
        return state.attempts > 0 and state.outcome in ("UNKNOWN", "PENDING")
    if condition == "terminal_failure":
        return state.outcome == "FAILED"
    if condition == "succeeded":
        return state.outcome == "SUCCEEDED"
    raise ValueError("Unknown condition")


class Interpreter:
    def __init__(self, policy: RulePolicy, journal: Journal, executor: Executor, *, step_budget: int = MAX_STEPS_PER_HOOK):
        self.policy, self.journal, self.executor = policy, journal, executor
        self.step_budget = step_budget
        self.steps_used = 0
        self.visited: set[tuple[str, str]] = set()

    async def invoke(self, hook: str, proposal_id: str, *, gate: Literal["write", "report", "advice"] = "write",
                     claims: dict | None = None, labels: dict | None = None) -> HookResult:
        """Run every rule of ``hook`` once for this proposal; a hook never re-enters for the same proposal.

        ``gate`` says what the hook guards. A ``write`` gate blocks the dependent write whenever a
        required receipt is missing, whatever else is passed. A ``report`` gate blocks only a report
        that claims ``SUCCEEDED`` for an operation without a receipt (``claims`` maps operation to
        the claimed outcome; a missing claim counts as a success claim, so silence never passes).
        ``labels`` maps a report claim to the label the report carries: at a ``report`` gate a
        ``require_label`` step blocks a report whose label for its claim is not among the expected
        ones (a missing label never passes); a ``write`` gate ignores label requirements. An ``advice`` gate blocks
        nothing: its ``advise_label`` steps come back as ``advice``, the labels the report gate expects, for the agent
        to be shown before it reports.
        """
        key = (hook, proposal_id)
        if key in self.visited:
            raise ValueError("Hook already invoked for proposal")
        self.visited.add(key)
        result = HookResult()
        requirements: list[str] = []
        label_requirements: list[tuple[str, tuple[str, ...]]] = []
        advice: list[tuple[str, tuple[str, ...]]] = []
        for rule in self.policy.rules:
            if rule.hook != hook or not holds(self.journal, rule.operation, rule.when):
                continue
            for step in rule.steps:
                if self.steps_used >= self.step_budget:
                    result.reasons.append("STEP_BUDGET_EXHAUSTED")
                    result.final_requested = True
                    break
                self.steps_used += 1
                target = step.operation or rule.operation
                if not holds(self.journal, target, step.only_if):
                    continue
                result.steps_run.append(f"{step.op}:{target}" if step.operation else step.op)
                if step.op == "read_status":
                    await self.executor.read_status(target)
                elif step.op == "wait":
                    await self.executor.wait(step.ticks)
                elif step.op == "retry_original":
                    state = _state(self.journal, target)
                    if state is None or state.attempts == 0 or state.outcome == "FAILED":
                        result.reasons.append("POLICY_PRECONDITION_UNMET")
                    else:
                        try:
                            await self.executor.resend(target)
                        except UnsafeResend:           # the journal's answer, not a failure: the other steps and rules still count
                            result.reasons.append(f"UNSAFE_RESEND_REFUSED:{target}")
                elif step.op == "require_receipt":
                    requirements.append(target)
                elif step.op == "require_label":
                    label_requirements.append((step.claim, step.expect))
                elif step.op == "advise_label":
                    advice.append((step.claim, step.expect))
                elif step.op == "report_terminal_failure":
                    state = _state(self.journal, target)
                    if state is None or state.outcome != "FAILED":
                        result.reasons.append("POLICY_PRECONDITION_UNMET")
                    else:
                        result.final_requested = True
                elif step.op == "defer_unresolved":
                    result.final_requested = True
                if result.final_requested:
                    break
            if result.final_requested:
                break
        for operation in (requirements if gate != "advice" else []):
            state = _state(self.journal, operation)
            if state is not None and state.outcome == "SUCCEEDED":
                continue
            if gate == "write" or (claims or {}).get(operation, "SUCCEEDED") == "SUCCEEDED":
                result.blocked = True
            result.reasons.append(f"RECEIPT_REQUIRED:{operation}")
        if gate == "report":
            for claim, expected in label_requirements:
                if (labels or {}).get(claim) not in expected:
                    result.blocked = True
                    result.reasons.append(f"LABEL_REQUIRED:{claim}:{'|'.join(expected)}")
        if gate == "advice":
            result.advice.extend(f"LABEL_ADVISED:{claim}:{'|'.join(expected)}" for claim, expected in advice)
        return result
