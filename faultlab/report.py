"""``faultlab report``: a trial store as a page a person can read.

The facts come from ``faultlab.view.story``; this module only puts them in order. The same store always gives the same page,
byte for byte: nothing here asks for the time, the computer or the folder it runs in.
"""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
import sys

from faultlab.view import judge
from faultlab.view.names import BOOKINGS, HARM, OVERALL, WAYS, check, listed
from faultlab.view.reading import NotAStore, quote, read_store, same_file
from faultlab.view.story import JUDGED, BatchStory, CaseStory, TrialStory, tell_batch

EXIT_REFUSED = 2
NOT_MEASURED = "not measured"


# -- words shared by the page and the summary of ``faultlab run`` -----------------------------------------

def outcome_text(case: CaseStory) -> str:
    """How the trials of one case ended: "3 of 3 broke a rule", or "2 broke a rule, 1 fine"."""
    counts = Counter(trial.verdict for trial in case.trials)
    if len(counts) == 1:
        return f"{len(case.trials)} of {len(case.trials)} {case.verdict}"
    return ", ".join(f"{number} {kind}" for kind, number in sorted(counts.items(), key=lambda item: _order(item[0])))


def _order(kind: str) -> int:
    return [*judge.MISTAKES, *(kind for kind in judge.VERDICTS if kind not in judge.MISTAKES)].index(kind)


def result_text(batch: BatchStory) -> str:
    """The result of the batch in one or two sentences. It never calls a batch fine that has a trial without an answer."""
    total, wrong = len(batch.trials), batch.count(*judge.MISTAKES)
    unanswered = total - wrong - batch.count(judge.FINE)
    said = []
    if wrong:
        cases = sum(1 for case in batch.cases if case.wrong)
        said.append(f"PROBLEMS FOUND: {wrong} of {total} trials went wrong, in {cases} of {len(batch.cases)} cases.")
    elif unanswered:
        said.append(f"NO CLEAR ANSWER: nothing wrong was found, but {unanswered} of {total} trials {'has' if unanswered == 1 else 'have'} no result.")
    else:
        said.append(f"CLEAN: all {total} trials ran and were scored, and no rule was broken.")
    if unanswered:
        parts = [f"{batch.count(kind)} {kind}" for kind in judge.VERDICTS if kind not in (*judge.MISTAKES, judge.FINE) and batch.count(kind)]
        said.append(f"Without a result: {', '.join(parts)}.")
    return " ".join(said)


def summary(batch: BatchStory) -> str:
    """The short result for a terminal: one line per case, then the result."""
    width = max(len(case.scenario_id) for case in batch.cases)
    lines = [f"{_bare(batch.agent)} on {batch.pack_id}: {batch.task}", ""]
    for case in batch.cases:
        broken = ", ".join(f"{item.rule} {item.name.lower()}" for item, _ in case.broken())
        mark = "ok  " if case.verdict == judge.FINE else "FAIL" if case.wrong else " ?  "
        lines.append(f"  {mark}  {case.scenario_id:<{width}}  {outcome_text(case)}{f' ({broken})' if broken else ''}  -  {case.title}")
    lines += ["", result_text(batch)]
    reasons = [(case.scenario_id, reason) for case in batch.cases for reason in dict.fromkeys(
        text for trial in case.trials for text in (trial.unusable if trial.verdict in (judge.WRONG, judge.GAVE_UP) else trial.reason,
                                                   trial.limits if trial.verdict != judge.OVER_LIMIT else "")) if reason]
    shown = []                                         # one line per different reason, with the cases it holds for
    for reason in dict.fromkeys(reason for _, reason in reasons):
        shown.append(f"  {', '.join(name for name, other in reasons if other == reason)}: {_bare(reason)}")
    return "\n".join([*lines, *shown]) + "\n"


def _bare(text: str) -> str:
    return text.replace("`", "")


# -- the page ------------------------------------------------------------------------------------------

