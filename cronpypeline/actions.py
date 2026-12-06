"""Action handlers and TickContext for cronpypeline.

Provides the pluggable ActionHandler interface and built-in handlers for
command, subprocess, and custom actions. The conversation_queue handler
lives in the plugins package.
"""

from __future__ import annotations

import errno
import fnmatch
import http.client
import ipaddress
import logging
import os
import re
import shlex
import signal
import socket
import ssl
import subprocess  # nosec B404 - subprocess is used by design to run pipeline commands/scripts
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from dataclasses import field as dc_field
from pathlib import Path
from typing import Any, cast

from cronpypeline.config import ActionSpec, ActionType
from cronpypeline.template_safety import (
    _is_scrubbable_key,
    flatten_target_config,
    matches_credential_key,
    validate_template_fields,
)
from cronpypeline.triggers import resolve_custom_callable

logger = logging.getLogger(__name__)


@dataclass
class TickContext:
    """Context passed to action handlers during a tick.

    :ivar target: Target name.
    :ivar workspace_dir: Root workspace directory.
    :ivar dry_run: Whether this is a dry run.
    :ivar verbose: Whether verbose output is enabled.
    :ivar env: Environment variables for the action.
    :ivar state: Pipeline state object (optional).
    :ivar pipeline: Pipeline instance (optional).
    :ivar target_config: Per-target configuration dict.
    :ivar retry_count: Number of retries so far (0 for first attempt).
    :ivar retry_data: Data from the previous processing marker (for continuation).
    :ivar handlers: Optional per-tick action-handler registry override.
    :ivar force: Whether a manual init/reinit requested a forced reset.
    """

    target: str
    workspace_dir: Path
    dry_run: bool = False
    verbose: bool = False
    env: dict[str, str] = dc_field(default_factory=dict)
    state: Any = None
    pipeline: Any = None
    target_config: dict[str, Any] = dc_field(default_factory=dict)
    retry_count: int = 0
    retry_data: dict[str, Any] | None = None
    handlers: dict[ActionType, ActionHandler] | None = None
    force: bool = False

    @property
    def target_dir(self) -> Path:
        """Directory for this target: workspace_dir / target."""
        return self.workspace_dir / self.target


@dataclass
class ActionResult:
    """Result of executing an action.

    :ivar success: Whether the action succeeded.
    :ivar stdout: Captured stdout output.
    :ivar stderr: Captured stderr output.
    :ivar exit_code: Process exit code.
    :ivar timed_out: Whether the action timed out.
    :ivar dry_run: Whether this was a dry run.
    :ivar data: Additional result data (e.g. queue_file, entry_id).
    :ivar command: The resolved action command/prompt/url/callable.
    """

    success: bool
    stdout: str = ""
    stderr: str = ""
    exit_code: int | None = None
    timed_out: bool = False
    dry_run: bool = False
    data: dict[str, Any] = dc_field(default_factory=dict)
    command: str = ""

    def __post_init__(self) -> None:
        """Initialize the result after construction.

        Ensures ``data`` is never None by defaulting it to an empty dict.
        """
        if self.data is None:
            self.data = {}


# Path segments that immediately follow one of these keywords are treated as
# secrets regardless of their shape (e.g. /token/abc123, /apikey/xyz).
_URL_PATH_SECRET_KEYWORDS = (
    "bot",
    "token",
    "key",
    "apikey",
    "api_key",
    "secret",
    "password",
    "passwd",
    "credential",
    "auth",
)
_PATH_REDACTION_PLACEHOLDER = "***"

# A segment that looks like an opaque credential: long, restricted charset, and
# either containing a ':' (Telegram bot tokens `123456:ABC-DEF...`) or mixing
# letters with digits (high-entropy API keys).
_PATH_TOKEN_RE = re.compile(r"[A-Za-z0-9:_-]{16,}")


def _looks_like_path_secret(segment: str) -> bool:
    """Return True if a single URL path segment appears to carry a credential.

    A segment is treated as secret-shaped when it is a long, opaque token made
    up of a restricted character set (letters, digits, ``_``, ``-``, and ``:``)
    and either contains a colon (e.g. a Telegram bot token) or mixes letters
    with digits (a typical high-entropy API key).

    :param segment: A single URL path segment (no ``/`` characters).
    :returns: ``True`` if the segment should be redacted.
    """
    if not _PATH_TOKEN_RE.fullmatch(segment):
        return False
    if ":" in segment:
        return True
    return any(c.isdigit() for c in segment) and any(c.isalpha() for c in segment)


def _redact_path_segments(path: str) -> str:
    """Redact credential-looking segments from a URL path.

    Splits ``path`` on ``/`` and replaces any segment that is secret-shaped
    (see :func:`_looks_like_path_secret`) or that immediately follows a secret
    keyword (``token``, ``key``, etc.) with the placeholder ``***``.
    Non-secret segments are preserved exactly, including any leading empty
    segment produced by a leading ``/``.

    :param path: The URL path portion (as returned by ``urlparse``).
    :returns: The path with secret-looking segments redacted.
    """
    if not path:
        return path
    segments = path.split("/")
    redacted: list[str] = []
    previous_was_keyword = False
    for segment in segments:
        lowered = segment.lower()
        if segment and (previous_was_keyword or _looks_like_path_secret(segment)):
            redacted.append(_PATH_REDACTION_PLACEHOLDER)
        else:
            redacted.append(segment)
        previous_was_keyword = bool(lowered) and lowered in _URL_PATH_SECRET_KEYWORDS
    return "/".join(redacted)


def _redact_url(url: str) -> str:
    """Remove userinfo, query params, and secret path segments from a URL.

    Strips userinfo (``user:pass@``), the query string, and the fragment, and
    additionally redacts credential-looking path segments (see
    :func:`_redact_path_segments`) so secrets embedded in the path (e.g.
    Telegram bot tokens) are not leaked into logs.

    :param url: The URL to redact for safe logging.
    :returns: The URL with userinfo, query/fragment, and secret path segments
        removed.
    """
    parsed = urllib.parse.urlparse(url)
    path = _redact_path_segments(parsed.path)
    return urllib.parse.urlunparse((parsed.scheme, parsed.netloc.split("@")[-1], path, "", "", ""))


_SCRUB_URL_RE = re.compile(r"https?://\S+")

# Inline credential patterns applied by _redact_inline_secrets AFTER URL
# redaction. Authorization headers are handled FIRST by the dedicated
# _SCRUB_AUTH_RE pattern (defined below), not by this tuple, so the single
# Authorization matcher can distinguish a ``<scheme> <credential>`` value from
# a bare ``<credential>`` value and consume only the credential token. The
# explicit token env-var pattern here handles ``GITHUB_TOKEN`` /
# ``SWE_GITHUB_TOKEN``, whose underscore delimiter means the generic substring
# credential check below would not flag the trailing ``token``.
_SCRUB_INLINE_RES = (
    re.compile(r"(?i)((?:SWE_GITHUB_TOKEN|GITHUB_TOKEN)\s*[=:]\s*)\S+"),
)

