"""Model HTTP transport and fail-closed streaming, without an SDK dependency."""

from __future__ import annotations

import http.client
import json
import re
import socket
import urllib.error
import urllib.request
from collections.abc import Callable

from . import __version__
from . import chat, responses
from .protocol import Callbacks, _validate_completion
from .transport import (Transport, APIError, _connection_failure, _events as _events,
                        MAX_RESPONSE_BYTES, MAX_RETRY_AFTER, TRANSIENT_STATUSES, _retry_after)

MISSING_REASONING = re.compile(
    r"The `?reasoning_text`? in the thinking mode must be passed back to the API\."
    r"(?: \(request_id: [A-Za-z0-9_.:/-]+\))?"
)


class ChatClient(Transport):
    _responses_completion = staticmethod(responses.completion)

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

    def _model_catalog(self, data):
        return data

    def _payload(self, messages: list, tools: list | None, stream: bool) -> dict:
        if self.config.uses_responses:
            return responses.payload(self.config, messages, tools, stream)
        return chat.payload(self.config, messages, tools, stream)

    def _read_json(self, response, phase_fields, progress, on_text):
        raw = response.read(MAX_RESPONSE_BYTES + 1)
        self.check_cancelled()
        if len(raw) > MAX_RESPONSE_BYTES:
            raise APIError("API response exceeded the size limit")
        try:
            result = json.loads(raw)
        except (ValueError, UnicodeError):
            raise APIError("API response is not valid JSON") from None
        if isinstance(result, dict) and result.get("error"):
            raise APIError(self._error_body(raw), provider_error=True)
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

    def _http_failure(self, error):
        retry_after = 0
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
        failure.provider_error = True
        missing_reasoning = error.code == 400 and MISSING_REASONING.fullmatch(detail)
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
        callbacks = Callbacks(on_text, on_tool, on_summary, on_thinking, on_reasoning)
        decoder = responses if self.config.uses_responses else chat
        without_thinking = False
        for attempt in range(self.config.max_retries + 2):
            self.check_cancelled()
            progress = {"generated": False}
            retry_after = 0
            missing_reasoning = False
            request_id = status = None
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
                    status = getattr(response, "status", None)
                    request_id = self._response_request_id(response)
                    self.check_cancelled()
                    if stream:
                        return decoder.stream(self, response, callbacks, progress, phase_fields)
                    return self._read_json(response, phase_fields, progress, on_text)
            except urllib.error.HTTPError as error:
                failure, request_id, retry_after, missing_reasoning = self._http_failure(error)
            except (TimeoutError, socket.timeout):
                failure = APIError("API request timed out; try again or increase --timeout", retryable=True)
            except (urllib.error.URLError, OSError, http.client.HTTPException) as error:
                failure = APIError("API connection failed: " + _connection_failure(error), retryable=True)
            except APIError as error:
                failure = error
                failure.status = failure.status or status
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
            if without_thinking:
                failure.request_id = failure.request_id or request_id
                raise failure from None
            self.wait_retry(failure, attempt, progress, request_id, retry_after)
        raise AssertionError("unreachable")
