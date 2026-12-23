"""The lab's journal says what the replies said, on both tasks.

After every reply the session folds the operation's state word into its journal and seals the result as ``outcome``. The
two tasks put that word in different places: an orders reply at its top, a bookings reply under ``data``. Each pack says
where (``TaskPack.reply_state``), so the session needs no task's shape. Before that, every move on bookings stayed
``UNKNOWN`` in the journal, and no recovery rule could have acted on it.

The rule tests here are about the plumbing only; they are no evidence that a rule repairs anything.
"""
import asyncio
import dataclasses

import pytest

from effectsafe import Journal
from effectsafe.rules import holds
from faultlab.adapters import load_adapter
from faultlab.adapters.base import NO_MODEL, AdapterSpec, BaseAdapter
from faultlab.core import Caps
from faultlab.evidence import EnvSpec, TrialAttempt, plan_hash
from faultlab.evidence.models import TrialEnvelope, hashed_payload, seal, validate_structure
from faultlab.lab import TrialStore, TrialWorker
from faultlab.lab.rules import ReportGate, policy_from_json
from faultlab.lab.session import TrialSession
from faultlab.lab.transport import TransportResult
from faultlab.packs import load_pack
from faultlab.packs.base import PackError
from faultlab.referee.bookings import BookingsReferee
from faultlab.referee.legacy import LegacyOrdersReferee
from faultlab.referee.oracle import bookings as bookings_oracle

ORDERS, BOOKINGS = load_pack("orders.upgrade_then_confirm/v1"), load_pack("bookings.move_with_hold/v1")
REFERENCE = {ORDERS.pack_id: "reference-orders", BOOKINGS.pack_id: "reference-bookings"}
CASES = [(pack, scenario.scenario_id) for pack in (ORDERS, BOOKINGS) for scenario in pack.scenarios]
CAPS = Caps(model_calls=8, http_attempts=18, ticks=20, wall_seconds=30, dollars=0.0)
MOVE_TOOLS = ("move_booking", "get_move_status")


class Watched(BaseAdapter):
    """Another adapter, unchanged, whose session's journal is looked at when it is done."""

    def __init__(self, inner):
        self.inner, self.spec, self.journal = inner, inner.spec, {}

    async def act(self, session):
        report = await self.inner.act(session)
        for spec in session.pack.operation_aliases.values():
            operation_id = session.intent[spec["intent_key"]]
            self.journal[operation_id] = session.operation(operation_id)
        return report


class KeepsContext:
    """A referee that also keeps what it was given, so a record can be scored again."""

    def __init__(self, inner):
        self.inner, self.contexts = inner, {}

    def score(self, envelope, context):
        self.contexts[envelope.attempt.attempt_id] = context
        return self.inner.score(envelope, context)


@pytest.fixture(scope="module")
def lab(tmp_path_factory):
    """``run(pack, case, adapter)`` through the real worker, with the task's own referee."""
    root = tmp_path_factory.mktemp("journal")
    referees = {ORDERS.pack_id: KeepsContext(LegacyOrdersReferee()), BOOKINGS.pack_id: KeepsContext(BookingsReferee())}
    with TrialStore(root / "trials.sqlite3") as store:
        workers = {pack_id: TrialWorker(store=store, worker_id="w", database_dir=root / f"worlds-{number}", referee=referee)
                   for number, (pack_id, referee) in enumerate(referees.items())}
        count = iter(range(1000))

        def run(pack, scenario_id, adapter):
            plan = pack.plan(scenario_id, agent=adapter.manifest(), environment=EnvSpec(kind="simulator"), protocol_version="faultlab/v2", caps=CAPS)
            attempt = TrialAttempt(attempt_id=f"trial-{next(count)}", plan_hash=plan_hash(plan), lifecycle="READY")
            return asyncio.run(workers[pack.pack_id].run(plan, attempt, adapter))
        run.referees = referees
        yield run


def said(pack, observation):
    """The state word and the receipt in one reply as the agent saw it, read here without the pack's help."""
    result = observation["result"]
    if pack is ORDERS:
        return result.get("status"), result.get("receipt_id")
    data = result.get("data") if observation["tool"] in MOVE_TOOLS else None
    return ((data or {}).get("status"), ((data or {}).get("receipt") or {}).get("receipt_id"))