# A single Authorization-header matcher, applied BEFORE _SCRUB_INLINE_RES. The
# optional scheme group matches an alphabetic auth-scheme token (``Bearer``,
# ``Basic``, ``token``, ...) followed by whitespace and then the credential;
# when the scheme is absent, the first token is treated as a bare credential
# and redacted whole. The scheme charset is deliberately limited to letters
# (plus ``-``) so an opaque credential that mixes letters with digits or
# underscores (``abc123token``, ``ghp_xyz``) is NOT mistaken for a scheme, and
# only the credential token is consumed, preserving trailing prose after a bare
# token (``Authorization: abc123token extra words here`` becomes
# ``Authorization: *** extra words here``). The placeholder ``***`` starts with
# ``*``, so it can never match the scheme group and already-redacted values
# remain idempotent.
_SCRUB_AUTH_RE = re.compile(
    r"(?i)(authorization\s*[:=]\s*)(?:(?P<scheme>[A-Za-z][A-Za-z-]*)\s+)?(?P<cred>[^\s\"']+)"
)


def _redact_auth_match(match: re.Match[str]) -> str:
    """Redact a single ``Authorization`` header match.

    Returns the header key/separator (``group(1)``) followed by either the
    preserved scheme token plus a space and the placeholder (for the
    ``Authorization: <scheme> <credential>`` form) or just the placeholder (for
    the bare ``Authorization: <credential>`` form). Only the credential token is
    consumed by the match, so trailing prose after a bare token is left intact
    and the substitution is idempotent.

    :param match: A ``_SCRUB_AUTH_RE`` match object.
    :returns: The redacted header fragment.
    """
    scheme = match.group("scheme")
    if scheme:
        return match.group(1) + scheme + " " + _PATH_REDACTION_PLACEHOLDER
    return match.group(1) + _PATH_REDACTION_PLACEHOLDER

# Generic ``key=value`` / ``key: value`` pair matchers. The value is redacted
# only when the key matches the shared fail-closed union credential policy (see
# :func:`_redact_kv_match`); the negative lookbehind keeps the key from eating a
# leading fragment of a longer word.
#
# The ``=`` and ``:`` separators are matched by two distinct regexes, applied
# ``=``-first then ``:``, so a credential assignment embedded after a benign
# ``word: `` prefix is still matched independently (``config: password=abc``
# redacts ``password=abc``, where a single combined matcher would swallow the
# whole thing into the non-credential ``config`` value and leak ``abc``). The
# value capture matches a quoted run (``"..."`` or ``'...'``, redacted as a
# whole including internal spaces) OR an unquoted run of non-whitespace
# characters that stops at the trailing punctuation ``,``/``;`` (kept intact so
# legitimate trailing prose is not swallowed into ``***``). A period ``.`` is
# deliberately NOT treated as trailing punctuation: secrets frequently contain
# dots (e.g. ``ghp_abc.def``), and stripping one would leave a leaked fragment
# after the ``.``. The ``:`` matcher's value still permits ``=`` (so
# ``token: abc=def`` redacts the whole ``abc=def``); the ``=``-first ordering
# means an embedded ``credential=value`` is redacted before any enclosing
# ``word: ...`` value can be considered.
_SCRUB_KV_EQ_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])(?P<key>[A-Za-z0-9_.-]+)(?P<sep>\s*=\s*)(?P<val>\"[^\"]*\"|'[^']*'|[^\s,;]+)"
)
_SCRUB_KV_COLON_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])(?P<key>[A-Za-z0-9_.-]+)(?P<sep>\s*:\s*)(?P<val>\"[^\"]*\"|'[^']*'|[^\s,;]+)"
)


def _redact_kv_match(match: re.Match[str]) -> str:
    """Redact the value of a credential-looking ``key=value``/``key: value`` pair.

    Keeps the key and separator intact and replaces the value with the shared
    redaction placeholder when the key matches the shared fail-closed union
    credential policy (via :func:`_is_scrubbable_key`, the union of the
    substring and whole-word policies), so underscore-delimited keys such as
    ``api_key``, ``client_secret``, ``DB_PASSWORD``, ``AWS_SECRET_ACCESS_KEY``,
    and ``foo_token`` AND hyphenated header-style keys such as ``X-Api-Key`` are
    redacted. Benign keys without a credential substring or word (e.g.
    ``monkey``, ``keychain``) are kept, while keys that merely contain a
    credential substring (e.g. ``tokenizer``) are redacted as an accepted
    fail-closed over-match.

    A quoted value (``"..."`` or ``'...'``) is redacted as a whole — the quotes
    are dropped and the entire quoted content (including internal spaces) is
    replaced by the placeholder, so an internal space cannot leave a fragment of
    the secret behind. Already-redacted values (``***``, quoted or unquoted) and
    non-credential keys are returned unchanged so the substitution is
    idempotent.

    :param match: A ``_SCRUB_KV_EQ_RE``/``_SCRUB_KV_COLON_RE`` match object.
    :returns: The original match, or the match with its value redacted.
    """
    val = match.group("val")
    if len(val) >= 2 and val[0] in "\"'" and val[-1] == val[0]:
        content = val[1:-1]
    else:
        content = val
    if content == _PATH_REDACTION_PLACEHOLDER:
        return match.group(0)
    if _is_scrubbable_key(match.group("key")):
        return match.group("key") + match.group("sep") + _PATH_REDACTION_PLACEHOLDER
    return match.group(0)


def _redact_inline_secrets(text: str) -> str:
    """Redact common inline credential patterns from arbitrary text.

    Applies, in order: (1) ``Authorization`` headers via
    :func:`_SCRUB_AUTH_RE`, a single pattern handling both the
    ``Authorization: <scheme> <credential>`` form (scheme token preserved, only
    the credential redacted) and the bare ``Authorization: <credential>`` form
    (whole value redacted, trailing prose preserved), (2) explicit token
    env-var assignments (``GITHUB_TOKEN``/``SWE_GITHUB_TOKEN``), (3) generic
    ``key=value`` pairs (``:func:`_SCRUB_KV_EQ_RE`), and (4) generic
    ``key: value`` pairs (``:func:`_SCRUB_KV_COLON_RE`), redacting the value only
    when the key matches the shared fail-closed union credential policy (via
    :func:`_is_scrubbable_key`, the union of the substring and whole-word
    policies). Redacted secrets are replaced with the ``***`` placeholder.

    Applying ``=``-separated pairs before ``:``-separated pairs means a
    credential assignment embedded after a benign ``word: `` prefix is still
    redacted independently (e.g. ``config: password=abc`` becomes
    ``config: password=***``) instead of being swallowed into the non-credential
    prefix's value and leaked. Values stop at whitespace and trailing ``,``/``;``
    punctuation (preserved), quoted values are redacted whole, and a ``.`` is
    kept in values because secrets may contain dots. The helper is idempotent:
    running it twice yields the same result as running it once.

    :param text: Arbitrary text that may contain inline credentials.
    :returns: The text with inline credentials redacted.
    """
    redacted = _SCRUB_AUTH_RE.sub(_redact_auth_match, text)
    for pattern in _SCRUB_INLINE_RES:
        redacted = pattern.sub(lambda match: match.group(1) + _PATH_REDACTION_PLACEHOLDER, redacted)
    redacted = _SCRUB_KV_EQ_RE.sub(_redact_kv_match, redacted)
    return _SCRUB_KV_COLON_RE.sub(_redact_kv_match, redacted)


