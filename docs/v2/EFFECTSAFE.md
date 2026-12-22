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
  placed in the payload is kept, otherwise one is derived);
  `dispatch` records the attempt before the request leaves and returns the bytes to send;
  `deliver` folds evidence into the outcome; `observe` folds what a status read reported into
  the write it reports on (only a pending or terminal state word moves the outcome, so a status
  read can never invent an attempt). A resend is only ever the pinned bytes, and a write
  the provider cannot recognise (`identity_scope == "none"`) is refused while any attempt's
  effect is unknown (`UnsafeResend`). That one refusal is how a duplicate hold or payment is
  prevented.
- **`outcome`**: the lattice `NOT_STARTED → UNKNOWN → PENDING → SUCCEEDED | FAILED`, plus
  `CONFLICT` for contradicting terminals. `UNKNOWN` and `PENDING` never decay to `NOT_STARTED`; a
  terminal never reverts; only an error the contract says happens before admission returns a
  write to `NOT_STARTED`.
- **`rules`**: the recovery-rule language (hooks, conditions, steps) and its interpreter, generic
  over operation and hook names. Conditions read the journal only, never the agent's beliefs;
  steps are bounded (read a status, wait, resend the pinned bytes, require a receipt or a report
  label, end unresolved or with a terminal failure); a hook never re-enters for the same proposal.
  `require_label` (added 2026-10-26 for the repair study) blocks, at a `report` gate, a report whose
  label for one claim is not among the expected ones; the agent is told why and may report again.
  It never rewrites a label, a `write` gate ignores it, and a missing label never passes
  ([VIOLATION_GAP_DESIGN_2026-10-25.md](../VIOLATION_GAP_DESIGN_2026-10-25.md), option B.1).

## A provider's own words

`SUCCEEDED` and `FAILED` mean what they say. If a provider ends an operation with other words, the contract says what each
one means:

```python
ToolContract(name="charge", kind="write", identity_scope="client_key", mismatch_behavior="replay",
             terminal_states=frozenset({"PAID", "DECLINED"}),
             success_states=frozenset({"PAID"}), failure_states=frozenset({"DECLINED"}))
```

- Creating a contract is **refused** when a terminal word has no declared meaning, when a word is declared as both, or when a
  success or failure word is missing from `terminal_states`. The rest of the words are never assumed to be failures.
- Words are matched exactly, including upper and lower case. A word the contract does not list settles nothing: after a
  dispatch the outcome stays `UNKNOWN`, and from a status read it is only recorded.
- The two new fields appear in a contract's JSON only when they differ from the standard words, so task fingerprints and
  stored contracts made before them are unchanged.
- **Old files.** A version before this one recorded every word except `SUCCEEDED` as `FAILED`. Such an operation stays readable
  with the outcome that was recorded then, which may be wrong: check `deliveries()` and `observations()` for the word itself.
  The word settles nothing any more, and the contract of that operation cannot be replaced by one that declares it.

## Long operations

An operation may have any number of attempts, deliveries and status checks (tested with 5,000 checks). Each event costs the
same however long the operation has run.

- `OperationState.history` holds only the **256 most recent** events. It is a summary for people; no decision reads it.
- The full record is in the journal's append-only tables: `attempts()`, `deliveries()` and `observations()`, each in the order
  the events were recorded. To interleave the three, use their timestamps.
- A file that an earlier version locked (it stored a 257th entry and then refused to read it) opens and continues; nothing in
  it needs repair.

## Evidence

`backend/tests/v2/test_effectsafe.py`: identity equals the lab's; pinned bytes; journal before
the wire; the lattice (lost reply stays `UNKNOWN`, acceptance to `PENDING`, receipt to
`SUCCEEDED`, contradiction to `CONFLICT`); the non-idempotent create refused while unknown and
allowed after a pre-admission error; reads always resendable; rules reading, waiting, blocking a
dependent write without a receipt, the step budget, and `require_label` (blocks only at the report gate,
only when its condition holds, never on a write gate; shape errors refused).

`backend/tests/v2/test_effectsafe_long_operations.py`: thousands of checks, resends and reads, and a locked file.
`backend/tests/v2/test_effectsafe_terminal_words.py`: declared, undeclared and contradictory words; unchanged fingerprints.
`backend/tests/v2/test_effectsafe_journal_files.py`: a journal file written by the version at `0689c4c` opens, accepts the same
contract and continues. Contracts are compared as promises, not as text, because the order a set of words is written in changes
from process to process.

Not done: receipts (signed, hash-chained), approvals, connector profiles, the transports and the
framework integrations; and the lab's broker still runs its own copy of this logic until a later
phase switches it over (parity with the 19 adapter tests is that phase's exit evidence).
