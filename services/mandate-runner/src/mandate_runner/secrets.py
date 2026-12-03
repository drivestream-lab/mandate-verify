"""The runner's App credentials, and redaction for everything the runner writes.

The key, the App JWT and installation tokens are never printed or logged.
Every log line and every run log passes through `redact` as a backstop.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.DOTALL),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*", re.DOTALL),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"),
    re.compile(r"(?i)(authorization:\s*)(basic|bearer|token)\s+\S+"),
)


# What the wave's evidence bundle adds on top (see Redactor): Paperclip's own key formats
# (pcp_board_, pcp_claim_, pcp_cli_auth_, pcp_invite_ ...), URLs that carry a database password,
# and a value written after a secret-looking name.
_WAVE_PATTERNS = (
    re.compile(r"\bpcp_[A-Za-z0-9_-]{8,}"),
    re.compile(r"(?i)\b(postgres(?:ql)?(?:\+\w+)?://)[^\s:@/]*:[^\s@/]+@"),
    re.compile(
        r"(?i)(\b[A-Za-z0-9_.-]*(?:password|passwd|secret|token|api[_-]?key|master[_-]?key)[A-Za-z0-9_.-]*"
        r"[\"']?\s*[=:]\s*[\"']?)[^\s\"',;}]+"
    ),
)
MIN_SECRET_LENGTH = 6  # a shorter value would blank ordinary words out of the bundle


_SECRET_NAME = re.compile(r"(?i)(password|passwd|secret|token|api[_-]?key|private[_-]?key|credential|master[_-]?key)")


def redact(text: str) -> str:
    for rx in _PATTERNS:
        text = rx.sub(lambda m: (m.group(1) if m.re.groups else "") + "[redacted]", text)
    return text


class Redactor:
    """Everything the runner knows to hide, for what goes into a wave's evidence bundle.

    Exact values first (every secret in the runner's environment and its mounted secret files,
    and anything the caller adds), longest first so a value that contains another goes whole.
    Then the shared patterns, then the wave patterns for Paperclip keys, database URLs and
    `NAME=value` pairs whose name says secret. Works on text; `scrub` walks parsed JSON.
    """

    def __init__(self, values: Iterable[str] = ()):
        self._values: list[str] = []
        self.add(values)

    def add(self, values: Iterable[str]) -> None:
        known = set(self._values)
        for value in values:
            value = value.strip()
            if len(value) >= MIN_SECRET_LENGTH and value not in known:
                known.add(value)
                self._values.append(value)
        self._values.sort(key=len, reverse=True)

    @classmethod
    def from_runner(cls, env: Mapping[str, str], secret_dirs: Iterable[Path], extra: Iterable[str] = ()) -> Redactor:
        """Values of every env var whose name says secret, every file in the secret folders, and `extra`."""
        values: list[str] = [v for k, v in env.items() if _SECRET_NAME.search(k)]
        for directory in secret_dirs:
            if not directory.is_dir():
                continue
            for path in sorted(directory.rglob("*")):
                if path.is_file():
                    try:
                        text = path.read_text(errors="replace")
                    except OSError:
                        continue
                    values.append(text)
                    values.extend(line for line in text.splitlines() if line.strip())
        values.extend(extra)
        return cls(values)

    def text(self, text: str) -> str:
        for value in self._values:
            text = text.replace(value, "[redacted]")
        text = redact(text)
        for rx in _WAVE_PATTERNS:
            text = rx.sub(lambda m: (m.group(1) if m.re.groups else "") + "[redacted]", text)
        return text

    def scrub(self, data: Any) -> Any:
        """The same, over parsed JSON: every string, and every key (a key can carry a secret too)."""
        if isinstance(data, str):
            return self.text(data)
        if isinstance(data, list):
            return [self.scrub(item) for item in data]
        if isinstance(data, dict):
            return {self.text(str(k)): self.scrub(v) for k, v in data.items()}
        return data


class RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


def configure_logging(level: int = logging.INFO) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(RedactingFormatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    logging.getLogger("httpx").setLevel(logging.WARNING)


class SecretsError(RuntimeError):
    pass


@dataclass(frozen=True)
class AppCredentials:
    app_id: int
    installation_id: int
    private_key: bytes = field(repr=False)


def load_credentials(directory: Path) -> AppCredentials:
    """Reads app-id, installation-id and private-key.pem. Errors name files, never content."""

    def read(name: str) -> bytes:
        path = directory / name
        try:
            return path.read_bytes()
        except OSError as exc:
            raise SecretsError(f"cannot read {path}: {exc.strerror}") from None

    def integer(name: str) -> int:
        raw = read(name).decode("ascii", "replace").strip()
        if not raw.isdigit():
            raise SecretsError(f"{directory / name} must hold a number")
        return int(raw)

    key = read("private-key.pem")
    if b"PRIVATE KEY-----" not in key:
        raise SecretsError(f"{directory / 'private-key.pem'} is not a PEM private key")
    return AppCredentials(app_id=integer("app-id"), installation_id=integer("installation-id"), private_key=key)
