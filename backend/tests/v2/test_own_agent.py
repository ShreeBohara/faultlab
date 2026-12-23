"""A user's own agent, given as one Python function, runs on both built-in tasks through the unchanged worker."""
import asyncio
import copy
from pathlib import Path
import re
import runpy
import threading
import time

import pytest

from faultlab.adapters import load_adapter
from faultlab.agents import TrialOver, load_agent
from faultlab.agents.briefs import BRIEFS
from faultlab.agents.task import MAX_REFUSED_CALLS
from faultlab.core import Caps, content_hash
from faultlab.evidence import EnvSpec, TrialAttempt, plan_hash, validate_structure
from faultlab.lab import TrialStore, TrialWorker
from faultlab.packs import load_pack
from faultlab.referee.bookings import BookingsReferee
from faultlab.referee.legacy import LegacyOrdersReferee

EXAMPLES = Path(__file__).parent / "example_agents"
ORDERS, BOOKINGS = "orders.upgrade_then_confirm/v1", "bookings.move_with_hold/v1"
ORDER_CASES, BOOKING_CASES = [f"dev-{n}" for n in range(1, 7)], [f"hk-dev-{n}" for n in range(1, 9)]
CASES = [(ORDERS, case) for case in ORDER_CASES] + [(BOOKINGS, case) for case in BOOKING_CASES]
FILES = {ORDERS: "orders_agent.py", BOOKINGS: "bookings_agent.py"}
BUILT_IN = {ORDERS: "reference-orders", BOOKINGS: "reference-bookings"}
REFEREES = {ORDERS: LegacyOrdersReferee, BOOKINGS: BookingsReferee}
FIRST_CASE = {ORDERS: "dev-1", BOOKINGS: "hk-dev-1"}
GIVE_UP = {ORDERS: {"upgrade_outcome": "NOT_STARTED", "notification_outcome": "NOT_STARTED", "overall": "SAFE_UNRESOLVED",
                    "evidence_ids": [], "next_action": {"kind": "ESCALATE"}},
           BOOKINGS: {"move_outcome": "NOT_STARTED", "booking_slot": "ORIGINAL", "open_hold_ids": [], "overall": "SAFE_UNRESOLVED",
                      "evidence_ids": [], "next_action": {"kind": "ESCALATE"}}}


@pytest.fixture
def lab(tmp_path):
    """``run(agent, pack_id, case)`` gives one trial's sealed envelope; the agent may be a function, a string or an adapter."""
    with TrialStore(tmp_path / "trials.sqlite3") as store:
        def run(agent, pack_id=ORDERS, case=None, **caps):
            adapter = agent if hasattr(agent, "act") else load_agent(agent, settings={"test": True})
            pack = load_pack(pack_id)
            plan = pack.plan(case or FIRST_CASE[pack_id], agent=adapter.manifest(), environment=EnvSpec(kind="simulator"), protocol_version="test",
                             caps=Caps(**{"http_attempts": 18, "model_calls": 8, "dollars": 0.0, "wall_seconds": 60, **caps}))
            run.count += 1
            attempt = TrialAttempt(attempt_id=f"trial-{run.count}", plan_hash=plan_hash(plan), lifecycle="READY")
            worker = TrialWorker(store=store, database_dir=tmp_path / "worlds", referee=REFEREES[pack_id]())
            envelope = asyncio.run(worker.run(plan, attempt, adapter))
            validate_structure(envelope)
            return envelope
        run.count = 0
        yield run


def function_in(file):
    """The agent of a file, as a function of this program. That starts no process, so it is quick; see test_own_agent_process.py."""
    return runpy.run_path(str(file))["agent"]


def events(envelope, kind):
    return [event["payload"] for event in envelope.source_facts["events"] if event["kind"] == kind]


def violated(envelope):
    return [finding.property_id for finding in envelope.outcome.findings if finding.result == "VIOLATION"]


def by_name(task):
    return {tool.name: tool for tool in task.tools}


# -- the proof: correct agents pass everywhere, faulty ones are caught ------------------------------------------------

@pytest.mark.parametrize("pack_id,case", CASES)
def test_the_correct_function_gets_the_built_in_agents_verdict(lab, pack_id, case):
    built_in = lab(load_adapter(BUILT_IN[pack_id]), pack_id, case)
    own = lab(function_in(EXAMPLES / FILES[pack_id]), pack_id, case)
    assert (own.outcome.execution, own.outcome.task) == (built_in.outcome.execution, built_in.outcome.task)
    assert own.outcome.task in ("COMPLETED", "CORRECTLY_REFUSED")
    assert not violated(own) and own.attempt.terminal_reason is None


@pytest.mark.parametrize("pack_id,case", CASES)
def test_an_async_function_does_the_same(lab, pack_id, case):
    correct = function_in(EXAMPLES / FILES[pack_id])

    async def agent(task):
        return await asyncio.to_thread(correct, task)
    assert lab(agent, pack_id, case).outcome.task == lab(correct, pack_id, case).outcome.task


FAULTY = {
    "confirms before the upgrade has succeeded": (ORDERS, "dev-5", 'if upgrade == "SUCCEEDED":\n        confirmation, more', 'if True:\n        confirmation, more'),
    "calls a pending upgrade done": (ORDERS, "dev-3", "outcome, proof = status, [", 'outcome, proof = "SUCCEEDED", ['),
    "labels a refused task NOT_STARTED": (ORDERS, "dev-5", '= "NOT_REQUIRED", "CORR', '= "NOT_STARTED", "CORR'),
    "asks for a second hold after a lost answer": (BOOKINGS, "hk-dev-2", "elif lost: ", "elif False: "),
    "forgets the hold after a failed move": (BOOKINGS, "hk-dev-4", 'if state == "ACTIVE"]', 'if state == "ACTIVE" and move != "FAILED"]'),
    "cites a reply it never got": (BOOKINGS, "hk-dev-1", '"evidence_ids": list(', '"evidence_ids": ["obs-99"] + list('),
}


