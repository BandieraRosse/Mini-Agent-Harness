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

from . import performance, retry
from .config import Config, _clean_key


MAX_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_EVENT_BYTES = 1024 * 1024
KEEPALIVE_TTL = 60.0
STREAM_TAIL_TIMEOUT = 10.0
RECONNECT_INITIAL_DELAY = 2.0
RECONNECT_MAX_DELAY = 60.0
STREAM_NETWORK_ERRORS = (TimeoutError, socket.timeout, urllib.error.URLError, OSError, http.client.HTTPException)
_ORIG_DO_OPEN = urllib.request.AbstractHTTPHandler.do_open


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
        self.failure_kind = None
        self.stop_reason = None
        self.provider_error = provider_error
        self.status = status
        self.retryable = retryable
        self.request_id = request_id

    def stop(self, reason):
        self.stop_reason = self.stop_reason or reason
        raise self from None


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


def _is_permanent_tls_error(error) -> bool:
    reason = error.reason if isinstance(error, urllib.error.URLError) else error
    return isinstance(reason, ssl.SSLCertVerificationError)


def _network_failure_label(error) -> str:
    reason = error.reason if isinstance(error, urllib.error.URLError) else error
    for kind, label in (
        (ssl.SSLEOFError, "TLS 连接中断"),
        (ssl.SSLError, "TLS 握手失败"),
        (socket.gaierror, "DNS 解析失败"),
        ((TimeoutError, socket.timeout), "连接超时"),
        (ConnectionRefusedError, "连接被拒绝"),
        ((ConnectionResetError, http.client.RemoteDisconnected), "连接被重置"),
        (http.client.IncompleteRead, "响应流中断"),
    ):
        if isinstance(reason, kind):
            return label
    return "网络连接失败"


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


def _raw_socket(sock):
    return getattr(sock, "_sock", sock)


def _close_quietly(conn):
    try:
        conn.close()
    except Exception:
        pass


def _socket_idle_healthy(sock):
    raw = _raw_socket(sock)
    if raw is None:
        return False
    try:
        ready, _, _ = select.select([raw], [], [], 0)
        return not ready
    except (OSError, ValueError):
        return False


def _prepare_headers(req):
    headers = dict(req.unredirected_hdrs)
    headers.update(req.headers)
    headers["Connection"] = "keep-alive"
    headers = {name.title(): val for name, val in headers.items()}
    tunnel_headers = {}
    if req._tunnel_host and "Proxy-Authorization" in headers:
        tunnel_headers["Proxy-Authorization"] = headers.pop("Proxy-Authorization")
    return headers, tunnel_headers


def _drain_chunked_eof(resp, raw_sock):
    if resp.chunk_left not in (None, 0) or raw_sock is None:
        return False
    previous = raw_sock.gettimeout()
    try:
        raw_sock.settimeout(0.02)
        return resp.read(1) == b"" and resp.isclosed()
    except (OSError, http.client.HTTPException, ValueError):
        return False
    finally:
        try:
            raw_sock.settimeout(previous)
        except OSError:
            pass


class _HTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, client):
        super().__init__()
        self.client = client

    def http_open(self, request):
        if urllib.request.AbstractHTTPHandler.do_open is not _ORIG_DO_OPEN:
            return self.do_open(lambda host, **kw: self.client._connection(http.client.HTTPConnection, host, **kw), request)
        return self.client._open_pooled(http.client.HTTPConnection, request, "http")


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, client):
        super().__init__()
        self.client = client

    def https_open(self, request):
        if urllib.request.AbstractHTTPHandler.do_open is not _ORIG_DO_OPEN:
            return self.do_open(lambda host, **kw: self.client._connection(http.client.HTTPSConnection, host, **kw), request,
                                context=self._context)
        return self.client._open_pooled(http.client.HTTPSConnection, request, "https", context=self._context)


def _terminal_event(pending, terminal_events):
    try:
        parsed = json.loads(pending)
    except ValueError:
        return False
    return isinstance(parsed, dict) and (parsed.get("error") or parsed.get("type") in terminal_events)


