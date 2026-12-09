"""Talking to the daemon over its Unix socket."""
import json
import socket

from . import core


def sock_request(msg, timeout=2.0, wait_reply=True, interim=None):
    """Send one JSON line to grovyd; optionally read one JSON line back. Raises OSError if unreachable.
    `interim(obj)`: called for each line before the answer; True means it was an interim message (a command's
    `{"asking": ...}` when the message asked for progress), so the next line is read."""
    path = core.client_sock_path()
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        try:
            s.connect(path)
        except (FileNotFoundError, ConnectionRefusedError):
            if path == core.sock_path():
                raise
            # The session's own socket isn't open (yet): the shared one tells the session apart by its process.
            s.close()
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(timeout)
            s.connect(core.sock_path())
        s.sendall(json.dumps(msg).encode() + b"\n")
        if not wait_reply:
            return None
        # No half-close: the daemon treats EOF as "this hook process is gone".
        data = b""
        while True:
            while b"\n" not in data:
                chunk = s.recv(65536)
                if not chunk:
                    break
                data += chunk
            line, nl, data = data.partition(b"\n")
            got = json.loads(line) if line.strip() else None
            if interim is not None and nl and isinstance(got, dict) and interim(got):
                continue
            return got
    finally:
        s.close()


def notify_daemon(msg):
    try:
        sock_request(msg, timeout=1.0, wait_reply=False)
    except OSError:
        pass
