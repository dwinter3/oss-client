import json, socket


def ask(sock_path, req, timeout=30):
    """One request to the daemon's owner-only unix socket. Raises OSError when the daemon is not there."""
    c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    c.settimeout(timeout)
    try:
        c.connect(str(sock_path))
        c.sendall(json.dumps(req).encode() + b"\n")
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = c.recv(65536)
            if not chunk:
                break
            buf += chunk
    finally:
        c.close()
    return json.loads(buf or b"{}")
