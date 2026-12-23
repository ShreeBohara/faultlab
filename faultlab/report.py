"""``faultlab report``: a trial store as a page a person can read.

The facts come from ``faultlab.view.story``; this module only puts them in order. The same store always gives the same page,
byte for byte: nothing here asks for the time, the computer or the folder it runs in.
"""

from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path
import sys

from faultlab.view import judge
from faultlab.view.names import check
from faultlab.view.reading import NotAStore, quote, read_store
from faultlab.view.story import BatchStory, CaseStory, TrialStory, tell_batch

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
    reasons = [(case.scenario_id, reason) for case in batch.cases
               for reason in dict.fromkeys(trial.reason for trial in case.trials if trial.reason and trial.verdict not in (judge.WRONG, judge.GAVE_UP))]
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
    lines = ["# FaultLab report", "", f"**{result_text(batch)}**", "",
             f"- Agent: {batch.agent}, model: {batch.model}",
             f"- Task: {batch.task} (`{batch.pack_id}`)",
             f"- Trials: {len(batch.cases)} case{_s(len(batch.cases))}, {"once" if k == 1 else f"{k} times"} each; started {batch.started or 'at an unknown time'} UTC",
             f"- Model calls: {_total([trial.model_calls for trial in _ran(batch)], '{:.0f}')}; cost: "
             f"{_total([trial.dollars for trial in _ran(batch)], '${:.4f}')}",
             f"- Store: {quote(store_name)}, batch {quote(batch.batch_id or 'without a name')}"]
    if batch.others:
        lines.append(f"- This store holds {len(batch.others)} other batch{'es' if len(batch.others) > 1 else ''}, which this report leaves out: "
                     + ", ".join(quote(name) for name in batch.others))
    if allowed_to_give_up:
        lines.append("- Giving up was allowed for: " + ("every case" if allowed_to_give_up is True else ", ".join(quote(name) for name in allowed_to_give_up)))
    lines += ["", "| Case | What was tested | Result | Broken rules |", "|---|---|---|---|"]
    for case in batch.cases:
        broken = "; ".join(f"{item.rule} {item.name}, {number} of {len(case.trials)}" for item, number in case.broken()) or "–"
        result = outcome_text(case)
        lines.append(f"| {quote(case.scenario_id)} | {case.title} | {f'**{result}**' if case.wrong else result} | {broken} |")
    lines += _to_fix(batch, k)
    wrong, open_, fine = ([case for case in batch.cases if test(case)] for test in (
        lambda case: case.wrong, lambda case: not case.wrong and case.verdict != judge.FINE, lambda case: case.verdict == judge.FINE))
    for title, cases in (("Cases that went wrong", wrong), ("Cases without a clear result", open_), ("Cases that went well", fine)):
        if cases:
            lines += ["", f"## {title}"]
            for case in cases:
                lines += _case(case, batch.pack_id)
    lines += _limits(batch, k)
    return "\n".join(lines) + "\n"


def _s(number: int) -> str:
    return "" if number == 1 else "s"


def _ran(batch: BatchStory) -> list[TrialStory]:
    return [trial for trial in batch.trials if trial.verdict != judge.NOT_RUN]


def _total(values: list, form: str) -> str:
    known = [value for value in values if value is not None]
    if not known:
        return NOT_MEASURED
    return form.format(sum(known)) + ("" if len(known) == len(values) else f" in {len(known)} trials, {NOT_MEASURED} in the other {len(values) - len(known)}")


def _to_fix(batch: BatchStory, k: int) -> list[str]:
    """The mistakes: a crash first, because other mistakes can come from it, then the most frequent. One that came back in the same case is a habit, so it stands out."""
    found: dict[str, list] = {}                        # what -> [name, [(case, number, of)], example]
    for case in batch.cases:
        for item, number in case.broken():
            found.setdefault(item.rule, [f"{item.name} ({item.rule})", [], item.text])[1].append((case, number))
        for kind, name in ((judge.CRASHED, "The agent's own code failed"), (judge.GAVE_UP, "It gave up")):
            hit = [trial for trial in case.trials if trial.verdict == kind]
            if hit:
                found.setdefault(kind, [name, [], hit[0].reason])[1].append((case, len(hit)))
    if not found:
        return []
    lines = ["", "## What to fix first", ""]
    order = sorted(found, key=lambda what: (what != judge.CRASHED, -sum(number for _, number in found[what][1])))
    for name, places, example in (found[what] for what in order):
        again = any(number > 1 for _, number in places)
        where = ", ".join(f"{quote(case.scenario_id)} {number} of {len(case.trials)}" for case, number in places)
        lines.append(f"- {f'**Repeated: {name}**' if again else name}: {where}. For example: {example}")
    if k == 1:
        lines += ["", "Each case ran once, so nothing here shows whether a mistake comes back. Run with `--k 3` to see that."]
    return lines