def scrub_secrets(text: str) -> str:
    """Redact URLs and common inline credential patterns within arbitrary text.

    First finds every ``http://`` or ``https://`` URL substring within ``text``
    and replaces it with its redacted form using :func:`_redact_url` (removing
    userinfo, the query/fragment, and secret-looking path segments). It then
    applies :func:`_redact_inline_secrets` to the result, redacting common
    inline credential patterns: ``Authorization`` headers via a single pattern
    that handles both the ``Authorization: <scheme> <credential>`` form (scheme
    token preserved, only the credential redacted) and the bare
    ``Authorization: <credential>`` form (whole value redacted, trailing prose
    after the token preserved), and ``key=value``/``key: value`` pairs whose key
    matches the shared fail-closed union credential policy (via
    :func:`_is_scrubbable_key`, the union of the substring and whole-word
    policies), so underscore-delimited keys such as
    ``api_key``, ``client_secret``, ``DB_PASSWORD``, ``AWS_SECRET_ACCESS_KEY``,
    and ``foo_token`` AND hyphenated header-style keys such as ``X-Api-Key`` are
    redacted (in addition to ``token``, ``secret``, ``password``, ``api_key``,
    ``bearer``, ``GITHUB_TOKEN``, and ``SWE_GITHUB_TOKEN``). Benign keys without
    a credential substring or word (e.g. ``monkey``, ``keychain``) are kept,
    while keys that merely contain a credential substring (e.g. ``tokenizer``)
    are redacted as an accepted fail-closed over-match.

    ``=``-separated pairs are matched before ``:``-separated pairs, so a
    credential assignment after a benign ``word: `` prefix is still redacted
    independently (``config: password=abc`` -> ``config: password=***``) instead
    of leaking. Inline values stop at whitespace and trailing ``,``/``;``
    punctuation (kept intact), quoted values (``"..."``/``'...'``) are redacted
    as a whole including internal spaces, and a ``.`` is retained in values
    because secrets often contain dots.
    Redacted secrets are replaced with the ``***`` placeholder. Redaction is
    fail-closed and idempotent (running twice equals running once); the
    returned value is always a string, and inputs with nothing to redact are
    returned unchanged.

    :param text: Arbitrary text that may contain URLs or inline credentials.
    :returns: The text with URLs and inline credentials redacted.
    """
    redacted = _SCRUB_URL_RE.sub(lambda match: _redact_url(match.group(0)), text)
    return _redact_inline_secrets(redacted)


def _as_bool(value: Any) -> bool | None:
    """Interpret a value as a boolean.

    Handles string representations of booleans (commonly produced by YAML
    configs where booleans may be quoted), actual booleans, and falls back
    to Python's normal truthiness for any other value.

    :param value: The value to interpret as a boolean.
    :returns: ``True``/``False`` for recognized values, ``None`` for ``None``,
        and Python's normal truthiness for any other value.
    """
    if value is None:
        return None
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "1", "yes", "on"):
            return True
        if lowered in ("false", "0", "no", "off"):
            return False
    return bool(value)


# Private/reserved IPv4 networks blocked by SSRF protection.
_PRIVATE_V4_NETWORKS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("192.0.0.0/24"),
    ipaddress.ip_network("192.0.2.0/24"),
    ipaddress.ip_network("198.18.0.0/15"),
    ipaddress.ip_network("198.51.100.0/24"),
    ipaddress.ip_network("203.0.113.0/24"),
    ipaddress.ip_network("224.0.0.0/4"),
    ipaddress.ip_network("240.0.0.0/4"),
)

