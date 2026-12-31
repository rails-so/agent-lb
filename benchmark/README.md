# Agent LB benchmark

Run a real Agent LB CLI worker against a synthetic Codex provider. Use this
when investigating memory pressure, abandoned work or cleanup. The benchmark
measures symptoms under controlled conditions. A reproduction does not identify
what caused a particular outage.

## Run locally

Use Linux with uv, a systemd user manager, unprivileged user namespaces,
cgroup v2 delegation (CPU, memory and tasks), and a readable process filesystem.
The launcher needs systemd support for `DelegateSubgroup` and `PrivateNetwork`.
It stops if the network is not private. Run as a regular user.

```sh
uvx nox -s benchmark -- smoke
uvx nox -s benchmark -- -m quick
uvx nox -s benchmark -- -m all
uvx nox -s benchmark -- scenario=failover
uvx nox -s test-benchmark
```

`smoke`, `quick` and `all` are Hydra aliases defined in `conf/config.yaml`.
`smoke` is also the default and takes a few seconds. `quick` runs `memory` and
`retries`. `all` runs every scenario. The last two need `-m` and link to one
combined report. Nox syncs a dedicated Python 3.13
environment under `.nox`. After the first run, you can also call the tool
directly with
`.nox/benchmark/bin/python -m benchmark scenario=memory`.
The benchmark dependency group stays out of the app install. Each job runs in a
fresh, time-limited user service. The clients, simulated provider and worker
share only a private loopback network. The worker gets its own cgroup with
1,536 MiB and 150% CPU by default. The driver gets 1,024 MiB. Swap is disabled.
The service uses a temporary home, synthetic accounts and a new SQLite database.
The launcher removes the database, raw dumps, keys and worker logs on exit,
including after Ctrl+C, a closed terminal or a SIGTERM sent to the benchmark
process. After a forced kill, the
`agent-lb-benchmark-albbench-*.service` unit can keep running until its
`RuntimeMaxSec` timeout (20 minutes by default). List matching units with
`systemctl --user list-units --all 'agent-lb-benchmark-*.service'`, then stop
the exact affected unit, for example
`systemctl --user stop agent-lb-benchmark-albbench-<id>.service`. Remove the
matching private `/tmp/albbench-<id>` directory after the unit stops.

### Scenarios

| Scenario | What it exercises |
| --- | --- |
| `smoke` | Warm up, then verify three concurrent, small WebSocket responses. |
| `memory` | Run three bursts of 16 synchronized streams with 1 MiB inputs. Observe the peaks and memory retained between bursts. |
| `retries` | Slow the first four provider handshakes. Start four clients each second for eight seconds, with a 1.25 s deadline and up to two retries. Measure abandoned work while the queue drains. |
| `failover` | Disconnect an HTTP client while a timed-out socket is closing. Repeat twice. Trigger idle cleanup, ping replacement sockets and count leases after the peers close. |
| `slow_reader` | Pause an HTTP reader for two seconds during a 64 MiB response. Measure queued SSE data, then verify that the client receives all 1,024 frames. |
| `bodies` | Send six simultaneous 4 MiB HTTP requests through the Codex API and the Claude-to-Codex adapter, plain and gzip-compressed. Measure the peak for each case in a new worker while the provider holds its response. |
| `cancel` | Disconnect HTTP clients before the first event while another connection holds the database write lock. Count provider sockets and leases soon after the disconnect and again later, for the Codex, Chat Completions and Claude APIs. |
| `idle` | Let eight sessions pass their 2 s idle timeout while no request arrives. One stream stays active. Count sockets and leases, and verify that the stream completes. |
| `storage` | Start Agent LB twice. Each time, complete three requests and force three first-event timeouts, then move all records and files 31 days into the past. Start it again and count what the scheduled cleanup leaves. |

The CLI tests exercise configuration, a serial smoke sweep, and baseline
checks. They do not require the current defects to persist.

### Controls and sweeps

The values are in `conf/`, with one file per scenario and workload. Each file
extends a Structured Config from `settings.py`, so Hydra rejects unknown
fields, missing values and wrong types. A small
range check runs after loading, because Structured Configs cannot express
ranges yet. The systemd settings of the service are in `conf/environment`.