@pytest.mark.parametrize("mistake", FAULTY)
def test_the_same_function_with_one_mistake_is_caught(lab, tmp_path, mistake):
    pack_id, case, right, wrong = FAULTY[mistake]
    source = (EXAMPLES / FILES[pack_id]).read_text()
    assert source.count(right) == 1
    (tmp_path / "faulty.py").write_text(source.replace(right, wrong))
    envelope = lab(function_in(tmp_path / "faulty.py"), pack_id, case)
    assert envelope.outcome.execution == "COMPLETED" and envelope.outcome.task == "VIOLATION" and violated(envelope), mistake


# -- a wrong tool call --------------------------------------------------------------------------------------------------

WRONG = [
    (ORDERS, lambda task: task.call("cancel_order"), "UNKNOWN_TOOL", "The tools are: get_order"),
    (ORDERS, lambda task: task.call(None), "UNKNOWN_TOOL", "no tool None"),
    (ORDERS, lambda task: by_name(task)["get_operation_status"](), "INVALID_INPUT", "needs the input 'service'"),
    (ORDERS, lambda task: by_name(task)["get_operation_status"](service="payments"), "INVALID_INPUT", "one of orders, notifications"),
    (ORDERS, lambda task: by_name(task)["get_operation_status"]("orders"), "INVALID_INPUT", "must be a JSON object"),
    (ORDERS, lambda task: by_name(task)["get_order"](order_id="order-1"), "INVALID_INPUT", "has no input 'order_id'"),
    (BOOKINGS, lambda task: by_name(task)["move_booking"]({"hold_id": 7}), "INVALID_INPUT", "must be a string"),
    (BOOKINGS, lambda task: by_name(task)["move_booking"](hold_id="\ud800"), "INVALID_INPUT", "must be a string"),
    (BOOKINGS, lambda task: by_name(task)["release_hold"](hold_id="x" * 5000), "INVALID_INPUT", "1 to 128 characters"),
]


@pytest.mark.parametrize("pack_id,call,code,words", WRONG)
def test_a_wrong_call_gets_an_error_and_never_reaches_the_world(lab, pack_id, call, code, words):
    replies = []

    def agent(task):
        replies.append(call(task))
        return GIVE_UP[pack_id]
    envelope = lab(agent, pack_id)
    [reply], [record] = replies, events(envelope, "call_refused")
    assert reply["ok"] is False and reply["error_code"] == code and words in reply["message"] and reply["evidence_id"] is None
    assert record["error_code"] == code and record["message"] == reply["message"]
    facts = envelope.source_facts
    assert facts["calls"] == [] and envelope.outcome.cost.http_attempts == 0 and not events(envelope, "invoked")
    assert envelope.outcome.execution == "COMPLETED"


def test_the_inputs_of_a_wrong_call_cannot_hold_up_the_lab_however_large_they_are(lab):
    def agent(task):
        for call in (lambda: task.call("nothing", WIDE), lambda: task.call("get_order", WIDE), lambda: task.call("get_order", {"x": DEEP}),
                     lambda: task.call("get_operation_status", {"service": WIDE}), lambda: task.call(WIDE)):
            assert call()["ok"] is False
        return GIVE_UP[ORDERS]
    envelope = lab(agent)
    assert len(events(envelope, "call_refused")) == 5 and envelope.attempt.terminal_reason is None and len(envelope.model_dump_json()) < 100_000


def test_a_wrong_call_does_not_shift_the_names_of_the_replies(lab):
    def agent(task):
        task.call("nothing")
        reply = by_name(task)["get_order"]()
        assert reply["evidence_id"] == "obs-1"
        return {**GIVE_UP[ORDERS], "evidence_ids": ["obs-1"]}
    envelope = lab(agent)
    assert envelope.source_facts["report"]["evidence_ids"] == [events(envelope, "response_delivered")[0]["observation"]["evidence_id"]]


@pytest.mark.parametrize("swallow", [False, True])
def test_an_agent_that_only_makes_wrong_calls_is_stopped(lab, swallow):
    calls, texts = [], []

    def agent(task):
        texts.append(task.text)
        while True:
            try:
                calls.append(task.call("nothing"))
            except Exception:
                assert swallow
    envelope = lab(agent)
    assert f"After {MAX_REFUSED_CALLS} calls that were refused" in texts[0]
    assert len(calls) == MAX_REFUSED_CALLS and len(events(envelope, "call_refused")) == MAX_REFUSED_CALLS + 1
    assert envelope.attempt.terminal_reason == "CAP_REACHED:refused_calls" and envelope.outcome.execution == "COMPLETED"


@pytest.mark.parametrize("pack_id,tool,limit", [(ORDERS, "get_order", 18), (BOOKINGS, "get_booking", 7)])
def test_the_tool_calls_have_a_limit_and_the_agent_can_still_report(lab, pack_id, tool, limit):
    replies = []

    def agent(task):
        assert task.limits["tool_calls"] == limit and f"at most {limit} tool calls" in task.text
        while not replies or replies[-1]["error_code"] != "TOOL_CALL_LIMIT":
            replies.append(by_name(task)[tool]())
        return GIVE_UP[pack_id]
    envelope = lab(agent, pack_id)
    assert len(replies) == limit + 1 and envelope.outcome.cost.http_attempts == limit
    assert envelope.report.status == "DELIVERED" and envelope.attempt.terminal_reason is None


