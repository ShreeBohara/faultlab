"""What the user's function is given, and the bridge that carries its calls to the lab.

The agent runs in its own thread, so a function that never returns cannot hold up the batch. Every tool call is handed to
the lab's event loop, which runs the calls one at a time in the order they arrive. That makes calls from other threads, or
several at once, safe. Refused, with a clear error and no effect: a call after the trial is over (``TrialOver``), a call by
work that an earlier trial left running, a call from another process, and a waiting call made on the lab's own thread.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import json
import os
from pathlib import Path
import threading
import traceback
from typing import Any

from effectsafe import JournalError, UnsafeResend
from faultlab.agents.briefs import TaskBrief, shown
from faultlab.agents.folders import Folders
from faultlab.lab.session import AgentError, CapExhausted, TrialSession, _clipped, _shape_problem, plain_text, without_secrets

MAX_REFUSED_CALLS = 10          # wrong or surplus calls an agent gets an answer to; the next one ends the trial
TURNS = 8                       # the bookings checks give an agent this many turns, the last one for its report
KERNEL_HTTP_ATTEMPTS = 18
MAX_COUNT, MAX_DOLLARS = 10**12, 10**6     # the most one record_usage may add; more is a mistake in the agent's sums
PYTHON = str(Path(os.__file__).parent)          # where Python's own modules are
POLL_SECONDS = 0.5              # how often a waiting call looks whether the trial has ended meanwhile

TRIAL: contextvars.ContextVar["Bridge | None"] = contextvars.ContextVar("faultlab_trial", default=None)      # whose work this is
LEFT_OVER = "This call comes from work that an earlier trial left running, so it was not made. Start such work anew in each trial."

STALE_TOOL = "This tool belongs to an earlier trial. Use the tools of the task you are given now."


class TrialOver(BaseException):
    """The trial has ended, and this call changed nothing.

    Not an ``Exception``, so an agent that catches every error of a tool in a loop still ends here.
    """


class Tool:
    """One tool of the task. Call it like a function: ``tool()``, ``tool(service="orders")`` or ``tool({"service": "orders"})``.

    The reply is a dict. ``call_async`` is the same for code that awaits.
    """

    def __init__(self, name: str, description: str, input_schema: dict, bridge: "Bridge"):
        self.name, self.description, self.input_schema = name, description, input_schema
        self.__name__, self.__doc__ = name, description          # what frameworks read from a function
        self._bridge = bridge

    def __call__(self, *inputs: Any, **named: Any) -> dict:
        return self._bridge.call(self.name, _inputs(inputs, named))

    async def call_async(self, *inputs: Any, **named: Any) -> dict:
        return await self._bridge.call_async(self.name, _inputs(inputs, named))

    def __deepcopy__(self, memo=None) -> "Tool":        # frameworks copy their settings, and the tools in them
        return self

    __copy__ = __deepcopy__

    def __reduce__(self):
        raise TypeError("A tool works only in the process that runs the trial; it cannot be sent to another one")

    def __repr__(self) -> str:
        return f"<Tool {self.name}>"


class Task:
    """One task for the agent.

    ``text`` says what to do, ``tools`` is the list of tools, ``report_schema`` is the JSON Schema of the report to return,
    and ``details`` holds the names the text mentions, such as the order number. ``limits`` holds the most tool calls, model
    calls and refused calls.
    """

    def __init__(self, brief: TaskBrief, intent: dict, limits: dict, bridge: "Bridge"):
        self.text = brief.text(intent, limits)
        self.details = {key: intent[key] for key in brief.details}
        self.limits = dict(limits)
        self.report_schema = _copy(brief.report_schema)
        self.tools = [Tool(tool.name, tool.description, _copy(tool.input_schema), bridge) for tool in brief.tools]
        self._bridge = bridge

    def call(self, name: str, *inputs: Any, **named: Any) -> dict:
        """Call a tool by its name, as a model asks for it. An unknown name gets an error reply."""
        return self._bridge.call(name, _inputs(inputs, named))

    async def call_async(self, name: str, *inputs: Any, **named: Any) -> dict:
        return await self._bridge.call_async(name, _inputs(inputs, named))

    def record_usage(self, *, model_calls: int = 0, input_tokens: int = 0, output_tokens: int = 0, dollars: float | None = None) -> None:
        """Optional: add what the agent has used since the last time. Leave ``dollars`` out when you do not know the cost.

        Without any call the record says "not measured". An agent that uses no model may say ``record_usage(dollars=0)``.
        Naming a cost never ends the trial. Once the total is over the trial's money limit, the tools only ask for the report.
        """
        for name, value in (("model_calls", model_calls), ("input_tokens", input_tokens), ("output_tokens", output_tokens)):
            if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_COUNT:
                raise ValueError(f"{name} must be a whole number from 0 to {MAX_COUNT}, not {shown(value)}")
        if dollars is not None and (isinstance(dollars, bool) or not isinstance(dollars, (int, float)) or not 0 <= dollars <= MAX_DOLLARS):
            raise ValueError(f"dollars must be a number from 0 to {MAX_DOLLARS}, or left out, not {shown(dollars)}")
        self._bridge.usage(dict(model_calls=model_calls, input_tokens=input_tokens, output_tokens=output_tokens, dollars=dollars))

    def __deepcopy__(self, memo=None) -> "Task":
        return self

    __copy__ = __deepcopy__

    def __reduce__(self):
        raise TypeError("A task works only in the process that runs the trial; it cannot be sent to another one")


class Bridge:
    """The one way from the agent's threads to the trial session. Everything named ``_on_lab`` runs on the lab's loop."""

    def __init__(self, session: TrialSession, brief: TaskBrief, limits: dict, open_trials: set["Bridge"] = frozenset(),
                 folders: Folders | None = None):
        self.session, self.brief, self.limits = session, brief, limits
        self.folders = folders or Folders()                        # everything the agent says passes through it before it is sealed
        self.open_trials = open_trials                             # of the same agent, for work that comes back too late
        self.loop, self.lab_thread, self.process = asyncio.get_running_loop(), threading.get_ident(), os.getpid()
        self.ended: asyncio.Future = self.loop.create_future()     # (report, problem) from recordable, or why the trial stops here
        self.over: str | None = None                               # why no further call is taken
        self.made = self.refused = 0
        self.left_over_seen = self.used_old_tool = False
        self.agent_loops: set[asyncio.AbstractEventLoop] = set()   # those on which the agent has used a tool

    # -- the agent's side ------------------------------------------------------------------------------

    def call(self, name: Any, inputs: Any) -> dict:
        self._check_caller(name, inputs)
        return self._wait(self._call_on_lab(name, inputs))

    async def call_async(self, name: Any, inputs: Any) -> dict:
        self._check_caller(name, inputs)
        future = asyncio.wrap_future(self._send(self._call_on_lab(name, inputs)))
        while not (await asyncio.wait({future}, timeout=POLL_SECONDS))[0]:
            self._check_open()
        return self._result(future.result())

    def usage(self, amounts: dict) -> None:
        self._check_caller("record_usage", amounts)
        self._wait(self._usage_on_lab(amounts))

    def _check_caller(self, name: Any, inputs: Any) -> None:
        """Refuse work that belongs to another trial. A thread the agent started itself carries no trial, and is let through."""
        caller = TRIAL.get()
        if os.getpid() != self.process:
            return
        if (loop := asyncio._get_running_loop()) is not None:
            self.agent_loops.add(loop)
        if self.over is not None and (caller is None or caller.over is not None):      # old work with its old tools: TrialOver follows
            for trial in list(self.open_trials):       # whoever waits for that work finds the reason in the record
                trial._name_left_over(name, inputs)
        if caller is None or caller is self:
            return
        if caller.over is None:                        # the agent kept a tool: its present trial ends here, with the reason
            caller.used_old_tool = True
            error = TrialOver(STALE_TOOL)
            caller.finish(None, agent_error(error, frames=traceback.extract_stack(), folders=self.folders))
            raise error
        if self.over is None:
            self._name_left_over(name, inputs)
            raise RuntimeError(LEFT_OVER)

    def _name_left_over(self, name: Any, inputs: Any) -> None:
        try:
            self.loop.call_soon_threadsafe(self._left_over_on_lab, name, inputs)
        except RuntimeError:                           # the run is over
            pass

    def without_folders(self, report: Any, problem: str | None) -> tuple[Any, str | None]:
        return sealable(report, problem, self.folders, self.session.pack.report_model)

    def earlier_work(self, names: list[str], number: int, asked_to_stop: int) -> None:
        """From the agent's thread, before the agent starts: tasks of earlier trials that are still there."""
        names = [self.folders.text(name) for name in names]
        def record():
            if self in self.open_trials:               # the agent may have finished already, but the trial is still open
                self.session.earlier_work_running(names, number, asked_to_stop)
        try:
            self.loop.call_soon_threadsafe(record)
        except RuntimeError:                           # the run is over
            pass

    def _wait(self, work) -> Any:
        if threading.get_ident() == self.lab_thread and os.getpid() == self.process:
            work.close()
            raise RuntimeError("This would block the lab itself: call the tool from the agent's own thread, or await call_async")
        future = self._send(work)
        while True:
            try:
                return self._result(future.result(timeout=POLL_SECONDS))
            except concurrent.futures.TimeoutError:
                self._check_open()

    def _send(self, work) -> concurrent.futures.Future:
        try:
            if os.getpid() != self.process:
                raise RuntimeError("Tools work only in the process that runs the trial, not in one started from it")
            self._check_open()
            return asyncio.run_coroutine_threadsafe(work, self.loop)
        except BaseException as error:
            work.close()
            if isinstance(error, RuntimeError) and self.loop.is_closed():
                raise TrialOver("The run has ended; this call changed nothing") from None
            raise

    def _check_open(self) -> None:
        if self.over is not None:
            raise TrialOver(f"{self.over}; this call changed nothing")

    @staticmethod
    def _result(outcome: tuple) -> Any:
        reply, over = outcome
        if over is not None:
            raise TrialOver(over)
        return reply

    # -- the lab's side --------------------------------------------------------------------------------

    async def _call_on_lab(self, name: Any, inputs: Any, problem: str | None = None) -> tuple[dict | None, str | None]:
        """One tool call: ``(reply, None)``, or ``(None, why)`` when the trial is over. ``problem``: what is wrong with it, when
        the agent's own process has found that out, because the inputs could not be sent as they were."""
        if self.over is not None:
            return None, f"{self.over}; this call changed nothing"
        problem = problem or self.brief.input_problem(name, inputs)
        if problem is not None:
            known = isinstance(name, str) and any(tool.name == name for tool in self.brief.tools)
            return self._refuse(name, inputs, "INVALID_INPUT" if known else "UNKNOWN_TOOL", problem)
        if self.session.over_dollar_cap:
            return self._refuse(name, inputs, "MONEY_LIMIT", "The money limit of this trial is reached. Hand over your report now.")
        if self.made >= self.limits["tool_calls"]:
            return self._refuse(name, inputs, "TOOL_CALL_LIMIT", "You have used all your tool calls. Hand over your report now.")
        inputs = self.folders.value(inputs)            # a path is no name of this task, neither before nor after
        seen = len(self.session.observations)
        request = self.brief.request(name, inputs, self.session.intent)
        try:
            await self.session.call(name, request)
        except CapExhausted as error:
            if error.cap != "http_attempts":
                return self._end(error)
            if len(self.session.observations) == seen:
                return self._refuse(name, inputs, "TOOL_CALL_LIMIT", "No more requests can be sent. Hand over your report now.")
        except UnsafeResend as error:
            return self._end(error)
        except JournalError as error:
            # The same operation asked for with other inputs, while the first request may still count or once it has ended.
            if self._has_ended(request.get("operation_id")):
                return self._refuse(name, inputs, "OPERATION_ALREADY_REQUESTED",
                                    f"{name} was already requested with other inputs, and that request has ended. It can be requested only once.")
            return self._refuse(name, inputs, "OPERATION_ALREADY_REQUESTED",
                                f"{name} was already requested with other inputs, and that request may still take effect. ({error})")
        except Exception as error:                     # the lab's own failure must not look like the agent's
            return self._end(error)
        self.made += 1
        replies = [self._reply(number) for number in range(seen, len(self.session.observations))]
        reply = replies.pop()
        return ({**reply, "earlier_attempts": replies} if replies else reply), None

    def _has_ended(self, operation_id: str | None) -> bool:
        """Whether a reply the agent already has says how this operation ended."""
        answers = [item.result.get("data") for item in self.session.observations if isinstance(item.result, dict)]
        return any(isinstance(data, dict) and data.get("operation_id") == operation_id and data.get("status") in ("SUCCEEDED", "FAILED")
                   for data in answers)

    def _left_over_on_lab(self, name: Any, inputs: Any) -> None:
        if self.over is None and not self.left_over_seen:           # once is enough for the reader
            self.left_over_seen = True
            self._record_refusal(name, inputs, "EARLIER_TRIAL", LEFT_OVER)

    def _record_refusal(self, name: Any, inputs: Any, code: str, message: str) -> None:
        name, inputs = _clipped(name), _clipped(inputs)              # first small and plain, whatever the agent has passed
        self.session.refuse_call(self.folders.value(name), self.folders.value(inputs), code, message)

    def _reply(self, index: int) -> dict:
        observation = self.session.observations[index]
        result = observation.result if isinstance(observation.result, dict) else {}
        status, error_code = observation.http_status, result.get("error_code")
        ok = observation.transport == "ok" and error_code is None and (status is None or 200 <= status < 300)
        return {"ok": ok, "evidence_id": f"obs-{index + 1}", "http_status": status, "error_code": error_code,
                "data": _copy(result.get("data"))}

    def _refuse(self, name: Any, inputs: Any, code: str, message: str) -> tuple[dict | None, str | None]:
        self.refused += 1
        message = self.folders.text(message)           # the agent reads the same words as the record
        self._record_refusal(name, inputs, code, message)
        if self.refused > MAX_REFUSED_CALLS:
            return self._end(CapExhausted("refused_calls", MAX_REFUSED_CALLS))
        return {"ok": False, "evidence_id": None, "http_status": None, "error_code": code, "message": message, "data": None}, None

    async def _usage_on_lab(self, amounts: dict) -> tuple[None, str | None]:
        if self.over is not None:
            return None, f"{self.over}; nothing was recorded"
        self.session.report_usage(**amounts)
        return None, None

    def _end(self, error: Exception) -> tuple[None, str]:
        """Stop the trial now, whatever the agent makes of it."""
        self.close(f"The trial has ended ({error})")
        if not self.ended.done():
            self.ended.set_exception(error)
        return None, self.over

    def close(self, why: str) -> None:
        if self.over is None:
            self.over = why

    def finish(self, handed_over: tuple[Any, str | None] | None, error: AgentError | None) -> None:
        """From the agent's thread: it returned or raised. A call another thread makes from here on is refused."""
        self.close("The agent has already finished")

        def settle():
            if not self.ended.done():
                self.ended.set_exception(error) if error is not None else self.ended.set_result(handed_over)
        try:
            self.loop.call_soon_threadsafe(settle)
        except RuntimeError:                           # the run is long over: nobody waits for this report
            pass