# Private/reserved IPv6 networks blocked by SSRF protection.
_PRIVATE_V6_NETWORKS = (
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("::/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("ff00::/8"),
)


def _is_private_ip(ip_str: str) -> bool:
    """Return True if ``ip_str`` is in a private/reserved IP range.

    Handles both IPv4 and IPv6 addresses. IPv4-mapped IPv6 addresses are
    checked via their embedded IPv4 address. Unparseable inputs return False.
    """
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False

    if isinstance(ip, ipaddress.IPv4Address):
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            return True
        return any(ip in net for net in _PRIVATE_V4_NETWORKS)

    # IPv4-mapped IPv6 addresses (::ffff:x.x.x.x) must be checked via their
    # embedded IPv4 address.  In Python 3.12+ IPv6Address.is_private returns
    # True for the entire ::ffff:0:0/96 range, so checking is_private before
    # extracting the mapped IPv4 would incorrectly block public addresses.
    mapped = ip.ipv4_mapped
    if mapped is not None:
        return _is_private_ip(str(mapped))

    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return True

    return any(ip in net for net in _PRIVATE_V6_NETWORKS)


def _host_matches(host: str, pattern: str) -> bool:
    """Match a hostname against a pattern (case-insensitive).

    Supports ``*`` wildcards (e.g. ``*.example.com``) via :func:`fnmatch.fnmatchcase`.
    """
    return fnmatch.fnmatchcase(host.lower(), pattern.lower())


def _validate_ssrf(url: str, params: dict) -> tuple[list[str] | None, str | None]:
    """Validate a URL against SSRF protections.

    Returns a tuple of (validated_ips, error_message). On success, validated_ips
    is always a non-empty list of resolved public IP addresses (never None) and
    error_message is None. On failure, validated_ips is None and error_message
    describes the failure.

    DNS resolution and private-IP validation always run to prevent SSRF. The
    connection is always pinned to the validated public IPs to prevent DNS
    rebinding. The ``pin_to_validated_ips`` and ``resolve_private_ip`` params are
    deprecated no-ops kept only for backward compatibility: they can no longer
    disable pinning. If either is present and explicitly set to a falsey value, a
    warning is logged (but pinning still applies). Private IPs are always blocked.
    """
    parsed = urllib.parse.urlparse(url)
    host = parsed.hostname
    if host is None:
        return None, f"Invalid URL: no hostname in {url!r}"

    allowed_hosts = params.get("allowed_hosts")
    if isinstance(allowed_hosts, str):
        return None, "allowed_hosts must be a list of hostname patterns, got str"
    if allowed_hosts and not any(_host_matches(host, pattern) for pattern in allowed_hosts):
        return None, f"Host not allowed: {host!r}"

    blocked_hosts = params.get("blocked_hosts")
    if isinstance(blocked_hosts, str):
        return None, "blocked_hosts must be a list of hostname patterns, got str"
    if blocked_hosts and any(_host_matches(host, pattern) for pattern in blocked_hosts):
        return None, f"Host blocked: {host!r}"

    # Warn if a deprecated param explicitly tries to disable pinning. Pinning is
    # always applied regardless; the params are accepted only for compatibility.
    for param_name in ("pin_to_validated_ips", "resolve_private_ip"):
        if param_name in params and _as_bool(params[param_name]) is False:
            logger.warning(
                "Disabling validated-IP pinning via %r is no longer supported; "
                "connections are always pinned to the validated IPs to prevent "
                "DNS rebinding",
                param_name,
            )

    # DNS resolution and private-IP validation always run to prevent SSRF. The
    # connection is always pinned to the validated public IPs (to prevent DNS
    # rebinding).
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return None, f"Could not resolve host: {host!r}"
    public_ips = []
    for info in infos:
        ip = str(info[4][0])
        if _is_private_ip(ip):
            return None, f"SSRF blocked: host {host!r} resolves to private IP {ip!r}"
        public_ips.append(ip)
    # All resolved IPs are public; always pin the connection to them.
    return public_ips, None


class _DefaultTimeout:
    """Sentinel type meaning 'use the socket module's global default timeout'."""


_DEFAULT_TIMEOUT: _DefaultTimeout = _DefaultTimeout()
"""Sentinel meaning 'use the socket module's global default timeout'.

The pinned connection classes below deliberately avoid the private
``socket._GLOBAL_DEFAULT_TIMEOUT`` sentinel (and other private ``http.client``
internals such as ``_create_connection``, ``_tunnel_host``, ``_tunnel`` and
``_context``). Instead they rely solely on the public ``http.client`` and
``socket`` API — :func:`socket.create_connection`,
:meth:`ssl.SSLContext.wrap_socket`, and the public ``HTTPConnection``
attributes ``host``/``port``/``timeout``/``source_address`` — so that SSRF
pinning survives CPython internal refactors across the supported 3.10-3.12
range.
"""


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection that connects to a pre-validated IP address.

    Only the public ``http.client``/``socket`` API is used internally so the
    pinning logic does not depend on CPython private attributes. Proxy
    tunnelling is intentionally unsupported (:meth:`set_tunnel` raises
    :class:`NotImplementedError`).
    """

    def __init__(self, host: str, port: int | None = None, timeout: float | None | _DefaultTimeout = _DEFAULT_TIMEOUT,
                 source_address: tuple[str, int] | None = None, blocksize: int = 8192, *, validated_ips: list[str] | None = None) -> None:
        """Initialize a pinned HTTP connection.

        :param host: Hostname to connect to.
        :param port: Port to connect to, or ``None`` for the default.
        :param timeout: Connection timeout in seconds, or ``None`` for the
            socket module's global default.
        :param source_address: Source address to bind to, or ``None``.
        :param blocksize: Buffer size for file reads in bytes.
        :param validated_ips: Pre-validated IP addresses to pin the connection to, or ``None``.
        """
        self._validated_ips = validated_ips
        if timeout is _DEFAULT_TIMEOUT:
            super().__init__(host, port, source_address=source_address, blocksize=blocksize)
        else:
            super().__init__(host, port, cast(float | None, timeout), source_address, blocksize=blocksize)
        self._source_address = source_address

    def connect(self) -> None:
        """Connect to a validated IP instead of re-resolving the hostname."""
        sys.audit("http.client.connect", self, self.host, self.port)
        connect_hosts = self._validated_ips or [self.host]
        last_err: OSError | None = None
        for connect_host in connect_hosts:
            try:
                self.sock = socket.create_connection(
                    (connect_host, self.port), self.timeout, self._source_address
                )
                break
            except OSError as e:
                last_err = e
        if self.sock is None:
            raise last_err if last_err is not None else OSError("connection failed")
        try:
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError as e:
            if e.errno != errno.ENOPROTOOPT:
                raise
        # Defense in depth: re-validate the actually-connected peer IP so a DNS
        # rebind that slipped past validation cannot connect to a private IP.
        # Only reject a private/reserved peer that was not already explicitly
        # validated (validated IPs are public in production).
        peer = self.sock.getpeername()
        peer_ip = str(peer[0]).split("%", 1)[0]
        if _is_private_ip(peer_ip) and peer_ip not in (self._validated_ips or []):
            self.sock.close()
            raise ConnectionError(f"SSRF blocked: connected peer IP {peer_ip!r} is private and was not validated")

    def set_tunnel(self, *args: Any, **kwargs: Any) -> None:
        """Reject proxy tunnelling for the pinned SSRF connection.

        Proxy tunnelling is not supported because implementing it would require
        reaching into private ``http.client`` internals (``_tunnel_host`` and
        ``_tunnel``), which these classes deliberately avoid to keep SSRF
        pinning robust across CPython internal refactors.
        """
        raise NotImplementedError(
            "Proxy tunnelling is not supported by the pinned SSRF connection classes"
        )


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection that connects to a pre-validated IP address.

    Only the public ``http.client``/``socket``/``ssl`` API is used internally
    so the pinning logic does not depend on CPython private attributes. Proxy
    tunnelling is intentionally unsupported (:meth:`set_tunnel` raises
    :class:`NotImplementedError`).
    """

    def __init__(self, host: str, port: int | None = None,
                 timeout: float | None | _DefaultTimeout = _DEFAULT_TIMEOUT, source_address: tuple[str, int] | None = None,
                 blocksize: int = 8192, *, context: ssl.SSLContext | None = None, validated_ips: list[str] | None = None) -> None:
        """Initialize a pinned HTTPS connection.

        :param host: Hostname to connect to.
        :param port: Port to connect to, or ``None`` for the default.
        :param timeout: Connection timeout in seconds, or ``None`` for the
            socket module's global default.
        :param source_address: Source address to bind to, or ``None``.
        :param blocksize: Buffer size for file reads in bytes.
        :param context: SSL context to use for TLS, or ``None`` for the default.
        :param validated_ips: Pre-validated IP addresses to pin the connection to, or ``None``.
        """
        self._validated_ips = validated_ips
        self.context = context if context is not None else ssl.create_default_context()
        if timeout is _DEFAULT_TIMEOUT:
            super().__init__(host, port, source_address=source_address, blocksize=blocksize, context=self.context)
        else:
            super().__init__(host, port, timeout=cast(float | None, timeout), source_address=source_address, blocksize=blocksize, context=self.context)
        self._source_address = source_address

    def connect(self) -> None:
        """Connect to a validated IP and do TLS with the original hostname."""
        sys.audit("http.client.connect", self, self.host, self.port)
        connect_hosts = self._validated_ips or [self.host]
        last_err: OSError | None = None
        for connect_host in connect_hosts:
            try:
                self.sock = socket.create_connection(
                    (connect_host, self.port), self.timeout, self._source_address
                )
                break
            except OSError as e:
                last_err = e
        if self.sock is None:
            raise last_err if last_err is not None else OSError("connection failed")
        try:
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError as e:
            if e.errno != errno.ENOPROTOOPT:
                raise
        # Defense in depth: re-validate the raw socket peer IP before wrapping
        # it in TLS so a DNS rebind cannot connect to a private IP. Only reject
        # a private/reserved peer that was not already explicitly validated
        # (validated IPs are public in production).
        peer = self.sock.getpeername()
        peer_ip = str(peer[0]).split("%", 1)[0]
        if _is_private_ip(peer_ip) and peer_ip not in (self._validated_ips or []):
            self.sock.close()
            raise ConnectionError(f"SSRF blocked: connected peer IP {peer_ip!r} is private and was not validated")
        # SNI and certificate validation use the original hostname (no proxy tunnel).
        self.sock = self.context.wrap_socket(self.sock, server_hostname=self.host)

    def set_tunnel(self, *args: Any, **kwargs: Any) -> None:
        """Reject proxy tunnelling for the pinned SSRF connection.

        Proxy tunnelling is not supported because implementing it would require
        reaching into private ``http.client`` internals (``_tunnel_host`` and
        ``_tunnel``), which these classes deliberately avoid to keep SSRF
        pinning robust across CPython internal refactors.
        """
        raise NotImplementedError(
            "Proxy tunnelling is not supported by the pinned SSRF connection classes"
        )


class _PinnedHTTPHandler(urllib.request.HTTPHandler):
    """HTTPHandler that pins connections to a pre-validated IP address."""

    def http_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        """Open an HTTP connection pinned to the validated IPs from ``req``.

        :param req: The request to open a connection for.
        :returns: The opened HTTP response, or falls back to the default
            ``http_open`` behavior when no validated IPs are present.
        :rtype: http.client.HTTPResponse
        """
        validated_ips = getattr(req, "_validated_ips", None)
        if validated_ips:
            return self.do_open(
                lambda host, timeout=None, **kwargs: _PinnedHTTPConnection(
                    host, timeout=timeout, validated_ips=validated_ips, **kwargs
                ),
                req,
            )
        return super().http_open(req)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    """HTTPSHandler that pins connections to a pre-validated IP address."""

    def __init__(self, debuglevel: int | None = None, context: ssl.SSLContext | None = None,
                 check_hostname: bool | None = None) -> None:
        """Initialize the handler, keeping a public copy of the SSL context.

        ``urllib.request.HTTPSHandler`` stores its context in a private
        ``_context`` attribute, so we build the context ourselves, keep a
        public ``self.context`` reference to it, and hand the very same
        object to the parent. This keeps the public copy and the context used
        for TLS identical (including any ``check_hostname`` override) without
        reaching into private ``urllib.request`` internals.

        :param debuglevel: Debug level for HTTP client output.
        :param context: SSL context to use, or ``None`` for a default one.
        :param check_hostname: Override the context's hostname-checking flag.
        """
        if context is None:
            context = ssl.create_default_context()
        if check_hostname is not None:
            context.check_hostname = check_hostname
        self.context = context
        super().__init__(debuglevel, context)

    def https_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        """Open an HTTPS connection pinned to the validated IPs from ``req``.

        :param req: The request to open a connection for.
        :returns: The opened HTTPS response, or falls back to the default
            ``https_open`` behavior when no validated IPs are present.
        :rtype: http.client.HTTPResponse
        """
        validated_ips = getattr(req, "_validated_ips", None)
        if validated_ips:
            return self.do_open(
                lambda host, timeout=None, **kwargs: _PinnedHTTPSConnection(
                    host, timeout=timeout, validated_ips=validated_ips, **kwargs
                ),
                req,
                context=self.context,
            )
        return super().https_open(req)


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """HTTP redirect handler that prevents automatic redirect following."""

    def redirect_request(self, req: urllib.request.Request, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        """Prevent automatic redirect following by always returning None.

        :param req: The original request being redirected.
        :param fp: File-like object for the response body.
        :param code: HTTP status code that triggered the redirect.
        :param msg: HTTP status message.
        :param headers: Response headers.
        :param newurl: URL the request would be redirected to.
        :returns: Always ``None`` to suppress automatic redirect handling.
        """
        return  # Don't follow redirects automatically


_HTTP_OPENER = urllib.request.build_opener(
    NoRedirectHandler(),
    _PinnedHTTPHandler(),
    _PinnedHTTPSHandler(),
)
_MAX_REDIRECTS = 5
_SENSITIVE_HEADERS = {"authorization", "cookie", "proxy-authorization"}


def _is_sensitive_header(name: str) -> bool:
    """Return True if a header name indicates it may carry credentials.

    A header is considered sensitive when its lowercase name is one of the
    well-known credential headers in ``_SENSITIVE_HEADERS`` or when it
    contains a credential-related keyword such as ``auth``, ``token``,
    ``key``, ``secret``, ``credential``, or ``password`` as a whole word.

    Keyword matching uses word boundaries so that a keyword appearing only as
    a substring of a larger word (e.g. ``key`` in ``monkey`` or ``keyless``)
    does not flag a header as sensitive. Hyphens and other non-word characters
    act as boundaries, so ``x-api-key`` is still flagged.

    :param name: Header name to inspect.
    :returns: ``True`` if the header may carry credentials, else ``False``.
    """
    return name.lower() in _SENSITIVE_HEADERS or matches_credential_key(name, whole_word=True)


def format_template(template: str, variables: dict[str, Any]) -> str:
    """Format a template string with variable substitution.

    Attribute/item access (``{obj.attr}``, ``{mapping[key]}``) and other
    non-identifier fields are rejected before substitution so a template cannot
    read secrets or object internals out of the variable mapping.

    :param template: Template string with ``{key}`` placeholders.
    :param variables: Mapping of keys to substitution values.
    :returns: Formatted string.
    :raises ValueError: If substitution fails (missing key, bad format, etc.).
    """
    try:
        validate_template_fields(template)
        return template.format(**variables)
    except (KeyError, IndexError, ValueError) as e:
        raise ValueError(f"Template substitution failed for: {template!r}: {e}") from e


def build_template_variables(context: TickContext) -> dict[str, Any]:
    """Build the template variable namespace for a tick context.

    Produces the base ``{target}``, ``{target_dir}``, and ``{workspace_dir}``
    variables, then flattens ``context.target_config`` keys into the namespace
    for direct template access (e.g. ``{test_cmd}``). The ``target_config`` key
    itself and any secret-bearing keys are excluded as defense-in-depth
    (alongside the template grammar validation in :func:`format_template` that
    rejects attribute/item access), so secrets never reach the prompt namespace.

    The sensitive-key filtering is centralized here so the protection is
    consistent across every path that flattens ``target_config`` keys into
    template variables, rather than being applied only in a single handler.

    :param context: Tick context carrying the target and per-target config.
    :returns: Mapping of template keys to substitution values.
    """
    variables: dict[str, Any] = {
        "target": context.target,
        "target_dir": str(context.target_dir),
        "workspace_dir": str(context.workspace_dir),
    }
    flatten_target_config(variables, context.target_config)
    return variables


def resolved_command(action: ActionSpec, context: TickContext) -> str:
    """Resolve an action's command/prompt/url/callable for logging.

    Produces a human-readable string describing what the action will do, with
    ``{target}``, ``{target_dir}``, and ``{workspace_dir}`` template variables
    (plus flattened ``target_config`` keys) substituted. Substitution failures
    fall back to the raw template so logging never raises.

    :param action: Action specification.
    :param context: Tick context for template substitution.
    :returns: Resolved command string (empty for unknown action types).
    """
    params = action.params
    variables = build_template_variables(context)

    def _subst(template: str) -> str:
        """Substitute template variables, returning the raw template on failure.

        :param template: Template string to substitute.
        :returns: Substituted string, or the original template if substitution fails.
        """
        try:
            return format_template(template, variables)
        except ValueError:
            return template

    if action.type == ActionType.COMMAND:
        return _subst(params.get("command", ""))
    if action.type == ActionType.SUBPROCESS:
        script = _subst(params.get("script", ""))
        args = [str(a) for a in params.get("args", [])]
        return shlex.join([script] + args)
    if action.type == ActionType.HTTP_REQUEST:
        return _redact_url(_subst(params.get("url", "")))
    if action.type == ActionType.CUSTOM:
        return params.get("callable", "")
    if action.type == ActionType.QUEUE_AGENT:
        agent = params.get("agent", "")
        prompt = params.get("prompt", "") or params.get("prompt_template", "")
        resolved_prompt = _subst(prompt)
        return resolved_prompt or agent
    return ""


def _reap_after_timeout(
    proc: subprocess.Popen,
    cmd_args: list[str],
    timeout: float | None,
) -> None:
    """Reap the child after a timeout and re-raise ``TimeoutExpired``.

    After the process group (POSIX) or process tree (Windows) has been killed,
    collect whatever output the child produced, then re-raise a
    :class:`subprocess.TimeoutExpired` carrying that partial output. If the
    child still refuses to exit, kill it directly and reap it one final time.

    :param proc: The child process that timed out.
    :param cmd_args: The command and its arguments (no shell).
    :param timeout: The timeout in seconds that expired.
    :raises subprocess.TimeoutExpired: Always — this helper never returns.
    """
    try:
        stdout, stderr = proc.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        stdout, stderr = proc.communicate()
    assert timeout is not None
    raise subprocess.TimeoutExpired(cmd=cmd_args, timeout=timeout, output=stdout, stderr=stderr)


def _timeout_partial_output(exc: subprocess.TimeoutExpired) -> tuple[str, str]:
    """Extract partial stdout/stderr from a TimeoutExpired exception as str.

    The values carried on the exception may be bytes or str depending on how
    the child was spawned; normalize both to str (decoding bytes with utf-8 and
    errors='replace') and fall back to empty strings for None.
    """
    def _coerce(value: Any) -> str:
        """Normalize a partial-output value into a str.

        Decode bytes as UTF-8 (errors='replace'), map ``None`` to an empty
        string, and return the value unchanged when it is already a str.

        :param value: The value to normalize (bytes, str, or None).
        :type value: Any
        :returns: The value normalized to a str.
        :rtype: str
        """
        if value is None:
            return ""
        if isinstance(value, bytes):
            return value.decode("utf-8", errors="replace")
        return value
    return _coerce(exc.stdout), _coerce(exc.stderr)


def run_with_timeout(
    cmd_args: list[str],
    *,
    cwd: str,
    timeout: float | None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a command with a timeout, killing the whole process group on timeout.

    The child is started in its own session/process group so that, on timeout,
    we can kill the direct child *and* any grandchildren it spawned (shell
    pipelines like ``foo && bar``, build/test tools that fork, test runners
    with workers) instead of orphaning them. On Windows the child is started
    in a new process group and killed via ``taskkill /T`` (tree kill).

    The child is spawned with :meth:`subprocess.Popen` so the pid is always
    available (unlike the ``.pid`` attribute on ``TimeoutExpired``, which does
    not exist on Python 3.12) for killing the process group/tree.

    :param cmd_args: The command and its arguments (no shell).
    :param cwd: Working directory for the child process.
    :param timeout: Timeout in seconds, or ``None`` for no timeout.
    :param env: Environment mapping, or ``None`` to inherit the parent's.
    :returns: The completed process on normal completion.
    :raises subprocess.TimeoutExpired: If the command times out, after the
        whole process group has been killed.
    """
    if sys.platform == "win32":
        creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        proc = subprocess.Popen(  # nosec B603 - arg list, no shell injection
            cmd_args,
            shell=False,
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            creationflags=creationflags,
        )
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                subprocess.run(  # nosec B603 - taskkill arg list, no shell
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    capture_output=True,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError):
                pass
            _reap_after_timeout(proc, cmd_args, timeout)
        return subprocess.CompletedProcess(cmd_args, proc.returncode, stdout, stderr)

    proc = subprocess.Popen(  # nosec B603 - arg list, no shell injection
        cmd_args,
        shell=False,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        _reap_after_timeout(proc, cmd_args, timeout)
    return subprocess.CompletedProcess(cmd_args, proc.returncode, stdout, stderr)


class ActionHandler:
    """Base class / interface for action handlers."""

    def _validate_cwd(self, cwd: str, workspace_dir: Path) -> ActionResult | None:
        """Validate that cwd is inside workspace_dir.

        Relative cwd paths are resolved against workspace_dir; absolute cwd
        paths are resolved as-is.

        :param cwd: The working directory path to validate.
        :param workspace_dir: The workspace root directory.
        :returns: An error ActionResult if cwd escapes the workspace, else None.
        """
        cwd_path = Path(cwd)
        if not cwd_path.is_absolute():
            cwd_path = workspace_dir / cwd_path
        cwd_path = cwd_path.resolve()
        workspace_resolved = workspace_dir.resolve()
        if not cwd_path.is_relative_to(workspace_resolved):
            return ActionResult(
                success=False,
                stderr=f"cwd escapes workspace directory: {cwd}",
            )
        return None

    def _resolve_cwd(self, cwd: str, workspace_dir: Path) -> Path:
        """Resolve a cwd string into an absolute, fully-resolved Path.

        An absolute ``cwd`` is resolved as-is; a relative ``cwd`` is resolved
        against ``workspace_dir``. The result is always absolute and symlink-free
        so that the directory used for execution (``mkdir`` and
        ``run_with_timeout``) is exactly the directory that ``_validate_cwd``
        checks, regardless of the process's current working directory.

        :param cwd: The working directory path to resolve.
        :param workspace_dir: The workspace root directory.
        :returns: The absolute, resolved working directory path.
        """
        cwd_path = Path(cwd)
        if not cwd_path.is_absolute():
            cwd_path = workspace_dir / cwd_path
        return cwd_path.resolve()

    def _validate_script(self, script: str, workspace_dir: Path) -> ActionResult | None:
        """Validate that an explicit script path stays inside workspace_dir.

        Bare command names (no path separator) are resolved via PATH and are
        therefore allowed through unchanged. Only explicit paths are checked:
        an absolute path is resolved as-is, while a relative path containing a
        separator is resolved against workspace_dir.

        :param script: The script path or command name to validate.
        :param workspace_dir: The workspace root directory.
        :returns: An error ActionResult if the script escapes the workspace,
            else None.
        """
        if not script:
            return None
        if not (Path(script).is_absolute() or os.sep in script or "/" in script):
            return None
        script_path = Path(script)
        if not script_path.is_absolute():
            script_path = workspace_dir / script_path
        script_path = script_path.resolve()
        workspace_resolved = workspace_dir.resolve()
        if not script_path.is_relative_to(workspace_resolved):
            return ActionResult(
                success=False,
                stderr=f"script escapes workspace directory: {script}",
            )
        return None

    def execute(self, action: ActionSpec, context: TickContext) -> ActionResult:
        """Execute the action.

        :param action: Action specification with parameters.
        :param context: Tick context with target, workspace, and config.
        :returns: Result of the action execution.
        :raises NotImplementedError: Always — subclasses must implement.
        """
        raise NotImplementedError

    def check_complete(self, action: ActionSpec, context: TickContext) -> bool:
        """Check if a previously dispatched action has completed.

        :param action: Action specification.
        :param context: Tick context.
        :returns: True if the action is complete.
        :raises NotImplementedError: Always — subclasses must implement.
        """
        raise NotImplementedError


class CommandActionHandler(ActionHandler):
    """Runs a shell command."""

    def execute(self, action: ActionSpec, context: TickContext) -> ActionResult:
        """Execute a shell command.

        :param action: Action spec with ``command`` and optional ``cwd`` params.
        :param context: Tick context for template substitution and working directory.
        :returns: Result with stdout, stderr, and exit code.
        """
        command_str = resolved_command(action, context)

        if context.dry_run:
            return ActionResult(success=True, dry_run=True, command=command_str)

        cmd = action.params.get("command", "")
        cwd = action.params.get("cwd", str(context.target_dir))

        # Substitute template variables
        # cmd is executed via an argument list (no shell) so variables must be shell-quoted
        cmd_variables = {
            "target": shlex.quote(context.target),
            "target_dir": shlex.quote(str(context.target_dir)),
            "workspace_dir": shlex.quote(str(context.workspace_dir)),
        }
        # cwd is used as a filesystem path so variables must NOT be quoted
        cwd_variables = {
            "target": context.target,
            "target_dir": str(context.target_dir),
            "workspace_dir": str(context.workspace_dir),
        }
        try:
            cmd = format_template(cmd, cmd_variables)
            cwd = format_template(cwd, cwd_variables)
        except ValueError as e:
            return ActionResult(success=False, stderr=str(e), command=command_str)

        cwd_path = self._resolve_cwd(cwd, context.workspace_dir)
        result = self._validate_cwd(str(cwd_path), context.workspace_dir)
        if result is not None:
            result.command = command_str
            return result

        timeout = action.timeout_seconds or 300  # Default to 5 minutes

        cwd_path.mkdir(parents=True, exist_ok=True)

        try:
            cmd_args = shlex.split(cmd)
        except ValueError as e:
            return ActionResult(success=False, stderr=f"Invalid command: {e}", command=command_str)

        try:
            proc = run_with_timeout(
                cmd_args,
                cwd=str(cwd_path),
                timeout=timeout,
                env={**os.environ, **context.env},
            )
            return ActionResult(
                success=proc.returncode == 0,
                stdout=proc.stdout,
                stderr=proc.stderr,
                exit_code=proc.returncode,
                command=command_str,
            )
        except subprocess.TimeoutExpired as exc:
            partial_stdout, partial_stderr = _timeout_partial_output(exc)
            return ActionResult(
                success=False,
                timed_out=True,
                exit_code=-1,
                stdout=partial_stdout,
                stderr=partial_stderr or f"Command timed out after {timeout}s",
                command=command_str,
            )


class SubprocessActionHandler(ActionHandler):
    """Runs a Python script as a subprocess."""

    def execute(self, action: ActionSpec, context: TickContext) -> ActionResult:
        """Execute a Python script as a subprocess.

        :param action: Action spec with ``script``, ``args``, and optional ``cwd`` params.
        :param context: Tick context for working directory and environment.
        :returns: Result with stdout, stderr, and exit code.
        """
        command_str = resolved_command(action, context)

        if context.dry_run:
            return ActionResult(success=True, dry_run=True, command=command_str)

        script = action.params.get("script", "")
        args = action.params.get("args", [])
        cwd = action.params.get("cwd", str(context.target_dir))

        cwd_variables = {
            "target": context.target,
            "target_dir": str(context.target_dir),
            "workspace_dir": str(context.workspace_dir),
        }
        try:
            cwd = format_template(cwd, cwd_variables)
        except ValueError as e:
            return ActionResult(success=False, stderr=str(e), command=command_str)

        cwd_path = self._resolve_cwd(cwd, context.workspace_dir)
        result = self._validate_cwd(str(cwd_path), context.workspace_dir)
        if result is not None:
            result.command = command_str
            return result

        result = self._validate_script(script, context.workspace_dir)
        if result is not None:
            result.command = command_str
            return result

        timeout = action.timeout_seconds or 300  # Default to 5 minutes

        if script.endswith(".py"):
            cmd = [sys.executable, script] + list(args)
        else:
            cmd = [script] + list(args)

        cwd_path.mkdir(parents=True, exist_ok=True)

        try:
            proc = run_with_timeout(
                cmd,
                cwd=str(cwd_path),
                timeout=timeout,
                env={**os.environ, **context.env},
            )
            return ActionResult(
                success=proc.returncode == 0,
                stdout=proc.stdout,
                stderr=proc.stderr,
                exit_code=proc.returncode,
                command=command_str,
            )
        except subprocess.TimeoutExpired as exc:
            partial_stdout, partial_stderr = _timeout_partial_output(exc)
            return ActionResult(
                success=False,
                timed_out=True,
                exit_code=-1,
                stdout=partial_stdout,
                stderr=partial_stderr or f"Subprocess timed out after {timeout}s",
                command=command_str,
            )


class CustomActionHandler(ActionHandler):
    """Calls a user-provided Python callable."""

    def execute(self, action: ActionSpec, context: TickContext) -> ActionResult:
        """Execute a custom Python callable.

        :param action: Action spec with ``callable`` dotted path and params.
        :param context: Tick context passed to the callable.
        :returns: Result adapted from the callable's return value.
        """
        callable_path = action.params.get("callable", "")

        if context.dry_run:
            return ActionResult(success=True, dry_run=True, command=callable_path)

        func = resolve_custom_callable(callable_path)

        result = func(action, context)

        if isinstance(result, ActionResult):
            if not result.command:
                result.command = callable_path
            return result
        elif isinstance(result, tuple):
            success, output = result
            return ActionResult(success=success, stdout=str(output), command=callable_path)
        elif isinstance(result, bool):
            return ActionResult(success=result, command=callable_path)
        elif isinstance(result, dict):
            result_dict: dict[str, Any] = result
            return ActionResult(
                success=result_dict.get("success", True),
                stdout=str(result_dict.get("output", "")),
                data=result_dict,
                command=callable_path,
            )
        else:
            return ActionResult(success=True, stdout=str(result), command=callable_path)


class HttpRequestActionHandler(ActionHandler):
    """Makes HTTP requests using urllib from the stdlib."""

    def execute(self, action: ActionSpec, context: TickContext) -> ActionResult:
        """Execute an HTTP request.

        :param action: Action spec with ``url``, ``method``, ``headers``, ``body``,
            and auth params. SSRF protection is controlled by the optional
            ``allowed_hosts`` and ``blocked_hosts`` params. The connection is
            always pinned to the validated public IPs to prevent DNS rebinding;
            ``pin_to_validated_ips`` (and its deprecated alias
            ``resolve_private_ip``) are accepted only for backward compatibility
            and can no longer disable pinning.
        :param context: Tick context for auth token resolution from env.
        :returns: Result with response body, status code, and request metadata.
        """
        command_str = resolved_command(action, context)

        if context.dry_run:
            return ActionResult(success=True, dry_run=True, command=command_str)

        params = action.params
        url = params.get("url", "")
        method = params.get("method", "GET").upper()
        headers = dict(params.get("headers", {}))
        body = params.get("body")
        timeout = action.timeout_seconds or 30  # Default to 30 seconds

        # Resolve auth token: direct value, then env var, then context env
        auth_token = params.get("auth_token")
        if not auth_token:
            auth_token_env = params.get("auth_token_env")
            if auth_token_env:
                auth_token = context.env.get(auth_token_env) or os.environ.get(auth_token_env)
        if auth_token:
            headers["Authorization"] = f"token {auth_token}"

        # Build request data
        data = body.encode("utf-8") if body else None

        # Restrict URL schemes to http/https only to prevent file:// or custom scheme access
        parsed_url = urllib.parse.urlparse(url)
        if parsed_url.scheme not in ("http", "https"):
            return ActionResult(
                success=False,
                exit_code=-1,
                stderr=f"Unsupported URL scheme: {parsed_url.scheme!r}",
                command=command_str,
            )

        current_url = url
        for _ in range(_MAX_REDIRECTS + 1):
            # Restrict URL schemes to http/https only for every hop
            parsed_url = urllib.parse.urlparse(current_url)
            if parsed_url.scheme not in ("http", "https"):
                return ActionResult(
                    success=False,
                    exit_code=-1,
                    stderr=f"Unsupported URL scheme: {parsed_url.scheme!r}",
                    command=command_str,
                )

            # Validate SSRF for the current URL
            validated_ips, ssrf_error = _validate_ssrf(current_url, params)
            if ssrf_error is not None:
                return ActionResult(
                    success=False,
                    exit_code=-1,
                    stderr=ssrf_error,
                    command=command_str,
                )

            req = urllib.request.Request(current_url, data=data, method=method, headers=headers)
            req._validated_ips = validated_ips  # type: ignore[attr-defined]

            try:
                with _HTTP_OPENER.open(req, timeout=timeout) as resp:  # nosec B310 - URL scheme is validated to http/https only just above
                    status = resp.status
                    body_bytes = resp.read()
                    body_str = body_bytes.decode("utf-8", errors="replace")
                    success = 200 <= status < 300
                    return ActionResult(
                        success=success,
                        stdout=body_str,
                        exit_code=status,
                        data={"status_code": status, "url": _redact_url(current_url), "method": method},
                        command=command_str,
                    )
            except urllib.error.HTTPError as e:
                if 300 <= e.code < 400:
                    # Redirect - validate and follow manually
                    resp_headers: Any = e.headers or {}
                    location = resp_headers.get("Location")
                    if not location:
                        return ActionResult(
                            success=False,
                            exit_code=e.code,
                            stderr=f"HTTP {e.code}: Redirect without Location header",
                            command=command_str,
                        )
                    original_url = current_url
                    current_url = urllib.parse.urljoin(current_url, location)
                    # Don't forward auth headers to a different host
                    redirect_parsed = urllib.parse.urlparse(current_url)
                    original_parsed = urllib.parse.urlparse(original_url)
                    original_scheme = urllib.parse.urlparse(original_url).scheme
                    redirect_scheme = urllib.parse.urlparse(current_url).scheme
                    if original_scheme == "https" and redirect_scheme == "http":
                        return ActionResult(
                            success=False,
                            exit_code=e.code,
                            stderr=f"Refusing HTTPS->HTTP downgrade redirect to {_redact_url(current_url)}",
                            command=command_str,
                        )
                    if redirect_parsed.netloc != original_parsed.netloc:
                        headers = {
                            k: v for k, v in headers.items()
                            if not _is_sensitive_header(k)
                        }
                    # Match urllib's default redirect behavior for method/body
                    if e.code in (301, 302, 303) and method == "POST":
                        method = "GET"
                        data = None
                    elif e.code in (307, 308) and method == "POST":
                        # urllib does not follow 307/308 redirects for POST
                        body_str = ""
                        try:
                            body_str = e.read().decode("utf-8", errors="replace")
                        except (OSError, UnicodeDecodeError):
                            pass
                        return ActionResult(
                            success=False,
                            stdout=body_str,
                            stderr=f"HTTP {e.code}: {e.reason}",
                            exit_code=e.code,
                            data={"status_code": e.code, "url": _redact_url(original_url), "method": method},
                            command=command_str,
                        )
                    continue
                body_str = ""
                try:
                    body_str = e.read().decode("utf-8", errors="replace")
                except (OSError, UnicodeDecodeError):
                    pass
                return ActionResult(
                    success=False,
                    stdout=body_str,
                    stderr=f"HTTP {e.code}: {e.reason}",
                    exit_code=e.code,
                    data={"status_code": e.code, "url": _redact_url(current_url), "method": method},
                    command=command_str,
                )
            except urllib.error.URLError as e:
                if isinstance(e.reason, socket.timeout):
                    return ActionResult(
                        success=False,
                        timed_out=True,
                        exit_code=-1,
                        stderr=f"Request timed out after {timeout}s",
                        command=command_str,
                    )
                return ActionResult(
                    success=False,
                    exit_code=-1,
                    stderr=str(e.reason),
                    command=command_str,
                )

        return ActionResult(
            success=False,
            exit_code=-1,
            stderr=f"Too many redirects (max {_MAX_REDIRECTS})",
            command=command_str,
        )


# ─── Registry ───────────────────────────────────────────────────────────────


def _build_default_handlers() -> dict[ActionType, ActionHandler]:
    """Build a fresh mapping of default action handlers."""
    return {
        ActionType.COMMAND: CommandActionHandler(),
        ActionType.SUBPROCESS: SubprocessActionHandler(),
        ActionType.CUSTOM: CustomActionHandler(),
        ActionType.HTTP_REQUEST: HttpRequestActionHandler(),
    }


_HANDLERS: dict[ActionType, ActionHandler] = _build_default_handlers()


def register_handler(action_type: ActionType, handler: ActionHandler) -> None:
    """Register a custom action handler.

    .. warning::
        This mutates **process-global** state: the module-level ``_HANDLERS``
        dict is shared across every :class:`~cronpypeline.pipeline.Pipeline`
        instance (and therefore across tests running in the same process).
        Prefer configuring a per-pipeline handler via
        ``PipelineConfig.action_handler`` (stored on the Pipeline instance),
        which does not leak across pipelines.

    Because built-in action types (COMMAND, SUBPROCESS, CUSTOM, HTTP_REQUEST)
    resolve through the module-global ``_HANDLERS``, registering a handler for
    one of these types overrides the built-in for every Pipeline that has not
    explicitly configured that action type per-instance.

    :param action_type: The action type to register the handler for.
    :param handler: The handler instance to register.
    """
    _HANDLERS[action_type] = handler


def get_default_handlers() -> dict[ActionType, ActionHandler]:
    """Return a fresh dict of the built-in default action handlers.

    Each Pipeline gets its own copy of this mapping so that configuring a
    per-pipeline handler never clobbers the handler used by other Pipeline
    instances.
    """
    return _build_default_handlers()


def execute_action(
    action: ActionSpec,
    context: TickContext,
    handlers: dict[ActionType, ActionHandler] | None = None,
) -> ActionResult:
    """Execute an action using the appropriate handler.

    The handler registry is selected from the explicit ``handlers`` argument
    and ``context.handlers`` mutually exclusively: if ``handlers`` is provided
    (even an empty dict), it is used and ``context.handlers`` is completely
    ignored; otherwise ``context.handlers`` is used. Within whichever registry
    is selected, a missing action type falls back to the module-global
    ``_HANDLERS`` (which supplies the built-in action types and any
    :func:`register_handler` overrides). This means a Pipeline uses only its
    explicitly-configured per-instance handlers, while built-in action types
    (COMMAND, SUBPROCESS, CUSTOM, HTTP_REQUEST) resolve through ``_HANDLERS``
    — so ``register_handler`` still overrides built-ins for any Pipeline that
    has not explicitly configured that action type.

    :param action: Action specification to execute.
    :param context: Tick context for the action.
    :param handlers: Optional explicit handler registry override.
    :returns: Result of the action execution.
    :raises ValueError: If no handler is registered for the action type.
    """
    registry = handlers if handlers is not None else context.handlers
    handler = registry.get(action.type) if registry else None
    if handler is None:
        handler = _HANDLERS.get(action.type)
    if handler is None:
        raise ValueError(f"No handler registered for action type: {action.type}")
    return handler.execute(action, context)
