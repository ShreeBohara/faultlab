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
from faultlab.agents.child import GO, GRACE_SECONDS, TRIAL
from faultlab.agents.function_agent import OwnAgent, _with_evidence_ids
from faultlab.agents.task import POLL_SECONDS, Bridge, limits_for
from faultlab.core import FaultLabError
from faultlab.lab.session import AgentError, ProtocolError, TrialSession

END_SECONDS = 30.0              # for the end of the process; it needs hardly more than GRACE_SECONDS
LOAD_SECONDS = 120.0            # the most the agent's file may take to load: a large library on a cold disk can take a minute
MAX_MESSAGE_BYTES = 16 * 1024 * 1024
NO_MESSAGE = "the agent's process sent something that is not a message"


class AgentNotReady(FaultLabError):
    """The trial has ended before the agent could begin. That is no result of the agent."""


class AgentRefused(Exception):
    """The agent cannot be loaded. ``trace``: where its own code failed, if it did; ``ran``: some of it has run."""

    def __init__(self, why: str, trace: str, ran: bool):
        super().__init__(why)
        self.trace, self.ran = trace, ran


class AgentProcess:
    """One process with the agent loaded in it."""

    def __init__(self, file: Path, function: str, also: dict[str, str] | None = None, earlier: dict[str, tuple[str, str]] | None = None):
        """``also``: the places of files that ``load`` has to compare as well. ``earlier``: what earlier processes have loaded from
        other folders than the agent's own, such as its ``src/``: module -> its file's name and hash. This one adds to it."""
        ours, theirs = socket.socketpair()
        try:
            self._process = subprocess.Popen(          # -P: this folder is not on the import path; -u: no ``print`` is lost
                [sys.executable, *subprocess._args_from_interpreter_flags(), "-P", "-u", str(Path(__file__).with_name("child.py")),
                 str(theirs.fileno())], pass_fds=[theirs.fileno()], start_new_session=True)
        except OSError as error:
            ours.close()
            raise AgentNotReady(f"Python could not be started for the agent: {error}") from None
        finally:
            theirs.close()
        self._socket, self._writer, self._said_last = ours, None, False
        self._earlier = {} if earlier is None else earlier
        self.ran: dict[str, str] = {}                  # what this process has loaded from other folders: name -> hash of what ran
        self.places: dict[str, str] = {}               # and where these files are
        self._start = {"path": _texts(sys.path), "argv": _texts(sys.argv), "file": str(file), "function": function, "also": also or {}}

    async def load(self, known: dict[str, str] | None = None) -> tuple[dict, dict]:
        """Have the agent's file run. Gives the hash of each of its files, and the versions of the packages it imports.

        ``known``: the hashes from the first time. If a file has changed since, ``FilesChanged`` comes before any of it runs."""
        self._reader, self._writer = await asyncio.open_connection(sock=self._socket)
        await self.send(self._start)
        try:
            async with asyncio.timeout(LOAD_SECONDS):
                try:
                    await self.receive()
                except AgentError as error:
                    raise AgentNotReady(f"Python could not be started for the agent: {error.message}") from None
                files = (await self._step("files"))["files"]
                if known is not None and files != known:
                    raise FilesChanged(files, known)
                await self.send({"answers": GO})
                return files, (await self._step("loaded", ran=True))["loaded"]
        except TimeoutError:
            raise AgentNotReady(f"it was not loaded within {LOAD_SECONDS:.0f} seconds") from None

    async def _step(self, name: str, ran: bool = False) -> dict:
        message = await self.receive()
        if "refused" in message:
            raise AgentRefused(str(message["refused"]), str(message.get("trace", "")), ran)
        if not isinstance(message.get(name), dict):
            raise AgentError("AgentProcessFailed", NO_MESSAGE)
        return message

    async def send(self, message: dict) -> None:
        body = json.dumps(message).encode()
        try:
            self._writer.write(struct.pack(">I", len(body)) + body)
            await self._writer.drain()
        except ConnectionError:                        # it has ended: ``receive`` says how
            pass

    async def receive(self) -> dict:
        """The next message, apart from those that say which file runs. ``FilesChanged`` when an earlier process ran another one."""
        while "ran" in (message := await self._receive()):
            match message:
                case {"ran": str(module), "file": str(name), "place": str(place), "sha256": str(sha)}:
                    self.ran[name], self.places[name] = sha, place
                    before = self._earlier.setdefault(module, (name, sha))
                    if before != (name, sha):
                        raise FilesChanged({name: sha}, dict([before]))
                case _:
                    raise AgentError("AgentProcessFailed", NO_MESSAGE)
        return message

    async def _receive(self) -> dict:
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
        raise AgentError("AgentProcessEnded", f"the agent's process ended ({await self._how()})")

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


