from __future__ import annotations

import logging
import os
import stat
import threading
import time
from collections.abc import Callable
from functools import lru_cache
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network, ip_network
from pathlib import Path

logger = logging.getLogger(__name__)

type Network = IPv4Network | IPv6Network
type Address = IPv4Address | IPv6Address
type Signature = tuple[int, ...] | None

CHECK_INTERVAL_SECONDS = 1.0
MAX_FILE_BYTES = 64 * 1024
MIN_IPV4_PREFIX = 8
MIN_IPV6_PREFIX = 32
_MAPPED_IPV4 = IPv6Network("::ffff:0:0/96")


class AllowedClientsError(ValueError):
    pass


def parse_entry(value: str) -> Network:
    try:
        network = ip_network(value)
    except ValueError:
        raise AllowedClientsError("not a valid address or CIDR (a CIDR must start at its network address)") from None
    minimum = MIN_IPV4_PREFIX if network.version == 4 else MIN_IPV6_PREFIX
    if isinstance(network, IPv6Network) and network.overlaps(_MAPPED_IPV4):
        minimum = _MAPPED_IPV4.prefixlen + MIN_IPV4_PREFIX
    if network.prefixlen < minimum:
        raise AllowedClientsError(f"too wide: /{network.prefixlen}, the widest accepted here is /{minimum}")
    return network


def parse_line(line: str) -> Network | None:
    value = line.partition("#")[0].strip()
    return parse_entry(value) if value else None


def parse_text(text: str) -> tuple[Network, ...]:
    if not text.endswith("\n"):
        raise AllowedClientsError("empty or cut off: the last line must end with a line break")
    networks: dict[Network, None] = {}
    for number, line in enumerate(text.split("\n"), 1):
        try:
            network = parse_line(line)
        except AllowedClientsError as exc:
            raise AllowedClientsError(f"line {number}: {exc}") from None
        if network is not None:
            networks[network] = None
    return tuple(networks)


def read_text(path: Path) -> str:
    if path.is_symlink():
        raise AllowedClientsError("it is a symbolic link")
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
    with os.fdopen(descriptor, "rb") as stream:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode):
            raise AllowedClientsError("it is not a regular file")
        if before.st_uid != os.geteuid():
            raise AllowedClientsError("it is not owned by the user running this process")
        if before.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise AllowedClientsError("group or others can write to it; run chmod 600 on it")
        content = stream.read(MAX_FILE_BYTES + 1)
        if _signature(before) != _signature(os.fstat(descriptor)):
            raise AllowedClientsError("it changed while being read")
    if len(content) > MAX_FILE_BYTES:
        raise AllowedClientsError(f"it is larger than {MAX_FILE_BYTES} bytes")
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError:
        raise AllowedClientsError("it is not UTF-8 text") from None


def _signature(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _path_signature(path: Path) -> Signature:
    try:
        return _signature(path.lstat())
    except FileNotFoundError:
        return None


class AllowedClientsFile:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._entries: tuple[frozenset[Address], tuple[Network, ...]] = (frozenset(), ())
        self.networks: tuple[Network, ...] = ()
        self._seen: Signature = ()
        self._settled: Signature = ()
        self._reported: str | None = None
        self._guarded(self._load)

    def contains(self, address: Address) -> bool:
        hosts, ranges = self._entries
        return address in hosts or any(address in network for network in ranges)

    def watch(self) -> None:
        threading.Thread(target=self._run, name="allowed-clients-file", daemon=True).start()

    def _run(self) -> None:
        while True:
            time.sleep(CHECK_INTERVAL_SECONDS)
            self._guarded(self._check)

    def _check(self) -> None:
        current = _path_signature(self._path)
        if current != self._seen:
            self._seen = current
            self._reported = None
            return
        if current == self._settled:
            return
        try:
            self._load()
        except AllowedClientsError:
            self._settled = current
            raise
        self._settled = current

    def _load(self) -> None:
        self._seen = _path_signature(self._path)
        if self._seen is None:
            self._apply(())
            self._report("it does not exist, so it allows no addresses")
            return
        self._apply(parse_text(read_text(self._path)))
        self._reported = None

    def _guarded(self, step: Callable[[], None]) -> None:
        try:
            step()
        except AllowedClientsError as exc:
            self._report(f"{exc}; keeping the last good list of {len(self.networks)}")
        except Exception as exc:
            reason = getattr(exc, "strerror", None) or type(exc).__name__
            self._report(f"cannot read it ({reason}); keeping the last good list of {len(self.networks)}")

    def _apply(self, networks: tuple[Network, ...]) -> None:
        added = len(set(networks) - set(self.networks))
        removed = len(set(self.networks) - set(networks))
        hosts = frozenset(network.network_address for network in networks if network.num_addresses == 1)
        self._entries = hosts, tuple(network for network in networks if network.num_addresses > 1)
        self.networks = networks
        if added or removed:
            logger.warning(
                "Allowed clients file applied: %d entries, %d added, %d removed", len(networks), added, removed
            )

    def _report(self, problem: str) -> None:
        if problem != self._reported:
            self._reported = problem
            logger.warning("Allowed clients file %s: %s", self._path, problem)


@lru_cache(maxsize=None)
def _watched(path: Path) -> AllowedClientsFile:
    watched = AllowedClientsFile(path.expanduser())
    watched.watch()
    return watched


def allowed_clients_file(path: Path | None) -> AllowedClientsFile | None:
    if path is None or path == Path():
        return None
    return _watched(path)
