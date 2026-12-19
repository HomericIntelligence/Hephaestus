"""Spawn and stop the isolation-lane relay server subprocess.

The host relay server runs as a subprocess of the worker
(``python -m agent_isolation_adapter.relay_server``). It reads one JSON
configuration document from stdin, binds a nonce-named unix socket, and
writes ``ready`` on stdout once the socket file exists. The provider
credential travels only on stdin and stays in the host process memory.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import select
import stat
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import IO, cast

logger = logging.getLogger(__name__)

_START_TIMEOUT_SECONDS = 10.0
_STOP_TIMEOUT_SECONDS = 5.0
_DEFAULT_COMMAND = (sys.executable, "-m", "agent_isolation_adapter.relay_server")

# The relay server rejects a socket path longer than this contract limit.
RELAY_SOCKET_PATH_MAX_BYTES = 100


class RelayServerError(RuntimeError):
    """Report one stable, credential-free relay server lifecycle failure."""

    def __init__(self, code: str) -> None:
        """Store one stable error code."""
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class RelayServerBinding:
    """Bind one host relay socket to one endpoint and body cap."""

    socket_path: str
    nonce: str
    endpoint: str
    max_body_bytes: int


class IsolationRelayServer:
    """Own one relay server subprocess for one run.

    ``start`` creates the owner-only socket directory, starts the relay
    server, writes the configuration document on stdin, and waits for the
    ``ready`` line. ``close`` stops the server and removes the socket path
    and per-run directory. ``close`` is idempotent.
    """

    def __init__(
        self,
        binding: RelayServerBinding,
        *,
        command: tuple[str, ...] = _DEFAULT_COMMAND,
        installed_tree_root: str | None = None,
        start_timeout: float = _START_TIMEOUT_SECONDS,
        stop_timeout: float = _STOP_TIMEOUT_SECONDS,
    ) -> None:
        """Validate the binding and prepare the launcher."""
        if not isinstance(binding, RelayServerBinding):
            raise RelayServerError("relay_binding_invalid")
        socket_path = binding.socket_path
        if (
            not isinstance(socket_path, str)
            or not socket_path.startswith("/")
            or not os.path.dirname(socket_path)
            or len(socket_path.encode("utf-8")) > RELAY_SOCKET_PATH_MAX_BYTES
        ):
            raise RelayServerError("relay_binding_invalid")
        if (
            not isinstance(command, tuple)
            or not command
            or any(not isinstance(item, str) or not item for item in command)
        ):
            raise RelayServerError("relay_binding_invalid")
        if installed_tree_root is not None and not isinstance(installed_tree_root, str):
            raise RelayServerError("relay_binding_invalid")
        self._binding = binding
        self._command = tuple(command)
        self._start_timeout = start_timeout
        self._stop_timeout = stop_timeout
        self._process: subprocess.Popen[bytes] | None = None
        self._spawned = False
        self._owned_directory = False
        environment = {"LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}
        if installed_tree_root is not None:
            environment["PYTHONPATH"] = installed_tree_root
        self._environment = environment

    def start(self, credential: str) -> None:
        """Create the socket directory and start the relay server."""
        if self._process is not None:
            raise RelayServerError("relay_already_started")
        if not isinstance(credential, str) or not credential:
            raise RelayServerError("relay_credential_invalid")
        self._prepare_directory()
        document = {
            "socket_path": self._binding.socket_path,
            "endpoint": self._binding.endpoint,
            "allowed_endpoints": [self._binding.endpoint],
            "max_body_bytes": self._binding.max_body_bytes,
            "nonce": self._binding.nonce,
            "credential": credential,
        }
        payload = json.dumps(document, separators=(",", ":"), sort_keys=True).encode("utf-8")
        try:
            process = subprocess.Popen(
                self._command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                env=self._environment,
                start_new_session=True,
            )
        except OSError as exc:
            self._cleanup_directory()
            raise RelayServerError("relay_spawn_failed") from exc
        self._spawned = True
        stdin = cast(IO[bytes], process.stdin)
        stdout = cast(IO[bytes], process.stdout)
        try:
            stdin.write(payload)
            stdin.close()
            del payload, document
            if not self._wait_ready(stdout):
                raise RelayServerError("relay_start_failed")
        except (OSError, ValueError):
            self._terminate(process)
            self._cleanup_directory()
            raise RelayServerError("relay_start_failed") from None
        except BaseException:
            self._terminate(process)
            self._cleanup_directory()
            raise
        self._process = process

    def close(self) -> None:
        """Stop the server and remove the socket path and per-run directory."""
        process = self._process
        self._process = None
        if process is not None:
            self._terminate(process)
        if self._spawned or self._owned_directory:
            self._cleanup_directory()

    def _prepare_directory(self) -> None:
        parent = os.path.dirname(self._binding.socket_path)
        try:
            if os.path.lexists(parent):
                status = os.lstat(parent)
                if (
                    not stat.S_ISDIR(status.st_mode)
                    or status.st_uid != os.geteuid()
                    or stat.S_IMODE(status.st_mode) != 0o700
                ):
                    raise RelayServerError("relay_socket_directory_invalid")
            else:
                os.mkdir(parent, 0o700)
                self._owned_directory = True
        except OSError as exc:
            raise RelayServerError("relay_socket_directory_invalid") from exc

    def _wait_ready(self, stdout: IO[bytes]) -> bool:
        descriptor = stdout.fileno()
        deadline = time.monotonic() + self._start_timeout
        data = b""
        while b"\n" not in data:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            readable, _, _ = select.select([descriptor], [], [], remaining)
            if not readable:
                return False
            chunk = os.read(descriptor, 64)
            if not chunk:
                return False
            data += chunk
        return data.split(b"\n", 1)[0] == b"ready"

    def _terminate(self, process: subprocess.Popen[bytes]) -> None:
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=self._stop_timeout)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=self._stop_timeout)
        for stream in (process.stdin, process.stdout):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()

    def _cleanup_directory(self) -> None:
        socket_path = self._binding.socket_path
        parent = os.path.dirname(socket_path)
        spawned = self._spawned
        owned = self._owned_directory
        self._spawned = False
        self._owned_directory = False
        if spawned:
            try:
                if os.path.lexists(socket_path):
                    os.unlink(socket_path)
            except OSError as exc:
                logger.warning("could not remove relay socket %s: %s", socket_path, exc)
        if owned or spawned:
            try:
                os.rmdir(parent)
            except FileNotFoundError:
                # The directory is already gone; cleanup is complete.
                pass
            except OSError as exc:
                logger.warning("could not remove relay socket directory %s: %s", parent, exc)