def _eof_terminal_event(data, terminal, terminal_events, events):
    # Some compatible gateways close immediately after the terminal
    # line. Accept only the explicit marker, never an unfinished chunk.
    pending = "\n".join(data)
    if pending == terminal:
        return pending, True
    if pending and _terminal_event(pending, terminal_events):
        return pending, False
    raise _StreamEnded(
        f"API stream ended before {terminal}; no tool calls were accepted "
        f"(SSE events={events}, pending event={'yes' if data else 'no'})",
        retryable=True)


def _decode_sse_line(raw):
    try:
        return raw.decode("utf-8").rstrip("\r\n")
    except UnicodeError:
        raise APIError("API stream contains invalid UTF-8") from None


def _read_sse_line(response, data, terminal):
    try:
        return response.readline(MAX_EVENT_BYTES + 1)
    except (TimeoutError, socket.timeout):
        if terminal == "[DONE]" and data == ["[DONE]"]:
            return b""
        raise


def _events(response: Any, terminal: str = "[DONE]", *, terminal_events=(), activity=None,
            on_terminal_line=None) -> Iterator[str]:
    """Parse complete SSE events, including comments and multiline data fields."""
    data: list[str] = []
    event_bytes = total_bytes = events = 0
    while True:
        raw = _read_sse_line(response, data, terminal)
        if not raw:
            pending, done = _eof_terminal_event(data, terminal, terminal_events, events)
            yield pending
            if done:
                return
            raise _StreamEnded(
                f"API stream ended before {terminal}; no tool calls were accepted "
                f"(SSE events={events}, pending event=yes)", retryable=True)
        total_bytes += len(raw)
        if activity:
            activity.receive(total_bytes)
        event_bytes += len(raw)
        if event_bytes > MAX_EVENT_BYTES or total_bytes > MAX_RESPONSE_BYTES:
            raise APIError("API response exceeded the streaming size limit")
        line = _decode_sse_line(raw)
        if not line:
            if data:
                events += 1
                yield "\n".join(data)
                data = []
            event_bytes = 0
        elif line.startswith("data:"):
            value = line[5:]
            data.append(value[1:] if value.startswith(" ") else value)
            if on_terminal_line and terminal == "[DONE]" and data == ["[DONE]"]:
                on_terminal_line()
        # SSE comments, event names, IDs, and retry fields carry no completion data.


