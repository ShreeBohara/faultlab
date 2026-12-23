# effectsafe 0.1 (alpha): the runtime action layer

Stage 1, phase 1.4, first cut. `effectsafe/` is a separate package at the repository root; it
never imports `faultlab` (the lab imports it). It is the legacy broker
(`backend/app/adapters/journal.py`, `business_tools.py`) and the policy interpreter
(`app/lab/policy_interpreter.py`, `policy_state.py`) extracted and made task-agnostic.

## Four pieces

- **`intent`**: an operation is `(operation_id, action, scope, payload)` with a digest over
  action, scope and payload (`intent_hash`), canonical bytes identical to the lab's, and a
  deterministic idempotency key derived from the intent and a namespace (same intent, same run,
  same key; a different payload is a different intent).
- **`contract`**: `ToolContract`, what a connector promises about a tool: whether it keys the
  operation (`identity_scope`), what a replay does, where the commit boundary is, which errors
  prove no effect. Shared object with the lab's packs and the future connector profiles.
- **`journal`**: SQLite, append-only. `prepare` pins the exact bytes (a change is refused, except
  once every attempt so far was refused with an error that proves no effect: the provider never
  started the operation, so the new bytes are pinned instead; a client key the caller already
  placed in the payload is kept, otherwise one is derived). The action and scope of an operation never
  change, not even then: another action or resource is another operation and needs its own id;
  `dispatch` records the attempt before the request leaves and returns the bytes to send
  (`dispatch_with_key` returns the key as well);
  `deliver` folds evidence into the outcome; `observe` folds what a status read reported into
  the write it reports on (only a pending or terminal state word moves the outcome, so a status
  read can never invent an attempt). A resend is only ever the pinned bytes, and a write
  the provider cannot recognise (`identity_scope == "none"`) is refused while any attempt's
  effect is unknown (`UnsafeResend`), and so is its first send once a status read has shown that the operation already
  exists. That refusal, and the same one for a key the provider may have
  forgotten (below, with its limits), is how a duplicate hold or payment is prevented.
- **`outcome`**: the lattice `NOT_STARTED → UNKNOWN → PENDING → SUCCEEDED | FAILED`, plus
  `CONFLICT` for contradicting terminals. `UNKNOWN` and `PENDING` never decay to `NOT_STARTED`; a
  terminal never reverts; only proof that the attempt did nothing returns a write to `NOT_STARTED` (next section).
- **`rules`**: the recovery-rule language (hooks, conditions, steps) and its interpreter, generic
  over operation and hook names. Conditions read the journal only, never the agent's beliefs;
  steps are bounded (read a status, wait, resend the pinned bytes, require a receipt or a report
  label, end unresolved or with a terminal failure); a hook never re-enters for the same proposal.
  `require_label` (added 2026-10-26 for the repair study) blocks, at a `report` gate, a report whose
  label for one claim is not among the expected ones; the agent is told why and may report again.
  It never rewrites a label, a `write` gate ignores it, and a missing label never passes
  ([VIOLATION_GAP_DESIGN_2026-10-25.md](../VIOLATION_GAP_DESIGN_2026-10-25.md), option B.1).
  A resend the journal refuses (`UnsafeResend`) is recorded as the reason `UNSAFE_RESEND_REFUSED:<operation>`, and the other steps
  and rules still run; it blocks nothing by itself. An operation that was never prepared has no state, so only `receipt_missing`
  holds for it. A journal that cannot be read raises its error instead.

## Proof that nothing happened

A write that provably did nothing may be sent again, even without a key. There are two ways to say so when you `deliver` the
answer of an attempt:

- its `error_code` is in the contract's `errors_proving_no_effect`;
- you know it yourself: `Evidence(transport="error", error_code="ECONNREFUSED", proves_no_effect=True)`.

Both count for every `transport`: a refused connection is as good a proof as a validation error. Use them only when the
request cannot have reached the provider or was refused before it acted. A lost answer proves nothing, so never list a code that
a timeout or a dropped connection can carry. The proof is about that one attempt: while another may have acted, the outcome stays
`UNKNOWN`.

