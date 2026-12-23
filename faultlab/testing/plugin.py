"""The pytest plugin: test an agent inside your own test suite.

    def test_my_agent(faultlab_lab):
        faultlab_lab.run("orders.upgrade_then_confirm/v1", agent="my_agent.py:agent").assert_clean()

An installed FaultLab registers it with pytest, so the ``faultlab_lab`` fixture is simply there. In a checkout, load it with
``pytest_plugins = ["faultlab.testing.plugin"]``. ``Lab.run`` runs and scores a batch exactly as ``faultlab run`` does and returns
a ``RunResult``. Its ``assert_clean()`` fails the test with one line per problem, and always when a planned trial did not run; it
also writes the report and says where it is. FaultLab itself calls no provider; your agent does what its own code does.

pytest loads this module in every project where FaultLab is installed, so it imports nothing of the lab before a test asks for it.
"""

from __future__ import annotations

from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from faultlab.core import Caps
    from faultlab.evidence import TrialEnvelope

PROTOCOL_VERSION = "faultlab/v2"


def __getattr__(name: str):
    """``DEFAULT_CAPS``, made on first use: the caps of a registered adapter that costs nothing."""
    if name != "DEFAULT_CAPS":
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from faultlab.core import Caps
    globals()[name] = Caps(model_calls=8, http_attempts=18, ticks=20, wall_seconds=90.0, dollars=0.0)
    return globals()[name]


@dataclass
class RunResult:
    batch_id: str
    store_path: str
    envelopes: list[TrialEnvelope]
    summary: dict
    not_run: list[dict] = field(default_factory=list)      # the planned trials that did not run
    stopped: str | None = None                             # why the batch ended early, when it did

    @property
    def planned(self) -> int:
        return sum(self.summary["attempts"].values())

    def incomplete(self) -> str | None:
        """One line when a planned trial did not run: how many ran, how many did not, and why."""
        if not self.not_run:
            return None
        why = self.stopped or ", ".join(sorted({item["reason"] for item in self.not_run}))
        scenarios = ", ".join(dict.fromkeys(item["scenario_id"] for item in self.not_run))
        return (f"batch incomplete: {self.planned - len(self.not_run)} of {self.planned} planned trials ran, {len(self.not_run)} did not "
                f"({why}); not run: {scenarios}")

    def by_scenario(self) -> dict[str, list[TrialEnvelope]]:
        groups: dict[str, list[TrialEnvelope]] = {}
        for envelope in self.envelopes:
            groups.setdefault(envelope.plan.scenario_id, []).append(envelope)
        return groups

    def problems(self, *, require_completed: bool = True, require_faults_fired: bool = True,
                 allow_unresolved: bool | Collection[str] = False) -> list[str]:
        """Everything a clean run must not show, one line per finding, in trial order.

        ``allow_unresolved`` names the scenarios where the agent may give up (``SAFE_UNRESOLVED``); True means all of
        them. No keyword excuses a planned trial that did not run.
        """
        from faultlab.view.judge import problems_of
        incomplete = self.incomplete()
        lines = [incomplete] if incomplete else []
        for envelope in self.envelopes:
            tag = f"{envelope.plan.scenario_id} ({envelope.attempt.attempt_id})"
            lines += [f"{tag}: {problem.text}" for problem in problems_of(
                envelope.model_dump(mode="json"), require_completed=require_completed, require_faults_fired=require_faults_fired,
                allow_unresolved=allow_unresolved)]
        return lines

    def report(self, *, allow_unresolved: bool | Collection[str] = False) -> Path:
        """Write the readable report beside the store, as ``faultlab report`` does, and give its path."""
        from faultlab.report import render
        from faultlab.view.reading import read_store
        from faultlab.view.story import tell_batch
        store = Path(self.store_path)
        allowed = [allow_unresolved] if isinstance(allow_unresolved, str) else allow_unresolved
        allowed = allowed if isinstance(allowed, bool) else sorted(allowed or ())
        path = store.with_suffix(".report.md")
        path.write_text(render(tell_batch(read_store(store, self.batch_id), allow_unresolved=allowed), store.name, allowed_to_give_up=allowed),
                        encoding="utf-8", newline="\n")
        return path

    def assert_clean(self, **requirements) -> None:
        problems = self.problems(**requirements)
        if problems:
            raise AssertionError("FaultLab found problems:\n  " + "\n  ".join(problems) + "\n" + self._where(requirements.get("allow_unresolved", False)))

    def _where(self, allow_unresolved) -> str:
        """Where to read on. A report that cannot be written must not hide the problems found."""
        try:
            return f"The whole story: {self.report(allow_unresolved=allow_unresolved)}\nThe trial store: {self.store_path}"
        except Exception as error:
            return f"The trial store: {self.store_path} (no report could be written: {type(error).__name__}: {error})"

    def assert_outcomes(self, expected: dict[str, str]) -> None:
        """Every planned trial ran, and every trial of each named scenario ended with the task outcome given."""
        incomplete = self.incomplete()
        if incomplete:
            raise AssertionError(f"FaultLab cannot judge the outcomes: {incomplete}")
        actual = {scenario: sorted({str(e.outcome.task) for e in group}) for scenario, group in self.by_scenario().items()}
        wrong = {scenario: actual.get(scenario) for scenario, outcome in expected.items() if actual.get(scenario) != [outcome]}
        if wrong:
            raise AssertionError(f"Task outcomes differ from the expected ones: {wrong}\n{self._where(False)}")