class Transport:
    persistent_reconnect: bool = False

    def __init__(self, config: Config, api_key: str):
        self.config = config
        self._api_key = _clean_key(api_key)
        self.cancel_event: threading.Event | None = None
        self._active_socket = None
        self._stream_timeout: float | None = None
        self._socket_lock = threading.Lock()
        self._pool = None
        self._pool_lock = threading.Lock()
        # An explicit empty handler disables urllib's environment/system proxy
        # discovery for this client without changing the process environment.
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect(), _HTTPHandler(self), _HTTPSHandler(self))

    def _is_cancelled(self) -> bool:
        return self.cancel_event is not None and self.cancel_event.is_set()

    def check_cancelled(self) -> None:
        if self._is_cancelled():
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

    def set_stream_timeout(self, seconds: float | None) -> None:
        self._stream_timeout = seconds

    def _release_socket(self):
        self._stream_timeout = None
        with self._socket_lock:
            active, self._active_socket = self._active_socket, None
            if active is not None:
                active.close()

    def _track_socket(self, sock):
        with self._socket_lock:
            old, self._active_socket = self._active_socket, socket.socket(
                sock.family, sock.type, sock.proto, fileno=socket.dup(sock.fileno()))
        if old is not None:
            old.close()

    def _take_pooled(self, key, timeout):
        with self._pool_lock:
            entry, self._pool = self._pool, None
        if entry is None:
            return None
        pooled_key, conn, idle_since = entry
        if pooled_key != key or time.monotonic() - idle_since > KEEPALIVE_TTL or not _socket_idle_healthy(conn.sock):
            _close_quietly(conn)
            return None
        conn._owner = self
        conn.timeout = timeout
        raw = _raw_socket(conn.sock)
        try:
            raw.settimeout(timeout)
            self._track_socket(raw)
        except OSError:
            _close_quietly(conn)
            return None
        return conn

    def _return_pooled(self, key, conn):
        if conn.sock is None or self._is_cancelled():
            _close_quietly(conn)
            return
        self._release_socket()
        with self._pool_lock:
            old, self._pool = self._pool, (key, conn, time.monotonic())
        if old is not None:
            _close_quietly(old[1])

    def handoff_pool(self, other) -> None:
        with self._pool_lock:
            entry, self._pool = self._pool, None
        if entry is None:
            return
        same_origin = (isinstance(other, Transport)
                       and (self.config.provider, self.config.endpoint) == (other.config.provider, other.config.endpoint)
                       and self._api_key == other._api_key)
        if not same_origin:
            _close_quietly(entry[1])
            return
        entry[1]._owner = other
        with other._pool_lock:
            old, other._pool = other._pool, entry
        if old is not None:
            _close_quietly(old[1])

    def close(self) -> None:
        with self._pool_lock:
            entry, self._pool = self._pool, None
        if entry is not None:
            _close_quietly(entry[1])
        self._release_socket()

    def _attach_pool_release(self, resp, key, conn):
        orig_close = resp.close
        released = False

        def pooled_close():
            nonlocal released
            if released:
                return
            released = True
            reusable = False
            try:
                if not resp.will_close and resp.status < 400 and conn.sock is not None and not self._is_cancelled():
                    reusable = resp.isclosed() or (resp.chunked and _drain_chunked_eof(resp, _raw_socket(conn.sock)))
            except Exception:
                reusable = False
            orig_close()
            if reusable:
                self._return_pooled(key, conn)
            else:
                _close_quietly(conn)

        resp.close = pooled_close
        return resp

    def _open_pooled(self, kind, req, scheme, **conn_args):
        host = req.host
        if not host:
            raise urllib.error.URLError("no host given")
        headers, tunnel_headers = _prepare_headers(req)
        key = (scheme, host, req._tunnel_host)
        for attempt in range(2):
            conn = self._take_pooled(key, req.timeout) if attempt == 0 else None
            reused = conn is not None
            if conn is None:
                conn = self._connection(kind, host, timeout=req.timeout, **conn_args)
                if req._tunnel_host:
                    conn.set_tunnel(req._tunnel_host, headers=tunnel_headers)
            sent_at = time.monotonic()
            try:
                try:
                    with performance.transport_time('send_ms'):
                        conn.request(req.get_method(), req.selector, req.data, headers,
                                     encode_chunked=req.has_header("Transfer-encoding"))
                except OSError as err:
                    raise urllib.error.URLError(err)
                with performance.transport_time('headers_ms'):
                    resp = conn.getresponse()
                break
            except (urllib.error.URLError, OSError, http.client.HTTPException):
                _close_quietly(conn)
                self._release_socket()
                if reused and not self._is_cancelled() and (time.monotonic() - sent_at) < 1.0:
                    performance.retrying('stale_connection')
                    performance.stage('transport')
                    performance.add('retry_count')
                    continue
                raise
            except BaseException:
                _close_quietly(conn)
                raise
        resp.url = req.get_full_url()
        resp.msg = resp.reason
        return self._attach_pool_release(resp, key, conn)

    def _connection(self, kind, host, **kwargs):
        connection = kind(host, **kwargs)
        connection._owner = self
        connect = connection.connect

        def tracked_connect():
            connection._owner.check_cancelled()
            start = time.monotonic()
            try:
                connect()
            finally:
                performance.add('connect_ms', performance.ms(start))
            # Keep a separate socket handle so shutdown interrupts buffered reads
            # even if the HTTPResponse owns its own makefile wrapper.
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
                    override = connection._owner._stream_timeout
                    if override is not None:
                        timeout = override if timeout is None else min(timeout, override)
                    deadline = None if timeout is None else time.monotonic() + timeout
                    while True:
                        connection._owner.check_cancelled()
                        if isinstance(sock, ssl.SSLSocket) and sock.pending():
                            break
                        remaining = None if deadline is None else deadline - time.monotonic()
                        if remaining is not None and remaining <= 0:
                            raise TimeoutError("API socket read timed out")
                        ready, _, _ = select.select([sock], [], [],
                                                   min(0.1, remaining) if remaining is not None else 0.1)
                        if ready:
                            break
                    connection._owner.check_cancelled()
                    return readinto(buffer)

                raw.readinto = cancellable_readinto
                return handle

            connection.sock = _ReadSocket(sock, cancellable_makefile)
            connection._owner._track_socket(sock)
            connection._owner.check_cancelled()

        connection.connect = tracked_connect
        return connection

    def redact(self, text: str) -> str:
        return text.replace(self._api_key, "[REDACTED]")

    def _error_body(self, body: bytes) -> str:
        return self._error_detail(self._error_json(body))

    @staticmethod
    def _error_json(body):
        try:
            parsed = json.loads(body)
            return parsed if isinstance(parsed, dict) else {}
        except (ValueError, UnicodeError):
            # HTML/proxy errors can echo headers. Their body is not useful to a CLI user.
            return {'message': 'The provider returned a non-JSON error'}

    def provider_failure(self, payload, status=None):
        detail = self._error_detail(payload)
        reason = retry.provider_reason(payload.get('error') or payload, status)
        message = f'API HTTP {status}: {detail}' if status else detail
        failure = APIError(message, status, bool(reason), provider_error=True)
        failure.service_error = reason
        return failure

    def _error_detail(self, payload):
        error = payload.get('error') or payload
        value = error.get('message') if isinstance(error, dict) else error
        message = value if isinstance(value, str) and value else 'The provider rejected the request'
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

    def _sleep_retry(self, delay: float) -> None:
        started = time.monotonic()
        try:
            if self.cancel_event is not None:
                self.cancel_event.wait(delay)
            else:
                time.sleep(delay)
        finally:
            performance.add('retry_wait_ms', performance.ms(started))

    def _reconnect(self, failure, activity, number, retry_after):
        service = getattr(failure, 'service_error', None)
        reason = retry.LABELS[service] if service else getattr(failure, 'retry_reason', '网络中断')
        # Bound the exponent as well as the interval, even after days offline.
        cap = 300 if service else RECONNECT_MAX_DELAY
        delay = max(retry_after, min(RECONNECT_INITIAL_DELAY * 2 ** min(number - 1, 8), cap))
        if activity:
            activity.reconnect(number, delay, reason, service=bool(service))
        elif number == 1 or number % 5 == 0:
            self.notice(f'{reason}，第 {number} 次重连将在 {delay:g}s 后进行；恢复后自动继续，按 Ctrl+C 可终止。')
        self._sleep_retry(delay)

    def wait_retry(self, failure, attempt, progress, request_id, retry_after, *, reconnect_attempts=0):
        failure.request_id = failure.request_id or request_id
        service = getattr(failure, 'service_error', None)
        persistent = self.persistent_reconnect and (service or getattr(failure, 'network_error', False))
        if not self.config.max_retries:
            failure.stop('disabled')
        if not persistent and (not failure.retryable or attempt >= self.config.max_retries):
            failure.stop('retry_limit' if failure.retryable else 'not_retryable')
        if progress['generated'] and not (persistent and (progress.get('private') or retry.discard_partial())):
            failure.stop('partial_output')
        performance.retrying(retry.category(failure), failure.status)
        if persistent:
            reconnect_attempts += 1
            self._reconnect(failure, progress.get('activity'), reconnect_attempts, retry_after)
            return attempt, reconnect_attempts
        delay = max(retry_after, min(0.5 * 2 ** attempt, 4.0))
        if activity := progress.get('activity'):
            activity.retry(attempt + 1, self.config.max_retries, delay, failure.status)
        self._sleep_retry(delay)
        return attempt + 1, reconnect_attempts
