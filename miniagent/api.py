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
from collections.abc import Callable, Iterator
from email.utils import parsedate_to_datetime
from typing import Any

from . import __version__
from .config import Config, _clean_key
from .messages import MARKERS, classify
from . import responses


MAX_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_EVENT_BYTES = 1024 * 1024
CHAT_PHASE_INSTRUCTION = (
    "Start each assistant text message with exactly one marker: [commentary] for progress "
    "or [final_answer] for the terminal reply. Tool calls alone need no text."
)
TRANSIENT_STATUSES = {408, 409, 425, 429, 500, 502, 503, 504}
MAX_RETRY_AFTER = 30
MISSING_REASONING = re.compile(
    r"The `?reasoning_text`? in the thinking mode must be passed back to the API\."
    r"(?: \(request_id: [A-Za-z0-9_.:/-]+\))?"
)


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
                 request_id: str | None = None):
        super().__init__(message)
        self.status = status
        self.retryable = retryable
        self.request_id = request_id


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


def _events(response: Any, terminal: str = "[DONE]", *, terminal_events=()) -> Iterator[str]:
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
            if pending:
                try:
                    parsed = json.loads(pending)
                except ValueError:
                    parsed = None
                if isinstance(parsed, dict) and (parsed.get("error") or parsed.get("type") in terminal_events):
                    yield pending
            raise _StreamEnded(
                f"API stream ended before {terminal}; no tool calls were accepted "
                f"(SSE events={events}, pending event={'yes' if data else 'no'})",
                retryable=True)
        total_bytes += len(raw)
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


# A gateway can report stop or tool_calls while Gemini reports an abnormal end.
_NATIVE_FAILURE_REASONS = frozenset({
    "finish_reason_unspecified", "safety", "content_filter", "recitation", "language",
    "other", "blocklist", "prohibited_content", "spii", "malformed_function_call",
    "image_safety", "image_prohibited_content", "image_other", "no_image",
    "image_recitation", "unexpected_tool_call", "too_many_tool_calls",
    "missing_thought_signature", "malformed_response", "escalation",
    "pup_limited_disabled", "continuation",
})


def _phase_fields(found, path, value):
    """Record only allowlisted field locations, never values or arbitrary keys."""
    if found is not None and isinstance(value, dict):
        for field in ("phase", "end_turn"):
            if value.get(field) is not None:
                found.add(f"{path}.{field}")


def _validate_completion(result: Any, *, phase_fields=None, transport=None) -> dict:
    """Reject incomplete transport/envelopes; argument semantics belong to the tool layer."""
    if not isinstance(result, dict) or not isinstance(result.get("choices"), list):
        raise APIError("API response has no valid choices")
    if len(result["choices"]) != 1 or not isinstance(result["choices"][0], dict):
        raise APIError("API must return exactly one completion choice")
    choice = result["choices"][0]
    reason = choice.get("finish_reason")
    native_reason = choice.get("native_finish_reason")
    if native_reason is not None and not isinstance(native_reason, str):
        raise APIError("API returned an invalid native finish reason")
    native_reason = (native_reason or "").strip().lower()
    if reason in ("length", "max_tokens") or native_reason in ("length", "max_tokens"):
        raise APIError("Model output reached its token limit; no tool calls were accepted")
    if reason not in ("stop", "tool_calls") or native_reason in _NATIVE_FAILURE_REASONS:
        raise APIError("Model response did not finish successfully; no tool calls were accepted")
    message = choice.get("message")
    if not isinstance(message, dict) or message.get("role") != "assistant":
        raise APIError("API response has no valid assistant message")
    if message.get("content") is not None and not isinstance(message["content"], str):
        raise APIError("API assistant content must be text")
    for field in ("refusal", "reasoning_content", "reasoning_summary"):
        if message.get(field) is not None and not isinstance(message[field], str):
            raise APIError("API assistant metadata must be text")
    calls = message.get("tool_calls") or []
    if not isinstance(calls, list) or len(calls) > 128:
        raise APIError("API returned an invalid tool call list")
    if bool(calls) != (reason == "tool_calls"):
        raise APIError("API tool calls do not match the completion finish reason")
    ids: set[str] = set()
    for call in calls:
        if not isinstance(call, dict):
            raise APIError("API returned a malformed tool call")
        function = call.get("function")
        call_id = call.get("id")
        if (not isinstance(call_id, str) or not call_id or call_id in ids
                or call.get("type") != "function" or not isinstance(function, dict)
                or not isinstance(function.get("name"), str) or not function["name"]
                or not isinstance(function.get("arguments"), str)):
            raise APIError("API returned incomplete or duplicate tool call metadata")
        ids.add(call_id)
    try:
        choice["message"] = classify(message, choice.get("end_turn"))
    except ValueError as exc:
        raise APIError(str(exc)) from None
    if phase_fields is not None:
        if transport == "chat/json":
            _phase_fields(phase_fields, "response", result)
            _phase_fields(phase_fields, "choice", choice)
            _phase_fields(phase_fields, "message", message)
        result["phase_diagnostic"] = {
            "transport": transport,
            "finish_reason": reason,
            "fields": sorted(phase_fields),
            "body_marker": any(marker in (message.get("content") or "") for marker in MARKERS),
            "body_marker_used": choice["message"].get("content") != message.get("content"),
        }
    return result