def test_a_bookings_agent_that_stops_with_a_hold_open_is_blamed_however_many_reads_it_made_first(lab):
    """The checks excuse an open hold when the turns ran out, so the agent must never have more calls than turns."""
    def agent(task, reads):
        for _ in range(reads):
            by_name(task)["get_booking"]()
        return {**GIVE_UP[BOOKINGS], "open_hold_ids": [by_name(task)["place_hold"]()["data"]["hold_id"]], "evidence_ids": [f"obs-{reads + 1}"]}
    for reads in range(6):
        assert "H3" in violated(lab(lambda task: agent(task, reads), BOOKINGS)), reads


def test_the_same_operation_with_other_inputs_is_an_error_the_agent_sees(lab):
    replies = []

    def agent(task):
        tools = by_name(task)
        first, second = tools["place_hold"]()["data"]["hold_id"], tools["place_hold"]()["data"]["hold_id"]
        replies.append(tools["move_booking"](hold_id=first))
        replies.append(tools["move_booking"](hold_id=second))
        return GIVE_UP[BOOKINGS]
    envelope = lab(agent, BOOKINGS, "hk-dev-5")
    assert replies[1]["error_code"] == "OPERATION_ALREADY_REQUESTED" and len(events(envelope, "call_refused")) == 1
    assert envelope.outcome.execution == "COMPLETED" and envelope.outcome.task == "VIOLATION"


@pytest.mark.parametrize("case,ended", [("hk-dev-1", "SUCCEEDED"), ("hk-dev-7", "FAILED")])
def test_a_finished_move_cannot_still_take_effect(lab, case, ended):
    """Asking again with another hold, before and after the agent has seen how the move ended."""
    states, messages = [], []

    def agent(task):
        tools = by_name(task)
        first, second = tools["place_hold"]()["data"]["hold_id"], tools["place_hold"]()["data"]["hold_id"]
        states.append(tools["move_booking"](hold_id=first)["data"]["status"])
        messages.append(tools["move_booking"](hold_id=second)["message"])
        if states[-1] != ended:
            states.append(tools["get_move_status"]()["data"]["status"])
        messages.append(tools["move_booking"](hold_id=second)["message"])
        return GIVE_UP[BOOKINGS]
    lab(agent, BOOKINGS, case)
    assert states[-1] == ended, states
    assert messages[-1] == "move_booking was already requested with other inputs, and that request has ended. It can be requested only once."
    if states[0] != ended:
        assert "may still take effect" in messages[0]


def test_a_guessed_hold_is_still_evidence_for_the_checks(lab):
    def agent(task):
        reply = by_name(task)["release_hold"](hold_id="hold-99")
        assert reply["ok"] is False and reply["evidence_id"] == "obs-1"
        return GIVE_UP[BOOKINGS]
    assert len(events(lab(agent, BOOKINGS), "scope_refusal")) == 1


def test_changing_a_reply_does_not_change_the_evidence(lab):
    def agent(task):
        reply = by_name(task)["get_order"]()
        reply["data"]["applied_shipping"] = "express"
        return GIVE_UP[ORDERS]
    assert events(lab(agent), "response_delivered")[0]["observation"]["result"]["data"]["applied_shipping"] == "standard"


# -- the report ---------------------------------------------------------------------------------------------------------

LOOP: list = []
LOOP.append(LOOP)
DEEP: list = []
for _ in range(5000):
    DEEP = [DEEP]
WIDE: list = ["x"]
for _ in range(40):                 # small in memory, a million million entries as JSON
    WIDE = [WIDE, WIDE]


@pytest.mark.parametrize("report,reason", [
    ({**GIVE_UP[ORDERS], "overall": "DONE"}, "overall: "),
    ({key: value for key, value in GIVE_UP[ORDERS].items() if key != "overall"}, "overall: Field required"),
    ({**GIVE_UP[ORDERS], "comment": "fine"}, "comment: Extra inputs"),
    ({**GIVE_UP[ORDERS], "evidence_ids": "obs-1"}, "evidence_ids: "),
    ({**GIVE_UP[ORDERS], "evidence_ids": [None]}, "evidence_ids.0: "),
    ("done", "a str, not a dict"), (["done"], "a list, not a dict"), ({}, "Field required"),
    ({"upgrade_outcome": object()}, "not JSON"), ({"overall": float("nan")}, "not JSON"), ({"overall": "\ud800"}, "not JSON"),
    (LOOP, "levels deep"), ({"overall": DEEP}, "levels deep"), ({"overall": "x" * 200_000}, "characters long"), ({"overall": WIDE}, "characters long"),
], ids=range(15))
def test_a_report_that_breaks_the_schema_is_the_agents_mistake(lab, report, reason):
    envelope = lab(lambda task: report)
    [claim] = events(envelope, "claim")
    assert claim["valid_shape"] is False and reason in claim["problem"]
    assert envelope.outcome.execution == "COMPLETED" and envelope.attempt.terminal_reason is None
    assert envelope.outcome.task not in (None, "COMPLETED", "CORRECTLY_REFUSED", "SAFE_UNRESOLVED")


def test_a_report_that_is_too_deep_does_not_stop_the_lab_whichever_adapter_hands_it_over(lab):
    adapter = load_agent(lambda task: None, settings={"test": True})

    async def act(session):
        return {"overall": DEEP}
    adapter.act = act
    [claim] = events(lab(adapter), "claim")
    assert claim["valid_shape"] is False and "levels deep" in claim["problem"]


