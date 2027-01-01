"""Model HTTP transport and fail-closed streaming, without an SDK dependency."""

from __future__ import annotations

import http.client
import json
import re
import socket
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import replace

from . import __version__
from . import capabilities, chat, native_search, performance, responses, retry
from .config import DEFAULT_MAX_RETRY_AFTER
from .protocol import Callbacks, _validate_completion
from .transport import (Transport, APIError, _StreamEnded, _connection_failure,
                        _events as _events, _is_permanent_tls_error, _network_failure_label,
                        MAX_RESPONSE_BYTES, _retry_after)

MISSING_REASONING = re.compile(
    r"The `?reasoning_text`? in the thinking mode must be passed back to the API\."
    r"(?: \(request_id: [A-Za-z0-9_.:/-]+\))?"
)


class _CountedBody:
    """Count only body bytes consumed by the JSON and SSE decoders."""

    def __init__(self, response):
        self.response = response
        self.received = 0

    def __getattr__(self, name):
        return getattr(self.response, name)

    def read(self, size):
        data = self.response.read(size)
        self.received += len(data)
        return data

    def readline(self, size):
        data = self.response.readline(size)
        self.received += len(data)
        return data


class ChatClient(Transport):
    activity = None
    prompt_cache_key: str | None = None
    record_traffic = staticmethod(lambda sent, received: None)
    notice = staticmethod(lambda message: None)
    ask_mode = staticmethod(lambda: False)

    def __init__(self, config, api_key):
        super().__init__(config, api_key)
        self.disabled = set()

    _responses_completion = staticmethod(responses.completion)

    def list_models(self) -> list[str]:
        """Return validated model IDs advertised by this endpoint; never change models."""
        self.check_cancelled()
        endpoint = self.config.endpoint.removesuffix("/chat/completions").removesuffix("/responses") + "/models"
        request = urllib.request.Request(endpoint, headers={
            "Authorization": f"Bearer {self._api_key}", "Accept": "application/json",
            "User-Agent": f"MiniAgent/{__version__}"}, method="GET")
        try:
            with self._opener.open(request, timeout=min(self.config.timeout, 10)) as response:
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

    def _model_catalog(self, data):
        return data

    def _payload(self, messages, tools, stream, config=None):
        config = config or capabilities.route(self.config, messages, tools, self.ask_mode())
        if config.uses_responses:
            return responses.payload(config, messages, tools, stream, allow_grammar="grammar" not in self.disabled,
                                     prompt_cache_key=self.prompt_cache_key)
        return chat.payload(config, messages, tools, stream)

    def _read_json(self, response, phase_fields, progress, on_text, decoder):
        raw = response.read(MAX_RESPONSE_BYTES + 1)
        self.check_cancelled()
        if len(raw) > MAX_RESPONSE_BYTES:
            raise APIError("API response exceeded the size limit")
        try:
            result = json.loads(raw)
        except (ValueError, UnicodeError):
            raise APIError("API response is not valid JSON") from None
        if isinstance(result, dict) and (result.get('error') or result.get('type') == 'error'):
            raise self.provider_failure(result)
        if decoder is responses:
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

    def _http_failure(self, error, sent=0):
        retry_after = 0
        request_id = self._response_request_id(error)
        try:
            raw = error.read(16384)
            if sent:
                self._traffic(sent, len(raw))
            payload = self._error_json(raw)
        except (OSError, http.client.HTTPException):
            payload = {'message': 'Unable to read the provider error'}
        finally:
            error.close()
        failure = self.provider_failure(payload, error.code)
        if failure.retryable and error.headers and (self.persistent_reconnect or error.code in (429, 503)):
            retry_after = _retry_after(error.headers.get('Retry-After', ''))
            limit = self.config.max_retry_after
            if limit is None:
                limit = 86400 if self.persistent_reconnect else DEFAULT_MAX_RETRY_AFTER
            if retry_after > limit:
                failure = APIError(f"{failure} (Retry-After {retry_after:g}s 超过上限 "
                                   f"{limit}s，稍后可用 /continue 继续)", error.code, provider_error=True)
                failure.stop_reason = 'retry_after_limit'
        missing_reasoning = error.code == 400 and MISSING_REASONING.fullmatch(self._error_detail(payload))
        return failure, request_id, retry_after, missing_reasoning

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
        name and arguments; callers must not execute or persist it. Replaying a partial
        stream requires a private request or a scoped display rollback. Ctrl+C propagates
        immediately; no partial response is returned.
        """
        self.check_cancelled()
        callbacks = Callbacks(on_text, on_tool, on_summary, on_thinking, on_reasoning)
        started_native = self.config.uses_responses
        disabled = set(self.disabled)
        compacting = compaction_limit is not None
        while True:
            performance.stage('prepare')
            config = capabilities.route(self.config, messages, tools, self.ask_mode())
            try:
                payload = self._payload(messages, tools, stream, config)
                capabilities.prepare(payload, disabled, compaction_limit)
                start = time.monotonic()
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                performance.add('serialize_ms', performance.ms(start))
                performance.add('body_bytes', len(body))
            except (TypeError, ValueError, UnicodeError):
                failure = APIError("Messages or tools cannot be encoded as JSON")
                failure.failure_kind = 'serialization'
                raise failure from None
            try:
                # A Responses preview cannot interpret Chat phase markers.
                display = replace(callbacks, text=None) if started_native and not config.uses_responses else callbacks
                result = self._send(config, body, display, stream, phase_diagnostics,
                                    compacting or "history" in disabled)
            except APIError as error:
                if not getattr(error, "http_rejection", False):
                    raise
                reason = capabilities.unsupported(error, payload, config, compacting)
                if reason in ('choice', 'reasoning') and payload.get('tool_choice') == 'none':
                    raise capabilities.TextCompactRejected('接口拒绝文本压缩参数') from None
                if error.missing_reasoning and config.uses_responses and not compacting:
                    reason = "history"
                if not reason or reason in disabled:
                    raise
                performance.add('fallback_count')
                self._fallback(reason, disabled)
                continue
            performance.stage('validate')
            message = result["choices"][0]["message"]
            capabilities.check_message(message, payload, config)
            native_search.record_request(message, payload, disabled)
            if display is not callbacks and on_text and message.get("content"):
                on_text(message["content"])
            return result

    def _fallback(self, reason, disabled):
        options = ("encrypted_reasoning", "sources") if reason == "include" else (reason,)
        disabled.update(options)
        for option in options:
            self._remember_fallback(option)

    def _remember_fallback(self, reason):
        if reason == "chat":
            self.config = replace(self.config, api_mode="chat")
            self.notice("接口不支持 Responses，已回退 Chat Completions。")
        elif reason == "bing":
            self.config = replace(self.config, search_mode="bing")
            self.notice("接口不支持厂商搜索，已切换到 MiniAgent Bing。")
        elif reason != "history":
            self.disabled.add(reason)
            if reason == "sources":
                self.notice("接口拒绝来源扩展，已移除此参数并保留厂商搜索。")
            if reason == "grammar":
                # Budget estimates use the client's effective config, not the retry payload.
                self.config = replace(self.config, grammar_mode="off")
                self.notice("接口拒绝编辑工具 Grammar，已回退 JSON 函数。")

    @contextmanager
    def _completion_response(self, request):
        with self._opener.open(request, timeout=self.config.timeout) as response:
            body = _CountedBody(response)
            try:
                yield body
            finally:
                self._traffic(len(request.data), body.received)

    def _traffic(self, sent, received):
        performance.add('sent_bytes', sent)
        performance.add('received_bytes', received)
        self.record_traffic(sent, received)

    def _start_attempt(self, stream, sent, *, reconnect_attempt=0):
        activity = self.activity if stream else None
        if activity:
            if reconnect_attempt > 0 and hasattr(activity, "attempt"):
                try:
                    activity.attempt(sent, reconnect_attempt=reconnect_attempt)
                except TypeError:
                    activity.attempt(sent)
            else:
                activity.attempt(sent)
        return {"generated": False, "activity": activity}

    def _classify_failure(self, error, body_len, status, request_id, progress):
        retry_after = 0
        if isinstance(error, urllib.error.HTTPError):
            failure, request_id, retry_after, missing = self._http_failure(error, body_len)
            performance.stage('http', error.code)
            failure.http_rejection = not progress["generated"]
            failure.missing_reasoning = missing
            return failure, request_id, retry_after
        if isinstance(error, (TimeoutError, socket.timeout)):
            failure = APIError("API request timed out; try again or increase --timeout",
                               status=status, retryable=True)
            failure.network_error = True
            failure.failure_kind = 'timeout'
            failure.retry_reason = "响应超时" if status is not None else "连接超时"
            failure.stream_started = progress["generated"] or status is not None
            return failure, request_id, retry_after
        if isinstance(error, (urllib.error.URLError, OSError, http.client.HTTPException)):
            retryable = not _is_permanent_tls_error(error)
            failure = APIError("API connection failed: " + _connection_failure(error),
                               status=status, retryable=retryable)
            failure.network_error = retryable
            failure.failure_kind = 'network' if retryable else 'tls'
            failure.retry_reason = _network_failure_label(error)
            failure.stream_started = progress["generated"] or status is not None
            return failure, request_id, retry_after
        error.status = error.status or status
        if isinstance(error, _StreamEnded):
            error.network_error = True
            error.retry_reason = "连接提前断开"
        return error, request_id, retry_after

    def _send(self, config, body, callbacks, stream, diagnostics, once):
        decoder = responses if config.uses_responses else chat
        attempt = reconnect_attempts = 0
        recovered = '网络'
        while True:
            self.check_cancelled()
            performance.stage('transport')
            progress = self._start_attempt(stream, len(body), reconnect_attempt=reconnect_attempts)
            progress['private'] = all(callback is None for callback in vars(callbacks).values())
            request_id = status = None
            phase_fields = set() if diagnostics else None
            request = urllib.request.Request(
                config.endpoint,
                data=body,
                headers={"Authorization": f"Bearer {self._api_key}",
                         "Content-Type": "application/json", "Accept": "text/event-stream" if stream else "application/json",
                         "User-Agent": f"MiniAgent/{__version__}"},
                method="POST",
            )
            try:
                with self._completion_response(request) as response:
                    status = getattr(response, "status", None)
                    performance.stage('stream' if stream else 'response', status)
                    request_id = self._response_request_id(response)
                    self.check_cancelled()
                    result = (decoder.stream(self, response, callbacks, progress, phase_fields) if stream
                              else self._read_json(response, phase_fields, progress, callbacks.text, decoder))
                    if reconnect_attempts > 0:
                        self.notice(f"{recovered}已恢复（第 {reconnect_attempts} 次重连成功），继续执行。")
                    return result
            except (urllib.error.HTTPError, TimeoutError, socket.timeout,
                    urllib.error.URLError, OSError, http.client.HTTPException, APIError) as error:
                failure, request_id, retry_after = self._classify_failure(
                    error, len(body), status, request_id, progress)
            finally:
                self._release_socket()
            self.check_cancelled()
            failure.generated = progress['generated']
            if once and not self.persistent_reconnect:
                failure.request_id = failure.request_id or request_id
                failure.stop('single_attempt')
            recovered = '服务' if getattr(failure, 'service_error', None) else '网络'
            attempt, reconnect_attempts = self.wait_retry(
                failure, attempt, progress, request_id, retry_after,
                reconnect_attempts=reconnect_attempts)
            self.check_cancelled()
            retry.check_input()
            performance.retry(getattr(failure, 'service_error', None), progress['generated'])

    def native_web_search(self, query: str, *, domains=None, max_results: int = 5, category: str = "auto") -> dict | None:
        """Run an isolated Responses web_search request for Gemini models without function tools."""
        if not self.config.is_gemini:
            return None
        self.check_cancelled()
        parts = [f"Search the web for: {query}"]
        if domains:
            parts.append("Restrict sources to domains: " + ", ".join(domains))
        if category == "news":
            parts.append("Focus on recent news.")
        parts.append(f"Provide a concise factual summary with up to {max_results} source URLs.")
        payload = {
            "model": self.config.model,
            "input": "\n".join(parts),
            "stream": False,
            "max_output_tokens": 1024,
            "tools": [{"type": "web_search"}],
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            self.config.api_base + "/responses",
            data=body,
            headers={"Authorization": f"Bearer {self._api_key}", "Content-Type": "application/json",
                     "Accept": "application/json", "User-Agent": f"MiniAgent/{__version__}"},
            method="POST",
        )
        try:
            with self._opener.open(request, timeout=min(self.config.timeout, 60)) as response:
                self.check_cancelled()
                data = json.loads(response.read().decode("utf-8-sig", "replace"))
        except urllib.error.HTTPError as error:
            failure, _, _, _ = self._http_failure(error)
            raise failure from None
        except (TimeoutError, socket.timeout):
            raise APIError("Native web search timed out.", retryable=True) from None
        except (urllib.error.URLError, OSError, http.client.HTTPException) as error:
            raise APIError("Native web search failed: " + _connection_failure(error), retryable=True) from None
        except ValueError:
            raise APIError("Native web search returned invalid JSON.") from None
        finally:
            self._release_socket()
        if not isinstance(data, dict) or data.get("status") != "completed":
            raise APIError("Native web search did not complete.")
        return responses.extract_web_search(data.get("output"))
