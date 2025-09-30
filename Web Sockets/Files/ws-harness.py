#!/usr/bin/env python3
"""
Web Socket Harness: Use traditional tools to assess web sockets.

- Python 3 compatible
- Thread-safe (uses ThreadingHTTPServer + a lock around ws send/recv)
- Better error handling and reconnect logic
- CLI options for port, proxy and TLS verification
Requires: websocket-client (pip install websocket-client)
"""

import argparse
import ssl
import os
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
from websocket import create_connection, WebSocketException

# Defaults
LOOP_BACK_PORT_NUMBER = 8000
RECONNECT_DELAY_SECONDS = 2
WS_RECV_TIMEOUT = 5  # seconds

# Globals populated in main()
ws = None
ws_lock = threading.Lock()
ws_message = ""
args = None
logger = logging.getLogger("ws_harness")


def load_message(file_path):
    """Read the message template file. Return string (empty on error)."""
    if not os.path.isfile(file_path):
        logger.error("Message file not found: %s", file_path)
        return ""
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            return f.read()
    except Exception as exc:
        logger.exception("Error reading message file: %s", exc)
        return ""


def connect_ws(url, verify_tls=True, proxy_host=None, proxy_port=None):
    """
    Create a WebSocket connection and return it.
    If verify_tls is False, certificate verification is disabled (useful for self-signed servers).
    """
    sslopt = {"cert_reqs": ssl.CERT_REQUIRED}
    if not verify_tls:
        sslopt = {"cert_reqs": ssl.CERT_NONE}

    proxy_opts = {}
    if proxy_host:
        proxy_opts = {"http_proxy_host": proxy_host, "http_proxy_port": proxy_port or 8080}

    # create_connection accepts sslopt and proxy kwargs
    try:
        conn = create_connection(url, sslopt=sslopt, **proxy_opts)
        conn.settimeout(WS_RECV_TIMEOUT)
        logger.info("Connected to WebSocket: %s", url)
        return conn
    except Exception:
        logger.exception("Failed to connect to WebSocket: %s", url)
        return None


def fuzz_websocket(fuzz_value):
    """
    Send ws_message with [FUZZ] replaced by fuzz_value and return the response.
    Uses a global ws with locking; will try to reconnect if needed.
    """
    global ws, ws_message, args
    if ws_message is None:
        return "No ws message loaded"

    payload = ws_message.replace("[FUZZ]", str(fuzz_value))

    # Ensure we have an active connection, else attempt reconnect
    attempt = 0
    while attempt < 2:
        with ws_lock:
            if ws is None:
                logger.debug("No WS connection; attempting to reconnect...")
                ws = connect_ws(args.url, verify_tls=not args.no_verify, proxy_host=args.proxy_host, proxy_port=args.proxy_port)
                if ws is None:
                    attempt += 1
                    time.sleep(RECONNECT_DELAY_SECONDS)
                    continue

            try:
                logger.debug("Sending payload: %s", payload)
                ws.send(payload)
                # receive may raise on timeout/closed socket
                response = ws.recv()
                logger.debug("Received response (len=%d)", len(response) if response else 0)
                return response
            except (WebSocketException, OSError) as we:
                logger.warning("WebSocket send/recv error: %s -- will attempt reconnect", we)
                try:
                    ws.close()
                except Exception:
                    pass
                ws = None
                attempt += 1
                time.sleep(RECONNECT_DELAY_SECONDS)
                continue

    return "ERROR: Unable to send/receive after reconnect attempts"


class MyWebServer(BaseHTTPRequestHandler):
    """HTTP handler that accepts GET requests with ?fuzz=... and proxies them to websocket."""

    def _send_text_response(self, status_code, text, content_type="text/plain; charset=utf-8"):
        self.send_response(status_code)
        self.send_header("Content-type", content_type)
        # CORS is helpful when using browser-based tools
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        if isinstance(text, str):
            text = text.encode("utf-8")
        self.wfile.write(text)

    def do_GET(self):
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        # expected: ?fuzz=value
        fuzz_list = qs.get("fuzz")
        if not fuzz_list:
            self._send_text_response(400, "Missing required parameter 'fuzz'\n")
            return

        fuzz_value = fuzz_list[0]
        logger.info("Received HTTP fuzz request: %s", fuzz_value)
        result = fuzz_websocket(fuzz_value)
        # Return 200 OK and the raw text response
        self._send_text_response(200, result)


def run_server(listen_host, listen_port):
    server = ThreadingHTTPServer((listen_host, listen_port), MyWebServer)
    logger.info("Started HTTP server on %s:%d", listen_host, listen_port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Keyboard interrupt, shutting down server")
    finally:
        server.shutdown()
        server.server_close()


def main():
    global ws, ws_message, args

    parser = argparse.ArgumentParser(description="Web Socket Harness: Use traditional tools to assess web sockets")
    parser.add_argument("-u", "--url", required=True, help="The remote WebSocket URL to target (ws:// or wss://).")
    parser.add_argument("-m", "--message", required=True, help="File containing WebSocket message template with [FUZZ] placeholder.")
    parser.add_argument("-p", "--port", type=int, default=LOOP_BACK_PORT_NUMBER, help="Local HTTP port to listen on (default 8000).")
    parser.add_argument("--host", default="127.0.0.1", help="Local HTTP host to bind (default 127.0.0.1).")
    parser.add_argument("--no-verify", action="store_true", help="Disable TLS cert verification for wss:// (insecure).")
    parser.add_argument("--proxy-host", help="Optional HTTP proxy host for websocket-client.")
    parser.add_argument("--proxy-port", type=int, help="Optional HTTP proxy port for websocket-client.")
    parser.add_argument("--log", default="INFO", help="Logging level (DEBUG, INFO, WARNING, ERROR).")
    args = parser.parse_args()

    # Configure logging
    logging.basicConfig(level=getattr(logging, args.log.upper(), logging.INFO),
                        format="%(asctime)s [%(levelname)s] %(message)s")

    ws_message = load_message(args.message)
    if not ws_message:
        logger.error("Message template empty or could not be loaded. Exiting.")
        return

    # initial connect
    ws = connect_ws(args.url, verify_tls=not args.no_verify, proxy_host=args.proxy_host, proxy_port=args.proxy_port)
    if ws is None:
        logger.warning("Initial WebSocket connect failed. Server will still start and attempt reconnects on requests.")

    # Run HTTP server (blocks)
    try:
        run_server(args.host, args.port)
    finally:
        # cleanup
        with ws_lock:
            try:
                if ws:
                    ws.close()
                    logger.info("WebSocket closed.")
            except Exception:
                pass


if __name__ == "__main__":
    main()