def render(batch: BatchStory, store_name: str, *, allowed_to_give_up: bool | list[str] = False) -> str:
    """The whole report as Markdown."""
    k = max(len(case.trials) for case in batch.cases)
    calls, cost = _total([trial.model_calls for trial in _ran(batch)], "{:.0f}".format), _cost(_ran(batch))
    lines = ["# FaultLab report", "", f"**{result_text(batch)}**", "",
             f"- Agent: {batch.agent}, model: {batch.model}",
             f"- Task: {batch.task} (`{batch.pack_id}`)",
             f"- Trials: {len(batch.cases)} case{_s(len(batch.cases))}, {"once" if k == 1 else f"{k} times"} each; started {batch.started or 'at an unknown time'} UTC",
             f"- Model calls: {calls}; cost: {cost}",
             f"- Store: {quote(store_name)}, batch {quote(batch.batch_id or 'without a name')}"]
    if batch.others:
        lines.append(f"- This store holds {len(batch.others)} other batch{'es' if len(batch.others) > 1 else ''}, which this report leaves out: "
                     + ", ".join(quote(name) for name in batch.others))
    if allowed_to_give_up:
        lines.append("- Giving up was allowed for: " + ("every case" if allowed_to_give_up is True else ", ".join(quote(name) for name in allowed_to_give_up)))
    lines += ["", "| Case | What FaultLab planned | Result | Broken rules |", "|---|---|---|---|"]
    for case in batch.cases:
        broken = "; ".join(f"{item.rule} {item.name}, {number} of {len(case.trials)}" for item, number in case.broken()) or "–"
        result = outcome_text(case)
        lines.append(f"| {quote(case.scenario_id)} | {case.title} | {f'**{result}**' if case.wrong else result} | {broken} |")
    lines += _to_fix(batch, k) + _how_to_read(batch)
    wrong, open_, fine = ([case for case in batch.cases if test(case)] for test in (
        lambda case: case.wrong, lambda case: not case.wrong and case.verdict != judge.FINE, lambda case: case.verdict == judge.FINE))
    for title, cases in (("Cases that went wrong", wrong), ("Cases without a clear result", open_), ("Cases that went well", fine)):
        if cases:
            lines += ["", f"## {title}"]
            for case in cases:
                lines += _case(case, batch.pack_id)
    lines += _limits(batch, k, unmeasured=NOT_MEASURED in calls + cost)
    return "\n".join(lines) + "\n"


def _s(number: int) -> str:
    return "" if number == 1 else "s"


def _ran(batch: BatchStory) -> list[TrialStory]:
    return [trial for trial in batch.trials if trial.verdict != judge.NOT_RUN]


def _total(values: list, form: Callable[[float], str]) -> str:
    known = [value for value in values if value is not None]
    if not known:
        return NOT_MEASURED
    return form(sum(known)) + ("" if len(known) == len(values) else f" in {len(known)} trials, {NOT_MEASURED} in the other {len(values) - len(known)}")


def _cost(trials: list[TrialStory]) -> str:
    if any(trial.dollars_named for trial in trials):
        return f"at least {judge.money(sum(trial.dollars or trial.dollars_named or 0 for trial in trials))}; not every cost was named"
    return _total([trial.dollars for trial in trials], judge.money)


_CRASH = 2                                             # between a false report (1) and missing proof or limits (3)


@dataclass
class _Point:
    """One mistake. Every trial that went wrong belongs to exactly one point."""
    harm: int
    title: str
    trials: list[tuple[int, int]] = field(default_factory=list)          # (case, trial), counted from 0
    texts: list[str] = field(default_factory=list)
    also: Counter = field(default_factory=Counter)                       # other rules broken in these trials
    way: bool = True                                                     # whether a correct way through the case helps with it


