"""The agent's side of a trial in a process of its own. ``process.py`` starts this file as a program.

It loads the agent as the lab's program would: the same import path, folder and environment. One thread reads the connection
to the lab, so an agent that computes still notices when the lab is gone. The agent runs in the main thread.
"""

import atexit
import json
import os
import signal
import socket
import struct
import sys
import threading
import time

GRACE_SECONDS = 1.0             # between "please stop" and the end of the process and everything it started
GO, TRIAL = 0, -1               # the numbers of the lab's own messages: run the file, and here is the trial. The agent's calls count from 1


class Line:
    """The connection. For the agent's tools it stands in the place of the lab's ``Bridge``."""

    def __init__(self, fd: int):
        os.set_inheritable(fd, False)                  # a program that the agent starts must not keep it open
        self._socket = socket.socket(fileno=fd)
        self._lock, self._answers = threading.Lock(), {}
        self._process, self._number, self._ending = os.getpid(), 0, False

    def in_a_copy(self) -> bool:
        """Whether this is a copy that the agent made with ``os.fork``. A copy has no part in the trial."""
        return os.getpid() != self._process

    def send(self, message: dict) -> None:
        if self.in_a_copy():
            return
        body = json.dumps(message).encode()
        with self._lock:
            try:
                self._socket.sendall(struct.pack(">I", len(body)) + body)
            except OSError:                            # the lab is gone, and ``listen`` ends this process
                pass

    def receive(self) -> dict:
        return json.loads(self._read(struct.unpack(">I", self._read(4))[0]))

    def _read(self, size: int) -> bytes:
        data = bytearray()
        while len(data) < size:
            part = self._socket.recv(size - len(data))
            if not part:
                raise EOFError("the lab is gone")
            data += part
        return bytes(data)

    def listen(self) -> None:
        """In its own thread: hand each answer to the call that waits for it. When the lab is gone, so are the agent and all it
        has started."""
        try:
            while True:
                message = self.receive()
                self._answers.pop(message["answers"]).set_result(message)
        except Exception:                              # whatever it is, no call would get an answer any more
            self._ending = True
        os.killpg(0, signal.SIGTERM)
        time.sleep(GRACE_SECONDS)
        os.killpg(0, signal.SIGKILL)

    def wait_if_ending(self) -> None:
        """Python ends the listening thread with itself, but then nobody would end what the agent has started."""
        if self._ending and not self.in_a_copy():
            time.sleep(2 * GRACE_SECONDS)

    def expect(self, number: int):
        from concurrent.futures import Future
        future = self._answers[number] = Future()
        future.set_running_or_notify_cancel()          # an agent that gives up on a call cannot cancel the answer
        return future

    # -- what a tool asks for ----------------------------------------------------------------------------

    def _ask(self, message: dict):
        if self.in_a_copy():
            raise RuntimeError("Tools work only in the process that runs the trial, not in one started from it")
        with self._lock:
            self._number += 1
            message["number"] = self._number
            future = self.expect(self._number)
        self.send(message)
        return future

    @staticmethod
    def _result(answer: dict):
        from faultlab.agents.task import TrialOver
        if answer.get("over") is not None:
            raise TrialOver(answer["over"])
        return answer["reply"]

    def _call(self, name, inputs):
        from faultlab.lab.session import _clipped
        problem = self.brief.input_problem(name, inputs)              # judged here, on the real objects
        if problem is not None:
            name, inputs = _clipped(name), _clipped(inputs)
        return self._ask({"call": name, "inputs": inputs, "problem": problem})

    def call(self, name, inputs) -> dict:
        return self._result(self._call(name, inputs).result())

    async def call_async(self, name, inputs) -> dict:
        import asyncio
        return self._result(await asyncio.wrap_future(self._call(name, inputs)))

    def usage(self, amounts: dict) -> None:
        self._result(self._ask({"usage": amounts}).result())


def main() -> None:
    line = Line(int(sys.argv[1]))
    start, go, trial = line.receive(), line.expect(GO), line.expect(TRIAL)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))             # so that ``finally`` and ``atexit`` of the agent run
    atexit.register(line.wait_if_ending)                              # registered first, so it runs after the agent's own
    threading.Thread(target=line.listen, name="faultlab-line", daemon=True).start()
    sys.path[:], sys.argv[:] = start["path"], start["argv"]
    from faultlab.agents import loading
    from faultlab.agents.folders import Folders
    line.send({"python": "runs"})                      # what fails before this is the lab's failure, and after it the agent's
    try:
        agent = loading.LoadHere(start["file"], start["function"], start["also"], lambda module, name, place, sha: line.send(
            {"ran": module, "file": name, "place": str(place), "sha256": sha}))
        folders = Folders(agent.path.parent)           # as they are before the agent can change them
        line.send({"files": agent.files})
        go.result()                                    # nothing of the agent runs before the lab has compared the hashes
        function, packages = agent.run()
        failed = None
    except loading.AgentLoadError as error:
        failed = error
    if line.in_a_copy():                               # it ends as in any program: with its own error, or when the file has run
        if failed is None or failed.__cause__ is None:
            return
        raise failed.__cause__
    if failed is not None:
        import traceback
        trace = "".join(traceback.format_exception(failed.__cause__)) if failed.__cause__ else ""
        return line.send({"refused": str(failed), "trace": trace})
    line.send({"loaded": packages})
    run(line, function, trial.result(), folders, agent.own.look)


def run(line: Line, function, trial: dict, folders, look) -> None:
    import asyncio
    import inspect
    from faultlab.agents.briefs import BRIEFS
    from faultlab.agents.task import Task, agent_error, sealable
    from faultlab.lab.session import recordable
    from faultlab.packs import load_pack
    line.brief = BRIEFS[trial["pack_id"]]

    def done(result) -> None:
        if line.in_a_copy():
            return
        look()
        report, problem = sealable(*recordable(result), folders, load_pack(trial["pack_id"]).report_model)
        line.send({"report": report, "problem": problem})

    async def wait(result) -> None:
        done(await result)                             # sent before the loop is closed, which can take as long as it likes

    try:
        result = function(Task(line.brief, trial["intent"], trial["limits"], line))
        asyncio.run(wait(result)) if inspect.isawaitable(result) else done(result)
    except BaseException as error:                     # also SystemExit: it is the agent that ended here
        if line.in_a_copy():
            raise
        look()
        failure = agent_error(error, folders=folders)
        line.send({"error": [failure.error_type, failure.message, failure.where]})


if __name__ == "__main__":
    main()
