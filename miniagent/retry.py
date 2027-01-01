"""Classify provider error envelopes and coordinate retries before a reply is committed."""
from contextlib import contextmanager
from contextvars import ContextVar
import re


TRANSIENT_STATUSES = {408, 409, 425, 429, 500, 502, 503, 504, 529}
PERMANENT = {
    'insufficient_quota', 'quota_exceeded', 'billing_hard_limit_reached', 'billing_not_active',
    'insufficient_balance', 'invalid_api_key', 'authentication_error', 'permission_denied',
    'permission_error', 'invalid_request_error', 'context_length_exceeded', 'model_not_found',
    'content_policy_violation', 'invalid_argument', 'unauthenticated', 'forbidden',
}
OVERLOAD = {'overloaded', 'overloaded_error', 'server_overloaded', 'model_overloaded',
            'engine_overloaded', 'server_busy', 'capacity_exceeded'}
RATE_LIMIT = {'rate_limit_exceeded', 'rate_limit_error', 'rate_limited', 'too_many_requests', '429'}
SERVER = {'server_error', 'internal_server_error', 'internal_error', 'service_unavailable',
          'temporarily_unavailable', 'gateway_timeout', 'request_timeout', 'timeout', 'unavailable', '500', '502', '503', '504'}
LABELS = {'overload': '服务过载', 'rate_limit': '临时限流', 'server': '服务暂时不可用'}


def _fields(error):
    fields = error if isinstance(error, dict) else {}
    codes = {str(fields.get(key, '')).lower() for key in ('code', 'type', 'status')}
    text = fields.get('message', error)
    return codes, text[:1000].lower() if isinstance(text, str) else ''


def provider_reason(error, status=None):
    """Only call for protocol errors, never for assistant text or tool arguments."""
    codes, text = _fields(error)
    if status is not None and status not in TRANSIENT_STATUSES:
        return None
    if codes & PERMANENT or re.search(
            r'insufficient[_ ](?:quota|balance)|exceeded your current quota|billing hard limit|'
            r'invalid api key|credit balance is too low|余额不足|额度已用尽', text):
        return None
    if codes & OVERLOAD or status == 529 or re.search(
            r'\boverloaded\b|\bserver (?:is )?busy\b|\bat capacity\b|服务(?:器)?过载', text):
        return 'overload'
    if status == 429 or codes & RATE_LIMIT or re.search(r'\brate limit(?:ed| reached| exceeded)\b|too many requests', text):
        return 'rate_limit'
    if status or codes & SERVER or 'temporarily unavailable' in text:
        return 'server'
    return None


def category(error):
    """Stable local tags only. Never inspect exception messages or remote error codes here."""
    from .transport import APIError, OutputLimitError, _StreamEnded

    if isinstance(error, KeyboardInterrupt):
        return 'cancelled'
    if isinstance(error, Superseded):
        return 'superseded'
    if isinstance(error, OutputLimitError):
        return 'output_limit'
    if isinstance(error, _StreamEnded):
        return 'stream_eof'
    if not isinstance(error, APIError):
        return 'client'
    label = getattr(error, 'service_error', None)
    if isinstance(label, str) and label in LABELS:
        return label
    if error.failure_kind in ('network', 'timeout', 'tls', 'serialization'):
        return error.failure_kind
    if getattr(error, 'http_rejection', False):
        return 'http'
    return 'provider' if error.provider_error else 'protocol'


class Superseded(Exception):
    """New input arrived while waiting. Rebuild the uncommitted request, not the turn."""


_scope = ContextVar('retry_scope', default=None)


@contextmanager
def watch_input(pending, discard=None):
    # Scoped to the current model call; background clients never touch its preview.
    token = _scope.set((pending, discard))
    try:
        yield
    finally:
        _scope.reset(token)


def discard_partial():
    scope = _scope.get()
    if scope and scope[1]:
        scope[1]()
        return True
    return False


def check_input():
    scope = _scope.get()
    if scope and scope[0]():
        raise Superseded()