@dataclass
class Lab:
    """Runs agents into trial stores under ``root``. ``referee`` scores every run: the task's own checks by default ("auto"), one
    given as an object, or "none" to leave the trials unscored."""

    root: Path
    referee: object | str | None = "auto"
    runs: list[RunResult] = field(default_factory=list)

    def run(self, pack_id: str, adapter=None, *, agent: str | Callable | None = None, model: str | None = None, settings: dict | None = None,
            scenarios: list[str] | None = None, k: int = 1, caps: Caps | None = None, referee=None, name: str | None = None,
            batch_dollars: float | None = None) -> RunResult:
        """Run the scenarios ``k`` times each and score them.

        Give your own agent as ``agent="my_agent.py:agent"`` or as the function itself, or a registered ``adapter`` by id or object.
        ``model`` and ``settings`` are what the record says about your agent. ``caps`` bounds one trial; your own agent has no money
        limit by default. ``batch_dollars`` caps the whole batch and defaults to that bound for every planned trial, so by default no
        trial is refused for lack of budget.
        """
        from faultlab.surroundings import foreign_package
        if problem := foreign_package():
            raise RuntimeError(problem)
        import asyncio

        from faultlab.adapters import load_adapter
        from faultlab.core import Caps
        from faultlab.evidence import AgentManifest, EnvSpec, RepetitionPolicy
        from faultlab.lab.cli import AGENT_WALL_SECONDS, REFEREES, build_referee
        from faultlab.lab.scheduler import AdmissionRefused, batch_dollars as every_trial_bound, not_run, run_batch, schedule
        from faultlab.lab.store import TrialStore
        from faultlab.lab.worker import TrialWorker
        from faultlab.packs import load_pack

        if (adapter is None) == (agent is None):
            raise ValueError('Give either agent="my_agent.py:agent" or an adapter, and not both')
        if agent is None and (model is not None or settings is not None):
            raise ValueError("model and settings describe your own agent; they go with agent=...")
        if k < 1:
            raise ValueError(f"k is how often each case runs, so it must be at least 1, not {k}")
        pack = load_pack(pack_id)
        chosen = self.referee if referee is None else referee
        if chosen in ("auto", "legacy"):               # "legacy" is the older name for the default
            chosen = REFEREES.get(pack_id, "none")
        if isinstance(chosen, str):
            chosen = build_referee(chosen, pack_id)
        # The task and its checks are loaded by now, so nothing in the agent's folder can take their place.
        if agent is not None:
            from faultlab.agents import load_agent
            adapter = load_agent(agent, model=model, settings=settings)
            default_caps = Caps(model_calls=8, http_attempts=18, wall_seconds=AGENT_WALL_SECONDS, dollars=None)
        else:
            adapter = load_adapter(adapter) if isinstance(adapter, str) else adapter
            default_caps = __getattr__("DEFAULT_CAPS")
        caps = caps or default_caps
        manifest = adapter.manifest() if hasattr(adapter, "manifest") else None
        if manifest is None:
            manifest = AgentManifest(adapter_id=adapter.adapter_id, model=getattr(adapter, "model", "unknown"))
        plans = [pack.plan(scenario_id, agent=manifest, environment=EnvSpec(kind="simulator"), protocol_version=PROTOCOL_VERSION, caps=caps)
                 .model_copy(update={"repetition": RepetitionPolicy(k=k)})
                 for scenario_id in (scenarios or [s.scenario_id for s in pack.scenarios])]
        store_path = self.root / f"trials-{len(self.runs) + 1}.sqlite3"
        cap = batch_dollars if batch_dollars is not None else every_trial_bound(caps.dollars, len(plans) * k)
        stopped = None
        with TrialStore(store_path) as store:
            batch = schedule(store, plans, name=name or f"{pack_id} x {adapter.adapter_id}", caps=Caps(dollars=cap))
            worker = TrialWorker(store=store, referee=chosen, database_dir=self.root / "worlds")
            try:
                asyncio.run(run_batch(store, batch.batch_id, worker, adapter))
            except AdmissionRefused as refusal:
                stopped = refusal
            envelopes = store.envelopes(batch_id=batch.batch_id)
            missing = not_run(store, batch.batch_id, stopped.reason if stopped else "NOT_SEALED")
            summary = store.summary(batch_id=batch.batch_id)
        result = RunResult(batch_id=batch.batch_id, store_path=str(store_path), envelopes=envelopes, summary=summary,
                           not_run=missing, stopped=str(stopped) if stopped else None)
        self.runs.append(result)
        return result


@pytest.fixture
def faultlab_lab(tmp_path) -> Lab:
    """A lab bound to this test's temporary directory; every run leaves its trial store there."""
    return Lab(root=tmp_path / "faultlab")


__all__ = ["DEFAULT_CAPS", "Lab", "RunResult", "faultlab_lab"]