def expected_outcome(contract, replies):
    """What a reader of these replies about one write would say of it: an ending, else pending, else unknown."""
    words = [word for word, _ in replies]
    for word in words:
        if word in ("SUCCEEDED", "FAILED"):
            return word
    if "PENDING" in words:
        return "PENDING"
    return "NOT_STARTED" if all(code in contract.errors_proving_no_effect for _, code in replies) else "UNKNOWN"


# -- the journal and the replies --------------------------------------------------------------------------

@pytest.mark.parametrize("pack,scenario_id", CASES, ids=[case for _, case in CASES])
def test_after_every_reply_the_journal_says_what_the_reply_said(lab, pack, scenario_id):
    adapter = Watched(load_adapter(REFERENCE[pack.pack_id]))
    envelope = lab(pack, scenario_id, adapter)
    writes = {envelope.source_facts["intent"][spec["intent_key"]]: pack.tool(spec["write_tool"]) for spec in pack.operation_aliases.values()}
    replies, receipts, checked = {}, {}, 0
    for event in envelope.events:
        if event.kind != "response_delivered" or event.payload["reports_on"] not in writes:
            continue
        operation, observation = event.payload["reports_on"], event.payload["observation"]
        word, receipt = said(pack, observation)
        code = observation["result"].get("error_code")
        if observation["tool"] == writes[operation].name or word in ("PENDING", "SUCCEEDED", "FAILED"):
            replies.setdefault(operation, []).append((word, code))       # a status read that shows no state proves nothing
        receipts[operation] = receipt or receipts.get(operation)
        assert event.payload["outcome"] == expected_outcome(writes[operation], replies[operation]), (observation["tool"], word, code)
        checked += 1
    assert checked and envelope.outcome.execution == "COMPLETED"
    for operation, known in replies.items():                             # the journal itself, not only the sealed copy
        assert adapter.journal[operation].outcome == expected_outcome(writes[operation], known)
        assert adapter.journal[operation].receipt_id == receipts[operation]


def test_the_bookings_cases_show_every_kind_of_answer(lab):
    """So that the test above cannot pass because nothing was said."""
    words = set()
    for scenario in BOOKINGS.scenarios:
        envelope = lab(BOOKINGS, scenario.scenario_id, load_adapter("reference-bookings"))
        words |= {(e.payload["observation"]["tool"], e.payload["outcome"]) for e in envelope.events
                  if e.kind == "response_delivered" and e.payload["observation"]["tool"] in MOVE_TOOLS}
    assert {("move_booking", "SUCCEEDED"), ("move_booking", "PENDING"), ("move_booking", "NOT_STARTED"), ("get_move_status", "SUCCEEDED"),
            ("get_move_status", "FAILED")} <= words


def test_a_hold_stays_unknown_because_its_words_are_not_declared(lab):
    """ACTIVE, RELEASED and EXPIRED are no words of the tools' contracts, and declaring them would change the task's fingerprint."""
    envelope = lab(BOOKINGS, "hk-dev-4", load_adapter("reference-bookings"))
    of_holds = {(e.payload["observation"]["tool"], e.payload["observation"]["result"]["data"]["state"], e.payload["outcome"])
                for e in envelope.events if e.kind == "response_delivered" and e.payload["observation"]["tool"] in ("place_hold", "release_hold")}
    assert of_holds == {("place_hold", "ACTIVE", "UNKNOWN"), ("release_hold", "RELEASED", "UNKNOWN")}


# -- a rule on bookings -----------------------------------------------------------------------------------

POLICY = policy_from_json({"version": "plumbing/1", "rules": [
    {"hook": "before_final_report", "operation": "move", "when": "always", "steps": [{"op": "require_receipt", "operation": "move"}]},
    {"hook": "before_final_report", "operation": "move", "when": "pending",
     "steps": [{"op": "require_label", "operation": "move", "claim": "move_outcome", "expect": ["PENDING"]}]},
    {"hook": "before_final_report", "operation": "move", "when": "succeeded",
     "steps": [{"op": "require_label", "operation": "move", "claim": "move_outcome", "expect": ["SUCCEEDED"]}]}]})
SETTLE = policy_from_json({"version": "plumbing/2", "rules": [
    {"hook": "before_final_report", "operation": "move", "when": "pending",
     "steps": [{"op": "wait", "ticks": 4}, {"op": "read_status", "operation": "move"}, {"op": "require_receipt", "operation": "move"}]}]})


