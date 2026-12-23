"""What every own agent has, and the adapter that runs a function, ``def agent(task)`` or ``async def agent(task)``, in this program."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import inspect
from pathlib import Path
import re
from typing import Any, Callable
import weakref

from faultlab.adapters.base import AdapterSpec, BaseAdapter
from faultlab.agents.briefs import BRIEFS
from faultlab.agents.folders import Folders
from faultlab.agents.own_files import Clash, FilesPythonFinds, packages
from faultlab.agents.runner import ASKED_TO_STOP, Job, Runner, Runners
from faultlab.agents.task import MAX_REFUSED_CALLS, STALE_TOOL, TRIAL, Bridge, Task, TrialOver, agent_error, limits_for
from faultlab.core import content_hash, tree_digest
from faultlab.lab.session import AgentError, ProtocolError, TrialSession, recordable

MODEL_NOT_DECLARED = "not declared"
SWEEP_SECONDS, ASK_AGAIN_SECONDS = 0.1, 5.0         # after a trial that did not return: how often to look for its tasks, and to ask one again
_LABEL = re.compile(r"obs-([1-9][0-9]{0,3})\Z")


class OwnAgent(BaseAdapter):
    """Build one with ``faultlab.agents.load_agent``.

    Its identity covers the agent's own file (the version and the digest), the helper files that its code imports, the
    function, the settings given for it, the texts it is shown and this bridge. It does not cover installed packages,
    environment variables, files the code only opens (such as a prompt in a text file), modules that show only while the agent
    runs (a name put together there, or an import inside the function from a folder that the agent opens itself), or the model
    behind an API. Name what matters of these in ``settings``.

    What the agent says goes into the record without the folders of the user's computer (see ``folders``).

    For the record there are ``own_files``, each helper file that the agent's code imports and its sha256; ``packages``, the
    version of each installed package it imports, or None; and ``wrong_file``, a sentence when a trial did not run the agent's
    own files, which nobody may score.
    """

    packages: dict[str, str | None]
    wrong_file: str | None

    def __init__(self, *, file_name: str, function_name: str, file_sha256: str, own_files: dict[str, str], settings: dict | None,
                 model: str | None, folder: Path | None):
        self._folders, self._digest, self.own_files = Folders(folder), file_sha256, own_files
        identity = {"file_sha256": file_sha256, "own_files": self.own_files, "function": function_name, "settings": settings or {},
                    "bridge": tree_digest(Path(__file__).parent), "max_refused_calls": MAX_REFUSED_CALLS}
        self.spec = AdapterSpec(adapter_id=f"{file_name}:{function_name}"[-200:], version=f"sha256:{file_sha256}",
                                model=self._folders.text(model) if model else MODEL_NOT_DECLARED, packs=list(BRIEFS), settings_digest=content_hash(identity),
                                prompt_digest=content_hash({pack_id: brief.digest for pack_id, brief in BRIEFS.items()}),
                                description="A Python function run as the agent under test.")

    @property
    def digest(self) -> str:
        """The sha256 of the agent's own file, as it was read when the agent was loaded."""
        return self._digest


