"""Small synchronous client for the fluffled unix socket (JSON lines)."""
import json
import socket

from . import paths


class NotRunning(Exception):
    """fluffled is not reachable."""


class DaemonError(Exception):
    """fluffled answered {"ok": false, "error": ...}."""


def call(op: dict, *, timeout: float | None = 5.0) -> dict:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        try:
            sock.settimeout(timeout)
            sock.connect(str(paths.socket_path()))
            sock.sendall((json.dumps(op) + "\n").encode())
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = sock.recv(65536)
                if not chunk:
                    break
                buf += chunk
        except OSError as e:  # includes refused, reset, broken pipe, TimeoutError
            raise NotRunning(str(e)) from e
    finally:
        sock.close()
    if not buf.endswith(b"\n"):
        raise NotRunning("fluffled closed the connection without a complete reply")
    try:
        resp = json.loads(buf)
    except ValueError as e:
        raise NotRunning(f"malformed reply from fluffled: {e}") from e
    if not isinstance(resp, dict):
        raise NotRunning("malformed reply from fluffled")
    if not resp.get("ok"):
        raise DaemonError(str(resp.get("error", "unknown error")))
    return resp