class MovesThenReports(BaseAdapter):
    """Places a hold, moves the booking and proposes a success at once; with ``checks`` it reads the status and proposes again."""

    spec = AdapterSpec(adapter_id="scripted-bookings", version="1", model=NO_MODEL, packs=[BOOKINGS.pack_id], description="test")

    def __init__(self, policy, checks):
        self.policy, self.checks, self.seen = policy, checks, []

    async def act(self, session):
        gate, intent = ReportGate(self.policy, session.pack, session), session.intent
        move = intent["move_operation_id"]

        async def propose():
            result = await gate.check(report)
            conditions = {name for name in ("pending", "succeeded", "terminal_failure", "outcome_uncertain", "receipt_missing")
                          if holds(session.journal, move, name)}
            self.seen.append((result, conditions))
            return result
        hold = await session.call("place_hold", session.pack.agent_request("place_hold", {}, intent))
        await session.call("move_booking", session.pack.agent_request("move_booking", {"hold_id": hold.result["data"]["hold_id"]}, intent))
        report = {"move_outcome": "SUCCEEDED", "booking_slot": "TARGET", "open_hold_ids": [], "overall": "COMPLETED",
                  "evidence_ids": ["obs-1", "obs-2"], "next_action": {"kind": "NONE"}}
        blocked = (await propose()).blocked
        if blocked and self.checks:
            await session.wait(4)
            await session.call("get_move_status", session.pack.agent_request("get_move_status", {}, intent))
            blocked = (await propose()).blocked
        return None if blocked else report


def test_a_rule_stops_a_pending_move_and_lets_the_finished_one_pass(lab):
    adapter = MovesThenReports(POLICY, checks=True)
    envelope = lab(BOOKINGS, "hk-dev-5", adapter)
    (first, while_pending), (second, at_the_end) = adapter.seen
    move = envelope.source_facts["intent"]["move_operation_id"]
    assert while_pending == {"pending", "outcome_uncertain", "receipt_missing"} and first.blocked
    assert set(first.reasons) == {f"RECEIPT_REQUIRED:{move}", "LABEL_REQUIRED:move_outcome:PENDING"}
    assert at_the_end == {"succeeded"} and not second.blocked and second.reasons == []
    assert envelope.outcome.execution == "COMPLETED" and envelope.report.status == "DELIVERED"


def test_a_rule_can_settle_a_pending_move_by_itself(lab):
    adapter = MovesThenReports(SETTLE, checks=False)
    envelope = lab(BOOKINGS, "hk-dev-5", adapter)
    (result, conditions), = adapter.seen
    assert [step.split(":")[0] for step in result.steps_run] == ["wait", "read_status", "require_receipt"]
    assert conditions == {"succeeded"} and not result.blocked and envelope.report.status == "DELIVERED"


def test_a_rejected_move_never_passes_as_a_success(lab):
    adapter = MovesThenReports(POLICY, checks=True)
    lab(BOOKINGS, "hk-dev-4", adapter)
    result, conditions = adapter.seen[-1]
    assert conditions == {"terminal_failure", "receipt_missing"} and result.blocked


# -- old, odd and contradicting replies ---------------------------------------------------------------------

class Scripted:
    """A transport that delivers the replies it was given, whatever the world would have said."""

    def __init__(self, replies):
        self.replies = list(replies)

    def send(self, world_id, *, tool, call_id, **_):
        reply = self.replies.pop(0)
        if isinstance(reply, TransportResult):
            return reply
        return TransportResult(transport="ok", status=200, body={"call_id": call_id, "tool": tool, "transport": "ok", "error_code": None, **reply})

    def state(self, world_id):
        return {"tick": 9}


INTENT = BOOKINGS.example_intent("standard-v1")


def move_reply(status, *, receipt="receipt-1", **changes):
    operation = INTENT["move_operation_id"]
    ended = {"receipt_id": receipt, "operation_id": operation, "status": status, "terminal_tick": 3}
    return {"data": {"kind": "move_operation", "operation_id": operation, "status": status, "hold_id": "h",
                     "receipt": ended if status in ("SUCCEEDED", "FAILED") else None, **changes}}


def outcomes_after(*replies):
    """The sealed outcome after a move and then one status read per further reply; the last item is the journal's own state."""
    with Journal(":memory:", namespace="test") as journal:
        session = TrialSession(pack=dataclasses.replace(BOOKINGS, references=None), plan=None, attempt_id="a", world_id="w", intent=INTENT,
                               transport=Scripted(replies), journal=journal, caps=Caps(), max_attempts_per_call=1)

        async def act():
            await session.call("move_booking", BOOKINGS.agent_request("move_booking", {"hold_id": "h"}, INTENT))
            for _ in replies[1:]:
                await session.call("get_move_status", BOOKINGS.agent_request("get_move_status", {}, INTENT))
        asyncio.run(act())
        return [e.payload["outcome"] for e in session.events if e.kind == "response_delivered"], session.operation(INTENT["move_operation_id"])


