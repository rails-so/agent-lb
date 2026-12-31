from __future__ import annotations

import argparse
import difflib
import fcntl
import os
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from app.core.allowed_clients import AllowedClientsError, Network, parse_entry, parse_line, parse_text, read_text

_SETTING = "AGENT_LB_PROXY_UNAUTHENTICATED_CLIENT_CIDRS_FILE"
_HEADER = "# Clients allowed to use the proxy without an API key: one address or CIDR per line.\n"


def add_parser(subparsers) -> None:
    parser = subparsers.add_parser(
        "allowed-clients", help="Clients that need no API key: add, remove or list, without a restart."
    )
    commands = parser.add_subparsers(dest="allowed_clients_command", required=True)
    for name, text in (("add", "Allow an address."), ("remove", "Stop allowing an address."), ("list", "Show them.")):
        command = commands.add_parser(name, help=text)
        if name != "list":
            command.add_argument("address", help="IP address or CIDR.")
        command.add_argument("--file", type=Path, help=f"Allowed clients file (default: {_SETTING}).")


def run(args: argparse.Namespace) -> None:
    path = _path(args.file)
    try:
        if args.allowed_clients_command == "list":
            for network in parse_text(_current(path)):
                print(_shown(network))
            return
        try:
            network = parse_entry(args.address.strip())
        except AllowedClientsError as exc:
            raise SystemExit(f"{args.address!r}: {exc}. Nothing changed.") from None
        with _locked(path.parent):
            _change(path, network, add=args.allowed_clients_command == "add")
    except AllowedClientsError as exc:
        raise SystemExit(f"{path}: {exc}. Nothing changed.") from None
    except OSError as exc:
        raise SystemExit(f"{path}: {exc.strerror}. Nothing changed.") from None


def _path(given: Path | None) -> Path:
    if given is None:
        from app.core.config.settings import get_settings

        given = get_settings().proxy_unauthenticated_client_cidrs_file
    if given is None or given == Path():
        raise SystemExit(f"Set {_SETTING} or pass --file.")
    return given.expanduser().absolute()


def _current(path: Path) -> str:
    try:
        return read_text(path)
    except FileNotFoundError:
        return _HEADER


def _shown(network: Network) -> str:
    return str(network.network_address) if network.num_addresses == 1 else str(network)


def _change(path: Path, network: Network, *, add: bool) -> None:
    before = _current(path)
    listed = parse_text(before)
    if add and network in listed:
        print(f"{_shown(network)} is already listed. Nothing changed.")
        return
    if not add and network not in listed:
        raise SystemExit(f"{_shown(network)} is not listed in {path}. Nothing changed.")
    if add:
        after = f"{before}{_shown(network)}\n"
    else:
        after = "\n".join(line for line in before.split("\n") if parse_line(line) != network) or _HEADER
    remaining = parse_text(after)
    _write(path, after)
    print("\n".join(difflib.unified_diff(before.splitlines(), after.splitlines(), "before", "after", lineterm="", n=1)))
    if not add:
        for other in remaining:
            if other.version == network.version and other.overlaps(network):
                print(f"Warning: {_shown(other)} is still listed and covers the same addresses.", file=sys.stderr)
    print(f"Saved {path}. A running balancer that uses this file follows within a few seconds.", file=sys.stderr)


@contextmanager
def _locked(directory: Path) -> Iterator[None]:
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def _write(path: Path, text: str) -> None:
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}-")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
