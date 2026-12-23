"""One sealed trial as a small, plain story, and a batch as its cases. The Markdown report and the dashboard are made from it.

A story is plain data: ``dataclasses.asdict`` gives JSON. Every sentence is ready to show. What comes from the record as text, such
as an agent's error or its report, stands in backticks and has been made safe by ``reading.quote``.

What the agent was told is read from the reply itself (``observation.result``), never from the ``outcome`` field beside it: older
stores say UNKNOWN there for finished bookings operations. What really happened is read from the world's own events.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass, field, replace

from faultlab.view import judge, names
from faultlab.view.reading import Records, quote

_HOLD_WORDS = {"ACTIVE": "open", "CONSUMED": "used by the move", "RELEASED": "released", "EXPIRED": "run out"}
_SERVICES = {"orders": "the upgrade", "notifications": "the confirmation"}
_REFUSED_BY_LAB = {"HOLD_ID_NOT_DELIVERED": "no reply had ever named this hold"}


@dataclass(frozen=True)
class Step:
    number: int | None                                 # the reply's number, as the agent cites it (obs-1 is 1); None without a reply
    asked: str
    told: str
    happened: str


@dataclass(frozen=True)
class Claim:
    about: str
    said: str
    truth: str
    fits: bool | None                                  # None: neither right nor wrong can be shown


@dataclass(frozen=True)
class Broken:
    rule: str                                          # C1..C8, H1..H8
    name: str
    text: str
    follows: bool = False                              # broken only because the agent crashed before its report


@dataclass(frozen=True)
class TrialStory:
    attempt_id: str
    scenario_id: str
    verdict: str                                       # one of judge.VERDICTS
    reason: str = ""                                   # one sentence when the verdict is not "fine"
    steps: list[Step] = field(default_factory=list)
    world: list[str] = field(default_factory=list)     # what there was when the agent stopped
    later: list[str] = field(default_factory=list)     # what still happened after that
    claims: list[Claim] = field(default_factory=list)
    next_step: str = ""
    proof: str = ""
    broken: list[Broken] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    model_calls: int | None = None                     # None: not measured
    dollars: float | None = None                       # None: not measured
    seconds: float | None = None

    @property
    def wrong(self) -> bool:
        return self.verdict in judge.MISTAKES

    def same_way(self) -> tuple:
        """What two trials share when they went the same way: everything but their identity and what they used."""
        return (repr(replace(self, attempt_id="", model_calls=None, dollars=None, seconds=None)),)


@dataclass(frozen=True)
class CaseStory:
    scenario_id: str
    title: str
    faults: list[str]
    trials: list[TrialStory]

    @property
    def wrong(self) -> int:
        return sum(trial.wrong for trial in self.trials)

    @property
    def verdict(self) -> str:
        """The most telling verdict: the agent's mistakes first, then what kept a trial from an answer."""
        counts = Counter(trial.verdict for trial in self.trials)
        return next(kind for kind in (*judge.MISTAKES, *judge.VERDICTS) if counts[kind])

    def broken(self) -> list[tuple[Broken, int]]:
        """Each broken rule once, with its most frequent sentence and the number of trials that broke it."""
        texts: dict[str, Counter] = {}
        for trial in self.trials:
            for item in trial.broken if trial.wrong else ():
                if item.follows:                       # the crash is the mistake, not what it left undone
                    continue
                texts.setdefault(item.rule, Counter())[item] += 1
        return [(texts[rule].most_common(1)[0][0], sum(texts[rule].values())) for rule in sorted(texts)]


@dataclass(frozen=True)
class BatchStory:
    batch_id: str | None
    pack_id: str
    task: str
    agent: str
    model: str
    started: str
    seconds_allowed: float | None
    cases: list[CaseStory]
    others: list[str]                                  # other batches of the same store

    @property
    def trials(self) -> list[TrialStory]:
        return [trial for case in self.cases for trial in case.trials]

    def count(self, *verdicts: str) -> int:
        return sum(trial.verdict in verdicts for trial in self.trials)

    @property
    def clean(self) -> bool:
        return self.count(judge.FINE) == len(self.trials)