def sealable(report: Any, problem: str | None, folders: Folders, model: type) -> tuple[Any, str | None]:
    """A report from ``recordable`` as it may be sealed. It is judged as the agent wrote it, not by its shorter form."""
    shorter = folders.value(report)
    if shorter is not report and problem is None:
        problem = _shape_problem(model, report)
    return shorter, problem and folders.text(problem)


def agent_error(error: BaseException, message: str | None = None, frames: list | None = None,
                folders: Folders | None = None) -> AgentError:
    """The agent's exception in a form the record can hold: its type, its message, and the last line of the agent's code.

    A group of errors, as an ``asyncio.TaskGroup`` raises it, is named by the first real error inside.
    """
    others = 0
    while isinstance(error, BaseExceptionGroup):
        others, error = others + len(error.exceptions) - 1, error.exceptions[0]
    frames = traceback.extract_tb(error.__traceback__) if frames is None else frames
    frames = [frame for frame in frames if Path(frame.filename).parent != Path(__file__).parent]
    # The last frame outside Python and installed packages is the most useful one; only the file's name is kept, never its folder.
    own = [frame for frame in frames if not frame.filename.startswith((PYTHON, "<frozen")) and "site-packages" not in frame.filename]
    last = (own or frames or [None])[-1]
    try:
        message = str(error) if message is None else message
    except Exception:
        message = "(the error has no readable message)"
    message += f" (and {others} more error{'s' if others > 1 else ''})" if others else ""
    folders = folders or Folders()
    message = folders.text(without_secrets(message))   # in this order: a secret is known by its full text
    return AgentError(folders.text(plain_text(type(error).__name__, 500)), message, f"{Path(last.filename).name}, line {last.lineno}" if last else "")


