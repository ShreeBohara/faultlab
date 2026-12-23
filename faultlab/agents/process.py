"""The lab's side of an agent that runs in a process of its own, a new one for each trial.

The lab never imports the agent's code. It starts ``child.py`` with one end of a private connection, and answers the calls that
arrive there as they come. At the end of the trial it ends the process and everything in its group. Only a program that the
agent has put into a session of its own goes on.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import signal
import socket
import struct
import subprocess
import sys

from faultlab.agents.briefs import BRIEFS
from faultlab.agents.child import GRACE_SECONDS, TRIAL
from faultlab.agents.function_agent import FunctionAgent, _with_evidence_ids
from faultlab.agents.own_files import Clash
from faultlab.agents.task import POLL_SECONDS, Bridge, limits_for
from faultlab.core import FaultLabError
from faultlab.lab.session import AgentError, ProtocolError, TrialSession

LOAD_SECONDS = 120.0            # the most the agent's file may take to load: a large library on a cold disk can take a minute
MAX_MESSAGE_BYTES = 16 * 1024 * 1024
NO_MESSAGE = "the agent's process sent something that is not a message"


class AgentNotReady(FaultLabError):
    """The trial has ended before the agent could begin. That is no result of the agent."""


class AgentProcess:
    """One process with the agent loaded in it."""

    def __init__(self, file: Path, function: str):
        ours, theirs = socket.socketpair()
        try:
            self._process = subprocess.Popen(          # -P: this folder is not on the import path; -u: no ``print`` is lost
                [sys.executable, *subprocess._args_from_interpreter_flags(), "-P", "-u", str(Path(__file__).with_name("child.py")),
                 str(theirs.fileno())], pass_fds=[theirs.fileno()], start_new_session=True)
        except BaseException:
            ours.close()
            raise
        finally:
            theirs.close()
        self._socket, self._writer, self._said_last = ours, None, False
        self._start = {"path": _texts(sys.path), "argv": _texts(sys.argv), "file": str(file), "function": function}

    async def load(self) -> dict:
        """The first answer: ``loaded`` with the hashes of the agent's helper files, or ``refused`` with the reason."""
        self._reader, self._writer = await asyncio.open_connection(sock=self._socket)
        await self.send(self._start)
        try:
            async with asyncio.timeout(LOAD_SECONDS):
                try:
                    await self.receive()
                except AgentError as error:
                    raise AgentNotReady(f"Python could not be started for the agent: {error.message}") from None
                return await self.receive()
        except TimeoutError:
            raise AgentNotReady(f"it was not loaded within {LOAD_SECONDS:.0f} seconds") from None

    async def send(self, message: dict) -> None:
        body = json.dumps(message).encode()
        try:
            self._writer.write(struct.pack(">I", len(body)) + body)
            await self._writer.drain()
        except ConnectionError:                        # it has ended: ``receive`` says how
            pass

    async def receive(self) -> dict:
        reading = asyncio.ensure_future(self._read())
        try:
            while not (await asyncio.wait({reading}, timeout=POLL_SECONDS))[0]:
                if self._process.poll() is not None:   # a program it started may still hold the connection open
                    await asyncio.wait({reading}, timeout=POLL_SECONDS)
                    break
            if reading.done():
                return reading.result()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        except (ValueError, RecursionError):
            raise AgentError("AgentProcessFailed", NO_MESSAGE) from None
        finally:
            reading.cancel()
        raise AgentError("AgentProcessEnded", f"the agent's process ended without a report ({await self._how()})")

    async def _read(self) -> dict:
        size, = struct.unpack(">I", await self._reader.readexactly(4))
        if size > MAX_MESSAGE_BYTES:
            raise ValueError("too long")
        message = json.loads(await self._reader.readexactly(size))
        if not isinstance(message, dict):
            raise ValueError("not a message")
        self._said_last = not message.keys().isdisjoint(("report", "error", "refused"))
        return message

    async def _how(self) -> str:
        await self._exit(GRACE_SECONDS)
        code = self._process.poll()
        if code is None:
            return "it closed the connection"
        try:
            return f"exit code {code}" if code >= 0 else f"signal {signal.Signals(-code).name}"
        except ValueError:
            return f"signal {-code}"

    async def _exit(self, seconds: float) -> None:
        end = asyncio.get_running_loop().time() + seconds
        while self._process.poll() is None and asyncio.get_running_loop().time() < end:
            await asyncio.sleep(0.01)

    async def end(self) -> None:
        """End it and all it has started, whatever interrupts this. If it is still at work, it is told to stop first."""
        try:
            if not self._said_last:
                self._signal(signal.SIGTERM)
            await self._exit(GRACE_SECONDS)
        finally:
            self.kill()
            self._process.wait()
            self._writer.close() if self._writer is not None else self._socket.close()

    def kill(self) -> None:
        self._signal(signal.SIGKILL)

    def _signal(self, number: int) -> None:
        try:
            os.killpg(self._process.pid, number)
        except (ProcessLookupError, PermissionError):  # nothing is left; a Mac says the second when only a dead process is
            pass


