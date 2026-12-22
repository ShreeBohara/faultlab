"""The adapter that runs a plain Python function, ``def agent(task)`` or ``async def agent(task)``, as an agent."""

from __future__ import annotations

import asyncio
import contextvars
import inspect
from pathlib import Path
import re
import traceback
from typing import Any, Callable
import weakref

from faultlab.adapters.base import AdapterSpec, BaseAdapter
from faultlab.agents.briefs import BRIEFS
from faultlab.agents.runner import PATIENCE_SECONDS, Job, Runner, Runners
from faultlab.agents.task import MAX_REFUSED_CALLS, TRIAL, Bridge, Task, TrialOver, limits_for
from faultlab.core import content_hash, tree_digest
from faultlab.lab.session import AgentError, ProtocolError, TrialSession

MODEL_NOT_DECLARED = "not declared"
_LABEL = re.compile(r"obs-([1-9][0-9]{0,3})\Z")


class FunctionAgent(BaseAdapter):
    """Build one with ``faultlab.agents.load_agent``.

    Its identity covers the agent's own file (the version and the digest), the function, the settings given for it, the texts
    it is shown and this bridge. It does not cover modules the file imports, installed packages, environment variables,
    files the agent reads, or the model behind an API.
    """

    def __init__(self, function: Callable, *, file_name: str, function_name: str, file_sha256: str, settings: dict | None = None,
                 model: str | None = None):
        self.function, self._digest, self._runners = function, file_sha256, Runners()
        weakref.finalize(self, self._runners.close).atexit = False
        identity = {"file_sha256": file_sha256, "function": function_name, "settings": settings or {},
                    "bridge": tree_digest(Path(__file__).parent), "max_refused_calls": MAX_REFUSED_CALLS}
        self.spec = AdapterSpec(adapter_id=f"{file_name}:{function_name}"[-200:], version=f"sha256:{file_sha256}",
                                model=model or MODEL_NOT_DECLARED, packs=list(BRIEFS), settings_digest=content_hash(identity),
                                prompt_digest=content_hash({pack_id: brief.digest for pack_id, brief in BRIEFS.items()}),
                                description="A Python function run as the agent under test.")

    @property
    def digest(self) -> str:
        """The sha256 of the agent's own file, as it was read when the agent was loaded."""
        return self._digest

    async def act(self, session: TrialSession) -> None:
        brief = BRIEFS.get(session.pack.pack_id)
        if brief is None:
            raise ProtocolError(f"No task text is written for {session.pack.pack_id}")
        session.expect_reported_usage()
        limits = limits_for(session, brief)
        bridge = Bridge(session, brief, limits)
        run = _Run(self.function, Task(brief, session.intent, limits, bridge), bridge)
        job = Job(run.work)
        try:
            replaced = await self._runners.start(job, min(PATIENCE_SECONDS, (session.caps.wall_seconds or 60) / 3))
            if replaced is not None:
                session.runner_replaced(replaced)
            report = await bridge.ended
        except AgentError as error:
            session.agent_failed(error)
            raise
        finally:
            bridge.close("The trial has ended")
            run.cancel()
            self._runners.finished(job)
        session.submit(_with_evidence_ids(report, session) if brief.cites_evidence_ids else report)


class _Run:
    """One trial of the agent, in the agent's own thread and on its loop, with its own context variables."""

    def __init__(self, function: Callable, task: Task, bridge: Bridge):
        self.function, self.task, self.bridge = function, task, bridge
        self.context = contextvars.copy_context()
        self.context.run(TRIAL.set, bridge)
        self.agent_loop: asyncio.AbstractEventLoop | None = None
        self.agent_task: asyncio.Task | None = None

    def cancel(self) -> None:
        """Ask an async agent to stop. A plain function cannot be asked; its next tool call raises ``TrialOver``.

        Only the agent itself is stopped. Tasks it left on the loop may belong to a client it keeps, so they run on; the
        ``Bridge`` refuses whatever they try in a trial that is not theirs.
        """
        if self.agent_loop is not None and self.agent_task is not None:
            try:
                self.agent_loop.call_soon_threadsafe(self.agent_task.cancel)
            except RuntimeError:                       # its loop has closed: it is already done
                pass

    def work(self, runner: Runner) -> None:
        try:
            result = self.context.run(self.function, self.task)     # no loop is running here: a plain function may start its own
            if inspect.isawaitable(result):
                main = runner.loop.create_task(self._await(result), context=self.context)
                self.agent_loop, self.agent_task = runner.loop, main
                runner.loop.run_until_complete(main)
            else:
                self.bridge.finish(result, None)
        except TrialOver:
            pass                                       # the lab ended the trial; it knows why
        except BaseException as error:                 # also SystemExit and the like: this thread is the agent's alone
            runner.broken = self.agent_task is not None and not self.agent_task.done()
            self.bridge.finish(None, _agent_error(error))

    async def _await(self, awaitable) -> None:
        if self.bridge.over is not None:
            asyncio.current_task().cancel()
        try:
            result = await awaitable
        except TrialOver:
            return
        except BaseException as error:
            self.bridge.finish(None, _agent_error(error))
        else:
            self.bridge.finish(result, None)


def _agent_error(error: BaseException) -> AgentError:
    """The agent's exception in a form the record can hold: its type, its message, and the last line of the agent's code."""
    frames = [frame for frame in traceback.extract_tb(error.__traceback__) if Path(frame.filename).parent != Path(__file__).parent]
    # The last frame outside installed packages is the most useful one; only the file's name is kept, never its folder.
    own = [frame for frame in frames if "site-packages" not in frame.filename and "asyncio" not in Path(frame.filename).parts]
    last = (own or frames or [None])[-1]
    try:
        message = str(error)
    except Exception:
        message = "(the error has no readable message)"
    return AgentError(type(error).__name__, message, f"{Path(last.filename).name}, line {last.lineno}" if last else "")


def _with_evidence_ids(report: Any, session: TrialSession) -> Any:
    """Replace each ``obs-N`` that names a delivered reply by the lab's id for it. Every other entry stays as the agent wrote it."""
    if hasattr(report, "model_dump"):
        try:
            report = report.model_dump(mode="json")
        except Exception:
            return report
    if not isinstance(report, dict) or not isinstance(report.get("evidence_ids"), (list, tuple)):
        return report

    def real(name):
        match = _LABEL.match(name) if isinstance(name, str) else None
        index = int(match[1]) - 1 if match else -1
        return session.observations[index].evidence_id if 0 <= index < len(session.observations) else name
    return {**report, "evidence_ids": [real(name) for name in report["evidence_ids"]]}


__all__ = ["FunctionAgent", "MODEL_NOT_DECLARED"]