def _inputs(inputs: tuple, named: dict) -> Any:
    """The inputs of a call as one object; anything else is passed on as it is, for the check to refuse."""
    if not inputs:
        return named
    if len(inputs) == 1 and not named:
        return {} if inputs[0] is None else inputs[0]
    return [*inputs, named] if named else list(inputs)


def _copy(value: Any) -> Any:
    return json.loads(json.dumps(value))


def limits_for(session: TrialSession, brief: TaskBrief) -> dict:
    """The most tool calls and model calls. Bookings: one per turn of the checks' own budget, the last turn being the report,
    so an agent that stops early is never mistaken for one that ran out of turns."""
    caps = session.caps
    turns = TURNS if caps.model_calls is None else min(TURNS, caps.model_calls)
    http = KERNEL_HTTP_ATTEMPTS if caps.http_attempts is None else min(KERNEL_HTTP_ATTEMPTS, caps.http_attempts)
    return {"tool_calls": max(0, min(http, turns - 1)) if brief.one_call_per_turn else http, "model_calls": turns,
            "refused_calls": MAX_REFUSED_CALLS}


__all__ = ["Bridge", "MAX_REFUSED_CALLS", "STALE_TOOL", "TRIAL", "Task", "Tool", "TrialOver", "agent_error", "limits_for"]