def _tell(session: TrialSession, what: str) -> None:
    """Starting and ending the process is not the agent's time. ``agent_starts`` and ``agent_ends`` come with package 3."""
    getattr(session, what, lambda: None)()


def _texts(entries: list) -> list[str]:
    """Without what Python ignores as well: a ``Path`` on ``sys.path``, for example."""
    return [entry for entry in entries if isinstance(entry, str)]


def load_once(file: Path, function: str) -> dict:
    """Load the agent in a process that ends at once, to find out before the first trial whether it can be loaded."""
    process = AgentProcess(file, function)

    async def load():
        try:
            return await process.load()
        finally:
            await process.end()
    other_thread = ThreadPoolExecutor(1)               # the caller may be inside an event loop
    try:
        return other_thread.submit(asyncio.run, load()).result()
    except BaseException:                              # also Ctrl-C: the thread ends as soon as the process has
        process.kill()
        raise
    finally:
        other_thread.shutdown(wait=False)


class PathAgent(FunctionAgent):
    """An agent named by its path. Its identity is made as for a function; each trial runs in a new process."""

    def __init__(self, file: Path, **identity):
        super().__init__(None, folder=file.parent, **identity)
        self._file, self._name = file, identity["function_name"]

    async def act(self, session: TrialSession) -> None:
        brief = BRIEFS.get(session.pack.pack_id)
        if brief is None:
            raise ProtocolError(f"No task text is written for {session.pack.pack_id}")
        session.expect_reported_usage()
        bridge = Bridge(session, brief, limits_for(session, brief), folders=self._folders)
        process, ready = AgentProcess(self._file, self._name), False
        try:
            loaded = await process.load()
            if "loaded" not in loaded:
                raise AgentError("AgentLoadError", self._folders.text(str(loaded.get("refused"))))
            if loaded["loaded"] != {"": self.digest, **self.own_files}:
                self._own._found = Clash("The files of the agent have changed since it was loaded. Start the program again.")
                raise AgentError("WrongHelperFile", self._own._found.short)          # the worker looks at ``_found`` too
            ready = True
            _tell(session, "agent_starts")
            await process.send({"answers": TRIAL, "pack_id": brief.pack_id, "limits": bridge.limits,
                                "intent": {key: session.intent[key] for key in ("task_text", *brief.details)}})
            report, problem = await self._answer(process, bridge)
            _tell(session, "agent_ends")
            bridge.close("The trial has ended")
            session.submit(_with_evidence_ids(report, session) if brief.cites_evidence_ids else report, problem)
        except AgentError as error:
            session.agent_failed(error)
            raise
        except asyncio.CancelledError:
            if not ready:
                raise AgentNotReady("The trial has ended before the agent was loaded") from None
            raise
        finally:
            bridge.close("The trial has ended")
            await process.end()

    @staticmethod
    async def _answer(process: AgentProcess, bridge: Bridge) -> tuple:
        """Answer the agent's calls, one at a time in the order they arrive, until it hands over its report."""
        while True:
            message = await process.receive()
            match message:
                case {"report": report, "problem": problem}:
                    return report, problem
                case {"error": [str(kind), str(text), str(where)]}:
                    raise AgentError(kind, text, where)
                case {"usage": dict(amounts), "number": int(number)}:
                    reply, over = await bridge._usage_on_lab(amounts)
                case {"call": name, "inputs": inputs, "problem": problem, "number": int(number)}:
                    reply, over = await bridge._call_on_lab(name, inputs, problem)
                case _:
                    raise AgentError("AgentProcessFailed", NO_MESSAGE)
            await process.send({"answers": number, "reply": reply, "over": over})
            if bridge.ended.done():                    # the lab has ended the trial, and says why
                bridge.ended.result()


__all__ = ["AgentNotReady", "AgentProcess", "PathAgent", "load_once"]