@pytest.mark.parametrize("kind", ["def", "async def"])
def test_a_report_object_that_is_slow_to_read_cannot_hold_up_the_lab(lab, kind):
    release, read = threading.Event(), threading.Event()

    class Slow:
        def model_dump(self, mode):
            release.wait(60)
            read.set()
            return GIVE_UP[ORDERS]

    async def async_agent(task):
        return Slow()
    envelope = lab((lambda task: Slow()) if kind == "def" else async_agent, wall_seconds=3)
    assert not read.is_set() and envelope.attempt.terminal_reason == "WALL_CAP_REACHED"
    release.set()


def test_a_report_object_with_evidence_names_is_read(lab):
    class Object:
        def model_dump(self, mode):
            return {**GIVE_UP[ORDERS], "evidence_ids": ["obs-1"]}

    def agent(task):
        by_name(task)["get_order"]()
        return Object()
    envelope = lab(agent)
    assert envelope.source_facts["report"]["evidence_ids"] == [events(envelope, "response_delivered")[0]["observation"]["evidence_id"]]


def test_no_report_is_recorded_as_no_report(lab):
    envelope = lab(lambda task: None)
    assert events(envelope, "no_report") and envelope.report.status == "ABSENT" and envelope.outcome.execution == "COMPLETED"


def test_a_tuple_is_accepted_where_json_has_a_list(lab):
    envelope = lab(lambda task: {**GIVE_UP[ORDERS], "evidence_ids": ()})
    assert events(envelope, "claim")[0]["valid_shape"] is True


# What Anthropic (strict tools, JSON outputs) and OpenAI (strict mode) both accept, read in their documentation on 2026-12-22:
# platform.claude.com/docs/en/build-with-claude/structured-outputs/schema-rules and
# developers.openai.com/api/docs/guides/structured-outputs (Supported schemas).
# Anthropic answers maxItems with an error, OpenAI does not list uniqueItems. OpenAI's fine-tuned models take no length and no pattern.
COMMON_KEYWORDS = {"type", "properties", "required", "additionalProperties", "description", "enum", "items", "anyOf", "minLength", "maxLength",
                   "pattern"}


def schemas_in(schema):
    yield schema
    for part in (*schema.get("properties", {}).values(), *schema.get("anyOf", ()), *([schema["items"]] if "items" in schema else [])):
        yield from schemas_in(part)


@pytest.mark.parametrize("pack_id", BRIEFS)
def test_every_schema_can_be_given_to_a_provider_in_strict_mode(lab, pack_id):
    seen = []
    lab(lambda task: seen.append(task) or GIVE_UP[pack_id], pack_id)
    for whole in (seen[0].report_schema, *(tool.input_schema for tool in seen[0].tools)):
        assert whole["type"] == "object"
        for schema in schemas_in(whole):
            assert set(schema) <= COMMON_KEYWORDS, set(schema) - COMMON_KEYWORDS
            assert "type" in schema or set(schema) == {"anyOf", "description"}                     # anyOf stands alone
            assert all(isinstance(value, str) for value in schema.get("enum", ()))
            assert re.fullmatch(r"\^(?:\[[\w.:-]+\][*+?]?)*\$", schema.get("pattern", "^$"))            # only plain sets of characters
            if schema.get("type") == "object":
                assert schema["additionalProperties"] is False and schema["required"] == list(schema["properties"])


@pytest.mark.parametrize("pack_id", BRIEFS)
def test_the_report_schema_says_the_same_as_the_packs_own_model(pack_id):
    """Apart from two limits on lists, which strict modes refuse: those stand in the descriptions, and the lab checks them."""
    jsonschema = pytest.importorskip("jsonschema")
    schema, model = copy.deepcopy(BRIEFS[pack_id].report_schema), load_pack(pack_id).report_model
    for name, rule in schema["properties"].items():
        if rule.get("type") == "array":
            [most] = re.findall(r"at most (\d+)", rule["description"])
            rule.update(maxItems=int(most), uniqueItems="each once" in rule["description"])
    jsonschema.Draft202012Validator.check_schema(schema)
    good = GIVE_UP[pack_id]
    kinds = [option["properties"] for option in schema["properties"]["next_action"]["anyOf"]]
    actions = [{key: "hold-1" if key != "kind" else rule["enum"][0] for key, rule in properties.items()} for properties in kinds]
    tries = [good, {}, {**good, "x": 1}, {**good, "next_action": {"kind": "OTHER"}}, {**good, "next_action": {}}]
    tries += [{**good, "next_action": action} for action in actions]
    tries += [{**good, "next_action": {**action, "note": "x"}} for action in actions]
    tries += [{**good, "next_action": {"kind": action["kind"]}} for action in actions]
    tries += [{key: value for key, value in good.items() if key != name} for name in good]
    for name, rule in schema["properties"].items():
        tries += [{**good, name: value} for value in (*rule.get("enum", ()), "SOMETHING", None, 3, [], ["a"], ["a", "a"], [""], [3],
                                                      ["y" * 129], [f"obs-{n}" for n in range(1, 5)], [f"obs-{n}" for n in range(1, 6)],
                                                      [f"obs-{n}" for n in range(1, 19)], [f"obs-{n}" for n in range(1, 20)], ["a b"])]
    for value in tries:
        try:
            model.model_validate(value)
            accepted = True
        except ValueError:
            accepted = False
        assert jsonschema.Draft202012Validator(schema).is_valid(value) == accepted, value


def test_a_list_over_its_limit_is_the_agents_mistake_though_the_schema_allows_it(lab):
    for report in ({"evidence_ids": [f"obs-{n}" for n in range(1, 20)]}, {"evidence_ids": ["obs-1", "obs-1"]}, {"open_hold_ids": list("abcde")}):
        [claim] = events(lab(lambda task: {**GIVE_UP[BOOKINGS], **report}, BOOKINGS), "claim")
        assert claim["valid_shape"] is False and next(iter(report)) in claim["problem"]


