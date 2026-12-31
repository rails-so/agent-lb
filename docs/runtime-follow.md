# Runtime follower

A service host requires evidence that every check passed for the exact fetched commit. Either a successful push run of the CI workflow on main exists for that commit, or the merged pull request passed every check on exactly the same files (see [Checks that are not repeated](#checks-that-are-not-repeated)). A failed main run always holds the update. The follower reads GitHub through the GitHub CLI in the source checkout. Confirm that the service account has read access before installing the updated follower. On a mirror host, set `AGENT_LB_FOLLOW_CHECKED_REV` to an absolute file path outside the source, stage and runtime. Only a trusted check runner should write that file, atomically replacing its contents with the full commit hash after all required checks pass. Missing, stale or failed evidence holds the update, even with force. A completed unsuccessful run or unavailable CI lookup delays the next lookup for that revision by one minute. New revisions and pending checks stay on the normal cadence. CLI-only hosts retain their existing sync behavior.

An isolated checked code revision is eligible in the same tick. A second distinct checked code revision observed within five seconds starts a burst. Each further revision resets the five-second quiet period, up to ten seconds from the first pending revision. Rechecking the same revision leaves the deadline unchanged. The deadline covers admission only. Checks, scheduling, staging, traffic handoff and health probes take additional time. Restart locks, standby traffic, paused sync, manual edits and failed deploy protections can hold admission longer.

The edge timer runs 15 seconds after each completed tick. With `AGENT_LB_FOLLOW_SCAN_S` set, a tick first asks origin for the head of main with `git ls-remote` and stops there while nothing changed. That is a Git request, so it doesn't use the GitHub API limit. When the head moved, the follower fetches it straight from origin, even if a local mirror is behind. The edge service sets `AGENT_LB_FOLLOW_SCAN_S` to 600, which keeps the full checksum comparison at every ten minutes. Unset, every tick fetches and compares as before. A changed revision or pending drift triggers a full comparison immediately. Install the service and timer together. Changing the templates in the repository leaves installed units untouched.

The follower state records elapsed milliseconds for the latest tick in `stage_ms` and keeps the latest deployment attempt in `last_attempt_ms`. The latter includes backup, install, restart with health checks and any restore. Use the status command to distinguish pending checks, coalescing, lock contention, standby traffic and failed attempts.

## Running answers

On a stop the service refuses new connections, lets every running answer finish and closes a WebSocket once its last answer is done. `UVICORN_TIMEOUT_GRACEFUL_SHUTDOWN` is the ceiling in seconds, 75 by default. Set the unit's `TimeoutStopSec` at least 120 seconds higher. For a 45 minute ceiling use 2700 and 2820, and set the follower unit's `TimeoutStartSec` to 7200. The standby takes its stop time from the primary unit. If an update reaches the ceiling, the follower raises an alert. Without a working standby it does not restart while answers are running.

A host with a front keeps serving on the standby while the old process finishes. The front itself is never restarted by an update: if its script changed, the follower alerts and `scripts/front-hot-swap.mjs` swaps it in place. A host without a front restarts only when no answer is running. Until then the status command shows `held (answers running)`.

## Checks that are not repeated

`scripts/checked_tree.py` proves that a commit on main holds the same files that passed on its pull request. It needs all of these:

- One merged pull request into main, from a branch in this repository, produced the commit. It targeted main all along, and no other pull request ever used its branch or its last commit.
- The pull request head already held the main it was merged into, and `ci.yml` is the same before and after the merge. So the workflow that ran is the one on main.
- The commit, the pull request head and the merge commit the run tested share one Git tree hash.
- Every pull request run of `ci.yml` for that head finished successfully.
- Every server check in that run, including each E2E shard, ran and succeeded. A skipped check doesn't count.

A pull request from a fork never counts, and neither does one that changes the workflow. The title of a run is only a cross-check, because a branch author can choose it. Any doubt or unreadable answer means a full run on main.

## One server first

`follow-release.json` in the follower root holds the revision and how it went: `installing`, `healthy`, `held`, `failed` or `stopped`. To let one server go first, leave it as it is and give every other server a command that prints that file, for example:

```
Environment="AGENT_LB_FOLLOW_FIRST_CMD=ssh -o BatchMode=yes first-server cat follow/follow-release.json"
```

The others install a revision only once the first server reports it as `healthy`. They stay on their version and alert when it reports `failed` or `stopped`, and also when they have been behind main for 30 minutes. New commits don't restart that time; only an install does. A paused first server holds all the others, on purpose. `--force` skips this wait, never the checks. Unset, a server installs on its own.

## Going back

After the switch the follower watches the service for `AGENT_LB_FOLLOW_WATCH_S` seconds, 60 by default. 0 turns the watch off. It puts the old version back when a unit stops or restarts by itself, when `/health` fails for 15 seconds, or when `/health/ready` fails for 30 seconds although it worked before the update. If answers are still running, the old version starts once they finish. A pause that begins in the meantime doesn't stop that: the follower finishes the way back and then stays paused.

Time in which the old code can't read the database either doesn't count against the new version. After ten watch times without the database the follower alerts, leaves the new version running and keeps checking. Until it is healthy, the other servers wait. If the old code can't run at all, that says nothing about the database: the follower goes back as usual, says so in the alert and may try the version again later.

A revision that was put back isn't tried again without `--force`. If the database couldn't be read at that moment, it may be tried again later. Later revisions wait too, because they usually carry the same fault: 30 minutes after the first time, then twice as long each time, up to four hours. The follower alerts when that holds a revision. Use `--force` to install a fix sooner. A successful install ends the wait.

With a standby, a new version that never becomes healthy there leaves the running service alone.

An older version refuses to start on a newer database revision. If the new version brings a migration, the follower reads the database revision before it goes back, and again right before the old version starts. If the database moved, or its revision can't be read, the follower leaves the new version in place, reports `stopped` and alerts. Release a fixed version, or restore the database by hand and then remove `follow-release.json`.

Without a `follow-release.json`, or after a version that wasn't healthy, the follower watches the installed version before it reports `healthy`. Removing the file therefore never lets an unchecked version through to the other servers.

Alerts go to the log, and to `AGENT_LB_FOLLOW_ALERT_TO` when it is set.

This covers systemd hosts. Where `lb-restart` does the restart, its result decides. A fault that appears after the watch, or that leaves both health answers intact, isn't noticed.

## Test shards

CI splits the E2E tests over 14 runners using the seconds in `tests/e2e/durations.json`. A test that isn't listed counts as half a second and still runs. Each shard prints its slow tests. Copy their times into the file when the shards drift apart.