A version before this one ignored the proof for `transport="error"`. An operation it left `UNKNOWN` for that reason stays `UNKNOWN`.

## The namespace

`Journal(path, namespace="invoices-2026-12")`: the namespace is required. The journal derives a key from the payload and the
namespace, so the same payload gets the **same key in the same namespace**, in any file, and another key in another one.

- For a retry that is right: the provider recognises the request.
- For a second real payment it is wrong: the provider drops it and reports the first one's success. Use a new namespace for each
  run that should act again, and the old one only to continue the same run.

A key the journal makes is `effect-send-` and 32 hex digits, 44 characters in all. Earlier versions wrote `key-` and 32 hex digits,
which secret scanners take for a Mailgun API key. A payload whose old key is in the file keeps that key, also under a new
`operation_id`, so the provider still recognises the request. A new file does not know the old keys: continue an old run in its own
file.

## Declared, but not acted on

The library stores these contract fields and never uses them to decide anything:

- `retry_safe_errors`: the library never retries by itself, and the only errors that change what `dispatch` allows are those in
  `errors_proving_no_effect`. Deciding when to retry is up to you; `dispatch` only refuses a resend that could act twice.
- `commit_boundary`: an answer moves the outcome by its status word, whatever this field says.
- `status_lookup`: the library never calls this read. Call it yourself and pass the answer to `observe`.

## Where the key goes

A resend is safe only if the provider receives the key with every attempt. A write with `identity_scope="client_key"` must
therefore say where its key goes; a contract that does not is **refused** when it is created.

| `key_placement` | Who adds the key | How to send |
|---|---|---|
| `"field"` | The journal, in the payload, under the name `idempotency_key` | `attempt_id, body = journal.dispatch(op)` |
| `"header"`, `"directive"` | **You**, on every attempt | `sent = journal.dispatch_with_key(op)` |

```python
sent = journal.dispatch_with_key("op-1")
reply = http.post(url, content=sent.body, headers={"Idempotency-Key": sent.key})   # your provider's header name
journal.deliver(sent.attempt_id, ...)
```

- Plain `dispatch` **refuses** an operation whose key is not in the bytes (`JournalError`, no attempt recorded), so the key
  cannot be forgotten in silence.
- It returns an object, not a tuple: `attempt_id`, `key`, `key_placement`, `original_bytes` (text) and `body` (the same as UTF-8
  bytes). With plain `dispatch`, encode the text as UTF-8 yourself before you send it.
- `dispatch_with_key` works for every operation, with the same refusals as `dispatch`. `key` is `None` when there is none to
  send: reads, natural keys and writes without a key.
- **Your own key.** With `"field"`, a payload that already has an `idempotency_key` keeps it. It must be non-empty text: a number,
  `""` or `null` is refused (`JournalError`), never replaced by another key. Leave the field out and the journal makes one.
- **What it cannot do:** the journal hands you the key; it cannot see whether you sent it. The payload field is always called
  `idempotency_key`. If your provider reads the key from a field with another name, `"field"` does not fit.
- **Old files.** An operation stored under a contract that named no place still opens and continues, through
  `dispatch_with_key` only. `prepare` cannot be repeated for it, because its contract can no longer be created.

## A provider's own words

`SUCCEEDED` and `FAILED` mean what they say. If a provider ends an operation with other words, the contract says what each
one means:

```python
ToolContract(name="charge", kind="write", identity_scope="client_key", key_placement="header",
             mismatch_behavior="replay", terminal_states=frozenset({"PAID", "DECLINED"}),
             success_states=frozenset({"PAID"}), failure_states=frozenset({"DECLINED"}))
```

- Creating a contract is **refused** when a terminal word has no declared meaning, when a word is declared as both success and
  failure, when `FAILED` is declared as success or `SUCCEEDED` as failure, when a word is in both `pending_states` and
  `terminal_states`, or when a success or failure word is missing from `terminal_states`. The rest of the words are never assumed to be failures.
- Words are matched exactly, including upper and lower case. A word the contract does not list settles nothing: after a
  dispatch the outcome stays `UNKNOWN`, and from a status read it is only recorded.
- The two new fields appear in a contract's JSON only when they differ from the standard words, so task fingerprints and
  stored contracts made before them are unchanged.
