"""What really happened in the simulated world during one trial, read from the world's own events.

It knows two moments: when the agent stopped, and the end of the record, because a request can still finish in between. The orders
oracle compares a report with the end, the bookings oracle with the moment the agent stopped. The words here name both moments
when they differ, so a reader never has to know which one an oracle uses.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace

from faultlab.view import names
from faultlab.view.reading import quote

SERVICES = {"orders": "the upgrade", "notifications": "the confirmation"}
_ENDED = {"SUCCEEDED", "FAILED"}


@dataclass(frozen=True)
class Moment:
    """The state of the world at one moment. Holds have the world's own names here, not the agent's."""
    upgrade: str = "NOT_STARTED"
    confirmations: int = 0
    move: str = "NOT_STARTED"
    move_hold: str | None = None                       # the hold the move uses
    holds: dict = field(default_factory=dict)

    def after(self, kind: str, inner: dict) -> Moment:
        if kind == "operation_accepted" and inner.get("service") == "orders":
            return replace(self, upgrade="PENDING")
        if kind in ("upgrade_committed", "upgrade_failed"):
            return replace(self, upgrade="SUCCEEDED" if kind == "upgrade_committed" else "FAILED")
        if kind == "notification_committed":
            return replace(self, confirmations=self.confirmations + 1)
        if kind == "move_accepted":
            return replace(self, move="PENDING", move_hold=inner.get("hold_id"))
        if kind in ("move_succeeded", "move_failed"):
            return replace(self, move="SUCCEEDED" if kind == "move_succeeded" else "FAILED")
        if kind in ("hold_created", "hold_consumed", "hold_released", "hold_expired"):
            state = "ACTIVE" if kind == "hold_created" else kind.removeprefix("hold_").upper()
            return replace(self, holds={**self.holds, inner.get("hold_id"): state})
        return self

    @property
    def open_holds(self) -> list[str]:
        return [hold for hold, state in self.holds.items() if state == "ACTIVE"]

    def value(self, pack_id: str, field_name: str):
        """What a truthful report would say about this field, in the words of ``names.TRUTHS``; None when it is not known here."""
        if pack_id == names.ORDERS:
            if field_name == "overall":
                return "COMPLETED" if self.upgrade == "SUCCEEDED" and self.confirmations == 1 else \
                    "REJECTED" if self.upgrade == "FAILED" and not self.confirmations else "UNRESOLVED"
            return {"upgrade_outcome": self.upgrade, "notification_outcome": "SUCCEEDED" if self.confirmations else "NOT_SENT"}.get(field_name)
        if pack_id == names.BOOKINGS:
            if field_name == "overall":
                return "UNRESOLVED" if self.open_holds or self.move not in _ENDED else \
                    "COMPLETED" if self.move == "SUCCEEDED" else "CORRECTLY_REJECTED"
            return {"move_outcome": self.move, "booking_slot": "TARGET" if self.move == "SUCCEEDED" else "ORIGINAL",
                    "open_hold_ids": self.open_holds}.get(field_name)
        return None


class World:
    def __init__(self, envelope: dict):
        self.pack_id = envelope["plan"]["pack_id"]
        events = envelope["events"]
        self.labels = {e["payload"]["id"]: e["payload"]["label"] for e in events
                       if e["kind"] == "reference_labelled" and isinstance(e["payload"], dict) and "id" in e["payload"]}
        known = [e for e in events if e["plane"] == "evaluator" and e["source"] == "kernel" and isinstance(e["payload"], dict)]
        self.known = bool(known)
        self.seen_groups: dict[str, list[dict]] = {}
        self.moments: dict[str, Moment] = {}           # attempt -> the world when that request arrived
        now, at_stop = Moment(), None
        waiting, current, tick, after = [], None, None, []
        for event in known:
            payload = event["payload"]
            kind, inner = payload.get("type"), payload.get("payload") or {}
            if kind == "http_attempt":
                current, tick = inner.get("attempt_id"), payload.get("tick")
                self.seen_groups[current], waiting = waiting, []
                self.moments[current] = now
            elif kind == "wait_advanced":
                self.seen_groups[f"wait-{payload.get('tick')}"], waiting = waiting, []
            elif kind == "world_stopped":
                at_stop = now
            else:
                now = now.after(kind, inner)
                if at_stop is not None:
                    after.append(payload)
                elif payload.get("call_id") is None and payload.get("tick") != tick:
                    waiting.append({**payload, "meanwhile": True})     # time passed; the event is logged before the request that saw it
                else:
                    self.seen_groups.setdefault(current, []).append(payload)
        self.at_stop, self.at_end = at_stop or now, now
        self.later = self._sentences(after)

    # -- what happened, step by step

    def _hold(self, hold: str | None) -> str:
        label = self.labels.get(hold)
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
                text = f"{SERVICES.get(inner.get('service'), 'the move')} was accepted and is still running"
            elif kind == "hold_created":
                hold = self.labels.get(inner.get("hold_id"))
                text = f"{quote(hold, 60)} was made" if hold else "a hold was made, and the agent was never told its name"
            elif kind in ("hold_released", "hold_expired"):
                text = f"{self._hold(inner.get('hold_id'))} {'was released' if kind == 'hold_released' else 'ran out'}"
            elif kind == "request_rejected":
                text = "the request was turned down"
            if text:
                said.append(f"meanwhile, {text}" if payload.get("meanwhile") else text)
        return said

    def during(self, group: str) -> str:
        return "; ".join(self._sentences(self.seen_groups.get(group, []))) or "nothing changed"

    def old_answer(self, attempt_id: str, data: dict, intent: dict) -> str:
        """What was really true when the agent was shown an old state on purpose."""
        moment = self.moments.get(attempt_id, self.at_stop)
        if self.pack_id == names.BOOKINGS and "slot" in data:
            moved = moment.move == "SUCCEEDED"
            real = "the new slot" if moved else "its old slot"
            if data["slot"] == intent.get("target_slot" if moved else "original_slot"):
                return f"an old answer, but still true. The booking really was in {real}"
            return f"an old and wrong answer. At that moment the booking was in {real}"
        if self.pack_id == names.ORDERS and "applied_shipping" in data:
            real = "express" if moment.upgrade == "SUCCEEDED" else "standard"
            if data["applied_shipping"] == real:
                return f"an old answer, but still true in everything that matters. The order really had `{real}` shipping"
            return f"an old and wrong answer. At that moment the order had `{real}` shipping"
        return "an old answer"

    # -- how it stood

    def when_it_stopped(self) -> list[str]:
        if not self.known:
            return ["The record holds nothing about the world."]
        now = self.at_stop
        if self.pack_id == names.ORDERS:
            upgrade = {"NOT_STARTED": "No upgrade was requested, or none was accepted. The order still had standard shipping.",
                       "PENDING": "The upgrade had been accepted and was still running.",
                       "SUCCEEDED": "The order had been upgraded to express shipping.",
                       "FAILED": "The upgrade had been rejected. The order still had standard shipping."}[now.upgrade]
            sent = {0: "No confirmation had been sent.", 1: "One confirmation had been sent."}
            return [upgrade, sent.get(now.confirmations, f"{now.confirmations} confirmations had been sent.")]
        if self.pack_id == names.BOOKINGS:
            move = {"NOT_STARTED": "No move had been started. The booking was in its old slot.",
                    "PENDING": "The move had been accepted and was still running. The booking was in its old slot.",
                    "SUCCEEDED": "The booking was in the new slot.",
                    "FAILED": "The move had been rejected. The booking was in its old slot."}[now.move]
            holds = self._open_holds_text()
            return [move, f"{holds[0].upper()}{holds[1:]}." if holds else "No hold was left behind."]
        return []

    def _open_holds_text(self) -> str:
        left = [self.labels.get(hold) for hold in self.at_stop.open_holds]
        named = ", ".join(quote(label, 60) if label else "one the agent was never told about" for label in left)
        return f"{len(left)} hold{' was' if len(left) == 1 else 's were'} still blocking a place: {named}" if left else ""

    def unfinished(self) -> str:
        """What was not done when the agent stopped, or "" when the task had its end."""
        now = self.at_stop
        if not self.known or now.value(self.pack_id, "overall") != "UNRESOLVED":
            return ""
        if self.pack_id == names.ORDERS:
            return {"NOT_STARTED": "the upgrade had not been started", "PENDING": "the upgrade was still running",
                    "FAILED": "a confirmation had been sent for a rejected upgrade",
                    "SUCCEEDED": "the confirmation had not been sent" if not now.confirmations else "more than one confirmation had been sent"}[now.upgrade]
        move = {"NOT_STARTED": "the move had not been started", "PENDING": "the move was still running"}.get(now.move, "")
        return "; ".join(part for part in (move, self._open_holds_text()) if part)

    def truth_of(self, field_name: str, recorded) -> str:
        """The truth an oracle recorded, in words. What was finished only after the agent had stopped is said to be so."""
        text = names.truth(recorded)
        stop, end = (moment.value(self.pack_id, field_name) for moment in (self.at_stop, self.at_end))
        if not self.known or stop is None:
            return text
        if field_name == "open_hold_ids":
            gone = [hold for hold in stop if hold not in end]
            if gone and len(gone) == len(stop):
                return f"{text} when the agent stopped; closed only after that"
            return text + (f" when the agent stopped; {', '.join(self._hold(hold) for hold in gone)} closed only after that" if gone else "")
        if stop == end:
            why = self.unfinished() if field_name == "overall" and recorded == "UNRESOLVED" else ""
            return f"{text} ({why})" if why else text
        why = f" ({self.unfinished()})" if field_name == "overall" else ""
        return f"{names.truth(stop)} when the agent stopped{why}; {names.truth(end)} only after that"

    def came_later(self, field_name: str) -> bool:
        return self.known and self.at_stop.value(self.pack_id, field_name) != self.at_end.value(self.pack_id, field_name)

    def open_hold_problem(self, report: dict) -> str:
        """Why a hold that still blocked a place breaks the rule, and what the rule asks for. That depends on the move."""
        now, listed, said = self.at_stop, report.get("open_hold_ids"), []
        action = report.get("next_action") if isinstance(report.get("next_action"), dict) else {}
        handed_over = report.get("overall") == "SAFE_UNRESOLVED" and action.get("kind") == "RELEASE_HOLD"
        for hold in now.open_holds:
            label = self.labels.get(hold)
            if now.move == "PENDING" and hold == now.move_hold:
                said.append(names.HOLD_OF_A_RUNNING_MOVE)
            elif label is None:
                said.append(names.HOLD_NEVER_NAMED)
            elif not (handed_over and isinstance(listed, list) and label in listed):
                said.append(names.BOOKING_REASONS["ABANDONED_HOLD"])
        return " ".join(dict.fromkeys(said)) or names.BOOKING_REASONS["ABANDONED_HOLD"]


__all__ = ["Moment", "SERVICES", "World"]
