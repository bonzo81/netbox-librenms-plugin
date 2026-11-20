"""Cache key generation and management for device import operations."""

import hashlib
import json
import logging
import math
from collections.abc import Mapping
from contextlib import nullcontext
from datetime import datetime, timezone

from django.core.cache import cache
from django.db import DatabaseError, connection, transaction
from redis.exceptions import RedisError

from ..librenms_ids import coerce_librenms_id, row_identity_matches

logger = logging.getLogger(__name__)

# The time that the plugin read a LibreNMS device row; the shared raw row of a device only moves to a later read.
DEVICE_ROW_FETCHED_AT = "_fetched_at"
# Seconds that a store of shared raw rows holds its lock, and waits for it.
DEVICE_ROW_LOCK_TIMEOUT = 30
DEVICE_ROW_LOCK_WAIT = 10


def _build_filter_hash(filters: dict) -> str:
    """
    Build a stable, collision-free hash from a filter dict.

    Removes None values (preserves valid falsy values like 0 and False),
    sorts by key, and returns the first 16 hex characters of the SHA-256
    digest of the JSON-serialized result.

    Args:
        filters (dict): The filter values to hash.

    Returns:
        str: The first 16 hexadecimal characters of the stable SHA-256 digest.
    """
    return hashlib.sha256(
        json.dumps({k: v for k, v in filters.items() if v is not None}, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()[:16]


def get_location_choices_cache_key(server_key: str) -> str:
    """Return the cache key for LibreNMS location choices for a given server."""
    return f"librenms_locations_choices:{server_key}"


def get_cache_index_key(server_key: str) -> str:
    """Return the cached-search index key for a LibreNMS server."""
    return f"librenms_cache_index_{server_key}"


def get_cache_metadata_key(
    server_key: str, filters: dict, vc_enabled: bool, use_sysname: bool = True, strip_domain: bool = False
) -> str:
    """
    Generate a consistent cache metadata key from filter parameters.

    Args:
        server_key: LibreNMS server identifier
        filters: Filter dictionary
        vc_enabled: Whether VC detection is enabled
        use_sysname: Whether sysName is preferred over hostname for device naming
        strip_domain: Whether domain suffix is stripped from device names

    Returns:
        str: Consistent cache key for metadata
    """
    # Sort filter items to ensure consistent key generation; use "is not None" to preserve
    # valid falsy values like 0 and False (filtering only None/missing entries).
    # Use JSON serialization for a stable, collision-free hash (avoids issues with
    # values containing "=" or "_" that could collide with the key separators).
    filter_hash = _build_filter_hash(filters)
    return f"librenms_filter_cache_metadata_{server_key}_{filter_hash}_{vc_enabled}_sysname={use_sysname}_strip={strip_domain}"


def _is_valid_cached_search_metadata(metadata, server_key: str) -> bool:
    """Return whether metadata contains the complete state needed for a cached-search link."""
    if not isinstance(metadata, dict) or metadata.get("server_key") != server_key:
        return False

    cache_timeout = metadata.get("cache_timeout")
    device_count = metadata.get("device_count")
    return (
        bool(metadata.get("cached_at"))
        and isinstance(cache_timeout, (int, float))
        and not isinstance(cache_timeout, bool)
        and cache_timeout > 0
        and isinstance(metadata.get("filters"), dict)
        and isinstance(metadata.get("vc_enabled"), bool)
        and isinstance(metadata.get("use_sysname"), bool)
        and isinstance(metadata.get("strip_domain"), bool)
        and isinstance(device_count, int)
        and not isinstance(device_count, bool)
        and device_count > 0
    )


def search_metadata_read_time(metadata: dict) -> datetime:
    """Return the list read time that *metadata* records."""
    return datetime.fromisoformat(metadata["cached_at"])


def get_active_cached_searches(server_key: str, serial_rules) -> list[dict]:
    """
    Retrieve all active cached searches for a server and enrich with display-friendly values.

    Enriches raw filter IDs with human-readable names by looking up location names
    from cached choices and converting type codes to display names.

    Args:
        server_key: LibreNMS server identifier
        serial_rules: The SerialRules that a search must have read its stacks under to be listed.

    Returns:
        List of dicts containing cache metadata with enriched display_filters
    """
    from datetime import datetime, timezone

    cache_index_key = get_cache_index_key(server_key)
    cache_index = cache.get(cache_index_key, [])

    active_searches = []
    valid_cache_keys = []

    # Get location and type choices for enriching display
    location_choices = {}
    type_choices = {
        "": "All Types",
        "network": "Network",
        "server": "Server",
        "storage": "Storage",
        "wireless": "Wireless",
        "firewall": "Firewall",
        "power": "Power",
        "appliance": "Appliance",
        "printer": "Printer",
        "loadbalancer": "Load Balancer",
        "other": "Other",
    }

    # Get cached location choices for enrichment; scoped by server_key so labels
    # from different LibreNMS servers don't bleed into each other's filter summaries.
    location_cache_key = get_location_choices_cache_key(server_key)
    cached_locations = cache.get(location_cache_key)
    if cached_locations:
        location_choices = dict(cached_locations)

    for cache_key in cache_index:
        metadata = cache.get(cache_key)
        if _is_valid_cached_search_metadata(metadata, server_key):
            metadata = metadata.copy()
            # Cache still exists, calculate time remaining
            cache_timeout = metadata["cache_timeout"]
            now = datetime.now(timezone.utc)
            cached_at = search_metadata_read_time(metadata)
            age_seconds = (now - cached_at).total_seconds()
            remaining_seconds = max(0, cache_timeout - age_seconds)

            if remaining_seconds > 0:
                # The index keeps a search of other serial rules: a rebuild under the current rules reuses its key.
                valid_cache_keys.append(cache_key)
                # A search of other serial rules would detect its stacks again, so it is not listed.
                if not search_metadata_is_current(metadata, serial_rules):
                    continue
                # Add remaining time and cache key
                metadata["remaining_seconds"] = int(remaining_seconds)
                metadata["cache_key"] = cache_key
                # Store numeric sort key so the final sort is unambiguous
                metadata["cached_at_ts"] = cached_at.timestamp()

                # Enrich filters with human-readable display values
                display_filters = metadata["filters"].copy()
                # Convert location ID to location name
                if "location" in display_filters and display_filters["location"] in location_choices:
                    display_filters["location"] = location_choices[display_filters["location"]]
                # Convert type code to display name
                if "type" in display_filters and display_filters["type"] in type_choices:
                    display_filters["type"] = type_choices[display_filters["type"]]
                metadata["display_filters"] = display_filters

                active_searches.append(metadata)

    # Clean up index if any keys have expired
    if len(valid_cache_keys) < len(cache_index):
        cache.set(cache_index_key, valid_cache_keys, timeout=3600)

    # Sort by most recent first
    active_searches.sort(key=lambda x: x.get("cached_at_ts", 0.0), reverse=True)

    return active_searches


def get_active_cached_searches_for_servers(servers: Mapping[str, str], serial_rules) -> list[dict]:
    """Return active cached searches from configured servers without merging namespaces."""
    active_searches = []
    for server_key, display_name in servers.items():
        for search in get_active_cached_searches(server_key, serial_rules):
            active_searches.append(
                {
                    **search,
                    "server_key": server_key,
                    "server_display_name": display_name,
                }
            )
    active_searches.sort(key=lambda search: search.get("cached_at_ts", 0.0), reverse=True)
    return active_searches


def serial_rules_version(serial_rules=None, *, reader="a cached search") -> str | None:
    """
    Return the serial rule version that the cached stack detection keys on; None *serial_rules* reads the rules.

    Return None when NetBox cannot read the rules; the read runs in a savepoint, so the caller's transaction continues.
    """
    from netbox_librenms_plugin.serial_identity import SerialRules

    rules = serial_rules or SerialRules.load()
    try:
        with transaction.atomic() if connection.in_atomic_block else nullcontext():
            return rules.digest[:16]
    except DatabaseError:
        logger.exception("NetBox could not read the serial rules for %s", reader)
        return None


def search_metadata_is_current(metadata, serial_rules=None) -> bool:
    """Return whether cached search *metadata* exists for the serial rules that its cached stack detection keys on."""
    version = serial_rules_version(serial_rules)
    return (
        version is not None
        and isinstance(metadata, dict)
        and metadata.get("serial_rules") == version
        and not read_has_expired(search_metadata_read_time(metadata).timestamp(), metadata["cache_timeout"])
    )


def get_import_device_cache_key(device_id: int | str, server_key: str) -> str | None:
    """
    Generate cache key for raw LibreNMS device data.

    This key is used to cache raw device data (without validation metadata)
    to avoid redundant API calls when users interact with dropdowns during
    the import workflow.

    Args:
        device_id: LibreNMS device ID, as an int or its text; every form of one ID gives one key.
        server_key: LibreNMS server identifier for multi-server setups. Required.

    Returns:
        str | None: Cache key for the device data; None when *device_id* is not a LibreNMS device ID.

    Example:
        >>> get_import_device_cache_key(123, "production")
        'import_device_data_production_123'
    """
    parsed = coerce_librenms_id(device_id)
    return None if parsed is None else f"import_device_data_{server_key}_{parsed}"


def forget_device_row(device_id, server_key: str) -> None:
    """Delete the shared raw row of *device_id*; a value that is not a LibreNMS device ID has no row."""
    if key := get_import_device_cache_key(device_id, server_key):
        cache.delete(key)


def get_chassis_inventory_cache_key(device_id: int | str, server_key: str) -> str:
    """Return the cache key of the chassis-class inventory that the DeviceType fallback reads for a device."""
    return f"librenms_chassis_inventory_{server_key}_{device_id}"


def get_import_search_cache_key(server_key: str, api_filters: dict, client_filters: dict) -> str:
    """
    Generate a deterministic cache key for a LibreNMS device search result.

    The key encodes the server, API-side filters, and client-side filters so
    that different filter combinations produce distinct cache entries.

    Args:
        server_key: Resolved LibreNMS server key (use ``api.server_key``).
        api_filters: Filters forwarded to the LibreNMS API.
        client_filters: Filters applied client-side after the API response.

    Returns:
        str: Cache key for the import search result.
    """
    return (
        f"librenms_devices_import_{server_key}_{_build_filter_hash(api_filters)}_{_build_filter_hash(client_filters)}"
    )


def fetch_time() -> float:
    """Return the time of a LibreNMS read, to store with the rows of that read."""
    return datetime.now(timezone.utc).timestamp()


def read_lifetime_left(fetched_at: float, timeout) -> float:
    """Return the seconds left of a LibreNMS read sent at *fetched_at* that lives *timeout* seconds."""
    return timeout - (fetch_time() - fetched_at)


def read_has_expired(fetched_at: float, timeout) -> bool:
    """Return whether the lifetime of a LibreNMS read sent at *fetched_at* has passed; Redis can keep its entry longer."""
    return read_lifetime_left(fetched_at, timeout) <= 0


def device_row(payload: dict, fetched_at: float) -> dict:
    """Return a LibreNMS device *payload* that names its device as a raw row: an int device ID and its read time."""
    return {**payload, "device_id": coerce_librenms_id(payload["device_id"]), DEVICE_ROW_FETCHED_AT: fetched_at}


def get_filter_job_rows_cache_key(job_pk: int) -> str:
    """Return the cache key of the raw rows that the device filter job *job_pk* found."""
    return f"librenms_filter_job_rows_{job_pk}"


def store_filter_job_rows(job_pk: int, rows, chassis_models: dict, fetched_at: float, timeout) -> bool:
    """
    Store the raw *rows* that the filter job *job_pk* found in a LibreNMS list read at *fetched_at*.

    *chassis_models* maps each device ID to the chassis model texts that the job read for its DeviceType match.
    The entry lives for the rest of the lifetime of that read, so a read whose lifetime has elapsed stores nothing.
    The results page validates each row again, so the entry holds no validation.
    Return whether the entry is stored.
    """
    stored = [device_row({k: v for k, v in row.items() if k != "_validation"}, fetched_at) for row in rows]
    entry = {"devices": stored, "chassis_models": chassis_models, "fetched_at": fetched_at, "timeout": timeout}
    # The copy of a large result can use up the rest of the lifetime, so the lifetime is read after it.
    remaining = read_lifetime_left(fetched_at, timeout)
    if remaining <= 0:
        return False
    cache.set(get_filter_job_rows_cache_key(job_pk), entry, timeout=remaining)
    return True


def filter_job_rows(job_pk: int) -> dict | None:
    """
    Return the entry of the filter job *job_pk*, or None when it has expired.

    The entry holds the raw rows (``devices``), the chassis model texts that the job read (``chassis_models``), and
    the read time (``fetched_at``) and lifetime (``timeout``) of the LibreNMS list read that the job used.
    """
    entry = cache.get(get_filter_job_rows_cache_key(job_pk))
    return None if entry is None or read_has_expired(entry["fetched_at"], entry["timeout"]) else entry


def store_device_rows(rows, fetched_at: float, server_key: str, timeout, *, replace_only: bool = False) -> None:
    """
    Store each row, read at *fetched_at*, as the shared raw row of its device, unless that entry holds a later read.

    The import dialog and the import writer read this entry, so a reopened older search cannot give them an old row.
    A row without a LibreNMS device ID gets no entry; a stored row carries the int device ID.
    A read whose lifetime has elapsed deletes the older rows and keeps the invalidation entries.
    When the store fails, its entries become invalidation entries, so the import reads those rows live and no read
    sent before the failure stores its row again; the caller keeps its rows.
    One Redis lock per server makes the compare and the write of each store one step for all workers.
    With *replace_only*, a row replaces only an older entry: a deleted entry stays deleted, so the import reads it live.
    """
    keyed = {key: row for row in rows if (key := get_import_device_cache_key(row.get("device_id"), server_key))}
    if not keyed:
        return
    try:
        with _device_rows_lock(server_key, DEVICE_ROW_LOCK_WAIT):
            stored = cache.get_many(list(keyed))
            newer = {
                key: device_row(row, fetched_at)
                for key, row in keyed.items()
                if fetched_at >= row_fetched_at(stored.get(key)) and (key in stored or not replace_only)
            }
            # A row lives only for the rest of the lifetime of its read, read after the copy that can use it up.
            remaining = read_lifetime_left(fetched_at, timeout)
            if remaining > 0:
                if newer:
                    # No rounding up: a row holds no lifetime that its reader can check.
                    cache.set_many(newer, timeout=remaining)
            # An elapsed read stores nothing, so an older row must not outlive it; an invalidation entry holds no row.
            elif older := [key for key in newer if isinstance(stored.get(key), dict)]:
                cache.delete_many(older)
    # A lock that is not acquired or not released raises LockError, a RedisError.
    except RedisError:
        logger.warning("Import device row store failed; invalidating the rows of this read", exc_info=True)
        _invalidate_device_rows(list(keyed), server_key, timeout)


def search_entry_lock(cache_key: str):
    """Return the lock that each write of the search entry *cache_key* holds: a device list or its search metadata."""
    return cache.lock(f"{cache_key}_lock", timeout=DEVICE_ROW_LOCK_TIMEOUT, blocking_timeout=DEVICE_ROW_LOCK_WAIT)


def _device_rows_lock(server_key: str, wait: float):
    """Return the lock that each change of the shared raw rows of *server_key* holds."""
    return cache.lock(f"import_device_rows_lock_{server_key}", timeout=DEVICE_ROW_LOCK_TIMEOUT, blocking_timeout=wait)


def _invalidate_device_rows(keys, server_key: str, timeout) -> None:
    """
    Replace each entry of *keys* with the time of this call: it holds no row, and a read sent before it cannot store.

    The entry lives *timeout* seconds, longer than each read that it blocks. A delete would lose that time.
    """
    try:
        # A holder keeps the lock for DEVICE_ROW_LOCK_TIMEOUT seconds at most, so this wait gets the lock.
        with _device_rows_lock(server_key, DEVICE_ROW_LOCK_TIMEOUT):
            cache.set_many(dict.fromkeys(keys, fetch_time()), timeout=math.ceil(timeout))
        return
    except RedisError:
        logger.warning("Import device row invalidation failed; writing it without the lock", exc_info=True)
    try:
        # Without the lock the entry still holds its time, so a store of an older read cannot replace it.
        cache.set_many(dict.fromkeys(keys, fetch_time()), timeout=math.ceil(timeout))
    except RedisError:
        logger.warning("Import device row invalidation failed; deleting the rows", exc_info=True)
        try:
            cache.delete_many(keys)
        except RedisError:
            logger.warning("Import device row drop failed; the cache is unavailable", exc_info=True)


def cached_device_rows(device_ids, server_key: str) -> dict:
    """Return ``{device_id: row}`` of the shared raw rows of *device_ids* that name their device."""
    keys = {key: device_id for device_id in device_ids if (key := get_import_device_cache_key(device_id, server_key))}
    return {keys[key]: row for key, row in cache.get_many(list(keys)).items() if row_identity_matches(row, keys[key])}


def row_fetched_at(row) -> float:
    """Return when the plugin read the stored *row*; an invalidation entry (a float) gives its own time."""
    if isinstance(row, float):
        return row
    if not isinstance(row, dict):
        return float("-inf")
    return row[DEVICE_ROW_FETCHED_AT]