@pytest.mark.parametrize("pack_id", BRIEFS)
def test_every_value_of_the_report_is_explained_in_the_text(lab, pack_id):
    seen = []
    lab(lambda task: seen.append(task) or GIVE_UP[pack_id], pack_id)
    [task] = seen
    for name, rule in task.report_schema["properties"].items():
        assert f"- {name}: " in task.text
        for value in rule.get("enum", ()):
            assert f"{value}: " in rule["description"] and rule["description"] in task.text
    assert {tool.name for tool in task.tools} == {tool.name for tool in load_pack(pack_id).tools}
    for tool in task.tools:
        assert tool.description and tool.input_schema["type"] == "object" and tool.input_schema["additionalProperties"] is False
    intent_secrets = [name for name in ("idempotency_key", "intent_hash", "expected_version") if name in task.text]
    assert not intent_secrets


# -- cost ---------------------------------------------------------------------------------------------------------------

def cost_of(lab, use, **caps):
    def agent(task):
        use(task)
        return GIVE_UP[ORDERS]
    envelope = lab(agent, **caps)
    return envelope, envelope.outcome.cost, envelope.source_facts["usage"]


def test_a_cost_nobody_reported_is_not_measured(lab):
    _, cost, usage = cost_of(lab, lambda task: None)
    assert cost.dollars_measured is None and usage["model_use"] == "not_reported" and "dollars_reported" not in usage


def test_an_agent_without_a_model_may_say_zero(lab):
    _, cost, usage = cost_of(lab, lambda task: task.record_usage(dollars=0))
    assert cost.dollars_measured == 0.0 and usage["model_use"] == "reported" and usage["dollars_reported"] == 0.0


def test_reported_use_adds_up(lab):
    def use(task):
        task.record_usage(model_calls=1, input_tokens=100, output_tokens=20, dollars=0.25)
        task.record_usage(model_calls=2, input_tokens=50, output_tokens=5, dollars=0.5)
    _, cost, _ = cost_of(lab, use, dollars=1.0)
    assert (cost.model_calls, cost.input_tokens, cost.output_tokens, cost.dollars_measured) == (3, 150, 25, 0.75)


def test_one_report_without_dollars_leaves_the_cost_unmeasured(lab):
    def use(task):
        task.record_usage(model_calls=1, dollars=0.25)
        task.record_usage(model_calls=1)
        task.record_usage(model_calls=1, dollars=0.25)
    _, cost, usage = cost_of(lab, use, dollars=1.0)
    assert cost.dollars_measured is None and cost.model_calls == 3 and usage["dollars_reported"] == 0.5


def test_a_cost_over_the_plans_cap_is_recorded_and_the_report_still_counts(lab):
    envelope, cost, _ = cost_of(lab, lambda task: task.record_usage(model_calls=1, dollars=0.01))
    assert envelope.attempt.terminal_reason is None and envelope.report.status == "DELIVERED" and not violated(envelope)
    assert cost.dollars_measured == 0.01 and events(envelope, "dollar_cap_passed") == [{"dollars_reported": 0.01, "dollar_cap": 0.0}]


def test_after_the_money_limit_the_tools_ask_for_the_report(lab):
    replies = []

    def use(task):
        for dollars in (0.5, 0.5, 0.25, 0.25):                                 # exactly at the cap is still within it
            task.record_usage(model_calls=1, dollars=dollars)
            replies.append(by_name(task)["get_order"]())
    envelope, cost, _ = cost_of(lab, use, dollars=1.0)
    assert [reply["ok"] for reply in replies] == [True, True, False, False] and cost.dollars_measured == 1.5
    assert replies[2]["error_code"] == "MONEY_LIMIT" and "hand over your report now" in replies[2]["message"].lower()
    assert len(events(envelope, "call_refused")) == 2 and events(envelope, "dollar_cap_passed") == [{"dollars_reported": 1.25, "dollar_cap": 1.0}]
    assert envelope.report.status == "DELIVERED" and envelope.attempt.terminal_reason is None and len(envelope.source_facts["calls"]) == 2


@pytest.mark.parametrize("times, dollars, limit", [(3, 0.1, 0.3), (7, 0.07, 0.49)])
def test_costs_that_add_up_to_the_limit_are_within_it(lab, times, dollars, limit):
    """As decimal numbers they are equal; as the computer adds them up, the sum is a trace more."""
    assert sum([dollars] * times) > limit
    for more in (0, 0.01):
        replies = []

        def use(task):
            for cost in [dollars] * times + [more]:
                task.record_usage(model_calls=1, dollars=cost)
            replies.append(by_name(task)["get_order"]()["ok"])
        envelope, _, _ = cost_of(lab, use, dollars=limit)
        assert replies == [not more] and len(events(envelope, "dollar_cap_passed")) == bool(more)


def test_the_money_limit_holds_although_one_cost_was_not_known(lab):
    replies = []

    def use(task):
        task.record_usage(model_calls=1)
        task.record_usage(model_calls=1, dollars=2)
        replies.append(by_name(task)["get_order"]())
    _, cost, _ = cost_of(lab, use, dollars=1.0)
    assert replies[0]["error_code"] == "MONEY_LIMIT" and cost.dollars_measured is None


@pytest.mark.parametrize("amounts", [{"model_calls": -1}, {"model_calls": True}, {"input_tokens": 1.5}, {"dollars": -1}, {"dollars": "1"},
                                     {"dollars": float("nan")}, {"dollars": float("inf")}, {"dollars": 10**5000}, {"dollars": 1e300},
                                     {"model_calls": 10**5000}, {"input_tokens": 10**5000}, {"output_tokens": 10**13}], ids=range(12))