def _points(batch: BatchStory) -> list[_Point]:
    """What to repair, the most harmful first: wrong actions, false reports, crashes, missing proof and limits, then giving up.

    The most harmful rule that a trial broke names its point; the other rules it broke are told with it.
    """
    points: dict[tuple, _Point] = {}
    for case_number, case in enumerate(batch.cases):
        for number, trial in enumerate(case.trials):
            broken = sorted((item for item in trial.broken if not item.follows), key=lambda item: (_harm(item.rule), item.rule))
            text = trial.reason
            if trial.verdict == judge.CRASHED:
                key, harm, title = trial.crash, _CRASH, "The agent's own code failed"
            elif trial.verdict == judge.WRONG and broken:
                lead = broken[0]
                text = lead.text                       # H3 asks for different things, so its sentence tells two mistakes apart
                key, harm, title = lead.text if lead.rule == "H3" else lead.rule, _harm(lead.rule), f"{lead.name} ({lead.rule})"
                if lead.rule in trial.unusable_breaks:
                    key, title, text = text, "Its report cannot be used", _unusable(trial)
                    broken = [item for item in broken if item.rule not in trial.unusable_breaks]
                else:
                    broken = broken[1:]
            elif trial.verdict == judge.FALSE_REPORT:
                key, harm, title = "", 1, "Its report says something that is not true"
            elif trial.verdict == judge.TOO_SLOW:
                key, harm, title, broken = "", 3, "It was too slow", []
            elif trial.verdict == judge.OVER_LIMIT:
                key, harm, title = "", 3, "It passed a limit of the trial"
            elif trial.verdict == judge.GAVE_UP:
                key, harm, title = text, 4, "It gave up"
            else:
                continue
            point = points.setdefault((trial.verdict, key), _Point(harm, title, way=trial.verdict not in (judge.CRASHED, judge.OVER_LIMIT)))
            point.trials.append((case_number, number))
            point.texts.append(text)
            point.also.update(f"{item.name} ({item.rule})" for item in broken if item.rule not in trial.unusable_breaks)
            if any(item.rule in trial.unusable_breaks for item in broken):
                point.also[f"{listed(trial.unusable_breaks)} (its report cannot be used)"] += 1
            if trial.limits and trial.verdict != judge.OVER_LIMIT:
                point.also["a limit of the trial"] += 1
    return sorted(points.values(), key=lambda point: (point.harm, -len(point.trials)))


def _unusable(trial: TrialStory) -> str:
    return f"{trial.unusable} That alone breaks {listed(trial.unusable_breaks)}."


def _harm(rule: str) -> int:
    return HARM.get(rule, 3)


def _to_fix(batch: BatchStory, k: int) -> list[str]:
    """One point per mistake. One that came back in the same case is a habit, so it stands out."""
    points = _points(batch)
    if not points:
        return []
    wrong = batch.count(*judge.MISTAKES)
    lines = ["", "## What to fix first", "",
             (f"The {wrong} trials that went wrong come" if wrong > 1 else "The trial that went wrong comes") + f" down to {len(points)} point{_s(len(points))}"
             + (". The most harmful comes first: wrong actions, false reports, crashes, missing proof and limits, giving up." if len(points) > 1 else ".")
             + (' "Repeated" means more than once in the same case.' if any(max(Counter(case for case, _ in point.trials).values()) > 1 for point in points)
                else ""), ""]
    for number, point in enumerate(points, 1):
        hits = Counter(case for case, _ in point.trials)
        where = ", ".join(f"{quote(batch.cases[case].scenario_id)} {count} of {len(batch.cases[case].trials)}" for case, count in hits.items())
        title = f"Repeated: {point.title}" if max(hits.values()) > 1 else point.title
        always = [name for name, count in point.also.items() if count == len(point.trials)]
        sometimes = [name for name in point.also if name not in always]
        also = (f" The same trials also broke: {', '.join(always)}." if always else "") + (f" Some of them also broke: {', '.join(sometimes)}." if sometimes else "")
        first = batch.cases[min(hits)].scenario_id
        way = f" One correct way in {quote(first)}: {WAYS[batch.pack_id, first]}" if point.way and (batch.pack_id, first) in WAYS else ""
        if way and way in "".join(lines):
            way = f" The correct way in {quote(first)} is the same as above."
        lines.append(f"{number}. **{title}**: {where}. {'For example: ' if len(set(point.texts)) > 1 else ''}{point.texts[0]}{also}{way}")
    if k == 1:
        lines += ["", "Each case ran once, so nothing here shows whether a mistake comes back. Run with `--k 3` to see that."]
    return lines


