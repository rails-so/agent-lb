"""Structured Config schemas for conf/. The values live in the YAML files."""

from dataclasses import dataclass, field, fields

from hydra.core.config_store import ConfigStore


def bounded(low: float, high: float):
    return field(metadata={"bounds": (low, high)})


@dataclass
class Bounded:
    """A very minimal range check. The Structured Configs already check names, types and missing values."""

    def __post_init__(self) -> None:
        for item in fields(self):
            if "bounds" in item.metadata:
                low, high = item.metadata["bounds"]
                if not low <= getattr(self, item.name) <= high:
                    raise ValueError(f"{item.name} must be between {low} and {high}")


@dataclass
class Scenario(Bounded):
    name: str


@dataclass
class StreamScenario(Scenario):
    frames: int = bounded(1, 128)
    interval_s: float = bounded(0, 0.5)


@dataclass
class RetryScenario(Scenario):
    slots: int = bounded(1, 16)
    handshake_s: float = bounded(0, 3)
    initial_handshake_s: float = bounded(0, 5)


@dataclass
class FailoverScenario(Scenario):
    close_delay_s: float = bounded(0.1, 3)


@dataclass
class SlowReaderScenario(Scenario):
    frames: int = bounded(1, 2048)


@dataclass
class StorageScenario(Scenario):
    cutoff_days: int = bounded(1, 365)


@dataclass
class Workload(Bounded):
    pass


@dataclass
class BurstWorkload(Workload):
    concurrency: int = bounded(1, 32)
    input_mib: float = bounded(0.001, 10)
    bursts: int = bounded(1, 20)
    idle_s: float = bounded(0.1, 60)


@dataclass
class RetryWorkload(Workload):
    concurrency: int = bounded(1, 8)
    input_mib: float = bounded(0.001, 2)
    waves: int = bounded(1, 12)
    attempts: int = bounded(1, 3)
    deadline_s: float = bounded(0.1, 20)


@dataclass
class FailoverWorkload(Workload):
    rounds: int = bounded(1, 8)
    disconnect: bool


@dataclass
class SlowReaderWorkload(Workload):
    pause_s: float = bounded(0.1, 10)


@dataclass
class StorageWorkload(Workload):
    sessions: int = bounded(1, 12)
    input_mib: float = bounded(0.001, 4)


@dataclass
class Environment(Bounded):
    worker_mib: int = bounded(384, 4096)
    worker_cpu_percent: int = bounded(25, 400)
    driver_mib: int = bounded(384, 2048)
    timeout_s: int = bounded(30, 1800)


@dataclass
class BenchmarkConfig:
    scenario: Scenario
    workload: Workload
    environment: Environment
    baseline: str | None = None


def register_schemas() -> None:
    store = ConfigStore.instance()
    store.store(name="base_config", node=BenchmarkConfig)
    store.store(group="schema", name="environment", node=Environment)
    for name, scenario, workload in (
        ("smoke", StreamScenario, BurstWorkload),
        ("memory", StreamScenario, BurstWorkload),
        ("retries", RetryScenario, RetryWorkload),
        ("failover", FailoverScenario, FailoverWorkload),
        ("slow_reader", SlowReaderScenario, SlowReaderWorkload),
        ("storage", StorageScenario, StorageWorkload),
    ):
        store.store(group="schema/scenario", name=name, node=scenario)
        store.store(group="schema/workload", name=name, node=workload)