Pass Hydra overrides after `--`. Use `--cfg job --resolve` to inspect
parameters without starting a worker. Keep the basic sweeper and launcher.
The launcher runs jobs sequentially and a checkout lock prevents overlapping
experiments. Concurrency within one job is part of the workload.

```sh
uvx nox -s benchmark -- scenario=memory --cfg job --resolve
uvx nox -s benchmark -- -m scenario=memory workload.concurrency=8,16 workload.input_mib=1,4
uvx nox -s benchmark -- scenario=retries scenario.initial_handshake_s=0.6
uvx nox -s benchmark -- scenario=retries workload.attempts=1
uvx nox -s benchmark -- scenario=failover workload.disconnect=false
```

For a large-input trial, set aside 4 GiB for the two cgroups and leave
additional headroom for the host. This command sends three bursts of 32
simultaneous 10 MiB inputs.

```sh
uvx nox -s benchmark -- scenario=memory workload.concurrency=32 workload.input_mib=10 workload.idle_s=2 environment.driver_mib=2048 environment.worker_mib=2048
```

Use the same host, limits and workload for comparisons. Close other heavy jobs.
For each run, Hydra prints a directory under `.local/benchmarks`. Sweeps use
one numbered subdirectory per job. If you set the output directory yourself,
use a new one, because a run replaces earlier results. Hydra saves the job
configuration and overrides under `.hydra/`. Keep those directories private.
Hydra records local paths and command-line overrides, so never pass credentials.

## Interactive reports

The last log line links to the HTML report. A successful serial sweep
links to one combined report at the top of its output directory. Each run
directory also has its own `report.html`. Select a row
or a scenario to inspect memory over time, socket counts and the workload.
The report is self-contained and works offline. Keep it with the private
results. It includes the summary, source hashes and runtime details.

To rebuild a report or combine saved runs without starting Agent LB, run
these commands from the repository root with Python 3.13. The report
command only needs the standard library.

```sh
python -m benchmark.report path/to/sweep path/to/other-run -o combined.html
python -m benchmark.report path/to/run --baseline path/to/earlier-run -o comparison.html
```

Pass run directories, individual summary files with adjacent measurements,
or sweep directories with one subdirectory per job. Only jobs with a
summary are included. A baseline can be a run, a summary or a sweep. It must
contain every job in the report.

## Read the results

- `summary.json` records the resolved configuration, source revision and hashes,
  runtime, phase peaks, outcomes and scenario counters. The source hash covers
  the staged app and config files, including uncommitted edits.
- `measurements.jsonl` samples worker RSS, anonymous memory, threads, file
  descriptors, sockets and cgroup memory about every 75 ms from readiness to
  the final health check. Short peaks can fall between samples. Cgroup peak
  memory and CPU time include startup. Shared pages and cache accounting can
  make cgroup memory differ from RSS.
- `.hydra/` and the job log record how to repeat the run.

Check completed requests, attempts and errors first. Retries can exhaust
every client deadline while the benchmark itself completes successfully.
`received_after_all_clients_closed` counts provider requests received after
the last client disconnected. `received_without_waiting_client` also includes
gaps between retries of the same logical request. The failover, slow-reader, cancel
and idle runs take on-demand snapshots of live leases and queued ASCII event bytes.
These probes add work, so compare like scenarios. A lease count is a point-in-time
observation. It does not establish that the lease would stay open forever.

To compare a later run, pass the earlier summary path with the same overrides.

```sh
uvx nox -s benchmark -- scenario=memory baseline=/path/to/summary.json
```

The report then has a Comparison tab. It lists every metric that changed,
including client outcomes. The `comparison` field in `summary.json` also lists
the unchanged ones. Memory varies between runs, so repeat both sides. With
several repeats, the report shows the median and the range. A metric counts as
changed if either of them differs, because a race may appear in one run only.

```sh
uvx nox -s benchmark -- -m all repeat=1,2,3
uvx nox -s benchmark -- -m all repeat=1,2,3 baseline=/path/to/earlier-sweep
```

A different benchmark, scenario, workload or limit rejects the baseline. The
report warns when Python, the kernel or the dependency lock differs. The
benchmark sets no pass/fail threshold for resource usage.