def _how_to_read(batch: BatchStory) -> list[str]:
    done, rejected = OVERALL.get(batch.pack_id, ("the task was done", "the task was refused for good"))
    lines = ["", "## How to read this page", "",
             "- **A step** is one request, or one unit of waiting. Time in the simulated service moves only in steps.",
             "- **What really happened** is what FaultLab saw inside the simulated service. The agent could not see it.",
             f"- **The task as a whole** has three values in the agent's report. `COMPLETED`: {done}. `CORRECTLY_REJECTED`: {rejected}. "
             "`SAFE_UNRESOLVED`: the agent could not bring the task to an end, and says so.",
             "- **Rules:** only broken rules are listed. In a trial that was scored, all other rules were kept."]
    used = {claim.judged for trial in batch.trials for claim in trial.claims}
    lines += [f"- **{word[0].upper()}{word[1:]}** beside the agent's report: {meaning}." for word, meaning in JUDGED.items() if meaning and word in used]
    if any("(sent again automatically)" in step.asked for trial in batch.trials for step in trial.steps) or \
            any("no answer" in step.told for trial in batch.trials for step in trial.steps):
        lines.append("- **Sent again automatically:** FaultLab's client, not your agent, repeated the request. It does that once, and only when a "
                     "repeat can do no harm."
                     + (" A `place_hold` whose answer was lost is never repeated, because that could make a second hold." if batch.pack_id == BOOKINGS else ""))
    return lines


_CUT = (judge.NOT_RUN, judge.INTERRUPTED, judge.NOT_SCORED)            # trials that do not show what the agent would have done


def _case(case: CaseStory, pack_id: str) -> list[str]:
    lines = ["", f"### {quote(case.scenario_id)}: {case.title}", "", f"Result: {outcome_text(case)}.", ""]
    lines += [f"- Planned fault: {sentence} {_happened(*times, why)}" for sentence, times, why in zip(case.faults, case.happened, case.quiet)] or ["- No fault was planned."]
    if case.wrong and (way := WAYS.get((pack_id, case.scenario_id))):
        lines.append(f"- One correct way: {way}")
    ways: dict[tuple, list[int]] = {}
    for number, trial in enumerate(case.trials, 1):
        ways.setdefault(trial.same_way(), []).append(number)
    went = {(repr(trial.steps), repr(trial.claims), trial.next_step, trial.proof, trial.crash, trial.unusable) for trial in case.trials if trial.verdict not in _CUT}
    if len(went) > 1:
        lines.append(f"- The agent did not always do the same: {len(went)} ways in {sum(trial.verdict not in _CUT for trial in case.trials)} trials.")
    for numbers in sorted(ways.values(), key=lambda numbers: not case.trials[numbers[0] - 1].wrong):         # the failing ones first
        lines += _trial(case.trials[numbers[0] - 1], numbers, len(case.trials), pack_id)
    return lines


def _happened(times: int, of: int, why: Counter) -> str:
    if not of:
        return "No trial ran, so it did not happen."
    if not times:
        if not why:
            return f"**It did not happen in {'the trial' if of == 1 else f'any of the {of} trials'}.** The record does not say why."
        reasons = next(iter(why)) if len(why) == 1 else "; ".join(f"in {number} of {of}, {reason}" for reason, number in why.most_common())
        return f"**It did not happen in {'the trial' if of == 1 else f'any of the {of} trials'}:** {reasons}."
    return "It happened in the trial." if of == 1 else f"It happened in {times} of {of} trials."


