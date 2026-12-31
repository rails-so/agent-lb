"""Structured Config schemas for conf/. The values live in the YAML files."""

from dataclasses import dataclass

from hydra.core.config_store import ConfigStore
from omegaconf import OmegaConf

RANGES = {
    "workload.concurrency": (1, 32),
    "workload.input_mib": (0.001, 10),
    "environment.worker_mib": (384, 4096),
    "environment.driver_mib": (384, 2048),
}


@dataclass
class Scenario:
    name: str


@dataclass
class StreamScenario(Scenario):
    frames: int
    interval_s: float


@dataclass
class RetryScenario(Scenario):
    slots: int
    handshake_s: float
    initial_handshake_s: float


@dataclass
class FailoverScenario(Scenario):
    close_delay_s: float


@dataclass
class SlowReaderScenario(Scenario):
    frames: int


@dataclass
class StorageScenario(Scenario):
    cutoff_days: int


@dataclass
class Workload:
    pass


@dataclass
class BurstWorkload(Workload):
    concurrency: int
    input_mib: float
    bursts: int
    idle_s: float


@dataclass
class RetryWorkload(Workload):
    concurrency: int
    input_mib: float
    waves: int
    attempts: int
    deadline_s: float


@dataclass
class FailoverWorkload(Workload):
    rounds: int
    disconnect: bool


@dataclass
class SlowReaderWorkload(Workload):
    pause_s: float


@dataclass
class StorageWorkload(Workload):
    sessions: int
    input_mib: float


@dataclass
class Environment:
    worker_mib: int
    worker_cpu_percent: int
    driver_mib: int
    timeout_s: int
    service: dict[str, str]


@dataclass
class BenchmarkConfig:
    scenario: Scenario
    workload: Workload
    environment: Environment
    baseline: str | None = None


def check_ranges(cfg: BenchmarkConfig) -> None:
    """Check only what Structured Configs cannot validate yet. Remove this once OmegaConf supports ranges."""
    for key, (low, high) in RANGES.items():
        value = OmegaConf.select(cfg, key)
        if value is not None and not low <= value <= high:
            raise ValueError(f"{key} must be between {low} and {high}")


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