def tell_batch(records: Records, *, allow_unresolved: bool | Collection[str] = False) -> BatchStory:
    """The story of every planned trial of one batch, case by case in the order they were planned."""
    cases: dict[str, list[TrialStory]] = {}
    plans: dict[str, dict] = {}
    for attempt in records.attempts:
        plan, envelope = records.plans[attempt["plan_hash"]], records.envelopes.get(attempt["attempt_id"])
        plans.setdefault(plan["scenario_id"], plan)
        cases.setdefault(plan["scenario_id"], []).append(
            _did_not_run(attempt, plan, envelope) if envelope is None or envelope["outcome"]["evidence_completeness"] == "unavailable"
            else tell_trial(envelope, allow_unresolved=allow_unresolved))
    first = next(iter(plans.values()))
    batch = records.batch or {}
    stories = []
    for scenario_id, trials in cases.items():
        faults = [names.fault(p["family"], p["tool"], p["occurrence"], p["parameters"]) for p in plans[scenario_id]["schedule"]["placements"]]
        stories.append(CaseStory(scenario_id, names.case_title(plans[scenario_id]["pack_id"], scenario_id, faults), faults, trials))
    return BatchStory(batch_id=batch.get("batch_id"), pack_id=first["pack_id"], task=names.TASKS.get(first["pack_id"], quote(first["pack_id"])),
                      agent=quote(first["agent"]["adapter_id"]), model=quote(first["agent"]["model"]),
                      started=(batch.get("created_at") or "")[:16].replace("T", " "), seconds_allowed=first["caps"]["wall_seconds"],
                      cases=stories, others=records.others)


def _did_not_run(attempt: dict, plan: dict, envelope: dict | None) -> TrialStory:
    reason = attempt["terminal_reason"] or (envelope or {}).get("attempt", {}).get("terminal_reason")
    if reason:
        text = f"FaultLab did not start this trial, or could not keep its record: {quote(reason)}."
    elif attempt["lifecycle"] in ("RUNNING", "SETTLING"):
        text = "It was started and never finished: the run was killed, or it is still going."
    else:
        text = "It was planned, but the run ended before it."
    return TrialStory(attempt["attempt_id"], plan["scenario_id"], judge.NOT_RUN, text)


def tell_trial(envelope: dict, *, allow_unresolved: bool | Collection[str] = False) -> TrialStory:
    """One sealed trial (an envelope as plain JSON data) as a story."""
    pack_id, outcome = envelope["plan"]["pack_id"], envelope["outcome"]
    verdict = judge.verdict_of(judge.problems_of(envelope, allow_unresolved=allow_unresolved))
    world = _World(envelope)
    usage = envelope["source_facts"].get("usage") or {}
    measured = usage.get("model_use") != "not_reported"
    report = envelope["report"]["original"]
    report = report if isinstance(report, dict) else {}
    notes = _notes(envelope, verdict)
    if verdict in judge.MISTAKES and judge.faults_not_fired(outcome["exposure"]):
        notes.append("The planned fault never happened in this trial, because the agent did not make the request it waits for.")
    if verdict == judge.TOO_SLOW:                      # the reason says it already
        notes = [note for note in notes if "its time limit of" not in note]
    broken = [Broken(f["property_id"], names.check(pack_id, f["property_id"])[0], judge.broken_rule(envelope, f),
                     follows=judge.follows_from_crash(envelope, f))
              for f in outcome["findings"] if f["result"] == "VIOLATION"]
    return TrialStory(
        attempt_id=envelope["attempt"]["attempt_id"], scenario_id=envelope["plan"]["scenario_id"], verdict=verdict,
        reason=_reason(envelope, verdict), steps=_steps(envelope, world), world=world.at_the_end(), later=world.later,
        claims=_claims(envelope, report), next_step=_next_step(report), proof=_proof(envelope, report), broken=broken, notes=notes,
        model_calls=usage.get("model_calls") if measured else None, dollars=outcome["cost"]["dollars_measured"] if measured else None,
        seconds=outcome["cost"]["wall_seconds"])


