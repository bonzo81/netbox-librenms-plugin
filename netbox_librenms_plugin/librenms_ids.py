"""Parse LibreNMS identifiers from stored values and API payloads."""

import re

# The text bound of 19 digits keeps int() off an oversized string, whatever CPython's int_max_str_digits is.
_ID_TEXT_SPACE = r"[ \t\r\n\f\v]*"
_ID_TEXT_SIGN = r"\+?"
_ID_TEXT_MAX_DIGITS = 19
_ID_MAX = 2**63 - 1  # The largest PostgreSQL bigint.
# Python and PostgreSQL both read this pattern. It covers every text that librenms_id_text_pattern() can match.
LIBRENMS_ID_TEXT_PATTERN = rf"^{_ID_TEXT_SPACE}{_ID_TEXT_SIGN}[0-9]{{1,{_ID_TEXT_MAX_DIGITS}}}{_ID_TEXT_SPACE}$"
_ASCII_POSITIVE_INTEGER_RE = re.compile(LIBRENMS_ID_TEXT_PATTERN)


def coerce_librenms_id(value) -> int | None:
    """
    Coerce a raw LibreNMS ID value (int or string-digit) to int, or None.

    Accepts only ``int`` and ``str`` — other types (None, dicts, MagicMocks, etc.)
    return None. Booleans are rejected because ``bool`` is a subclass of ``int`` in
    Python, so ``int(True)`` silently becomes ``1`` — a valid-looking device ID. Zero
    and negative values are also rejected since LibreNMS IDs are strictly positive
    integers. A value above the largest PostgreSQL bigint is rejected in both forms.

    Args:
        value: The raw LibreNMS id value to coerce.

    Returns:
        int | None: The positive integer id, or None if it can't be coerced.

    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 < value <= _ID_MAX else None
    if isinstance(value, str):
        if not _ASCII_POSITIVE_INTEGER_RE.fullmatch(value):
            return None
        try:
            coerced = int(value)
        except ValueError:
            return None
        return coerced if 0 < coerced <= _ID_MAX else None
    return None


def librenms_id_text_pattern(*values: int) -> str:
    """Return one SQL regex for the stored text forms of these coerce_librenms_id() results that it also reads."""
    forms = "|".join(f"0{{0,{_ID_TEXT_MAX_DIGITS - len(str(value))}}}{value}" for value in values)
    return rf"^{_ID_TEXT_SPACE}{_ID_TEXT_SIGN}(?:{forms}){_ID_TEXT_SPACE}$"


def normalize_librenms_port_id(value) -> int | None:
    """Normalize a LibreNMS port_id to a positive integer, or None."""
    return coerce_librenms_id(value)


def row_identity_matches(row, device_id) -> bool:
    """
    Decide whether a LibreNMS device payload verifiably describes *device_id*.

    A real LibreNMS device read always returns a dict carrying its own ``device_id``, so
    anything else (a non-dict payload, a missing or contradicting id, an un-coercible
    requested id) fails closed. Shared by the pre-fetched rows, the collision pre-check
    and the live-fetch fallback so a payload that fails this check is neither imported
    nor written into the shared cache.

    Args:
        row: The fetched (or cached) payload to identity-check.
        device_id: The LibreNMS device id the caller asked for.

    Returns:
        bool: True when the payload's own device_id equals the requested id.

    """
    requested_id = coerce_librenms_id(device_id)
    if requested_id is None:
        return False
    row_id = coerce_librenms_id(row.get("device_id")) if isinstance(row, dict) else None
    return row_id == requested_id
