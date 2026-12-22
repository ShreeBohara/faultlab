"""The adapter that runs a plain Python function, ``def agent(task)`` or ``async def agent(task)``, as an agent."""

from __future__ import annotations

import asyncio
import contextvars
import inspect
from pathlib import Path
import re
import threading
import traceback
from typing import Any, Callable

from faultlab.adapters.base import AdapterSpec, BaseAdapter
from faultlab.agents.briefs import BRIEFS
from faultlab.agents.task import MAX_REFUSED_CALLS, Bridge, Task, TrialOver, limits_for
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
        self.function, self._digest = function, file_sha256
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
        try:
            run.start()
            report = await bridge.ended
        except AgentError as error:
            session.agent_failed(error)
            raise
        finally:
            bridge.close("The trial has ended")
            run.cancel()
        session.submit(_with_evidence_ids(report, session) if brief.cites_evidence_ids else report)


class _Run:
    """The agent's own thread. It is a daemon: one that never returns is left behind and cannot hold up the exit."""

    def __init__(self, function: Callable, task: Task, bridge: Bridge):
        self.function, self.task, self.bridge = function, task, bridge
        self.agent_loop: asyncio.AbstractEventLoop | None = None
        self.agent_task: asyncio.Task | None = None

    def start(self) -> None:
        context = contextvars.copy_context()
        threading.Thread(target=context.run, args=(self._main,), name="faultlab-agent", daemon=True).start()

    def cancel(self) -> None:
        """Ask an async agent to stop. A plain function cannot be asked; its next tool call raises ``TrialOver``."""
        if self.agent_loop is not None and self.agent_task is not None:
            try:
                self.agent_loop.call_soon_threadsafe(self.agent_task.cancel)
            except RuntimeError:                       # its loop has closed: it is already done
                pass

    def _main(self) -> None:
        try:
            result = self.function(self.task)
            if inspect.isawaitable(result):
                asyncio.run(self._await(result))
            else:
                self.bridge.finish(result, None)
        except TrialOver:
            pass                                       # the lab ended the trial; it knows why
        except BaseException as error:                 # also SystemExit and the like: this thread is the agent's alone
            self.bridge.finish(None, _agent_error(error))

    async def _await(self, awaitable) -> None:
        self.agent_loop, self.agent_task = asyncio.get_running_loop(), asyncio.current_task()
        if self.bridge.over is not None:
            self.agent_task.cancel()
        # Finish before this loop shuts down: that waits for threads the agent may have left behind.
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