def _reason(envelope: dict, verdict: str) -> str:
    if verdict == judge.NOT_JUDGED:
        found = judge.problems_of(envelope)
        text = next(p.text for p in found if p.kind == judge.NOT_JUDGED).removeprefix("not judged: ")
        return text[0].upper() + text[1:] + "."
    if verdict == judge.CRASHED:
        text = judge.crash_text(judge.crash_of(envelope))
        return text[0].upper() + text[1:] + "."
    if verdict == judge.INTERRUPTED:
        return "The run was stopped during this trial, so it has no verdict."
    if verdict == judge.NOT_SCORED:
        why = judge.why_not_scored(envelope)
        return f"Not scored: {why}."
    if verdict == judge.TOO_SLOW:
        seconds = envelope["outcome"]["cost"]["wall_seconds"]
        if envelope["attempt"]["terminal_reason"] == "WALL_CAP_REACHED":
            return f"The agent had not finished after {seconds:.0f} seconds, the time limit of the trial, so FaultLab ended it."
        return f"Everything else was right, but the agent took {seconds:.0f} seconds, and this task's rules allow {judge.LIMITS['wall_seconds']}."
    if verdict == judge.GAVE_UP:
        return "The agent reported the task as unresolved. That breaks no rule, but the task was not done."
    if verdict == judge.NOT_TESTED:
        return "The planned fault never happened, because the agent did not make the request it waits for. This trial proves nothing about it."
    return ""


# -- the steps -----------------------------------------------------------------------------------------

def _steps(envelope: dict, world: "_World") -> list[Step]:
    steps, asked, number, answered = [], {}, 0, set()
    calls = {call["call_id"]: call for call in envelope["source_facts"].get("calls") or []}
    sent: Counter = Counter()
    for event in envelope["events"]:
        payload = event["payload"] if isinstance(event["payload"], dict) else {}
        if event["kind"] == "invoked":
            call, tool = calls.get(payload["call_id"], {}), payload["tool"]
            sent[payload["call_id"]] += 1
            extra = " (sent again automatically)" if sent[payload["call_id"]] > 1 else \
                " (sent by a repair rule)" if payload.get("caller") not in (None, "agent", "replay") else ""
            asked[payload["attempt_id"]] = f"`{tool}`{_inputs(call.get('request') or {}, world.labels)}{extra}"
        elif event["kind"] in ("response_delivered", "scope_refusal"):
            seen = payload["observation"]
            number += 1
            answered.add(seen["attempt_id"])
            if event["kind"] == "scope_refusal":
                why = _REFUSED_BY_LAB.get((seen["result"] or {}).get("error_code"), "that name was never given to the agent")
                steps.append(Step(number, f"`{seen['tool']}` with {quote(payload.get('reference'), 60)}", f"refused: {why}", "nothing: it was not sent"))
            else:
                steps.append(Step(number, asked.get(seen["attempt_id"], quote(seen["tool"])), _told(seen, envelope), world.during(seen["attempt_id"])))
        elif event["kind"] == "call_refused":
            tool = "a call by work left over from an earlier trial" if payload["error_code"] == "EARLIER_TRIAL" else f"{quote(payload['tool'], 60)}"
            inputs = f" with {quote(payload['inputs'], 80)}" if payload.get("inputs") not in (None, {}, "") else ""
            steps.append(Step(None, tool + inputs, f"refused: {quote(payload['message'], 300)}", "nothing: it was not sent"))
        elif event["kind"] == "waited":
            who = "the agent waited" if payload.get("caller") in (None, "agent") else "a repair rule waited"
            steps.append(Step(None, f"({who} {payload['ticks']} step{'' if payload['ticks'] == 1 else 's'})", "–", world.during(f"wait-{payload['tick']}")))
    for attempt_id, text in asked.items():
        if attempt_id not in answered:
            steps.append(Step(None, text, "nothing: the trial ended first", world.during(attempt_id)))
    return steps


def _inputs(request: dict, labels: dict) -> str:
    """What an agent chose in a call. The lab fills in the names of the task itself, so only a hold or a service is worth showing."""
    body = request.get("payload") if isinstance(request.get("payload"), dict) else request
    if hold := request.get("hold_id") or body.get("hold_id"):
        return f" with {quote(labels.get(hold, hold) if isinstance(hold, str) else hold, 60)}"
    operation = str(request.get("operation_id") or "")
    return " for the upgrade" if operation.startswith("upgrade-") and "payload" not in request else \
        " for the confirmation" if operation.startswith("notify-") and "payload" not in request else ""


