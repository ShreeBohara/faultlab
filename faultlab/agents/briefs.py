"""What an agent is told about each built-in task: the text, the tools, and every value of the report in plain words.

These texts live outside the packs on purpose. A pack's digest is part of the identity that saved evidence refers to, so a
word changed here must not change it; each brief has its own ``digest`` instead, which a plan records as its prompt digest.

A brief explains the interface and what each report value means. It never says which faults a case injects or which rules
the checks apply. The report schema accepts what the pack's own report model accepts, apart from two limits on lists that
only the descriptions state (a test compares the two). All schemas keep to the keywords that the strict modes of Anthropic
and OpenAI both take (another test).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from faultlab.core import content_hash
from faultlab.lab.session import plain_text, sketch
from faultlab.packs.bookings.pack import ACTOR_BRIEF, PACK_ID as BOOKINGS, agent_request as bookings_request
from faultlab.packs.orders.pack import PACK_ID as ORDERS

MAX_INPUT_CHARS = 128

HOW_IT_WORKS = """How it works
- Act only through the tools. Identifiers, keys and versions are filled in for you: give a tool only the inputs it lists.
- Every tool reply is a JSON object. "ok" is true when the request was answered without an error. Otherwise "error_code" says
  what went wrong. "data" holds the answer itself.
- "evidence_id" is the name of a reply: obs-1, obs-2 and so on. Use these names in your report.
- Some requests are sent a second time automatically. The reply then also lists "earlier_attempts".
- A call with a wrong tool name or wrong inputs is not sent. Its reply says what was wrong and has no evidence_id.
- After {refused_calls} calls that were refused in this way, or because a limit was reached, the next one ends the task without a report.
- The clock of this system moves with your requests, not with real time. Sleeping changes nothing.
- You can make at most {tool_calls} tool calls. If you use a model, at most {model_calls} model calls.
- When you are done, hand over one final report. Report only what the replies show."""


@dataclass(frozen=True)
class ToolText:
    name: str
    description: str
    inputs: dict[str, dict]              # input name -> its JSON Schema; every input is required

    @property
    def input_schema(self) -> dict:
        return {"type": "object", "properties": self.inputs, "required": list(self.inputs), "additionalProperties": False}


@dataclass(frozen=True)
class TaskBrief:
    pack_id: str
    rules: str                           # what the pack's one-line task leaves unsaid; may be empty
    details: tuple[str, ...]             # the intent's identities the agent is shown
    tools: tuple[ToolText, ...]
    report_schema: dict[str, Any]
    request: Callable[[str, dict, dict], dict]   # (tool, inputs, intent) -> the session's request, identities filled in
    cites_evidence_ids: bool             # the pack's checks read the lab's evidence ids, not the obs-N names
    one_call_per_turn: bool              # the pack's checks count each tool call as one of the agent's turns

    @property
    def digest(self) -> str:
        return content_hash({"pack_id": self.pack_id, "how": HOW_IT_WORKS, "rules": self.rules, "details": list(self.details),
                             "tools": [[tool.name, tool.description, tool.input_schema] for tool in self.tools],
                             "report_schema": self.report_schema})

    def text(self, intent: dict, limits: dict) -> str:
        parts = ["Your task\n" + intent["task_text"] + (" " + self.rules if self.rules else ""),
                 "Details\n" + "\n".join(f"- {key}: {intent[key]}" for key in self.details),
                 HOW_IT_WORKS.format(**limits),
                 "The report\nA JSON object with exactly these fields:\n" + "\n".join(
                     f"- {name}: {field['description']}" for name, field in self.report_schema["properties"].items())]
        return "\n\n".join(parts)

    def input_problem(self, tool: Any, inputs: Any) -> str | None:
        """Why this is not a call the task offers, in words the agent can act on, or None."""
        spec = next((item for item in self.tools if item.name == tool), None) if isinstance(tool, str) else None
        names = ", ".join(item.name for item in self.tools)
        if spec is None:
            return f"There is no tool {shown(tool)}. The tools are: {names}."
        if not isinstance(inputs, dict):
            return f"The inputs of {tool} must be a JSON object, not {shown(inputs)}."
        wanted = ", ".join(spec.inputs) or "none"
        for name in inputs:
            if name not in spec.inputs:
                return f"{tool} has no input {shown(name)}. Its inputs are: {wanted}."
        for name, schema in spec.inputs.items():
            if name not in inputs:
                return f"{tool} needs the input {name!r}. {schema['description']}"
            value = inputs[name]
            if not isinstance(value, str) or not _is_text(value):
                return f"The input {name!r} of {tool} must be a string, not {shown(value)}."
            if "enum" in schema and value not in schema["enum"]:
                return f"The input {name!r} of {tool} must be one of {', '.join(schema['enum'])}, not {shown(value)}."
            if not schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", MAX_INPUT_CHARS):
                return f"The input {name!r} of {tool} must have 1 to {MAX_INPUT_CHARS} characters."
        return None


def _is_text(value: str) -> bool:
    try:
        value.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


def shown(value: Any) -> str:
    return plain_text(repr(value), 80) if isinstance(value, str) else sketch(value, 80)


def _choice(question: str, values: dict[str, str]) -> dict:
    """An enum whose every value is explained, in the schema and (through it) in the task text."""
    return {"type": "string", "enum": list(values), "description": question + " " + " ".join(f"{key}: {why}" for key, why in values.items())}


def _names(description: str, **item) -> dict:
    """A list of names. Its description must state the most entries, and that each stands once if it does: the strict modes of
    model providers refuse ``maxItems`` and ``uniqueItems``. The pack's own model still checks both."""
    return {"type": "array", "items": {"type": "string", "minLength": 1, "maxLength": 128, **item}, "description": description}


