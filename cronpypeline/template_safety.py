"""Template safety helpers for ``str.format``-based substitution.

``str.format`` allows attribute access (``{obj.attr}``) and item access
(``{mapping[key]}``), which would let a template read secrets out of a
variable mapping or arbitrary object internals. These helpers restrict
substitution to simple ``{name}`` identifier fields only.
"""

import re
import string
from typing import Any

# Canonical lowercase credential fragments used for substring matching. These
# are the single source of truth for the "what looks like a secret" policy and
# are shared by actions.py (via matches_credential_key(whole_word=True) for
# header matching; CREDENTIAL_WORDS is applied internally by that helper) and
# webui/app.py (via matches_credential_key for config-key redaction).
#
# NOTE: substring matching is deliberately over-broad, not whole-word. This
# over-matches benign keys (e.g. "tokenizer" and "authentication" are flagged
# because they contain "token" / "auth_"), which is an accepted, fail-closed
# trade-off: a false positive merely drops a harmless key from the template
# namespace, whereas a false negative could leak a real secret. Keeping the
# matcher a simple substring check errs on the side of caution and should not
# be "fixed" to whole-word matching.
CREDENTIAL_SUBSTRINGS = (
    "token",
    "secret",
    "password",
    "passwd",
    "credential",
    "api_key",
    "apikey",
    "access_key",
    "private_key",
    "_auth",
    "auth_",
)

# Backward-compatible alias for the substring fragments, retained so any
# external references to the historical private name keep working.
_SENSITIVE_SUBSTRINGS = CREDENTIAL_SUBSTRINGS

# Canonical lowercase credential keywords used for whole-word matching (e.g.
# HTTP header names such as ``x-api-key``). Unlike CREDENTIAL_SUBSTRINGS, these
# are matched on word boundaries so a keyword appearing only as a substring of
# a larger word (e.g. ``key`` inside ``monkey``) is not flagged.
CREDENTIAL_WORDS = ("auth", "token", "key", "secret", "credential", "password")


def iter_template_fields(template: str) -> list[str]:
    """Return the field names referenced by a ``str.format`` template.

    ``str.format`` also substitutes nested replacement fields inside a format
    spec (e.g. ``{x:{y.w}}`` performs ``y.w`` attribute access), so this recurses
    into the ``format_spec`` element of each parsed tuple to surface those fields
    too.
    """
    fields: list[str] = []
    for _, field, format_spec, _ in string.Formatter().parse(template):
        if field is not None:
            fields.append(field)
        if format_spec:
            fields.extend(iter_template_fields(format_spec))
    return fields


def validate_template_fields(template: str) -> list[str]:
    """Validate that a template only uses simple ``{name}`` substitution.

    Rejects attribute access (``.``), item access (``[``/``]``), and any other
    non-identifier field name by raising :class:`ValueError`.
    Returns the list of validated field names.

    :raises ValueError: if a field uses attribute/item access or is not a valid
        identifier/template syntax.
    """
    try:
        fields = iter_template_fields(template)
    except ValueError as e:
        raise ValueError(f"Unsupported/invalid template field: {e}") from e
    for field in fields:
        if "." in field or "[" in field or "]" in field or not field.isidentifier():
            raise ValueError(f"Unsupported/invalid template field: {field!r}")
    return fields


def matches_credential_key(name: str, *, whole_word: bool = False, exact_auth: bool = False) -> bool:
    """Return True if ``name`` looks like a credential/secret key.

    Case-insensitive. Two documented matching modes are supported:

    * **Substring mode** (``whole_word=False``, the default): the lowercased
      name is sensitive if it is exactly ``"auth"`` and ``exact_auth`` is True,
      or if any fragment in :data:`CREDENTIAL_SUBSTRINGS` appears as a
      substring. This over-matches benign keys (e.g. "tokenizer",
      "authentication") as a fail-closed trade-off.

    * **Whole-word mode** (``whole_word=True``): the lowercased name is
      sensitive if any keyword in :data:`CREDENTIAL_WORDS` appears as a whole
      word, matched with ``\\b`` word boundaries. This is intended for HTTP
      header names, where ``key`` in ``monkey`` should not be flagged.

    :param name: Key or header name to inspect.
    :param whole_word: When True, use word-boundary matching against
        :data:`CREDENTIAL_WORDS`; when False, use substring matching against
        :data:`CREDENTIAL_SUBSTRINGS`.
    :param exact_auth: In substring mode only, treat a bare ``"auth"`` name as
        sensitive. (``is_sensitive_key`` passes ``exact_auth=True``; the webui
        passes ``exact_auth=False`` so the plain key ``"auth"`` is kept.)
    :returns: ``True`` if the name likely carries a secret, else ``False``.
    """
    lowered = name.lower()
    if whole_word:
        return any(
            re.search(r"\b" + re.escape(keyword) + r"\b", lowered)
            for keyword in CREDENTIAL_WORDS
        )
    if lowered == "auth" and exact_auth:
        return True
    return any(sub in lowered for sub in CREDENTIAL_SUBSTRINGS)