class FilesChanged(FaultLabError):
    """A trial would run other code than the plan names, so it does not begin; or it runs other code than an earlier one."""

    def __init__(self, files: dict[str, str], known: dict[str, str]):
        names = sorted(name for name in {*files, *known} if files.get(name) != known.get(name))
        super().__init__(f"{', '.join(names)[:300]} changed after this agent was loaded, so its trials do not all run the same code. "
                         "Start the program again.")


def _texts(entries: list) -> list[str]:
    """Without what Python ignores as well: a ``Path`` on ``sys.path``, for example."""
    return [entry for entry in entries if isinstance(entry, str)]


def load_once(file: Path, function: str) -> tuple[dict, dict, dict, dict]:
    """Load the agent in a process that ends at once, to find out before the first trial whether it can be loaded.

    Gives the hash of each of its files; what it loaded from other folders, as ``earlier``; the places of these files; and the
    versions of the packages it imports."""
    earlier: dict[str, tuple[str, str]] = {}
    process = AgentProcess(file, function, earlier=earlier)

    async def load():
        try:
            files, packages = await process.load()
            return files, earlier, process.places, packages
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


class PathAgent(OwnAgent):
    """An agent named by its path. Each trial runs in a new process. The first four values are those of ``load_once``.

    Its identity is what showed when it was loaded first. A file from another folder that its function imports shows only in a
    trial: from then on it is in ``own_files``, and a later trial that loads another one in its place has no result.
    """

    def __init__(self, file: Path, function: str, files: dict[str, str], earlier: dict[str, tuple[str, str]], also: dict[str, str],
                 packages: dict[str, str | None], *, settings: dict | None, model: str | None):
        self._file, self._name, self._also, self._earlier = file, function, also, earlier
        self._files = {**files, **dict(earlier.values())}                       # compared before anything of a trial runs
        self._beside = {name: sha for name, sha in files.items() if name != file.name}
        self._loaded_first = {name: sha for name, sha in self._files.items() if name != file.name}
        self.packages, self.wrong_file = packages, None
        super().__init__(file_name=file.name, function_name=function, file_sha256=files[file.name], settings=settings, model=model,
                         own_files=self._loaded_first, folder=file.parent)

    async def act(self, session: TrialSession) -> None:
        brief = BRIEFS.get(session.pack.pack_id)
        if brief is None:
            raise ProtocolError(f"No task text is written for {session.pack.pack_id}")
        session.expect_reported_usage()
        bridge = Bridge(session, brief, limits_for(session, brief), folders=self._folders)
        self.own_files, self.wrong_file = self._loaded_first, None              # first: starting the process can fail
        session.agent_prepares(LOAD_SECONDS + END_SECONDS)                      # starting and ending the process is not its time
        process, ready = AgentProcess(self._file, self._name, self._also, self._earlier), False
        try:
            try:
                _, self.packages = await process.load(self._files)
            except AgentRefused as refused:
                if not refused.ran:                    # it could be read when the batch began
                    raise FilesChanged({}, {self._file.name: ""}) from None
                raise AgentError("AgentLoadError", self._folders.text(str(refused))) from None
            ready = True
            session.agent_starts()
            await process.send({"answers": TRIAL, "pack_id": brief.pack_id, "limits": bridge.limits,
                                "intent": {key: session.intent[key] for key in ("task_text", *brief.details)}})
            report, problem = await self._answer(process, bridge)
            bridge.close("The trial has ended")
            session.submit(_with_evidence_ids(report, session) if brief.cites_evidence_ids else report, problem)
        except AgentError as error:
            session.agent_failed(error)
            raise
        except FilesChanged as error:                  # not an ``AgentError``: this is no result of the agent
            self.wrong_file = str(error)
            session.agent_failed(AgentError("WrongHelperFile", self.wrong_file))
            raise
        except asyncio.CancelledError:
            if not ready:
                raise AgentNotReady("The trial has ended before the agent was loaded") from None
            raise
        finally:
            if ready:
                session.agent_ends(END_SECONDS)
            bridge.close("The trial has ended")
            if ready or process.ran:
                self.own_files = {**self._beside, **process.ran}
                helpers = {module.partition(".")[0] for module in self._earlier}
                self.packages = {name: version for name, version in self.packages.items() if name not in helpers}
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


__all__ = ["AgentNotReady", "AgentProcess", "AgentRefused", "FilesChanged", "PathAgent", "load_once"]
