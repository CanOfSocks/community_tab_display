"""Docker health check: GET /healthz on the address gunicorn binds to (GUNICORN_BIND).

Works for "host:port", "[::]:port", "port" and "unix:/path/to.sock". HEALTHCHECK_URL overrides it.
"""
import http.client
import os
import socket
import sys
import urllib.request


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path, timeout):
        super().__init__("localhost", timeout=timeout)
        self.unix_path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.unix_path)


def main() -> int:
    timeout = 4
    url = os.getenv("HEALTHCHECK_URL")
    if url:
        urllib.request.urlopen(url, timeout=timeout)
        return 0
    bind = os.getenv("GUNICORN_BIND", "0.0.0.0:9000").strip()
    if bind.startswith("unix:"):
        connection = UnixHTTPConnection(bind[len("unix:"):], timeout)
        connection.request("GET", "/healthz")
        return 0 if connection.getresponse().status == 200 else 1
    port = bind.rsplit(":", 1)[-1] if ":" in bind else bind
    urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=timeout)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:  # any failure means unhealthy
        print(f"health check failed: {e}", file=sys.stderr)
        sys.exit(1)
