"""Redaction is hygiene, not a sandbox or a secret scanner."""

import re


def protected_path(parts: tuple[str, ...]) -> bool:
    return any(part.lower() in {".git", ".deepseek_api_key", ".openai_api_key", ".api_key", ".env", "chatgpt-auth.dat", "chatgpt-auth.lock"}
               or part.lower().endswith(".key")
               or part.lower().startswith("chatgpt-auth-")
               or (part.lower().startswith(".env.") and not part.lower().endswith(".example"))
               for part in parts)


class Redactor:
    def __init__(self, *secrets):
        self.secrets = ()
        self.add(*secrets)

    def add(self, *secrets):
        """Retain old and refreshed credentials for in-flight output redaction."""
        self.secrets = tuple(sorted(set(self.secrets).union(s for s in secrets if isinstance(s, str) and s),
                                    key=len, reverse=True))

    def _redact_known(self, text):
        text = str(text)
        for secret in self.secrets:
            text = text.replace(secret, "[REDACTED]")
        return text

    def __call__(self, text):
        text = self._redact_known(text)
        # Avoid a full word-boundary regex scan over every saved tool result.
        if 'sk-' not in text:
            return text
        return re.sub(r"\bsk-[A-Za-z0-9_-]{16,}\b", "[REDACTED]", text)

    def value(self, value):
        if isinstance(value, str):
            return self(value)
        if isinstance(value, list):
            return [self.value(item) for item in value]
        if isinstance(value, dict):
            encrypted_reasoning = value.get("type") == "reasoning"
            return {
                self(str(key)): (
                    self._redact_known(item)
                    if encrypted_reasoning and key == "encrypted_content" and isinstance(item, str)
                    else self.value(item)
                )
                for key, item in value.items()
            }
        return value


class StreamRedactor:
    """Release ordinary text immediately; retain possible secret prefixes only."""

    def __init__(self, redact):
        self.redact = redact
        self.pending = ""

    def feed(self, text, *, final=False):
        self.pending += text
        if final:
            result, self.pending = self.redact(self.pending), ""
            return result
        for secret in self.redact.secrets:
            self.pending = self.pending.replace(secret, "[REDACTED]")
        hold = 0
        for secret in self.redact.secrets:
            for length in range(min(len(secret) - 1, len(self.pending)), 0, -1):
                if self.pending.endswith(secret[:length]):
                    hold = max(hold, length)
                    break
        generic = re.search(r"\b(?:s|sk|sk-[A-Za-z0-9_-]*)$", self.pending)
        if generic:
            hold = max(hold, len(generic.group()))
        if hold > 8192:
            self.pending = self.pending[:-hold] + "[REDACTED]"
            hold = 0
        split = len(self.pending) - hold
        result, self.pending = self.redact(self.pending[:split]), self.pending[split:]
        return result