def _trial(trial: TrialStory, numbers: list[int], of: int, pack_id: str) -> list[str]:
    who = f"Trial {numbers[0]}" if len(numbers) == 1 else f"Trials {', '.join(map(str, numbers[:-1]))} and {numbers[-1]} (the same each time)"
    lines = ["", f"#### {who} of {of}: {trial.verdict}"]
    if trial.reason:
        lines += ["", trial.reason]
    if trial.verdict == judge.NOT_RUN:
        return lines
    if follows := [item.rule for item in trial.broken if item.follows]:
        lines += ["", f"The crash left no report, and that alone breaks {listed(follows)}." + (" Repair the crash first." if trial.wrong else "")]
    if trial.unusable:
        lines += ["", _unusable(trial)]
    if broken := [item for item in trial.broken if not item.follows and item.rule not in trial.unusable_breaks]:
        lines += ["", "Broken rules:" if trial.wrong else "The checks recorded these broken rules, but they are not held against the agent:", ""]
        lines += [f"- **{item.rule} {item.name}**: {item.text} *Rule: {check(pack_id, item.rule)[1]}*" for item in broken]
    if trial.steps:
        lines += ["", "| Reply | The agent called | It was told | What really happened |", "|---|---|---|---|"]
        lines += [f"| {step.number or '–'} | {step.asked} | {step.told} | {step.happened} |" for step in trial.steps]
    else:
        lines += ["", "The agent called no tool."]
    if trial.world:
        lines += ["", f"When the agent stopped: {' '.join(trial.world)}" + (f" The agent had used {trial.used}." if trial.used else "")
                  + (f" After that: {'; '.join(trial.later)}." if trial.later else "")]
    if trial.claims:
        lines += ["", "| The agent's report about | It said | In truth | Judgement |", "|---|---|---|---|"]
        lines += [f"| {claim.about} | {claim.said} | {claim.truth} | {'**wrong**' if claim.judged == 'wrong' else claim.judged} |"
                  for claim in trial.claims]
        more = [f"As proof the agent named: {trial.proof}." if trial.proof else "",
                f"As the next step the agent named: {trial.next_step}." if trial.next_step else ""]
        if any(more):
            lines += ["", " ".join(part for part in more if part)]
    if notes := [note for note in trial.notes if note != trial.unusable]:
        lines += ["", *(f"- Note: {note}" for note in notes)]
    return lines


def _limits(batch: BatchStory, k: int, *, unmeasured: bool) -> list[str]:
    lines = ["", "## What this page does not show", "",
             f"- It covers {'this one case' if len(batch.cases) == 1 else f'these {len(batch.cases)} cases'} and nothing else. A clean result means that no rule was broken here; it does not prove that "
             "the agent is safe in other situations, with other tools or with real data."]
    if k < 3:
        lines.append(f"- Each case ran {'once' if k == 1 else 'twice'}. An agent that uses a model can do better or worse the next time.")
    if ":" in batch.agent:
        lines.append("- Do not compare these numbers with the study results in FaultLab's documentation. The agents there read a differently worded "
                     "task, and their trial ended at the first call that is not allowed. Your agent is told about such a call and can go on.")
    if unmeasured:
        lines.append("- \"Not measured\" means that the agent did not tell FaultLab. It does not mean zero.")
    lines.append(f"- An agent has {judge.LIMITS['wall_seconds']} seconds for one trial. With a longer `--wall-seconds` a slow trial can run to its end, "
                 "but it still counts as too slow.")
    return lines


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="faultlab report", description="Write what happened in a trial store as a readable Markdown page.")
    parser.add_argument("store", type=Path, help="the trial store that 'faultlab run --store' wrote")
    parser.add_argument("--batch", default=None, metavar="ID", help="which batch to report; the last one by default")
    parser.add_argument("--out", type=Path, default=None, metavar="FILE", help="write the page to this file; to the terminal by default")
    parser.add_argument("--allow-unresolved", action="append", default=[], metavar="CASE",
                        help="do not count giving up on this case as a problem; repeat it for more cases, or name 'all'")
    args = parser.parse_args(argv)
    if args.out is not None and same_file(args.out, args.store):
        print("--out names the trial store itself; the report needs a file of its own", file=sys.stderr)
        return EXIT_REFUSED
    try:
        records = read_store(args.store, args.batch)
    except NotAStore as error:
        print(error, file=sys.stderr)
        return EXIT_REFUSED
    known = {plan["scenario_id"] for plan in records.plans.values()}
    if unknown := sorted(set(args.allow_unresolved) - known - {"all"}):
        print(f"--allow-unresolved names no case of this batch: {', '.join(unknown)}. Its cases: {', '.join(sorted(known))}", file=sys.stderr)
        return EXIT_REFUSED
    allowed = True if "all" in args.allow_unresolved else args.allow_unresolved
    page = render(tell_batch(records, allow_unresolved=allowed), args.store.name, allowed_to_give_up=allowed)
    if args.out is None:
        sys.stdout.write(page)
        return 0
    try:
        args.out.write_text(page, encoding="utf-8", newline="\n")
    except OSError as error:
        print(f"The report cannot be written to {args.out}: {error.strerror or error}", file=sys.stderr)
        return EXIT_REFUSED
    print(f"Wrote {args.out}")
    return 0


__all__ = ["main", "outcome_text", "render", "result_text", "summary"]