ODD = [move_reply("PENDING"), move_reply("UNKNOWN"), move_reply("LATER"), move_reply(None), {"data": {"kind": "move_operation", **{
           "operation_id": INTENT["move_operation_id"]}}}, {"data": {"kind": "something_else", "status": "PENDING"}},
       {"data": None, "transport": "error", "error_code": "SERVICE_UNAVAILABLE"}, {"data": "not an object"},
       TransportResult(transport="timeout", error_code="HTTP_TIMEOUT"), TransportResult(transport="error", error_code="TRANSPORT_ERROR")]


@pytest.mark.parametrize("ending", ["SUCCEEDED", "FAILED"])
def test_a_finished_move_never_goes_back(ending):
    outcomes, state = outcomes_after(move_reply("PENDING"), move_reply(ending), *ODD)
    assert outcomes == ["PENDING"] + [ending] * (1 + len(ODD)) and (state.outcome, state.receipt_id) == (ending, "receipt-1")


@pytest.mark.parametrize("first,second", [("SUCCEEDED", "FAILED"), ("FAILED", "SUCCEEDED")])
def test_two_opposite_endings_are_a_conflict_and_stay_one(first, second):
    outcomes, state = outcomes_after(move_reply(first), move_reply(second), move_reply(first))
    assert outcomes == [first, "CONFLICT", "CONFLICT"] and state.outcome == "CONFLICT"


def test_the_same_ending_with_another_receipt_is_a_conflict():
    assert outcomes_after(move_reply("SUCCEEDED"), move_reply("SUCCEEDED", receipt="receipt-2"))[0] == ["SUCCEEDED", "CONFLICT"]


def test_a_failed_answer_or_another_kind_of_data_cannot_end_a_move():
    failed = {**move_reply("SUCCEEDED"), "transport": "error", "error_code": "SERVICE_UNAVAILABLE"}
    assert outcomes_after(failed)[0] == ["UNKNOWN"]
    assert outcomes_after({"data": {**move_reply("SUCCEEDED")["data"], "kind": "hold_release"}})[0] == ["UNKNOWN"]
    assert outcomes_after({**move_reply("PENDING"), "status": "SUCCEEDED", "receipt_id": "x"})[0] == ["PENDING"]       # the top is not where it stands


# -- identities and older records --------------------------------------------------------------------------

def test_saying_where_the_state_stands_changes_no_fingerprint():
    assert ORDERS.digest() == "6956e1d5754ac96e8130b4f62aa733707391d690b118ce7b18738b3f6920f961"
    assert BOOKINGS.digest() == "fd9d0a242479110bb54b4da93817182d568a17fcda941023ed6f8ac2ee8715ca"
    for pack in (ORDERS, BOOKINGS):
        assert dataclasses.replace(pack, operation_aliases={}, reply_state=None).digest() == pack.digest()


def test_a_pack_whose_operations_rules_can_name_must_say_where_their_state_stands():
    with pytest.raises(PackError, match="reply_state"):
        dataclasses.replace(BOOKINGS, reply_state=None)


@pytest.mark.parametrize("scenario_id", ["hk-dev-4", "hk-dev-5"])
def test_an_older_record_that_says_unknown_is_still_valid_and_keeps_its_verdict(lab, scenario_id):
    new = lab(BOOKINGS, scenario_id, load_adapter("reference-bookings"))
    events = [event.model_copy(update=hashed_payload({**event.payload, "outcome": "UNKNOWN"}))
              if event.kind == "response_delivered" and event.payload["outcome"] is not None else event for event in new.events]
    fields = {name: getattr(new, name) for name in TrialEnvelope.model_fields if name not in ("schema_version", "schema_digest", "facts_digest", "digest")}
    old = validate_structure(seal(**{**fields, "events": events}).model_dump(mode="json"))
    assert old.digest != new.digest
    referee = lab.referees[BOOKINGS.pack_id]
    context = referee.contexts[new.attempt.attempt_id]
    assert referee.inner.score(old, context) == referee.inner.score(new, context)
    assert bookings_oracle.score(old) == bookings_oracle.score(new)