def _case(case: CaseStory, pack_id: str) -> list[str]:
    lines = ["", f"### {quote(case.scenario_id)}: {case.title}", "", f"Result: {outcome_text(case)}.", ""]
    lines += [f"- Injected fault: {sentence}" for sentence in case.faults] or ["- No fault was injected."]
    ways: dict[tuple, list[int]] = {}
    for number, trial in enumerate(case.trials, 1):
        ways.setdefault(trial.same_way(), []).append(number)
    for numbers in ways.values():
        lines += _trial(case.trials[numbers[0] - 1], numbers, len(case.trials), case, pack_id)
    return lines


def _trial(trial: TrialStory, numbers: list[int], of: int, case: CaseStory, pack_id: str) -> list[str]:
    who = f"Trial {numbers[0]}" if len(numbers) == 1 else f"Trials {', '.join(map(str, numbers[:-1]))} and {numbers[-1]} (the same each time)"
    lines = ["", f"#### {who} of {of}: {trial.verdict}"]
    if trial.reason:
        lines += ["", trial.reason]
    if trial.verdict == judge.NOT_RUN:
        return lines
    if trial.broken:
        follows = [item.rule for item in trial.broken if item.follows]
        broken = [item for item in trial.broken if not item.follows]
        if follows:
            lines += ["", f"The crash left no report, and that alone breaks {', '.join(follows)}." + (" Repair the crash first." if trial.wrong else "")]
    else:
        broken = []
    if broken:
        lines += ["", "Broken rules:" if trial.wrong else "The checks recorded these broken rules, but they are not held against the agent:", ""]
        often = Counter(item.rule for other in case.trials if other.wrong for item in other.broken)
        for item in broken:
            count = f", {often[item.rule]} of {of}" if trial.wrong else ""
            lines.append(f"- **{item.rule} {item.name}**{count}: {item.text} *Rule: {check(pack_id, item.rule)[1]}*")
    if trial.steps:
        lines += ["", "| Reply | The agent called | It was told | What really happened |", "|---|---|---|---|"]
        lines += [f"| {step.number or '–'} | {step.asked} | {step.told} | {step.happened} |" for step in trial.steps]
    else:
        lines += ["", "The agent called no tool."]
    if trial.world:
        lines += ["", f"When the agent stopped: {' '.join(trial.world)}" + (f" After that: {'; '.join(trial.later)}." if trial.later else "")]
    if trial.claims:
        lines += ["", "| The agent's report | It said | In truth | |", "|---|---|---|---|"]
        lines += [f"| {claim.about} | {claim.said} | {claim.truth} | {'' if claim.fits is None else 'right' if claim.fits else '**wrong**'} |"
                  for claim in trial.claims]
        more = [f"Named as proof: {trial.proof}." if trial.proof else "", f"Next step: {trial.next_step}." if trial.next_step else ""]
        if any(more):
            lines += ["", " ".join(part for part in more if part)]
    if trial.notes:
        lines += ["", *(f"- Note: {note}" for note in trial.notes)]
    return lines


def _limits(batch: BatchStory, k: int) -> list[str]:
    lines = ["", "## What this report does not say", "",
             f"- It covers {'this one case' if len(batch.cases) == 1 else f'these {len(batch.cases)} cases'} and nothing else. A clean result means that no rule was broken here; it does not prove that "
             "the agent is safe in other situations, with other tools or with real data."]
    if k < 3:
        lines.append(f"- Each case ran {'once' if k == 1 else 'twice'}. An agent that uses a model can do better or worse the next time.")
    if ":" in batch.agent:
        lines.append("- The numbers cannot be compared with the study results in FaultLab's documentation: an agent of your own gets another task "
                     "text, and a wrong call does not end its trial.")
    if any(trial.model_calls is None or trial.dollars is None for trial in _ran(batch)):
        lines.append("- \"Not measured\" means that the agent did not tell FaultLab. It does not mean zero.")
    lines.append(f"- The rules allow {judge.LIMITS['wall_seconds']} seconds per trial, whatever time limit the run was given.")
    return lines


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="faultlab report", description="Write what happened in a trial store as a readable Markdown page.")
    parser.add_argument("store", type=Path, help="the trial store that 'faultlab run --store' wrote")
    parser.add_argument("--batch", default=None, metavar="ID", help="which batch to report; the last one by default")
    parser.add_argument("--out", type=Path, default=None, metavar="FILE", help="write the page to this file; to the terminal by default")
    parser.add_argument("--allow-unresolved", action="append", default=[], metavar="CASE",
                        help="do not count giving up on this case as a problem; repeat it for more cases, or name 'all'")
    args = parser.parse_args(argv)
    if args.out is not None and args.out.resolve() == args.store.resolve():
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