- **Old files.** A version before this one recorded every word except `SUCCEEDED` as `FAILED`. Such an operation stays readable
  with the outcome that was recorded then, which may be wrong: check `deliveries()` and `observations()` for the word itself.
  The word settles nothing any more, and the contract of that operation cannot be replaced by one that declares it. A stored
  word that was both pending and terminal now counts as pending.

## Key lifetimes

A provider remembers an idempotency key for a limited time. After that, the same request creates a second effect. Declare the
time as `key_retention_seconds`, and `dispatch` raises `UnsafeResend` when both are true:

1. **An earlier attempt may have acted:** the outcome is anything but `NOT_STARTED`. If every attempt was refused with an error
   that proves no effect, the operation may still be sent, however old its key is.
2. **The key may have expired,** as far as the journal's clock and records show.

A refusal records no attempt and changes nothing. The operation can still be settled: check its status with the provider and
pass the answer to `observe`.

| Question | Answer |
|---|---|
| Counted from when? | The first `dispatch` of that key for that tool: not `prepare`, and not the latest attempt. If two operations share a key, from whichever sent it first. New bytes with a new key start a new lifetime. |
| The exact boundary? | A resend is allowed while its age is **less than** the lifetime, and refused from exactly the lifetime on. `0` means a resend that could act twice is never allowed. |
| No lifetime declared (`None`)? | The age is **not checked**, as before: a keyed write may be resent at any time. This means "not declared", not "kept forever", so declare the lifetime whenever the provider documents one. |
| The clock jumped backwards? | If the clock reads earlier than the last record of this operation or key, the age is unknown and the resend is refused until the clock has caught up. Once it has caught up, the steps back that show between two records of this journal are added to the age. This is a help, not a guarantee: a step can be counted too small or not at all (see below), and a clock that was wrongly ahead and then corrected can make a safe resend look too old. |
| Sent from somewhere else? | Refused, when a status read showed the operation at the provider and no send recorded here before that can explain it: there is none, or each provably did nothing. The key was then used at a time the journal does not know. |
| A natural key? | The same rule, counted from the first attempt of the operation. The journal does not know the key itself, so it cannot see that another operation used it. |

What it cannot do:
- **It cannot see the request travel.** The check happens in `dispatch`; a slow request can reach the provider later. Declare a
  lifetime shorter than the provider's by at least your longest request time.
- **It cannot rule out a second effect after a large change of the clock.** The journal sees a step back only as the difference
  between two records, so the time that passed between them hides part of it, or all of it. Example: a key lives 1,000 s, the clock
  is set back 950 s right after the send, and the next record is made 900 s after the send. The journal notes a step of 50 s, and 1,500 s after the send
  it still allows the resend. A refused `dispatch` records nothing, so it does not show a step either. Keep the machine's clock
  synchronised, and check the operation's status yourself after a large change.
- **A refusal after a small correction can last.** If the clock is corrected between a send and its first status check, and that check
  finds the operation (for example `PENDING`), the check has an earlier time than the send. That looks like a send from somewhere
  else, and every later resend is refused too; waiting does not help. This is safe: the provider already has the request, and
  further status checks settle it.
- **It cannot record a second answer.** If you learn that the provider never received an attempt, you can record that only
  while the attempt has no answer yet: `deliver(attempt_id, Evidence(transport="ok", proves_no_effect=True))`. Once a timeout or
  another answer is recorded for it, the operation stays `UNKNOWN` until a status check finds it; `observe` records "not found"
  but changes nothing. Then decide yourself, and send it again as a new operation.
- **It does not judge a new operation.** The first `dispatch` of a new `operation_id` is not a resend, even when its key was used
  before (the same payload in the same namespace gives the same key). After the key has expired it is a new effect. To repeat an
  action on purpose, such as a weekly payment, use a new namespace for each run: with an old shared key, a lost reply is never
  resent.

For tests, `Journal(..., clock=...)` takes a function that returns the current time with its time zone. The journal stamps every
record with it, in UTC. The function must not wait for anything and must not use the journal: it is called in the middle of a write.

