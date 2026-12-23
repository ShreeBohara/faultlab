# FaultLab

FaultLab tests AI agents that take actions. It runs an agent on a simulated business task, injects the faults real
services produce (an answer is lost after the action went through, an operation is slow, a call fails), records what
actually happened, and checks the agent's actions and its final report against fixed rules.

Two tasks are built in: upgrading an order and moving a booking. Everything runs on your machine; FaultLab itself calls
no model.

```bash
pip install faultlab
faultlab run --pack bookings.move_with_hold/v1 --adapter reference-bookings --referee bookings --store trials.sqlite3
faultlab run --pack orders.upgrade_then_confirm/v1 --adapter reference-orders --referee legacy --store trials.sqlite3
```

**Alpha:** interfaces may change in any release. macOS and Linux, Python 3.12 or newer. The agent under test runs as
trusted code in the same process; there is no sandbox.

Source, documentation and issues: https://github.com/ShreeBohara/faultlab. Report security problems through GitHub's
private advisories on that repository.