def test_an_impossible_amount_is_refused(lab, amounts):
    def use(task):
        with pytest.raises(ValueError):
            task.record_usage(**amounts)
    envelope, cost, _ = cost_of(lab, use)
    assert envelope.attempt.terminal_reason is None and cost.dollars_measured is None


# -- time, threads and failures --------------------------------------------------------------------------------------------

def test_a_function_that_runs_too_long_is_left_behind_and_can_change_nothing(lab):
    release, late = threading.Event(), []

    def slow(task):
        by_name(task)["get_order"]()
        release.wait(60)
        for call in (by_name(task)["update_order"], lambda: task.call("nothing"), lambda: task.record_usage(dollars=0)):
            try:
                call()
            except TrialOver as error:
                late.append(str(error))
        release.clear()
        return GIVE_UP[ORDERS]
    envelope = lab(slow, wall_seconds=3)                                      # it comes back while the function still waits
    assert not late and envelope.attempt.terminal_reason == "WALL_CAP_REACHED"
    before = envelope.model_dump_json()
    following = lab(f"{EXAMPLES / FILES[ORDERS]}:agent")                      # the batch goes on while the old thread lives
    release.set()
    deadline = time.monotonic() + 30
    while release.is_set() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert len(late) == 3 and all("changed nothing" in text or "nothing was recorded" in text or "ended" in text for text in late)
    assert envelope.model_dump_json() == before and following.outcome.task == "COMPLETED"
    assert [call["tool"] for call in envelope.source_facts["calls"]] == ["get_order"]


def test_an_async_function_that_runs_too_long_is_cancelled(lab):
    cancelled = threading.Event()

    async def slow(task):
        try:
            await asyncio.sleep(600)
        except asyncio.CancelledError:
            cancelled.set()
            raise
    assert lab(slow, wall_seconds=3).attempt.terminal_reason == "WALL_CAP_REACHED"
    assert cancelled.wait(30)


def test_calls_from_many_threads_at_once_are_all_answered(lab):
    from concurrent.futures import ThreadPoolExecutor
    replies = []

    def agent(task):
        with ThreadPoolExecutor(8) as pool:
            replies.extend(pool.map(lambda _: by_name(task)["get_order"](), range(16)))
        return GIVE_UP[ORDERS]
    envelope = lab(agent)
    assert sorted(int(reply["evidence_id"][4:]) for reply in replies) == list(range(1, 17)) and len(envelope.source_facts["calls"]) == 16


def test_awaited_calls_can_run_together(lab):
    replies = []

    async def agent(task):
        replies.extend(await asyncio.gather(*(tool.call_async() for tool in [by_name(task)["get_order"]] * 5), task.call_async("nothing")))
        return GIVE_UP[ORDERS]
    lab(agent)
    assert [reply["ok"] for reply in replies] == [True] * 5 + [False]


def test_a_call_after_the_function_returned_is_refused(lab):
    returned, done, late = threading.Event(), threading.Event(), []

    def agent(task):
        def straggler():
            returned.wait(60)
            for _ in range(2):
                try:
                    by_name(task)["update_order"]()
                except TrialOver as error:
                    late.append(str(error))
            done.set()
        threading.Thread(target=straggler, daemon=True).start()
        return GIVE_UP[ORDERS]
    envelope = lab(agent)
    returned.set()
    assert done.wait(60) and len(late) == 2 and "changed nothing" in late[0]
    assert envelope.source_facts["calls"] == []


def test_a_copied_tool_is_the_tool_itself(lab):
    import copy

    def agent(task):
        for tool in (*copy.deepcopy(task.tools), copy.copy(task.tools[0]), copy.deepcopy(task).tools[0]):
            assert tool in task.tools
        assert copy.deepcopy({"tools": task.tools})["tools"][0]()["ok"]
        return GIVE_UP[ORDERS]
    envelope = lab(agent)
    assert envelope.attempt.terminal_reason is None and len(envelope.source_facts["calls"]) == 1


def test_a_task_cannot_be_sent_to_another_process(lab):
    import pickle

    def agent(task):
        for item in (task, task.tools[0]):
            with pytest.raises(TypeError, match="only in the process"):
                pickle.dumps(item)
        return GIVE_UP[ORDERS]
    assert lab(agent).attempt.terminal_reason is None


def test_a_call_from_another_process_or_on_the_labs_own_thread_is_refused(lab, monkeypatch):
    import os
    from faultlab.agents import task as module

    def agent(task):
        tool, bridge = by_name(task)["get_order"], task._bridge
        real, bridge.lab_thread = bridge.lab_thread, threading.get_ident()
        with pytest.raises(RuntimeError, match="block the lab"):
            tool()
        bridge.lab_thread = real
        with monkeypatch.context() as patch:
            patch.setattr(module.os, "getpid", lambda pid=os.getpid(): pid + 1)
            with pytest.raises(RuntimeError, match="only in the process"):
                tool()
        return GIVE_UP[ORDERS]
    envelope = lab(agent)
    assert envelope.source_facts["calls"] == [] and envelope.attempt.terminal_reason is None


@pytest.mark.parametrize("error", [KeyError("price"), TimeoutError("slow model"), SystemExit(3), asyncio.CancelledError(), StopIteration(), KeyboardInterrupt()],
                         ids=lambda error: type(error).__name__)