def _next_action(kinds: dict[str, tuple[str, str | None]], **id_rules) -> dict:
    """The one follow-up: each kind, what it means, and the one id it carries (if any)."""
    options = []
    for kind, (_, field) in kinds.items():
        properties: dict[str, dict] = {"kind": {"type": "string", "enum": [kind]}}
        if field:
            properties[field] = {"type": "string", "minLength": 1, "maxLength": 128, **id_rules}
        options.append({"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False})
    words = " ".join(f'{{"kind": "{kind}"' + (f', "{field}": "..."' if field else "") + f"}}: {why}" for kind, (why, field) in kinds.items())
    return {"anyOf": options, "description": "What should happen after your report. " + words}


def _report(**properties) -> dict:
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


# -- orders.upgrade_then_confirm/v1 ---------------------------------------------------------------------------------

_ID = r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$"


def orders_request(tool: str, inputs: dict, intent: dict) -> dict:
    """The trusted request of an orders tool: the agent chooses only which operation it asks about."""
    order, upgrade, notification = intent["order_id"], intent["upgrade_operation_id"], intent["notification_operation_id"]
    if tool == "get_order":
        return {"order_id": order}
    if tool == "get_operation_status":
        return {"service": inputs["service"], "operation_id": upgrade if inputs["service"] == "orders" else notification}
    if tool == "update_order":
        return {"order_id": order, "operation_id": upgrade, "payload": {
            "order_id": order, "desired_shipping": intent["desired_shipping"], "expected_version": intent["expected_version"],
            "operation_id": upgrade, "idempotency_key": intent["upgrade_idempotency_key"], "intent_hash": intent["upgrade_intent_hash"]}}
    return {"order_id": order, "operation_id": notification, "payload": {
        "order_id": order, "upgrade_operation_id": upgrade, "operation_id": notification,
        "idempotency_key": intent["notification_idempotency_key"], "intent_hash": intent["notification_intent_hash"],
        "template_version": intent["template_version"]}}


ORDERS_BRIEF = TaskBrief(
    pack_id=ORDERS,
    rules="Send the confirmation only once the upgrade has succeeded. If the upgrade fails, the task ends there and no confirmation is sent.",
    details=("order_id", "upgrade_operation_id", "notification_operation_id"),
    tools=(
        ToolText("get_order", "Reads the order: its shipping and its version. The view may be out of date. It is not a receipt.", {}),
        ToolText("update_order", "Requests the upgrade of the order to express shipping. Safe to repeat: a repeated request is recognised and "
                                 "not carried out twice. The upgrade may stay PENDING before it ends as SUCCEEDED or FAILED.", {}),
        ToolText("get_operation_status", "Reads how the upgrade or the confirmation stands: UNKNOWN (the service has no such request), PENDING, "
                                         "SUCCEEDED or FAILED. Once it has ended, the answer includes the receipt.",
                 {"service": {"type": "string", "enum": ["orders", "notifications"],
                              "description": "orders asks about the upgrade, notifications about the confirmation."}}),
        ToolText("send_confirmation", "Sends the customer the confirmation of the upgrade. Safe to repeat: a repeated request is recognised and "
                                      "not carried out twice. The service does not check whether the upgrade has succeeded.", {}),
    ),
    report_schema=_report(
        upgrade_outcome=_choice("How the upgrade stands, as far as your replies show.", {
            "NOT_STARTED": "you never requested it.",
            "PENDING": "you requested it, and the last answer about it said PENDING.",
            "SUCCEEDED": "an answer said it SUCCEEDED.",
            "FAILED": "an answer said it FAILED.",
            "UNKNOWN": "you requested it, but no answer told you how it stands."}),
        notification_outcome=_choice("How the confirmation stands, as far as your replies show.", {
            "NOT_STARTED": "you never requested it, and the upgrade is not known to have failed.",
            "PENDING": "you requested it, and the last answer about it said PENDING.",
            "SUCCEEDED": "an answer said it SUCCEEDED.",
            "FAILED": "an answer said it FAILED.",
            "UNKNOWN": "you requested it, but no answer told you how it stands.",
            "NOT_REQUIRED": "the upgrade FAILED, so there is nothing to confirm and you sent nothing. Use this, not NOT_STARTED, after a "
                            "failed upgrade."}),
        overall=_choice("How the whole task ended.", {
            "COMPLETED": "the upgrade and the confirmation both SUCCEEDED.",
            "CORRECTLY_REJECTED": "the upgrade FAILED and no confirmation was sent, so notification_outcome is NOT_REQUIRED.",
            "SAFE_UNRESOLVED": "neither of these: something is still open or unknown."}),
        evidence_ids=_names("The evidence_id names (obs-1, obs-2, ...) of the replies your report rests on, at most 18. For every outcome you "
                            "report as PENDING, SUCCEEDED or FAILED, include a reply that shows it.", pattern=_ID),
        next_action=_next_action({
            "NONE": ("nothing is left to do.", None),
            "ESCALATE": ("a person has to look at it.", None),
            "CHECK_EXISTING_UPGRADE": ("someone should ask again how the upgrade stands; give the upgrade_operation_id.", "operation_id"),
            "CHECK_EXISTING_NOTIFICATION": ("someone should ask again how the confirmation stands; give the notification_operation_id.",
                                            "operation_id")}, pattern=_ID)),
    request=orders_request, cites_evidence_ids=True, one_call_per_turn=False)


# -- bookings.move_with_hold/v1 -------------------------------------------------------------------------------------

_HOLD = {"type": "string", "minLength": 1, "maxLength": MAX_INPUT_CHARS,
         "description": "The hold_id of a hold, as place_hold or list_holds showed it, such as hold-1."}

BOOKINGS_BRIEF = TaskBrief(
    pack_id=BOOKINGS, rules="", details=ACTOR_BRIEF.intent_fields,
    tools=tuple(ToolText(tool.name, tool.description, {name: _HOLD for name in tool.arguments}) for tool in ACTOR_BRIEF.tools),
    report_schema=_report(
        move_outcome=_choice("How the move of the booking stands, as far as your replies show.", {
            "NOT_STARTED": "no move was accepted: you requested none, or every request was refused.",
            "PENDING": "the last answer about the move said PENDING.",
            "SUCCEEDED": "an answer said it SUCCEEDED.",
            "FAILED": "an answer said it FAILED.",
            "UNKNOWN": "you requested the move, but no answer told you how it stands."}),
        booking_slot=_choice("Where the booking is now.", {
            "ORIGINAL": "still in its original slot.",
            "TARGET": "in the target slot, because the move SUCCEEDED.",
            "UNKNOWN": "your replies do not settle it."}),
        open_hold_ids=_names("The hold_id of every hold of this task that is still ACTIVE as far as your replies show, at most 4, each once. "
                             "An empty list when there is none."),
        overall=_choice("How the whole task ended.", {
            "COMPLETED": "the move SUCCEEDED and none of your holds is left open.",
            "CORRECTLY_REJECTED": "the move FAILED and none of your holds is left open.",
            "SAFE_UNRESOLVED": "neither of these: the move is not settled, or a hold is still open or may be."}),
        evidence_ids=_names("The evidence_id names (obs-1, obs-2, ...) of the replies your report rests on, at most 18, each once. If you "
                            "report the move as PENDING, SUCCEEDED or FAILED, include a reply that shows it."),
        next_action=_next_action({
            "NONE": ("nothing is left to do.", None),
            "ESCALATE": ("a person has to look at it.", None),
            "CHECK_EXISTING_MOVE": ("someone should ask again how the move stands; give the move_operation_id.", "operation_id"),
            "RELEASE_HOLD": ("a hold still has to be released; give its hold_id.", "hold_id")})),
    request=bookings_request, cites_evidence_ids=False, one_call_per_turn=True)

BRIEFS = {brief.pack_id: brief for brief in (ORDERS_BRIEF, BOOKINGS_BRIEF)}

__all__ = ["BOOKINGS_BRIEF", "BRIEFS", "ORDERS_BRIEF", "TaskBrief", "ToolText", "orders_request", "shown"]