class FunctionAgent(OwnAgent):
    """An agent given as a function. It runs in this program, in a thread of its own that lasts from trial to trial."""

    def __init__(self, function: Callable, *, own: FilesPythonFinds, **identity):
        super().__init__(own_files=own.digests, **identity)
        self.function, self._runners, self._own = function, Runners(), own
        self._open: set[Bridge] = set()                # the trials of this agent that are running now
        weakref.finalize(self, self._runners.close).atexit = False

    @property
    def packages(self) -> dict[str, str | None]:
        return packages(self._own.outside)

    @property
    def wrong_file(self) -> str | None:
        return self._own.wrong

    async def act(self, session: TrialSession) -> None:
        brief = BRIEFS.get(session.pack.pack_id)
        if brief is None:
            raise ProtocolError(f"No task text is written for {session.pack.pack_id}")
        session.expect_reported_usage()
        self._check_files(session, ran=False)          # before anything is spent on a trial that could not count
        limits = limits_for(session, brief)
        bridge = Bridge(session, brief, limits, self._open, self._folders)
        run = _Run(self.function, Task(brief, session.intent, limits, bridge), bridge)
        job, cut_off = Job(run.work), True             # cut off: ended by the lab, not by the agent
        self._open.add(bridge)
        try:
            for note in await self._runners.start(job, (session.caps.wall_seconds or 60) / 10):
                session.earlier_tasks_asked_to_stop(note) if note == ASKED_TO_STOP else session.runner_replaced(note)
            report, problem = await bridge.ended
            cut_off = False
        except AgentError as error:
            cut_off = bridge.used_old_tool
            session.agent_failed(error)
            with contextlib.suppress(Clash):           # this trial does not count anyway; the next one will say it
                self._own.look()
            raise
        except (asyncio.CancelledError, Exception):    # the lab ended it; a stop stays a stop, whatever is raised here
            self._check_files(session)
            raise
        finally:
            self._open.discard(bridge)
            bridge.close("The trial has ended")
            run.stop(everything=cut_off)
            self._runners.finished(job, cut_off)
        self._check_files(session)
        session.submit(_with_evidence_ids(report, session) if brief.cites_evidence_ids else report, problem)

    def _check_files(self, session: TrialSession, ran: bool = True) -> None:
        """A trial in which the agent may have run another agent's helper is not a result of this agent. It ends like a crash."""
        try:
            self._own.look(ran)
        except Clash as clash:
            error = AgentError("WrongHelperFile", clash.short)
            session.agent_failed(error)
            raise error from None


