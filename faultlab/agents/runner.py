"""The thread and event loop an agent runs in: one for all its trials.

A client, a lock or a database connection that an agent makes once belongs to the event loop or the thread it was made in, so
every trial of one loaded agent runs in the same thread, on the same loop. The loop also runs between trials, for a client's own
background work. A trial that does not come back leaves its runner stuck; the next trial then gets a new one. That trial and
every later one is told so, because what the agent kept from before stays lost.
"""

from __future__ import annotations

import asyncio
import threading
from typing import Callable

PATIENCE_SECONDS = 0.5          # how long a trial waits for one before it that was cut off; the wait counts as its own time
WAKING_SECONDS = 2.0            # the same after an agent that came back by itself: only a very busy machine needs more than a moment
CLOSING_SECONDS = 5.0           # how long a runner that ends waits for the tasks it stops
STUCK = "an earlier trial of this agent was still running"
STOPPED = "an earlier trial stopped the agent's event loop"
OVERLAP = "another trial of this agent was running at the same time"
ASKED_TO_STOP = "an earlier trial of this agent was cut off or ended with an error, and the tasks it had left running were asked to stop"


class Job:
    """One trial's work for a runner. ``work(runner)`` runs in the runner's thread, at most once: each hand-over has its own
    ticket, and only the latest one counts."""

    def __init__(self, work: Callable[["Runner"], None]):
        self.work, self.lab_loop, self.taken = work, asyncio.get_running_loop(), asyncio.Event()
        self.holds_kept_runner = False
        self.ticket: object | None = object()          # None once a runner has begun, or the lab has given up
        self._lock = threading.Lock()

    def take_back(self) -> bool:
        """Make the job free for another runner; False when one has already begun it."""
        with self._lock:
            if self.ticket is None:
                return False
            self.ticket = object()
            return True

    def withdraw(self) -> None:
        with self._lock:
            self.ticket = None

    def run(self, runner: "Runner", ticket: object) -> None:
        with self._lock:
            if self.ticket is not ticket:
                return
            self.ticket = None
        try:
            self.lab_loop.call_soon_threadsafe(self.taken.set)
        except RuntimeError:                           # the lab's run is over, and with it this trial
            return
        self.work(runner)


class Runner:
    """A daemon thread with an event loop: one that never comes back is left behind and cannot hold up the exit."""

    def __init__(self, *notes: str):
        self.notes = list(notes)                       # what every trial in this runner has to know
        self.loop = asyncio.new_event_loop()
        self.loop.set_exception_handler(_report_problem)
        self.broken = False                            # its loop was stopped in the middle of a trial
        self._inbox: asyncio.Queue = asyncio.Queue()
        threading.Thread(target=self._main, name="faultlab-agent", daemon=True).start()

    def note(self, text: str) -> None:
        if text not in self.notes:
            self.notes.append(text)

    def submit(self, job: Job | None) -> None:
        try:
            self.loop.call_soon_threadsafe(self._inbox.put_nowait, job and (job, job.ticket))
        except RuntimeError:                           # it has ended: the job is never taken
            pass

    def retire(self) -> None:
        """End the thread once it has nothing left to do."""
        self.submit(None)

    def _main(self) -> None:
        following = None
        while not (self.broken or self.loop.is_closed()):
            following = following or self.loop.create_task(self._inbox.get())
            try:
                self.loop.run_until_complete(following)
            except BaseException:                      # something an earlier trial left running raised SystemExit, or stopped the loop
                continue
            item, following = following.result(), None
            if item is None:
                break
            job, ticket = item
            job.run(self, ticket)
            del item, job                              # an idle runner keeps nothing of the last trial
        self._close()

    def _close(self) -> None:
        if self.loop.is_closed():
            return
        self.loop.set_exception_handler(lambda loop, context: None)
        try:
            left = asyncio.all_tasks(self.loop)
            for task in left:
                task.cancel()
            if left:
                self.loop.run_until_complete(asyncio.wait(left, timeout=CLOSING_SECONDS))
            self.loop.run_until_complete(self.loop.shutdown_asyncgens())
        except BaseException:
            pass
        finally:
            self.loop.close()


def _report_problem(loop: asyncio.AbstractEventLoop, context: dict) -> None:
    """Python's usual report on stderr, except for leftover work that was stopped because its trial is over."""
    from faultlab.agents.task import TrialOver
    if not isinstance(context.get("exception"), TrialOver):
        loop.default_exception_handler(context)


class Runners:
    """The runner one loaded agent keeps, and the replacements it needs."""

    def __init__(self):
        self._lock, self._kept, self._in_use = threading.Lock(), None, False
        self._cut_off = False                          # the lab ended the last trial, so its agent may still be running

    async def start(self, job: Job, most: float) -> list[str]:
        """Run the job, after waiting for the kept runner for at most ``most`` seconds. Returns what can have broken the things
        the agent kept from earlier trials; normally nothing."""
        with self._lock:
            overlap, self._in_use = self._in_use, True
            job.holds_kept_runner = not overlap
        if overlap:
            extra = Runner(OVERLAP)
            extra.submit(job)
            extra.retire()
            return list(extra.notes)
        why = []
        if self._kept is not None:
            if self._kept.broken or self._kept.loop.is_closed():
                why = [STOPPED]
            else:
                patience = min(PATIENCE_SECONDS if self._cut_off else WAKING_SECONDS, most)
                self._kept.submit(job)
                try:
                    await asyncio.wait_for(job.taken.wait(), patience)
                    return list(self._kept.notes)
                except TimeoutError:
                    if not job.take_back():            # begun at the last moment
                        return list(self._kept.notes)
                    why = [STUCK]
            self._kept.retire()
        self._kept = Runner(*why)
        self._kept.submit(job)
        return why

    def finished(self, job: Job, cut_off: bool) -> None:
        """The lab is done with this trial, whether or not the agent has come back."""
        job.withdraw()
        if job.holds_kept_runner:
            with self._lock:
                self._in_use, job.holds_kept_runner, self._cut_off = False, False, cut_off

    def close(self) -> None:
        if self._kept is not None:
            self._kept.retire()


__all__ = ["ASKED_TO_STOP", "Job", "Runner", "Runners"]