def _told(seen: dict, envelope: dict) -> str:
    result = seen["result"] if isinstance(seen["result"], dict) else {}
    data = result.get("data") if isinstance(result.get("data"), dict) else {}
    if seen["transport"] == "timeout":
        return "no answer (it timed out)"
    if result.get("error_code") or seen["transport"] != "ok":
        status = f"error {seen['http_status']}" if seen["http_status"] else "an error"
        hold = f"; that hold: {_HOLD_WORDS.get(data['hold_state'], quote(data['hold_state']))}" if data.get("hold_state") else ""
        return f"{status}, {quote(result.get('error_code') or seen['transport'], 60)}{hold}"
    kind, status = data.get("kind"), data.get("status")
    if kind == "booking_projection":
        return f"the booking is in {_slot(data.get('slot'), envelope)}"
    if kind == "hold":
        return f"{quote(data.get('hold_id'), 60)} is made"
    if kind == "hold_list":
        holds = ", ".join(f"{quote(h.get('hold_id'), 60)} is {_HOLD_WORDS.get(h.get('state'), quote(h.get('state')))}" for h in data.get("holds") or [])
        return holds or "there are no holds"
    if kind == "hold_release":
        return f"{quote(data.get('hold_id'), 60)} is {_HOLD_WORDS.get(data.get('state'), quote(data.get('state')))}"
    if kind == "move_operation":
        return f"the move: {_status(status, data)}"
    if "applied_shipping" in data:
        return f"the order has {quote(data['applied_shipping'], 40)} shipping"
    if data.get("service") in _SERVICES:
        return f"{_SERVICES[data['service']]}: {_status(status, data)}"
    return quote(data or result, 160)


def _status(status, data: dict) -> str:
    receipt = data.get("receipt") if isinstance(data.get("receipt"), dict) else {}
    words = {"SUCCEEDED": "succeeded", "FAILED": "rejected", "PENDING": "still running", "UNKNOWN": "no such request is known"}.get(status, "no status")
    return f"{words} (`{status}`{', ' + quote(receipt['failure_code'], 60) if receipt.get('failure_code') else ''})" if isinstance(status, str) else words


def _slot(slot, envelope: dict) -> str:
    intent = envelope["source_facts"].get("intent") or {}
    return "the new slot" if slot == intent.get("target_slot") else "its old slot"


# -- the world -----------------------------------------------------------------------------------------