def is_sensitive_key(name: str) -> bool:
    """Return True if a config key name likely carries a secret.

    Case-insensitive. Matching is deliberately substring-based (not whole-word),
    so it intentionally over-matches benign keys such as "tokenizer" or
    "authentication". This is a fail-closed trade-off: a false positive only
    drops a harmless key from the template namespace, while a false negative
    could leak a real secret. The simplicity of the substring check is kept on
    purpose and should not be "fixed" to whole-word matching.
    """
    return matches_credential_key(name, exact_auth=True)


def _is_scrubbable_key(name: str) -> bool:
    """Return True if a nested mapping key should be dropped when scrubbing.

    Uses the union of both credential-matching modes so that both
    underscore-style keys (``api_key`` -> substring match) and hyphenated HTTP
    header names (``X-Api-Key`` -> whole-word match on ``key``) are caught.
    Whole-word matching alone keeps benign keys such as ``monkey`` or
    ``keychain`` from being flagged, so the union is fail-closed without
    over-dropping harmless keys like ``Accept`` or ``user_name``.

    :param name: Mapping key name to inspect.
    :returns: True if the key likely carries a secret.
    """
    return is_sensitive_key(name) or matches_credential_key(name, whole_word=True)


def scrub_secrets_deep(value: Any) -> Any:
    """Recursively remove sensitive keys from dicts and lists.

    Returns a new structure in which any dict key flagged by
    :func:`_is_scrubbable_key` (a fail-closed union of the substring and
    whole-word credential policies, so both ``api_key`` and ``X-Api-Key`` are
    caught) is dropped, and every surviving value is scrubbed recursively.
    Lists are preserved but each item is scrubbed in turn. Non-container values
    are returned unchanged, so the helper never mutates its input.

    :param value: The value to scrub (a dict, list, or any scalar).
    :returns: A scrubbed copy with sensitive keys removed recursively.
    """
    if isinstance(value, dict):
        return {
            k: scrub_secrets_deep(v)
            for k, v in value.items()
            if not _is_scrubbable_key(str(k))
        }
    if isinstance(value, list):
        return [scrub_secrets_deep(item) for item in value]
    return value


def flatten_target_config(ctx: dict[str, Any], target_config: dict[str, Any] | None) -> dict[str, Any]:
    """Flatten ``target_config`` keys into ``ctx``, excluding sensitive keys.

    Iterates ``target_config`` (treated as empty when ``None``), skipping the
    literal ``"target_config"`` key and any key for which
    :func:`is_sensitive_key` returns True (so secrets never reach marker
    filenames, directories, or logs). Non-scalar (dict/list) surviving values
    are recursively scrubbed via :func:`scrub_secrets_deep` before being
    flattened, so nested credentials under a benign-named key never reach the
    template namespace. Only non-conflicting keys are set: ``ctx[k] = v`` is
    performed only when ``k`` is not already present in ``ctx``, preserving any
    pre-existing base variables.

    :param ctx: Base context dict to flatten into (mutated in place).
    :param target_config: Per-target configuration dict, or ``None``.
    :returns: The ``ctx`` dict, for convenience.
    """
    for k, v in (target_config or {}).items():
        if k == "target_config" or is_sensitive_key(str(k)):
            continue
        if isinstance(v, (dict, list)):
            v = scrub_secrets_deep(v)
        if k not in ctx:
            ctx[k] = v
    return ctx