class ChatClient:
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

    def list_models(self) -> list[str]:
        """Return validated model IDs advertised by this endpoint; never change models."""
        self.check_cancelled()
        endpoint = self.config.endpoint.removesuffix("/chat/completions").removesuffix("/responses") + "/models"
        request = urllib.request.Request(endpoint, headers={
            "Authorization": f"Bearer {self._api_key}", "Accept": "application/json",
            "User-Agent": f"MiniAgent/{__version__}"}, method="GET")
        try:
            with self._opener.open(request, timeout=self.config.timeout) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
            self.check_cancelled()
            if len(raw) > MAX_RESPONSE_BYTES:
                raise APIError("API model list exceeded the size limit")
            try:
                data = json.loads(raw)
            except (ValueError, UnicodeError):
                raise APIError("API model list is not valid JSON") from None
            data = self._model_catalog(data)
            if (not isinstance(data, dict) or not isinstance(data.get("data"), list)
                    or len(data["data"]) > 4096):
                raise APIError("API returned no valid model list")
            models = []
            for item in data["data"]:
                model = item.get("id") if isinstance(item, dict) else None
                if (not isinstance(model, str) or not model or len(model) > 256
                        or any(c.isspace() or ord(c) < 32 or 127 <= ord(c) <= 159 for c in model)
                        or self._api_key in model):
                    raise APIError("API returned an invalid model ID")
                if model not in models:
                    models.append(model)
            if not models:
                raise APIError("API returned an empty model list")
            return models
        except urllib.error.HTTPError as error:
            try:
                detail = self._error_body(error.read(16384))
            except (OSError, http.client.HTTPException):
                detail = "Unable to read the provider error"
            finally:
                error.close()
            self.check_cancelled()
            raise APIError(f"API HTTP {error.code}: {detail}", error.code) from None
        except (urllib.error.URLError, OSError, http.client.HTTPException) as error:
            self.check_cancelled()
            raise APIError("Unable to load models: " + _connection_failure(error)) from None
        finally:
            self._release_socket()

    def redact(self, text: str) -> str:
        return text.replace(self._api_key, "[REDACTED]")

    def _model_catalog(self, data):
        return data

    def _payload(self, messages: list, tools: list | None, stream: bool) -> dict:
        if self.config.uses_responses:
            return responses.payload(self.config, messages, tools, stream)
        clean_messages = []
        for message in messages:
            clean = dict(message)
            clean.pop("summary_seconds", None)
            clean.pop("deepseek_thinking", None)
            clean.pop("reasoning_summary", None)
            clean.pop("responses_reasoning", None)
            clean.pop("responses_items", None)
            clean.pop("phase_confirmation", None)
            phase = clean.pop("phase", None)
            if clean.pop('phase_missing', False):
                clean['content'] = 'Previous reply with unconfirmed phase:\n' + (clean.get('content') or '')
            if clean.pop('completion_deferred', False):
                phase = 'commentary'
                clean['content'] = 'Unaccepted draft; required job results were still pending:\n' + (clean.get('content') or '')
            if phase and isinstance(clean.get("content"), str):
                clean["content"] = f"[{phase}]\n" + clean["content"]
            if self.config.provider == "openai":
                clean.pop("reasoning_content", None)
            clean_messages.append(clean)
        if clean_messages and clean_messages[0]["role"] == "system":
            clean_messages[0]["content"] += "\n\n" + CHAT_PHASE_INSTRUCTION
        payload: dict = {"model": self.config.model, "messages": clean_messages, "stream": stream}
        limit_field = "max_completion_tokens" if self.config.provider == "openai" else "max_tokens"
        payload[limit_field] = self.config.max_tokens
        if stream:
            payload["stream_options"] = {"include_usage": True}
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        return payload

    def _error_body(self, body: bytes) -> str:
        try:
            parsed = json.loads(body)
            error = parsed.get("error", {}) if isinstance(parsed, dict) else {}
            value = error.get("message", "") if isinstance(error, dict) else error
            message = str(value) if value else "The provider rejected the request"
        except (ValueError, UnicodeError):
            # HTML/proxy errors can echo headers. Their body is not useful to a CLI user.
            message = "The provider returned a non-JSON error"
        return " ".join(self.redact(message).split())[:1000]

    def _response_request_id(self, response):
        headers = getattr(response, 'headers', None)
        if headers is not None:
            value = headers.get('x-request-id') or headers.get('request-id')
            if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_.:/-]{1,200}', value):
                return self.redact(value)
        return None

    def complete(
        self,
        messages: list,
        tools: list | None = None,
        on_text: Callable[[str], None] | None = None,
        stream: bool = True,
        on_tool: Callable[[dict], None] | None = None,
        *, on_summary: Callable[[str], None] | None = None,
        on_reasoning: Callable[[str], None] | None = None,
        on_thinking: Callable[[bool], None] | None = None, phase_diagnostics: bool = False, compaction_limit: int | None = None,
    ) -> dict:
        """Return a complete response, or raise without exposing executable partial calls.

        Text callbacks are raw model fragments: the UI must redact secrets across chunk
        boundaries. Tool callbacks receive a display-only snapshot of the assembled
        name and arguments; callers must not execute or persist it. A retry is allowed
        only before any text, reasoning, or call arrives. Ctrl+C propagates immediately;
        no partial response is returned. Data already delivered to display callbacks
        may remain visible until the UI clears it.
        """
        self.check_cancelled()
        try:
            if not self.config.deepseek_thinking:
                on_reasoning = None
            payload = self._payload(messages, tools, stream)
            if compaction_limit is not None:
                name = tools[0]["function"]["name"]
                if self.config.uses_responses:
                    payload["tool_choice"] = {"type": "function", "name": name}
                    payload["reasoning"] = {"effort": "none"}
                else:
                    payload["tool_choice"] = {"type": "function", "function": {"name": name}}
                for key in ("max_tokens", "max_completion_tokens", "max_output_tokens"):
                    if key in payload:
                        payload[key] = min(payload[key], compaction_limit)
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        except (TypeError, ValueError, UnicodeError):
            raise APIError("Messages or tools cannot be encoded as JSON") from None
        without_thinking = False
        for attempt in range(self.config.max_retries + 2):
            self.check_cancelled()
            progress = {"generated": False}
            retry_after = 0
            missing_reasoning = False
            request_id = None
            phase_fields = set() if phase_diagnostics else None
            request = urllib.request.Request(
                self.config.endpoint,
                data=body,
                headers={"Authorization": f"Bearer {self._api_key}",
                         "Content-Type": "application/json", "Accept": "text/event-stream" if stream else "application/json",
                         "User-Agent": f"MiniAgent/{__version__}"},
                method="POST",
            )
            try:
                with self._opener.open(request, timeout=self.config.timeout) as response:
                    request_id = self._response_request_id(response)
                    self.check_cancelled()
                    if stream:
                        if self.config.uses_responses:
                            return self._stream_responses(response, on_text, on_tool, progress, phase_fields, on_summary, on_thinking, on_reasoning)
                        return self._stream(response, on_text, on_tool, progress, phase_fields, on_summary, on_thinking, on_reasoning)
                    raw = response.read(MAX_RESPONSE_BYTES + 1)
                    self.check_cancelled()
                    if len(raw) > MAX_RESPONSE_BYTES:
                        raise APIError("API response exceeded the size limit")
                    try:
                        result = json.loads(raw)
                    except (ValueError, UnicodeError):
                        raise APIError("API response is not valid JSON") from None
                    if isinstance(result, dict) and result.get("error"):
                        raise APIError(self._error_body(raw))
                    if self.config.uses_responses:
                        result = self._responses_completion(result, phase_fields, "responses/json")
                    else:
                        result = _validate_completion(result, phase_fields=phase_fields, transport="chat/json")
                    message = result["choices"][0]["message"]
                    visible = message.get("content") or message.get("refusal")
                    if on_text and visible:
                        progress["generated"] = True
                        self.check_cancelled()
                        on_text(visible)
                    self.check_cancelled()
                    return result
            except urllib.error.HTTPError as error:
                request_id = self._response_request_id(error)
                try:
                    detail = self._error_body(error.read(16384))
                except (OSError, http.client.HTTPException):
                    detail = "Unable to read the provider error"
                finally:
                    error.close()
                failure = APIError(f"API HTTP {error.code}: {detail}", error.code,
                                   error.code in TRANSIENT_STATUSES)
                if error.code in (429, 503) and error.headers:
                    retry_after = _retry_after(error.headers.get("Retry-After", ""))
                    if retry_after > MAX_RETRY_AFTER:
                        failure = APIError(f"{failure} (Retry-After exceeds {MAX_RETRY_AFTER}s, try later)",
                                           error.code)
                missing_reasoning = error.code == 400 and MISSING_REASONING.fullmatch(detail)
            except (TimeoutError, socket.timeout):
                failure = APIError("API request timed out; try again or increase --timeout", retryable=True)
            except (urllib.error.URLError, OSError, http.client.HTTPException) as error:
                failure = APIError("API connection failed: " + _connection_failure(error), retryable=True)
            except APIError as error:
                failure = error
            finally:
                self._release_socket()
            self.check_cancelled()
            if compaction_limit is not None:
                raise failure
            if (missing_reasoning and self.config.provider == "deepseek" and self.config.uses_responses
                    and not progress["generated"] and not without_thinking):
                # The server could not recover the history's reasoning. Retry
                # only this request, leaving the persisted history intact.
                payload["reasoning"] = {"effort": "none"}
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                without_thinking = True
                continue
            if (progress["generated"] or without_thinking
                    or not failure.retryable or attempt >= self.config.max_retries):
                failure.request_id = failure.request_id or request_id
                raise failure from None
            delay = max(retry_after, min(0.5 * 2 ** attempt, 4.0))
            if self.cancel_event is not None:
                self.cancel_event.wait(delay)
            else:
                time.sleep(delay)
        raise AssertionError("unreachable")

    @staticmethod
    def _responses_completion(result, phase_fields=None, transport=None):
        if not isinstance(result, dict):
            raise APIError("Responses API returned an invalid response")
        if result.get("status") != "completed":
            details = result.get("incomplete_details")
            if isinstance(details, dict) and details.get("reason") == "max_output_tokens":
                raise APIError("Model output reached its token limit; no tool calls were accepted")
            raise APIError("Responses API did not finish successfully; no tool calls were accepted")
        try:
            message, items = responses.project_items(result.get("output"))
        except ValueError as exc:
            raise APIError(str(exc)) from None
        message["responses_items"] = items
        if phase_fields is not None:
            _phase_fields(phase_fields, "response", result)
            for item in result["output"]:
                _phase_fields(phase_fields, "output[*]", item)
        reason = "tool_calls" if message.get("tool_calls") else "stop"
        usage = result.get("usage")
        return _validate_completion({"choices": [{"index": 0, "message": message, "finish_reason": reason,
                                                  "end_turn": result.get("end_turn")}],
                                     "usage": usage if isinstance(usage, dict) else {}},
                                    phase_fields=phase_fields, transport=transport)

    def _stream_responses(self, response, on_text, on_tool, progress, phase_fields=None,
                          on_summary=None, on_thinking=None, on_reasoning=None):
        thinking = False
        previews = {}
        summary_parts = {}
        text_key = None
        preview_enabled = on_text is not None
        terminal = ("response.completed", "response.incomplete", "response.failed", "error")
        for event in _events(response, "a Responses terminal event", terminal_events=terminal):
            self.check_cancelled()
            try:
                chunk = json.loads(event)
            except ValueError:
                raise APIError("Responses API stream contains invalid JSON") from None
            if not isinstance(chunk, dict):
                raise APIError("Responses API stream contains an invalid event")
            kind = chunk.get("type")
            if kind == "error" or chunk.get("error"):
                raise APIError(self._error_body(event.encode("utf-8")))
            if not isinstance(kind, str):
                raise APIError("Responses API stream contains an invalid event")
            if phase_fields is not None:
                _phase_fields(phase_fields, "event", chunk)
                _phase_fields(phase_fields, "event.item", chunk.get("item"))
            item = chunk.get("item")
            item_type = item.get("type") if isinstance(item, dict) else None
            if (kind.startswith(("response.reasoning_text.", "response.reasoning_summary_"))
                    or (kind == "response.output_item.added" and item_type == "reasoning")):
                progress["generated"] = True
                if not thinking and on_thinking:
                    on_thinking(True)
                    thinking = True
            elif thinking and (kind in terminal or kind.startswith(("response.output_text.",
                    "response.function_call_arguments.")) or item_type in ("message", "function_call")):
                on_thinking(False)
                thinking = False
            if kind in terminal:
                result = chunk.get("response")
                if kind != "response.completed" and (not isinstance(result, dict) or result.get("status") == "completed"):
                    raise APIError("Responses API did not finish successfully; no tool calls were accepted")
                completion = self._responses_completion(result, phase_fields, "responses/sse")
                message = completion["choices"][0]["message"]
                if summary_parts and not message.get("reasoning_summary"):
                    message["reasoning_summary"] = "\n".join(summary_parts[k] for k in sorted(summary_parts))
                if on_tool:
                    calls = completion["choices"][0]["message"].get("tool_calls", [])
                    for index, call in enumerate(calls):
                        self.check_cancelled()
                        if not any(p["id"] == call["id"] for p in previews.values()):
                            on_tool({"index": len(previews) + index, "id": call["id"], **call["function"]})
                return completion
            if kind.startswith("response.output_item.") or kind.endswith((".delta", ".done")):
                progress["generated"] = True
            if kind == "response.reasoning_text.delta" and on_reasoning:
                part = chunk.get("delta")
                if not isinstance(part, str):
                    raise APIError("Invalid DeepSeek reasoning delta")
                if part:
                    on_reasoning(part)
            if kind in ("response.reasoning_summary_text.delta", "response.reasoning_summary_text.done"):
                key = (chunk.get("output_index", 0), chunk.get("summary_index", 0))
                if any(type(i) is not int or i < 0 for i in key):
                    raise APIError("Invalid reasoning summary index")
                part = chunk.get("delta" if kind.endswith(".delta") else "text")
                if not isinstance(part, str):
                    raise APIError("Invalid public reasoning summary")
                first = key not in summary_parts
                previous = summary_parts.get(key, "")
                current = previous + part if kind.endswith(".delta") else part
                summary_parts[key] = current
                if on_summary and current.startswith(previous) and current != previous:
                    on_summary(("\n" if first and len(summary_parts) > 1 else "") + current[len(previous):])
            index = chunk.get("output_index")
            if kind == "response.output_item.added" and type(index) is int and isinstance(chunk.get("item"), dict):
                item = chunk["item"]
                if item.get("type") == "function_call":
                    preview = {"index": len(previews), "id": item.get("call_id", ""),
                               "name": item.get("name", ""), "arguments": item.get("arguments", "")}
                    if not all(isinstance(preview[k], str) for k in ("id", "name", "arguments")):
                        raise APIError("Invalid streaming function metadata")
                    previews[index] = preview
                    if on_tool:
                        on_tool(preview.copy())
            if kind == "response.function_call_arguments.delta" and type(index) is int:
                preview = previews.get(index)
                if preview and isinstance(chunk.get("delta"), str):
                    preview["arguments"] += chunk["delta"]
                    if on_tool:
                        on_tool(preview.copy())
            if kind in ("response.output_text.delta", "response.output_text.done"):
                key = (chunk.get("output_index", 0), chunk.get("content_index", 0))
                done = kind.endswith(".done")
                part = chunk.get("text" if done else "delta")
                if not isinstance(part, str) or any(type(i) is not int or i < 0 for i in key):
                    raise APIError("Responses API stream contains invalid text or index")
                progress["generated"] = True
                # Append only ordered parts. On interleaving, wait for the authoritative
                # completed output instead of appending an earlier item out of order.
                if text_key is not None and key < text_key:
                    preview_enabled = False
                if not preview_enabled or not part:
                    continue
                if done and key == text_key:
                    continue
                separator = "\n\n" if text_key and text_key[0] != key[0] else ""
                text_key = key
                on_text(separator + part)
        raise AssertionError("SSE parser returned without a Responses terminal event")

    def _stream(self, response: Any, on_text: Callable[[str], None] | None,
                on_tool: Callable[[dict], None] | None, progress: dict, phase_fields=None, on_summary=None, on_thinking=None, on_reasoning=None) -> dict:
        content: list[str] = []
        thinking = False
        reasoning: list[str] = []
        summary: list[str] = []
        refusal: list[str] = []
        calls: dict[int, dict] = {}
        finish = native_finish = None
        phase = end_turn = None
        usage: dict = {}

        def events():
            try:
                yield from _events(response)
            except _StreamEnded as error:
                # Report enough to distinguish pre-output EOF from a lost final
                # marker without logging response text or tool arguments.
                raise APIError(
                    f"{error}; finish_reason={finish if finish in ('stop', 'tool_calls', 'length', 'max_tokens', 'content_filter') else 'missing/unknown'}, "
                    f"tool calls={len(calls)}, generated={'yes' if progress['generated'] else 'no'}",
                    retryable=True) from None

        for event in events():
            self.check_cancelled()
            if event == "[DONE]":
                break
            try:
                chunk = json.loads(event)
            except ValueError:
                raise APIError("API stream contains invalid JSON") from None
            if not isinstance(chunk, dict):
                raise APIError("API stream contains an invalid event")
            if chunk.get("error"):
                raise APIError(self._error_body(event.encode("utf-8")))
            if isinstance(chunk.get("usage"), dict):
                usage = chunk["usage"]
            choices = chunk.get("choices")
            if not isinstance(choices, list) or len(choices) > 1:
                raise APIError("API stream contains invalid choices")
            if phase_fields is not None:
                _phase_fields(phase_fields, "event", chunk)
            for choice in choices:
                if not isinstance(choice, dict) or choice.get("index", 0) != 0:
                    raise APIError("API stream contains an unexpected choice index")
                delta = choice.get("delta")
                if not isinstance(delta, dict):
                    raise APIError("API stream contains an invalid delta")
                if finish is not None:
                    raise APIError("API stream continued after its finish reason")
                if delta.get("role") not in (None, "assistant"):
                    raise APIError("API stream contains an unexpected role")
                if phase_fields is not None:
                    _phase_fields(phase_fields, "choice", choice)
                    _phase_fields(phase_fields, "delta", delta)
                    _phase_fields(phase_fields, "message", choice.get("message"))
                if delta.get("phase") is not None:
                    if phase is not None and phase != delta["phase"]:
                        raise APIError("API stream changed assistant phase")
                    phase = delta["phase"]
                if choice.get("end_turn") is not None:
                    if end_turn is not None and end_turn != choice["end_turn"]:
                        raise APIError("API stream changed end_turn signal")
                    end_turn = choice["end_turn"]
                for name, target in (("reasoning_content", reasoning), ("reasoning_summary", summary),
                                     ("content", content), ("refusal", refusal)):
                    part = delta.get(name)
                    if part is not None and not isinstance(part, str):
                        raise APIError("API stream contains non-text content")
                    if part:
                        progress["generated"] = True
                        if on_thinking and name in ("reasoning_content", "reasoning_summary") and not thinking:
                            on_thinking(True)
                            thinking = True
                        target.append(part)
                        if name == "reasoning_content" and on_reasoning:
                            on_reasoning(part)
                        if name == "reasoning_summary" and on_summary:
                            on_summary(part)
                        if name in ("content", "refusal") and thinking:
                            on_thinking(False)
                            thinking = False
                        if name in ("content", "refusal") and on_text:
                            self.check_cancelled()
                            on_text(part)
                updates = delta.get("tool_calls") or []
                if not isinstance(updates, list):
                    raise APIError("API stream contains invalid tool calls")
                if updates and thinking:
                    on_thinking(False)
                    thinking = False
                for update in updates:
                    progress["generated"] = True
                    if not isinstance(update, dict) or type(update.get("index")) is not int:
                        raise APIError("API stream contains a tool call without an index")
                    index = update["index"]
                    if not 0 <= index < 128:
                        raise APIError("API stream tool call index is out of range")
                    call = calls.setdefault(index, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                    if update.get("type") not in (None, "function"):
                        raise APIError("API returned an unsupported tool call type")
                    function = update.get("function") or {}
                    if not isinstance(function, dict):
                        raise APIError("API stream contains an invalid function")
                    for source, key, target in ((update, "id", call), (function, "name", call["function"]), (function, "arguments", call["function"])):
                        value = source.get(key)
                        if value is not None:
                            if not isinstance(value, str):
                                raise APIError("API stream contains invalid tool call fragments")
                            target[key] += value
                    if on_tool is not None:
                        self.check_cancelled()
                        on_tool({"index": index, "id": call["id"],
                                 "name": call["function"]["name"],
                                 "arguments": call["function"]["arguments"]})
                if choice.get("finish_reason") is not None:
                    finish = choice["finish_reason"]
                if choice.get("native_finish_reason") is not None:
                    if native_finish is not None and native_finish != choice["native_finish_reason"]:
                        raise APIError("API stream changed native finish reason")
                    native_finish = choice["native_finish_reason"]
        self.check_cancelled()
        if thinking:
            on_thinking(False)
        message: dict = {"role": "assistant", "content": "".join(content) or None}
        if phase is not None:
            message["phase"] = phase
        if reasoning:
            message["reasoning_content"] = "".join(reasoning)
        if summary:
            message["reasoning_summary"] = "".join(summary)
        if refusal:
            message["refusal"] = "".join(refusal)
        if calls:
            if sorted(calls) != list(range(len(calls))):
                raise APIError("API stream omitted a tool call index")
            message["tool_calls"] = [calls[index] for index in sorted(calls)]
        return _validate_completion({"choices": [{"index": 0, "message": message, "finish_reason": finish,
                                                 "native_finish_reason": native_finish,
                                                 "end_turn": end_turn}], "usage": usage},
                                    phase_fields=phase_fields, transport="chat/sse")
