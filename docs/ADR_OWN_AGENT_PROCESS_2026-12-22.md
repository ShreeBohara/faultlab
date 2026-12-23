# ADR: should every own agent run in a process of its own?

Date: 2026-12-22. Status: accepted on 2026-12-22, to be built before 0.1. The text below describes the state before that work.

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
