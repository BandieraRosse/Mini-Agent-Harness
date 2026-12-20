"""Model HTTP transport and fail-closed streaming, without an SDK dependency."""

from __future__ import annotations

import http.client
import json
import re
import select
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from email.utils import parsedate_to_datetime
from typing import Any

from .config import Config, _clean_key


MAX_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_EVENT_BYTES = 1024 * 1024
TRANSIENT_STATUSES = {408, 409, 425, 429, 500, 502, 503, 504}
MAX_RETRY_AFTER = 30


def _retry_after(value: str) -> float:
    value = value.strip()
    if value.isascii() and value.isdigit():
        return float(value)
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is not None:
            return max(0, date.timestamp() - time.time())
    except (ValueError, TypeError, OverflowError, OSError):
        pass
    return 0


class APIError(RuntimeError):
    """A safe, user-facing API failure. Never attach an unredacted HTTP exception."""

    def __init__(self, message: str, status: int | None = None, retryable: bool = False,
                 request_id: str | None = None, *, provider_error=False):
        super().__init__(message)
        self.provider_error = provider_error
        self.status = status
        self.retryable = retryable
        self.request_id = request_id


class OutputLimitError(APIError):
    def __init__(self):
        super().__init__("Model output reached its token limit; no tool calls were accepted")