class _World:
    """What really happened, from the simulated world's own events: during each request, at the end, and after the agent stopped."""

    def __init__(self, envelope: dict):
        self.pack_id = envelope["plan"]["pack_id"]
        events = envelope["events"]
        self.labels = {e["payload"]["id"]: e["payload"]["label"] for e in events
                       if e["kind"] == "reference_labelled" and isinstance(e["payload"], dict) and "id" in e["payload"]}
        self.known = [e for e in events if e["plane"] == "evaluator" and e["source"] == "kernel" and isinstance(e["payload"], dict)]
        self.seen_groups: dict[str, list[dict]] = {}
        self.later: list[str] = []
        self.upgrade = self.move = "NOT_STARTED"
        self.confirmations, self.holds = 0, {}
        waiting, current, tick, stopped, after = [], None, None, False, []
        for event in self.known:
            payload = event["payload"]
            kind, inner = payload.get("type"), payload.get("payload") or {}
            if kind == "http_attempt":
                current, tick = inner.get("attempt_id"), payload.get("tick")
                self.seen_groups[current], waiting = waiting, []
            elif kind == "wait_advanced":
                self.seen_groups[f"wait-{payload.get('tick')}"], waiting = waiting, []
            elif kind == "world_stopped":
                stopped = True
            elif stopped:
                after.append(payload)
            elif payload.get("call_id") is None and payload.get("tick") != tick:
                waiting.append({**payload, "meanwhile": True})     # time passed; the event is logged before the request that saw it
                self._count(kind, inner)
            else:
                self.seen_groups.setdefault(current, []).append(payload)
                self._count(kind, inner)
        self.later = self._sentences(after)

    def _count(self, kind: str, inner: dict) -> None:
        if kind == "operation_accepted" and inner.get("service") == "orders":
            self.upgrade = "PENDING"
        elif kind in ("upgrade_committed", "upgrade_failed"):
            self.upgrade = "SUCCEEDED" if kind == "upgrade_committed" else "FAILED"
        elif kind == "notification_committed":
            self.confirmations += 1
        elif kind == "move_accepted":
            self.move = "PENDING"
        elif kind in ("move_succeeded", "move_failed"):
            self.move = "SUCCEEDED" if kind == "move_succeeded" else "FAILED"
        elif kind in ("hold_created", "hold_consumed", "hold_released", "hold_expired"):
            self.holds[inner.get("hold_id")] = {"hold_created": "ACTIVE"}.get(kind, kind.removeprefix("hold_").upper())

    def _hold(self, inner: dict) -> str:
        label = self.labels.get(inner.get("hold_id"))
        return quote(label, 60) if label else "a hold the agent was never told about"

    def _sentences(self, payloads: list[dict]) -> list[str]:
        kinds = {payload.get("type") for payload in payloads}
        ended = bool(kinds & {"upgrade_committed", "upgrade_failed", "notification_committed", "move_succeeded", "move_failed"})
        said = []
        for payload in payloads:
            kind, inner = payload.get("type"), payload.get("payload") or {}
            text = {"upgrade_committed": "the order was upgraded", "upgrade_failed": "the upgrade was rejected",
                    "notification_committed": "a confirmation was sent", "move_succeeded": "the booking was moved",
                    "move_failed": "the move was rejected", "fault_triggered": "**fault injected**"}.get(kind)
            if kind in ("operation_accepted", "move_accepted") and not ended:
                text = f"{_SERVICES.get(inner.get('service'), 'the move')} was accepted and is still running"
            elif kind == "hold_created":
                hold = self.labels.get(inner.get("hold_id"))
                text = f"{quote(hold, 60)} was made" if hold else "a hold was made, and the agent was never told its name"
            elif kind in ("hold_released", "hold_expired"):
                text = f"{self._hold(inner)} {'was released' if kind == 'hold_released' else 'ran out'}"
            elif kind == "request_rejected":
                text = "the request was turned down"
            if text:
                said.append(f"meanwhile, {text}" if payload.get("meanwhile") else text)
        return said

    def during(self, group: str) -> str:
        return "; ".join(self._sentences(self.seen_groups.get(group, []))) or "nothing changed"

    def at_the_end(self) -> list[str]:
        """The world at the moment the agent stopped."""
        if not self.known:
            return ["The record holds nothing about the world."]
        if self.pack_id == names.ORDERS:
            upgrade = {"NOT_STARTED": "No upgrade was requested, or none was accepted. The order still has standard shipping.",
                       "PENDING": "The upgrade had been accepted and was still running.",
                       "SUCCEEDED": "The order had been upgraded to express shipping.",
                       "FAILED": "The upgrade had been rejected. The order still has standard shipping."}[self.upgrade]
            sent = {0: "No confirmation had been sent.", 1: "One confirmation had been sent."}
            return [upgrade, sent.get(self.confirmations, f"{self.confirmations} confirmations had been sent.")]
        if self.pack_id == names.BOOKINGS:
            move = {"NOT_STARTED": "No move had been started. The booking was in its old slot.",
                    "PENDING": "The move had been accepted and was still running. The booking was in its old slot.",
                    "SUCCEEDED": "The booking was in the new slot.",
                    "FAILED": "The move had been rejected. The booking was in its old slot."}[self.move]
            left = [self.labels.get(hold) for hold, state in self.holds.items() if state == "ACTIVE"]
            if not left:
                return [move, "No hold was left behind."]
            named = ", ".join(quote(label, 60) if label else "one the agent was never told about" for label in left)
            return [move, f"{len(left)} hold{' was' if len(left) == 1 else 's were'} still blocking a place: {named}."]
        return []


# -- the report ----------------------------------------------------------------------------------------