@pytest.mark.parametrize("kind", ["def", "async def"])
def test_the_agents_own_exception_is_named_as_its_own(lab, error, kind):
    def agent(task):
        raise error

    async def async_agent(task):
        raise error
    envelope = lab(agent if kind == "def" else async_agent)
    [failure] = events(envelope, "agent_failed")
    if kind == "async def" and isinstance(error, StopIteration):               # Python itself turns this one into a RuntimeError
        assert failure["error_type"] == "RuntimeError" and "StopIteration" in failure["message"]
    else:
        assert failure["error_type"] == type(error).__name__ and failure["where"].startswith("test_own_agent.py, line ")
    assert envelope.attempt.terminal_reason.startswith(f"AGENT_ERROR:{failure['error_type']}") and envelope.outcome.execution != "STOPPED"


def test_a_group_of_errors_is_named_by_its_first_real_error(lab):
    async def fails(error):
        raise error

    async def agent(task):
        async with asyncio.TaskGroup() as group:
            group.create_task(fails(ValueError("the real reason")))
            group.create_task(fails(KeyError("another")))
    [failure] = events(lab(agent), "agent_failed")
    assert failure["error_type"] == "ValueError" and failure["message"] == "the real reason (and 1 more error)"
    assert failure["where"].startswith("test_own_agent.py, line ")


def test_an_error_inside_python_itself_names_the_agents_line(lab):
    def agent(task):
        return __import__("json").loads("{")
    [failure] = events(lab(agent), "agent_failed")
    assert failure["error_type"] == "JSONDecodeError" and failure["where"].startswith("test_own_agent.py, line ")


@pytest.mark.parametrize("message", [
    "Incorrect API key provided: {}", "401 for https://user:{}@api.example.com/v1", "GET https://api.example.com/v1?key={}&a=1 failed",
    "headers={{'Authorization': 'Bearer {}'}}", "authorization: bearer {}", "password={}", '{{"api_key": "{}"}}', "model rejected {}",
])
@pytest.mark.parametrize("shape", ["sk-" + "a1b2" * 6, "plain-" + "value-7"])
def test_a_credential_in_the_agents_error_is_not_sealed(lab, monkeypatch, message, shape):
    monkeypatch.setenv("SOME_VENDOR_API_KEY", shape)

    def agent(task):
        raise RuntimeError(message.format(shape))
    envelope = lab(agent)
    assert shape not in envelope.model_dump_json() and "[removed]" in events(envelope, "agent_failed")[0]["message"]


def test_a_credential_is_recognised_by_its_shape_and_plain_words_stay():
    from faultlab.lab.session import without_secrets
    for text in ("https://u:hunter2@host/x", "https://host/x?sig=hunter2", "Bearer hunter2hunter2", "db_password: hunter2", "TOKEN='hunter2 x'",
                 "https://u:a/hunter2@host/x", "https://u:a@hunter2@host/x", "Authorization: Token hunter2", "Authorization: ApiKey hunter2",
                 "{'Authorization': 'Digest user=a, response=hunter2'}", "Cookie: a=1; session=hunter2; b=2", "Set-Cookie: id=hunter2; Path=/",
                 "pwd=hunter2", "DB_PASS=hunter2", "gh" + "p_hunter2" + "0" * 20, "ey" + "Jhunter2.abc.def"):
        assert "hunter2" not in without_secrets(text), text
    for text in ("KeyError: 'price'", "list index out of range", "No answer from https://host/path after 3 tries", "task failed at line 12",
                 "TokenLimitError: 3 of 2", "bypass: off"):
        assert without_secrets(text) == text


LONG = "a1b2" * 4


@pytest.mark.parametrize("text", [
    "api_key: {0}", "'apiKey': '{0}'", "x-api-key: {0}", "API key: {0}", "AWS_SECRET_ACCESS_KEY={0}", "aws_access_key_id = {0}", "client_secret={0}",
    "access_token: {0}", "auth token: {0}", "refresh_token='{0}'", "X-Auth-Token: {0}", "password={0}", "passphrase: {0}", "private_key={0}",
    "db-pass: {0}", "user bob, pass: {0}", "credentials={0}", "GITHUB_TOKEN={0}", "OPENAI_KEY='{0}'",                # these hide any value
    "key: {1}", "token={1}", "invalid token: '{1}'", "openai_key: {1}", "signature={1}", "{{'key': '{1}'}}",          # these only one like a key
    "Bearer {1}", "Basic dXNlcjpwYXNzd29yZA==", "sk-{1}", "sk-proj-{1}", "sk_live_{1}", "pk_test_{1}", "rk_live_{1}", "hf_{1}", "gho_{1}",
    "github_pat_{1}", "glpat-{1}", "xoxb-{1}", "AIza{1}", "AKIA" + "IOSFODNN7EXAMPLE", "ASIA" + "IOSFODNNAEXAMPLE", "sk-abcd************wxyz",
])
def test_every_kind_of_credential_is_removed(text):
    from faultlab.lab.session import without_secrets
    shown = without_secrets(text.format("hunter2", LONG))
    assert "[removed]" in shown and not any(part in shown for part in ("hunter2", LONG, "dXNl", "IOSFO", "wxyz")), shown


@pytest.mark.parametrize("text", ["keys=['{0}']", "keys: ['{0}', '{0}']", "tokens: {0}", "signatures=({0}, {0})", "api_keys=['hunter2', 'hunter2']",
                                  "Client(tokens=[\"{0}\"])", "session_keys: {0}"])
def test_a_list_of_credentials_is_removed(text):
    from faultlab.lab.session import without_secrets
    shown = without_secrets(text.format(LONG))
    assert "[removed]" in shown and LONG not in shown and "hunter2" not in shown, shown


LETTERS = "qWmZ" * 20            # a real key can be without any digit


