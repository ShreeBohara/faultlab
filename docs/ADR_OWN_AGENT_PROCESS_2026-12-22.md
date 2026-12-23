# ADR: should every own agent run in a process of its own?

Date: 2026-12-22. Status: accepted and built on 2026-12-22. The next section says what was built. The text after it is the note that
was decided on, and describes the state before that work.

## As built

**An agent named by its path (`my_agent.py:agent`) runs in a new process for each trial. An agent given as a function runs in the
user's program, as before.** The code is in `faultlab/agents/process.py` (the lab's side) and `child.py` (the agent's side).

- **The lab never imports the agent's file,** also not to load it. `load_agent` starts a process that loads the file, says what it
  found, and ends. So the top level of the file runs once at the start and once more for each trial: **no paid calls there.**
- **The end of a trial.** The process is asked to stop. One second later it is ended, with everything in its group. If the lab itself
  dies, also through `kill -9`, the process notices and ends in the same way.
- **Every way to end is the agent's own** and the batch goes on: `sys.exit`, `os._exit`, a crash in C code, killed for its memory, or
  nonsense on the connection. What the agent reported before that still counts. A Python that cannot start, and a file that takes more
  than two minutes to load, are not blamed on the agent (`AgentNotReady`).
- **Files.** Each trial compares the hashes of the agent's files before any of its code runs. After a change the trial ends as
  `FilesChanged`, with a sentence that names the file, and is not scored.
- **Helpers in another folder,** such as a `src/` that the agent opens itself, show only when the agent's code runs. The process
  reads such a file, runs exactly what it read, and tells the lab its name and hash at that moment, so this holds also for a trial
  that crashes or runs out of time. If an earlier trial ran another file under that name, or another content, the trial ends there as
  `FilesChanged`: before the agent has its task when the import is at the top of the file. Only what both trials loaded is compared.
- **What the identity cannot know.** The agent's identity is fixed before the first trial, from what loading its file shows. A helper
  imported at the top belongs to it, also one in `src/`. A helper from `src/` that only the function imports does not, and neither does
  a module whose name is put together while the agent runs. These are in the record of each trial that loads them.
- **Copies made with `os.fork()`** say nothing to the lab. They end as in any Python program, with their own exit code and traceback.
- **What the lab can read:** `own_files` (name and hash of each helper; after a trial, of those that this trial had), `packages`
  (what the agent imports, with versions, as its own process found them) and `wrong_file` (None, or why nobody may score the trial).
  Both kinds of agent have them.

**The same records both ways.** One set of tests runs the same agents as a path and as a function, and compares the whole record:
both tasks on all 14 public cases, refused calls, errors, reports, costs, shortened folders and removed secrets.

**Differences that stay:**

| | Named by its path | Given as a function |
|---|---|---|
| Kept between trials | nothing | clients, locks and caches |
| Start of each trial | at least 0.3 s, plus the agent's own imports. It does not count as the agent's time once package 3 is merged | nothing |
| The time limit | ends the process and all its threads and programs | asks its tasks to stop, also those on a loop of its own that has used a tool. Threads go on |
| `os._exit`, a crash in C code | ends the trial | ends the lab |
| Two agents with a `tools.py` each | fine | refused, or noticed when it has run |
| `print` | shown at once. pytest's `capfd` sees it, `capsys` does not | both see it |
| Mocks and closures of a test | do not work | work |
| Windows | not yet: a clear message says to give the function | works as before |

**Limits.** A program that the agent puts into a session of its own goes on. A compiled helper, or a file that the agent loads by
its place (`spec_from_file_location`), is read when loading or the trial ends, not when it runs. Helpers that only a copy or
another program of the agent loads are not seen. An agent that writes new code into its own folder in each trial and imports it
has no result from the second one on; code written into the folder for temporary files does not count. A changed file ends every
remaining trial before anything runs, but does not stop the batch at once; that would be a change in the command line. If an agent
changes its own files while it runs, the next trial is refused. The agent's process gets the lab's folder, environment, `sys.path`
and `sys.argv`, but not an import hook that the program added to `sys.meta_path` itself. Only the agent's files are compared
before each trial: somebody who edits FaultLab's own code during a batch gets the new code in the next process, while the record
names the old one.

**Corrected:** the cost table below gives 0.06 s for a new process. That prototype took less over than the real one, which loads the
part of FaultLab the agent needs. The real figure is at least 0.3 s on a quiet machine.

**Closed by this:** R4, P3, S2, S6 and S7 for path agents; S3 and S4 for both (tried in all four orders of path and function).

Today an own agent runs inside the lab's program, in one lasting thread with one event loop. Many cases from the reviews of
package 2 come from this sharing. The alternatives are one process for all trials of an agent, or a new process for each trial.

## Which known cases disappear

"Tried" means run in a throwaway prototype. The other answers were not run; they follow from two processes sharing no modules.

| Case | Today | Per agent | Per trial |
|---|---|---|---|
| A1: a kept client or lock breaks in the next trial (a lock tried) | solved by the lasting loop | the same solution is still needed | gone: nothing is kept |
| A2: kept tools of an earlier trial (tried) | a clear error | the same solution is still needed | gone |
| S1: stopping leftovers breaks a kept client | solved, except after the time limit | the same solution is still needed | gone |
| R4: a plain function with `asyncio.run` goes on after the time limit (tried) | **open** | gone, killed; the next trial gets a new process | gone, killed |
| Threads that go on after a trial (tried) | **open** | open after a normal end, until the agent's process ends | gone |
| S2, P2: two agents share a helper file | refused in all known forms | gone | gone |
| S6: two agents at the same time (tried) | **open**, one runs the other's file | gone | gone |
| S7: a late `src/` finds another agent's helper | **open**, but the record is true | gone | gone |
| P3: loading an agent replaces the user's own module | **open** | gone | gone |
| S3, S4: a healthy second agent is refused | **open** | gone | gone |
| The agent ends its program, as `os._exit` or a crash in C code does (`os._exit` tried) | **open**, the whole batch dies | the trial fails, the batch goes on | the same |

S2, P2, S3, S4, S6, S7 and P3 need two agents, or the agent and the user's own code, in one program. A command that runs one agent
does not meet them. For such a command the gains are R4, leftover threads, crashes, and trials that cannot influence each other.

No way stops a program that the agent itself started in a session of its own (tried: it went on in all three).

## What it costs

One whole trial with a scripted agent, 24 of each, taken in turns. The Mac was very busy (load near 39), so the fastest trial is
the best guide.

| Agent | Today: fastest / median | Per agent | Per trial |
|---|---|---|---|
| orders | 73 / 128 ms | 73 / 114 ms | 134 / 162 ms |
| bookings | 89 / 168 ms | 78 / 195 ms | 152 / 237 ms |
| orders, and the file imports `openai` | 80 / 233 ms | 129 / 234 ms | 1,300 / 2,108 ms |

So a new process costs about 0.06 s, plus the agent's own imports each time: `langchain_core` 0.3 s, `smolagents` 0.6 s, `mcp` 0.9
to 1.4 s, `openai` 1.4 to 1.9 s here. A large local model would be loaded in every trial. A process with `openai` takes about 65 MB.

## What changes for the user

| | Today | In a process (per agent or per trial) |
|---|---|---|
| **A live object in a test** (closure, mock, patched function) | works | does not work: a closure, a `Mock` and a lock cannot be sent (tried), and a list the agent fills stays empty in the test |
| **`print`** | shown; pytest's `capsys` and `capfd` see it | shown; `capfd` sees it, `capsys` does not. The process must write unbuffered, or the last lines are lost when it is killed (tried) |
| **`breakpoint()`** | not tried here | works in a terminal (tried without the lab). The time limit goes on, as today. Editors must follow child processes; not tried |
| **Ctrl-C** | the lab stops, and the agent's thread ends with the program | the lab stops the agent (tried). If the lab itself is killed hard, the agent goes on (tried), so it must watch for that |
| **A client kept between trials** | is kept | per agent: kept, but lost after a kill. Per trial: made again each time; what the agent learned or cached is gone |

New cases to handle:

- **Per agent and per trial:** a message format with numbered calls, because an agent may call tools from several threads; the
  agent's process must watch for the end of the lab; Windows needs another kind of connection than the prototype's.
- **Per trial only:** somebody edits the agent's files during a batch. Each new process would read the new files, so the hashes must
  be checked in every trial, and the batch must stop with a clear message. Code at the top of the file runs in every trial.

## Recommendation

**Not every agent. An agent named by its path gets a new process for each trial. An agent given as a function stays in the user's
program, as today.**

1. **Per trial is better than per agent.** Per agent still needs the lasting loop, the refusal of old tools and the notes about
   leftover work. Per trial needs none of these for path agents, and it makes repeated trials independent. The price is import time.
2. **Functions must stay in the program,** because tests with mocks and closures cannot be sent to another process. So today's code
   stays too. That is the main cost of this choice: two ways to maintain.

**When:** before 0.1, if the release can wait for it. The switch changes what an agent keeps between trials, and with that possibly
its results, so it is easier before anyone has results to compare. If 0.1 should not wait, ship today's way. The guide must then say:
one agent per command, the time limit does not stop everything an agent started, and a later version will start path agents afresh.

**What it means for the open list, once built:**

| | Path agents | Function agents |
|---|---|---|
| R4 | gone | open; the lab could stop the tasks on the agent's own loop |
| P3, S3, S4 | gone | seen only when a path agent was loaded first, so gone too; to be checked when built |
| S6, S7 | gone | open, rare; one sentence in the guide |

If the answer is "stay as today", R4 comes first, because it can spend the user's money unseen; then P3, S3 and S4.