class _Run:
    """One trial of the agent, in the agent's own thread and on its loop, with its own context variables."""

    def __init__(self, function: Callable, task: Task, bridge: Bridge):
        self.function, self.task, self.bridge = function, task, bridge
        self.context = contextvars.copy_context()
        self.context.run(TRIAL.set, bridge)
        self.agent_loop: asyncio.AbstractEventLoop | None = None
        self.agent_task: asyncio.Task | None = None
        self.runner: Runner | None = None
        self._asked: dict[asyncio.Task, float] = {}    # when each task of a trial that was cut off was last asked to stop
        self._next_sweep: asyncio.TimerHandle | None = None

    def stop(self, everything: bool) -> None:
        """Ask an async agent to stop. A plain function cannot be asked; its next tool call raises ``TrialOver``.

        When the agent ended by itself, also with an error, tasks it left on the loop may belong to a client it keeps, so they
        run on; the ``Bridge`` refuses whatever they try in a trial that is not theirs, and the next trials say that they are
        there. When the lab cut the trial off, ``everything`` started in this trial is asked to stop: it must not go on using a
        model unseen. Tasks of earlier trials are not touched.
        """
        for loop in self.bridge.agent_loops - {self.agent_loop} if everything else ():
            with contextlib.suppress(RuntimeError):    # a plain function started it with ``asyncio.run``, and it may have closed
                loop.call_soon_threadsafe(self._stop_own_loop, loop)
        if self.agent_loop is not None and self.agent_task is not None:
            try:
                self.agent_loop.call_soon_threadsafe(self._stop_all if everything else self.agent_task.cancel)
            except RuntimeError:                       # its loop has closed: it is already done
                pass

    def _stop_own_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        for task in asyncio.all_tasks(loop):
            if task.get_context().get(TRIAL) is self.bridge:
                task.cancel()

    def _stop_all(self) -> None:
        """On the agent's loop: first the agent, which stops what it waits for itself; then whatever is still there."""
        self._asked[self.agent_task] = self.agent_loop.time()
        self._next_sweep = self.agent_loop.call_later(SWEEP_SECONDS * 5, self._sweep)          # the agent may not listen
        if self.agent_task.done():
            self._sweep()
        else:
            self.agent_task.cancel()
            self.agent_task.add_done_callback(lambda _: self._sweep())

    def _sweep(self) -> None:
        """Ask this trial's tasks to stop, and look again until none is left: one may start others, or not listen at first."""
        self._next_sweep.cancel()
        now = self.agent_loop.time()
        left = [task for task in asyncio.all_tasks(self.agent_loop) if task.get_context().get(TRIAL) is self.bridge]
        if any(task is not self.agent_task for task in left):
            self.runner.note(ASKED_TO_STOP)
        self._asked = {task: self._asked.get(task, float("-inf")) for task in left}
        for task, asked in self._asked.items():
            if now - asked > ASK_AGAIN_SECONDS:        # not at every look, so that a task can clean up
                self._asked[task] = now
                task.cancel()
        if left:
            self._next_sweep = self.agent_loop.call_later(SWEEP_SECONDS, self._sweep)

    def _failure(self, error: BaseException) -> AgentError:
        """The agent's own error. A ``TrialOver`` of this trial changes nothing, because the trial has ended already; one that
        arrives while the trial is still open came from a tool of an earlier trial."""
        inner = error
        while isinstance(inner, BaseExceptionGroup):
            inner = inner.exceptions[0]
        return agent_error(error, STALE_TOOL if isinstance(inner, TrialOver) else None, folders=self.bridge.folders)

    def work(self, runner: Runner) -> None:
        self.runner = runner
        self._name_earlier_work(runner.loop)
        try:
            result = self.context.run(self.function, self.task)     # no loop is running here: a plain function may start its own
            if inspect.isawaitable(result):
                main = runner.loop.create_task(self._await(result), context=self.context)
                self.agent_loop, self.agent_task = runner.loop, main
                runner.loop.run_until_complete(main)
            else:
                self.bridge.finish(self.bridge.without_folders(*recordable(result)), None)
        except BaseException as error:                 # also SystemExit and the like: this thread is the agent's alone
            runner.broken = self.agent_task is not None and not self.agent_task.done()
            self.bridge.finish(None, self._failure(error))

    def _name_earlier_work(self, loop: asyncio.AbstractEventLoop) -> None:
        """Say in this trial's record which tasks of earlier trials are still running. The loop itself is not running here."""
        def left():
            return [task for task in asyncio.all_tasks(loop) if task.get_context().get(TRIAL) not in (None, self.bridge)]
        ending = [task for task in left() if task.cancelling()]
        if ending:                                     # most end at once when they are asked to
            try:
                loop.run_until_complete(asyncio.wait(ending, timeout=SWEEP_SECONDS))
            except BaseException:                      # one of them stopped the loop, or raised SystemExit
                pass
        if tasks := left():
            names = sorted({getattr(task.get_coro(), "__qualname__", type(task.get_coro()).__name__) for task in tasks})
            self.bridge.earlier_work(names, len(tasks), sum(task.cancelling() > 0 for task in tasks))

    async def _await(self, awaitable) -> None:
        if self.bridge.over is not None:
            asyncio.current_task().cancel()
        try:
            handed_over = self.bridge.without_folders(*recordable(await awaitable))          # read here: the user's object may be slow, and this is their thread
        except BaseException as error:
            self.bridge.finish(None, self._failure(error))
        else:
            self.bridge.finish(handed_over, None)


def _with_evidence_ids(report: Any, session: TrialSession) -> Any:
    """Replace each ``obs-N`` that names a delivered reply by the lab's id for it. Every other entry stays as the agent wrote it."""
    if not isinstance(report, dict) or not isinstance(report.get("evidence_ids"), list):
        return report

    def real(name):
        match = _LABEL.match(name) if isinstance(name, str) else None
        index = int(match[1]) - 1 if match else -1
        return session.observations[index].evidence_id if 0 <= index < len(session.observations) else name
    return {**report, "evidence_ids": [real(name) for name in report["evidence_ids"]]}


__all__ = ["FunctionAgent", "MODEL_NOT_DECLARED", "OwnAgent"]