In a file from an earlier version, the attempts it already holds count from their recorded times.

## Long operations

An operation may have any number of attempts, deliveries and status checks (tested with 5,000 checks). Recording one costs the
same however long the operation has run, with one exception: when the contract declares `key_retention_seconds`, each resend reads all
earlier records of that operation and its key, so a resend takes longer the more there are.

- `OperationState.history` holds only the **256 most recent** events. It is a summary for people; no decision reads it.
- The full record is in the journal's append-only tables: `attempts()`, `deliveries()` and `observations()`, each in the order
  the events were recorded. To interleave the three, use their timestamps.
- A file that an earlier version locked (it stored a 257th entry and then refused to read it) opens and continues; nothing in
  it needs repair.

## Threads and processes

Threads may share one `Journal`: every read and write waits its turn. Processes, or several `Journal` objects, may share one file:
writers wait for each other for up to five seconds, and then SQLite's `OperationalError: database is locked` is raised.
A write that fails for this or any other reason is undone completely: nothing is recorded, and the same call may be repeated.

## Journal files

A file carries a format number (SQLite's `PRAGMA user_version`; now `1`).

| The file is | What opening it does |
|---|---|
| new | Creates the tables. |
| from an earlier version (`0`) | Adds the missing tables and indexes and raises the number, in one transaction. What was recorded stays as it was. |
| from an earlier version, and cannot be written | Reads it as it is; a write raises SQLite's `OperationalError`. |
| of the current format | Writes nothing. |
| from a newer version | Refused (`JournalError`) and left alone. |

An empty path is refused: SQLite would keep the journal in a nameless file and delete it on close. Use `":memory:"` to keep nothing
on purpose. Versions before the number do not look at it, so do not go back to one with a file a later version has opened.

Journal files, and logs of the requests, hold these keys and everything the caller sent, so they do not belong in a public repository.

## Evidence

`backend/tests/v2/test_effectsafe.py`: identity equals the lab's; pinned bytes; journal before
the wire; the lattice (lost reply stays `UNKNOWN`, acceptance to `PENDING`, receipt to
`SUCCEEDED`, contradiction to `CONFLICT`); the non-idempotent create refused while unknown and
allowed after a pre-admission error; reads always resendable; rules reading, waiting, blocking a
dependent write without a receipt, the step budget, and `require_label` (blocks only at the report gate,
only when its condition holds, never on a write gate; shape errors refused).

`backend/tests/v2/test_effectsafe_rules.py`: a refused resend is a reason, and an unreadable journal is an error.
`backend/tests/v2/test_effectsafe_threads.py`: threads reading and writing one journal.
`backend/tests/v2/test_effectsafe_transactions.py`: a write that cannot be committed is undone and locks nobody out.
`backend/tests/v2/test_effectsafe_long_operations.py`: thousands of checks, resends and reads, and a locked file.
`backend/tests/v2/test_effectsafe_terminal_words.py`: declared, undeclared and contradictory words; unchanged fingerprints.
`backend/tests/v2/test_effectsafe_operation_identity.py`: another action or resource under the same operation id is refused.
`backend/tests/v2/test_effectsafe_key_placement.py`: a key outside the bytes is never left out in silence.
`backend/tests/v2/test_effectsafe_key_expiry.py`: the boundary, what counts as the first dispatch, clocks, shared and natural keys.
`backend/tests/v2/test_effectsafe_acted_elsewhere.py`: a status read shows an operation this journal did not send.
`backend/tests/v2/test_effectsafe_no_effect_proof.py`: proof that an attempt did nothing, for every transport, and when it can be given.
`backend/tests/v2/test_effectsafe_opening.py`: what a journal needs to be opened, and which files it opens.
`backend/tests/v2/test_effectsafe_journal_files.py`: a journal file written by the version at `0689c4c` opens, accepts the same
contract, keeps its old keys and continues. Contracts are compared as promises, not as text, because the order a set of words is
written in changes from process to process.

Not done: receipts (signed, hash-chained), approvals, connector profiles, the transports and the
framework integrations; and the lab's broker still runs its own copy of this logic until a later
phase switches it over (parity with the 19 adapter tests is that phase's exit evidence).