class _StreamEnded(APIError):
    """EOF without a terminal event; contains protocol metadata only."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Even same-origin redirects can turn into cross-origin credential forwarding.
        return None


class _ReadSocket:
    """Delegate socket operations while supplying a cancellable HTTP reader."""

    def __init__(self, sock, makefile):
        self._sock = sock
        self.makefile = makefile

    def __getattr__(self, name):
        return getattr(self._sock, name)


def _connection_failure(error):
    """Classify without exposing exception strings, proxy passwords or headers."""
    reason = error.reason if isinstance(error, urllib.error.URLError) else error
    if isinstance(reason, ssl.SSLCertVerificationError):
        return "TLS certificate verification failed; check system trust and proxy certificates (verification remains enabled)"
    if isinstance(reason, ssl.SSLEOFError):
        return "TLS connection closed unexpectedly (SSL EOF); check the proxy/VPN connection and retry"
    if isinstance(reason, ssl.SSLError):
        return "TLS handshake failed; check the proxy/VPN and system TLS configuration"
    if isinstance(reason, socket.gaierror):
        return "DNS lookup failed; check network and proxy hostname resolution"
    if isinstance(reason, (TimeoutError, socket.timeout)):
        return "Connection timed out; check the network/proxy or increase --timeout"
    if isinstance(reason, ConnectionRefusedError):
        return "Connection refused; check that the configured proxy or endpoint is running"
    if isinstance(reason, (ConnectionResetError, http.client.RemoteDisconnected)):
        return "Connection reset or closed by the peer; check the network/proxy and retry"
    return "Connection failed; check the endpoint, network and proxy settings"


class _HTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, client):
        super().__init__()
        self.client = client

    def http_open(self, request):
        return self.do_open(lambda host, **kw: self.client._connection(http.client.HTTPConnection, host, **kw), request)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, client):
        super().__init__()
        self.client = client

    def https_open(self, request):
        return self.do_open(lambda host, **kw: self.client._connection(http.client.HTTPSConnection, host, **kw), request,
                            context=self._context)


def _terminal_event(pending, terminal_events):
    try:
        parsed = json.loads(pending)
    except ValueError:
        return False
    return isinstance(parsed, dict) and (parsed.get("error") or parsed.get("type") in terminal_events)


def _events(response: Any, terminal: str = "[DONE]", *, terminal_events=(), activity=None) -> Iterator[str]:
    """Parse complete SSE events, including comments and multiline data fields."""
    data: list[str] = []
    event_bytes = total_bytes = 0
    events = 0
    while True:
        raw = response.readline(MAX_EVENT_BYTES + 1)
        if not raw:
            # Some compatible gateways close immediately after the terminal
            # line. Accept only the explicit marker, never an unfinished chunk.
            pending = "\n".join(data)
            if pending == terminal:
                yield pending
                return
            if pending and _terminal_event(pending, terminal_events):
                yield pending
            raise _StreamEnded(
                f"API stream ended before {terminal}; no tool calls were accepted "
                f"(SSE events={events}, pending event={'yes' if data else 'no'})",
                retryable=True)
        total_bytes += len(raw)
        if activity:
            activity.receive(total_bytes)
        event_bytes += len(raw)
        if event_bytes > MAX_EVENT_BYTES or total_bytes > MAX_RESPONSE_BYTES:
            raise APIError("API response exceeded the streaming size limit")
        try:
            line = raw.decode("utf-8").rstrip("\r\n")
        except UnicodeError:
            raise APIError("API stream contains invalid UTF-8") from None
        if not line:
            if data:
                events += 1
                yield "\n".join(data)
                data = []
            event_bytes = 0
        elif line.startswith("data:"):
            value = line[5:]
            data.append(value[1:] if value.startswith(" ") else value)
        # SSE comments, event names, IDs, and retry fields carry no completion data.


class Transport:
    def __init__(self, config: Config, api_key: str):
        self.config = config
        self._api_key = _clean_key(api_key)
        self.cancel_event: threading.Event | None = None
        self._active_socket = None
        self._socket_lock = threading.Lock()
        # An explicit empty handler disables urllib's environment/system proxy
        # discovery for this client without changing the process environment.
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect(), _HTTPHandler(self), _HTTPSHandler(self))

    def check_cancelled(self) -> None:
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise KeyboardInterrupt()

    def cancel(self) -> None:
        """Interrupt established network reads without waiting on a buffered reader lock.

        DNS, connecting and TLS negotiation still use the configured timeout. The
        caller must wait for the current operation to stop before reusing this client.
        """
        if self.cancel_event is None:
            self.cancel_event = threading.Event()
        self.cancel_event.set()
        with self._socket_lock:
            active = self._active_socket
            if active is not None:
                try:
                    active.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def _release_socket(self):
        with self._socket_lock:
            active, self._active_socket = self._active_socket, None
            if active is not None:
                active.close()

    def _connection(self, kind, host, **kwargs):
        connection = kind(host, **kwargs)
        connect = connection.connect

        def tracked_connect():
            self.check_cancelled()
            connect()
            # urllib closes the connection socket after handing its makefile to
            # HTTPResponse. Keep a separate handle so shutdown still interrupts
            # that reader. A plain socket handle also works for TLS shutdown.
            sock = connection.sock
            makefile = sock.makefile

            def cancellable_makefile(*args, **kwargs):
                handle = makefile(*args, **kwargs)
                raw = getattr(handle, "raw", handle)
                readinto = raw.readinto

                def cancellable_readinto(buffer):
                    # Windows select may keep waiting after another socket handle
                    # is shut down. Bound each readiness wait instead. Do not use
                    # short socket timeouts: they poison buffered HTTP readers.
                    timeout = sock.gettimeout()
                    deadline = None if timeout is None else time.monotonic() + timeout
                    while True:
                        self.check_cancelled()
                        if isinstance(sock, ssl.SSLSocket) and sock.pending():
                            break
                        remaining = None if deadline is None else deadline - time.monotonic()
                        if remaining is not None and remaining <= 0:
                            raise TimeoutError("API socket read timed out")
                        ready, _, _ = select.select([sock], [], [],
                                                   min(0.1, remaining) if remaining is not None else 0.1)
                        if ready:
                            break
                    self.check_cancelled()
                    return readinto(buffer)

                raw.readinto = cancellable_readinto
                return handle

            connection.sock = _ReadSocket(sock, cancellable_makefile)
            with self._socket_lock:
                self._active_socket = socket.socket(
                    sock.family, sock.type, sock.proto, fileno=socket.dup(sock.fileno()))
            self.check_cancelled()

        connection.connect = tracked_connect
        return connection

    def redact(self, text: str) -> str:
        return text.replace(self._api_key, "[REDACTED]")

    def _error_body(self, body: bytes) -> str:
        try:
            parsed = json.loads(body)
            error = parsed.get("error", {}) if isinstance(parsed, dict) else {}
            value = error.get("message", "") if isinstance(error, dict) else error
            message = str(value) if value else "The provider rejected the request"
        except (ValueError, UnicodeError):
            # HTML/proxy errors can echo headers. Their body is not useful to a CLI user.
            message = "The provider returned a non-JSON error"
        if (any(marker in message.lower() for marker in ("data:image/", "data:audio/", "data:video/", "input_audio"))
                or re.search(r"[A-Za-z0-9+/]{128,}", message)):
            return "The provider rejected the request (media content omitted)"
        return " ".join(self.redact(message).split())[:1000]

    def _response_request_id(self, response):
        headers = getattr(response, 'headers', None)
        if headers is not None:
            value = headers.get('x-request-id') or headers.get('request-id')
            if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_.:/-]{1,200}', value):
                return self.redact(value)
        return None

    def wait_retry(self, failure, attempt, progress, request_id, retry_after):
        if (progress["generated"]
                or not failure.retryable or attempt >= self.config.max_retries):
            failure.request_id = failure.request_id or request_id
            raise failure from None
        delay = max(retry_after, min(0.5 * 2 ** attempt, 4.0))
        if activity := progress.get("activity"):
            activity.retry(attempt + 1, self.config.max_retries, delay)
        if self.cancel_event is not None:
            self.cancel_event.wait(delay)
        else:
            time.sleep(delay)