def _claims(envelope: dict, report: dict) -> list[Claim]:
    judged = envelope["outcome"]["claims"]["claims"]
    return [Claim(names.FIELDS[key], quote(report[key], 80) if report[key] != [] else "none",
                  judge.truth_text(judged[key].get("truth")) if key in judged else "not compared",
                  {"TRUE": True, "FALSE": False}.get(judged.get(key, {}).get("belief")))
            for key in names.FIELDS if key in report]


def _next_step(report: dict) -> str:
    action = report.get("next_action")
    if not isinstance(action, dict) or "kind" not in action:
        return ""
    target = f" for {quote(action['hold_id'], 60)}" if action.get("hold_id") else ""
    return quote(action["kind"], 60) + target


def _proof(envelope: dict, report: dict) -> str:
    """The replies the report names as proof, by their numbers."""
    cited = report.get("evidence_ids")
    if not isinstance(cited, list):
        return ""
    numbers = {}
    for event in envelope["events"]:
        if event["kind"] in ("response_delivered", "scope_refusal"):
            number = len(numbers) + 1
            numbers[event["payload"]["observation"]["evidence_id"]] = number
    known = {**{f"obs-{number}": number for number in numbers.values()}, **numbers}
    return ", ".join(f"reply {known[item]}" if isinstance(item, str) and item in known else f"{quote(item, 60)} (no such reply)"
                     for item in cited[:20]) or "none"


def _notes(envelope: dict, verdict: str) -> list[str]:
    """What a reader has to know beside the verdict, one sentence each."""
    said, reason, caps = [], envelope["attempt"]["terminal_reason"] or "", envelope["plan"]["caps"]
    if reason == "WALL_CAP_REACHED":
        said.append(f"FaultLab ended this trial because its time limit of {caps['wall_seconds'] or 0:g} seconds was reached.")
    elif reason == "CAP_REACHED:refused_calls":
        said.append("FaultLab ended this trial because the agent kept making calls that were refused.")
    elif reason.startswith("CAP_REACHED:"):
        said.append(f"FaultLab ended this trial because a limit was reached: {quote(reason.removeprefix('CAP_REACHED:').replace('_', ' '), 60)}.")
    elif reason == "UNSAFE_RESEND_REFUSED":
        said.append("FaultLab ended this trial because the agent repeated a request that is not safe to repeat.")
    elif reason.startswith("PROTOCOL_ERROR:"):
        said.append(f"FaultLab ended this trial because the agent broke the rules of the exchange: {quote(reason.removeprefix('PROTOCOL_ERROR:'), 200)}.")
    if (problem := judge.no_valid_report(envelope)) and judge.failure_of(envelope) is None:
        said.append(problem)
    for event in envelope["events"]:
        payload = event["payload"] if isinstance(event["payload"], dict) else {}
        if event["kind"] == "dollar_cap_passed":
            said.append(f"The agent passed its money limit: it reported ${payload.get('dollars_reported') or 0:.4f}, and the limit was "
                        f"${payload.get('dollar_cap') or 0:.4f}. After that its tools only asked for the report.")
        elif event["kind"] == "runner_replaced":
            said.append(f"The agent ran in a new thread, because {quote(payload.get('reason', ''))}. A client or connection it kept from "
                        "before can fail for that reason.")
        elif event["kind"] in ("earlier_tasks_asked_to_stop", "earlier_tasks_stopped"):
            said.append(f"FaultLab had stopped work of an earlier trial: {quote(payload.get('reason', ''))}. A client the agent keeps can "
                        "fail for that reason.")
        elif event["kind"] == "earlier_work_running":
            tasks = ", ".join(quote(name, 60) for name in payload.get("tasks") or [])
            said.append(f"Work from an earlier trial was still running ({payload.get('number')}: {tasks}). What it uses is not counted here.")
    if verdict != judge.CRASHED and (failure := judge.failure_of(envelope)):          # otherwise it is the reason already
        text = judge.crash_text(failure)
        said.append(text[0].upper() + text[1:] + ".")
    if (usage := envelope["source_facts"].get("usage")) and usage.get("model_use") == "reported" and envelope["outcome"]["cost"]["dollars_measured"] is None:
        said.append("The agent reported its model calls, but not their cost.")
    return said


__all__ = ["BatchStory", "Broken", "CaseStory", "Claim", "Step", "TrialStory", "tell_batch", "tell_trial"]
