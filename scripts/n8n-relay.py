"""Fixed-route relay for the existing n8n internal Docker network."""

from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import re

ROUTE = re.compile(r"/tasks(?:/[0-9a-f]{32}(?:/events|/metrics|/start|/timeline(?:\?after=[0-9]{1,9})?)?)?")
PORT = int(os.getenv("PIPELINE_PORT", "8765"))


class Relay(BaseHTTPRequestHandler):
    def forward(self):
        if not ROUTE.fullmatch(self.path) or (self.command == "POST" and
                                             self.path != "/tasks" and not self.path.endswith("/start")):
            return self.send_error(404)
        headers = {}
        for name in ("Authorization", "Content-Type", "Idempotency-Key"):
            if value := self.headers.get(name):
                headers[name] = value
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return self.send_error(400)
        if not 0 <= length <= 8192:
            return self.send_error(413)
        body = self.rfile.read(length) if length else None
        connection = HTTPConnection("host.docker.internal", PORT, timeout=10)
        try:
            connection.request(self.command, self.path, body, headers)
            response = connection.getresponse()
            data = response.read(2_000_001)
            if len(data) > 2_000_000:
                return self.send_error(502)
            self.send_response(response.status)
            self.send_header("Content-Type", response.getheader("Content-Type", "application/json"))
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except OSError:
            self.send_error(502)
        finally:
            connection.close()

    do_GET = do_POST = forward

    def log_message(self, format, *args):
        pass


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8765), Relay).serve_forever()