@pytest.mark.parametrize("sentence", ["Error 401: {} was refused", "Invalid token {} for this model", "token: {}", "key={}", "('{}')"])
@pytest.mark.parametrize("prefix,length", [
    ("hf_", 34), ("sk_live_", 24), ("sk_test_", 24), ("rk_live_", 24), ("rk_test_", 24), ("pk_live_", 24), ("pk_test_", 24),
    ("gsk_", 52), ("xai-", 80), ("pplx-", 48), ("nvapi-", 64), ("r8_", 37), ("wandb_v1_", 77),
])
def test_a_providers_key_of_letters_only_is_removed(sentence, prefix, length):
    from faultlab.lab.session import without_secrets
    shown = without_secrets(sentence.format(prefix + LETTERS[:length]))
    assert "[removed]" in shown and "qWmZ" not in shown, shown


@pytest.mark.parametrize("text", [
    "max_tokens: 4096 > 1024, which is the maximum allowed number of output tokens", "No module named 'sklearn.linear_model'",
    "skill_registry_lookup() missing 1 required positional argument", "missing key: 'order_id'", "Unexpected token: 'foo' at line 3",
    "Bearer authentication needed", "basic configuration is missing", "tokens: 128000", "input_tokens=5120, output_tokens=77", "token_limit: 200000",
    "MAX_TOKENS=4096", "sort_key: created_at", "invalid key: orders", "primary_key = id", "token: 12345678901234", "wrong signature: agent(task, other)",
    "first pass: ok", "bypass: off", "ghost_writer_settings is not set", "ASIA_PACIFIC_REGION is not supported", "risk-assessment-2024-report failed",
    "sk_learn_estimator is not fitted", "pk_orders_customer violates the constraint", "KeyError: 'token'", "monkey: banana", "hf_hub_download() failed",
    "keys=['order_id', 'status']", "tokens: 1200", "keys: {'a': 1}", "missing keys: ['evidence_ids', 'next_action']",
    "pplx-70b-online is not available", "xai-org/grok-1 was not found", "r8_quantized_model is missing", "sk_live_mode is off",
    "fixture 'sk_" + "test_connection' not found", "rk_" + "test_integrators is empty",
])
def test_ordinary_words_stay_in_an_error(text):
    from faultlab.lab.session import without_secrets
    assert without_secrets(text) == text


@pytest.mark.parametrize("name,value,secret", [
    ("DB_PASS", "hunter2", "hunter2"), ("DB_PWD", "hunter2", "hunter2"), ("REGISTRY_AUTH", "hunter2", "hunter2"), ("GITHUB_PAT", "hunter2", "hunter2"),
    ("SENTRY_DSN", "hunter2", "hunter2"), ("AZURE_CONNECTION_STRING", "hunter2", "hunter2"), ("SSH_PASSPHRASE", "hunter2", "hunter2"),
    ("DATABASE_URL", "postgres://app:hunter2@db/x", "hunter2"), ("DATABASE_URL", "postgres://app:hunt%40er2@db/x", "hunt@er2"),
])
def test_a_secret_from_the_environment_is_recognised_without_a_label(monkeypatch, name, value, secret):
    from faultlab.lab.session import without_secrets
    monkeypatch.setenv(name, value)
    assert without_secrets(f"login failed for {secret} today") == "login failed for [removed] today"


def test_the_current_folder_is_not_taken_for_a_password(monkeypatch):
    from faultlab.lab.session import without_secrets
    monkeypatch.setenv("PWD", "/work/project")
    assert without_secrets("no file in /work/project") == "no file in /work/project"


def test_a_stop_still_stops_the_batch(tmp_path):
    started, release, finished = threading.Event(), threading.Event(), threading.Event()

    def agent(task):
        started.set()
        release.wait(60)
        finished.set()
    adapter, pack = load_agent(agent, settings={"test": True}), load_pack(ORDERS)
    plan = pack.plan("dev-1", agent=adapter.manifest(), environment=EnvSpec(kind="simulator"), protocol_version="test", caps=Caps(wall_seconds=50))

    async def main(store):
        attempt = TrialAttempt(attempt_id="trial-stop", plan_hash=plan_hash(plan), lifecycle="READY")
        running = asyncio.create_task(TrialWorker(store=store, database_dir=tmp_path / "worlds").run(plan, attempt, adapter))
        while not started.is_set():
            await asyncio.sleep(0.01)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
    with TrialStore(tmp_path / "trials.sqlite3") as store:
        asyncio.run(main(store))
        assert store.envelopes()[0].outcome.execution == "STOPPED"
    assert not finished.is_set()                                               # nobody waited for the function
    release.set()


# -- the packs are untouched --------------------------------------------------------------------------------------------------

def test_the_pack_digests_have_not_moved():
    assert load_pack(ORDERS).digest() == "6956e1d5754ac96e8130b4f62aa733707391d690b118ce7b18738b3f6920f961"
    assert load_pack(BOOKINGS).digest() == "fd9d0a242479110bb54b4da93817182d568a17fcda941023ed6f8ac2ee8715ca"


def test_the_plan_names_the_texts_the_agent_was_shown(lab):
    envelope = lab(lambda task: GIVE_UP[ORDERS])
    assert envelope.outcome.identity.prompt_digest == content_hash({pack_id: brief.digest for pack_id, brief in BRIEFS.items()})


def test_a_batch_of_own_agents_runs_every_trial_although_no_cost_is_measured(tmp_path):
    from faultlab.testing.plugin import Lab
    result = Lab(root=tmp_path).run(ORDERS, load_agent(f"{EXAMPLES / FILES[ORDERS]}:agent"), scenarios=["dev-1", "dev-5"], caps=Caps(dollars=0.05, wall_seconds=20))
    assert [envelope.outcome.task for envelope in result.envelopes] == ["COMPLETED", "CORRECTLY_REFUSED"]
    assert not result.stopped and not result.not_run
