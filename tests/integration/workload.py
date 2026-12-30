"""Small in-cluster HTTP and UDP oracle. Run inside a disposable Python container."""

import errno
import http.client
import json
import select
import socket
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

HTTP_PORT = 8080
UDP_PORT = 8081
PACKETS = 32
BULK = b"x" * (256 * 1024)


class Echo(BaseHTTPRequestHandler):
    """Echo the path and request header, counting requests received at the fault path."""

    hits = 0
    arrivals = 0

    def do_GET(self):
        received = time.time()
        if self.path == "/fault":
            Echo.hits += 1
        body = (
            BULK
            if self.path == "/bulk"
            else json.dumps(
                {
                    "path": self.path,
                    "seen": self.headers.get("X-Case", ""),
                    "received": received,
                    "hits": Echo.hits,
                    "arrivals": Echo.arrivals,
                }
            ).encode()
        )
        self.send_response(200)
        self.send_header(
            "Content-Type", "application/octet-stream" if body is BULK else "application/json"
        )
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def serve_udp():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        # Linux IPv4 only. Deliver damaged echoes so the probe can tell
        # corruption apart from loss without changing system settings.
        sock.setsockopt(socket.SOL_SOCKET, getattr(socket, "SO_NO_CHECK", 11), 1)
        sock.bind(("", UDP_PORT))
        while True:
            payload, peer = sock.recvfrom(1024)
            if payload == b"one-way":
                Echo.arrivals += 1
            else:
                sock.sendto(payload, peer)


def request(address, path):
    """Measure inside the Pod so kubectl latency is excluded."""
    connection = http.client.HTTPConnection(address, HTTP_PORT, timeout=4)
    start = time.monotonic()
    sent = time.time()
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        raw = response.read()
        elapsed = time.monotonic() - start
        end = time.time()
        if path == "/bulk":
            assert response.status == 200 and raw == BULK
            return {"elapsed": elapsed}
        body = json.loads(raw)
        return {
            "status": response.status,
            "path": body["path"],
            "seen": body["seen"],
            "hits": body["hits"],
            "header": response.getheader("X-Case", ""),
            "elapsed": elapsed,
            "request": body["received"] - sent,
            "response": end - body["received"],
        }
    except (http.client.RemoteDisconnected, ConnectionResetError):
        return {"status": "closed"}
    except (socket.timeout, TimeoutError):
        return {"status": "timeout"}
    finally:
        connection.close()


def request_group(addresses):
    """Start one client per path in the same interpreter and keep each response."""
    with ThreadPoolExecutor(max_workers=len(addresses)) as pool:
        pending = {
            name: pool.submit(request, address, "/fault") for name, address in addresses.items()
        }
        return {name: task.result() for name, task in pending.items()}


def datagrams(address):
    """Send a bounded train of distinct messages and observe their returned bytes and order."""
    expected = [bytes([i]) * 768 for i in range(PACKETS)]
    received = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.connect((address, UDP_PORT))
        for payload in expected:
            sock.send(payload)
            time.sleep(0.005)
        deadline = time.monotonic() + 0.65
        while len(received) < 4 * PACKETS:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([sock], [], [], remaining)[0]:
                break
            received.append(sock.recv(1024))
    order = [msg[0] for msg in received if msg in expected]
    return {
        "unique": len(set(order)),
        "duplicates": len(order) - len(set(order)),
        "damaged": len(received) - len(order),
        "reordered": order != sorted(order),
    }


def send_one_way(address):
    """Arrival is observed on the receiver's loopback path, independent of return traffic."""
    denied = 0
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        for _ in range(4):
            try:
                sock.sendto(b"one-way", (address, UDP_PORT))
            except PermissionError as error:
                # An egress partition can reject the write locally.
                if error.errno != errno.EPERM:
                    raise
                denied += 1
            time.sleep(0.01)
    return denied


if __name__ == "__main__":
    mode = sys.argv[1]
    if mode == "serve":
        Thread(target=serve_udp, daemon=True).start()
        ThreadingHTTPServer(("", HTTP_PORT), Echo).serve_forever()
    elif mode == "udp":
        print(json.dumps(datagrams(sys.argv[2])))
    elif mode == "send":
        print(send_one_way(sys.argv[2]))
    elif mode == "arrivals":
        connection = http.client.HTTPConnection("127.0.0.1", HTTP_PORT, timeout=2)
        connection.request("GET", "/ready")
        print(json.loads(connection.getresponse().read())["arrivals"])
        connection.close()
    elif mode == "http":
        print(json.dumps(request(sys.argv[2], sys.argv[3])))
    elif mode == "http-group":
        print(json.dumps(request_group(json.loads(sys.argv[2]))))
