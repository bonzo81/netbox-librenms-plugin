"""Device filtering and retrieval from LibreNMS."""

import logging
from typing import List, NamedTuple

from django.core.cache import cache

from ..librenms_api import LibreNMSAPI, LibreNMSUnreachable
from ..librenms_ids import coerce_librenms_id
from .cache import (
    fetch_time,
    get_import_search_cache_key,
    read_has_expired,
    read_lifetime_left,
    search_entry_lock,
    store_device_rows,
)

logger = logging.getLogger(__name__)


class DeviceListRead(NamedTuple):
    """The rows of one device search, and the LibreNMS read that the rows come from."""

    devices: List[dict]
    from_cache: bool
    fetched_at: float
    # The cache timeout of the read; the rows and the search metadata expire at fetched_at + timeout.
    timeout: int


def _rows_with_device_id(devices) -> List[dict]:
    """Return the rows that name a LibreNMS device, each with an int ID; the dialog and the import read no other row."""
    rows = []
    for row in devices:
        if isinstance(row, dict) and (device_id := coerce_librenms_id(row.get("device_id"))) is not None:
            # A text ID such as " 42 " or "+42" names device 42; the table URLs and the readers take an int.
            rows.append(row if row["device_id"] == device_id else {**row, "device_id": device_id})
    return rows


def _safe_disabled(device: dict) -> int:
    """
    Return 1 if the device is disabled, 0 otherwise.

    Handles None, booleans, numeric strings, and common truthy/falsy tokens
    (e.g. "true"/"yes"/"on" → 1, "false"/"no"/"off" → 0) without raising.
    """
    val = device.get("disabled", 0)
    if isinstance(val, bool):
        return int(val)
    if isinstance(val, str):
        normalized = val.strip().lower()
        if normalized in ("1", "true", "yes", "on"):
            return 1
        if normalized in ("0", "false", "no", "off", ""):
            return 0
    try:
        int_val = int(val)
        return 1 if int_val else 0
    except (TypeError, ValueError):
        return 0


def get_device_count_for_filters(
    api: LibreNMSAPI,
    filters: dict,
    clear_cache: bool = False,
    show_disabled: bool = True,
) -> int:
    """
    Get count of LibreNMS devices matching filters.

    This is a lightweight function to determine device count for background job
    decision making. Uses the same caching as get_librenms_devices_for_import().

    Args:
        api: LibreNMS API client instance
        filters: Filter dict with location, type, os, hostname, sysname keys
        clear_cache: Whether to force cache refresh
        show_disabled: Whether to include disabled devices

    Returns:
        int: Count of devices matching filters
    """
    devices = get_librenms_devices_for_import(api, filters=filters, force_refresh=clear_cache)

    # Filter out disabled devices if requested. LibreNMS's "disabled" field (1=disabled,
    # 0=enabled) reflects manual device disablement; "status" reflects SNMP reachability.
    # show_disabled controls the former: hidden when disabled==1, shown regardless of status.
    if not show_disabled:
        devices = [d for d in devices if _safe_disabled(d) != 1]

    return len(devices)


def get_librenms_devices_for_import(
    api: LibreNMSAPI = None,
    filters: dict = None,
    server_key: str = None,
    *,
    force_refresh: bool = False,
    return_cache_status: bool = False,
) -> List[dict] | tuple[List[dict], bool]:
    """
    Retrieve LibreNMS devices based on filters.

    Args:
        api: LibreNMSAPI instance (if not provided, creates one with server_key)
        filters: Dict containing filter parameters:
            - location: LibreNMS location/site filter
            - type: Device type filter
            - os: Operating system filter
            - hostname: Hostname filter (partial match)
            - sysname: System name filter (partial match)
            - status: Device status filter (1=up, 0=down)
            - disabled: Include disabled devices (0=active only, 1=all)
        server_key: Key for specific server configuration (used if api not provided)
        force_refresh: When True, bypass the cache and fetch fresh data
        return_cache_status: When True, returns (devices, from_cache) tuple

    Returns:
        List of device dictionaries from LibreNMS, or tuple of (devices, from_cache)
        if return_cache_status is True. from_cache=True means data was loaded from
        existing cache; from_cache=False means data was just fetched from LibreNMS.
    """
    if api is None:
        api = LibreNMSAPI(server_key=server_key)
    read = read_librenms_devices_for_import(api, filters, force_refresh=force_refresh)
    return (read.devices, read.from_cache) if return_cache_status else read.devices


def split_device_filters(filters: dict | None) -> tuple[dict, dict]:  # noqa: C901
    """
    Return ``(api_filters, client_filters)`` of the import search *filters*.

    LibreNMS applies the one API filter, the plugin applies the client filters.
    """
    # Build LibreNMS API filters using the type/query format
    # LibreNMS API v0 expects ?type=X&query=Y format, not direct parameters
    # NOTE: API only supports ONE type/query pair, so we'll use the most
    # specific filter for the API and apply others client-side
    api_filters = {}
    client_filters = {}  # Filters to apply after fetching from API

    if filters:
        # Check for status filter first - it has special handling
        if filters.get("status") is not None:
            # Normalize to int: form fields send strings ("1"/"0"), API may send ints
            try:
                status_val = int(filters["status"])
            except (ValueError, TypeError):
                status_val = None
            # Status filter uses special types that don't need query param
            if status_val == 1:
                api_filters["type"] = "up"
            elif status_val == 0:
                api_filters["type"] = "down"

            # Save ALL other filters for client-side filtering when status is used
            if filters.get("location"):
                client_filters["location"] = filters["location"]
            if filters.get("type"):
                client_filters["type"] = filters["type"]
            if filters.get("os"):
                client_filters["os"] = filters["os"]
            if filters.get("hostname"):
                client_filters["hostname"] = filters["hostname"]
            if filters.get("sysname"):
                client_filters["sysname"] = filters["sysname"]
            if filters.get("hardware"):
                client_filters["hardware"] = filters["hardware"]
        else:
            # Priority order for type/query filters: location > type > os > hostname > sysname
            # Note: When sysname is combined with other filters, it's applied client-side for partial matching
            # When sysname is alone, it uses API exact match (type=sysName)
            # Note: hardware is always applied client-side for partial matching
            # Use first available for API, save others for client-side filtering
            if filters.get("location"):
                api_filters["type"] = "location_id"
                api_filters["query"] = filters["location"]
                # Save remaining filters for client-side
                if filters.get("type"):
                    client_filters["type"] = filters["type"]
                if filters.get("os"):
                    client_filters["os"] = filters["os"]
                if filters.get("hostname"):
                    client_filters["hostname"] = filters["hostname"]
                if filters.get("sysname"):
                    client_filters["sysname"] = filters["sysname"]
                if filters.get("hardware"):
                    client_filters["hardware"] = filters["hardware"]
            elif filters.get("type"):
                api_filters["type"] = "type"
                api_filters["query"] = filters["type"]
                # Save remaining filters for client-side
                if filters.get("os"):
                    client_filters["os"] = filters["os"]
                if filters.get("hostname"):
                    client_filters["hostname"] = filters["hostname"]
                if filters.get("sysname"):
                    client_filters["sysname"] = filters["sysname"]
                if filters.get("hardware"):
                    client_filters["hardware"] = filters["hardware"]
            elif filters.get("os"):
                api_filters["type"] = "os"
                api_filters["query"] = filters["os"]
                # Save remaining filters for client-side
                if filters.get("hostname"):
                    client_filters["hostname"] = filters["hostname"]
                if filters.get("sysname"):
                    client_filters["sysname"] = filters["sysname"]
                if filters.get("hardware"):
                    client_filters["hardware"] = filters["hardware"]
            elif filters.get("hostname"):
                api_filters["type"] = "hostname"
                api_filters["query"] = filters["hostname"]
                # Save sysname and hardware for client-side
                if filters.get("sysname"):
                    client_filters["sysname"] = filters["sysname"]
                if filters.get("hardware"):
                    client_filters["hardware"] = filters["hardware"]
            elif filters.get("sysname"):
                # sysname-only filter: Use API exact match (type=sysName&query=<value>)
                # This is safe - returns empty if no exact match found
                api_filters["type"] = "sysName"
                api_filters["query"] = filters["sysname"]
                # Save hardware for client-side
                if filters.get("hardware"):
                    client_filters["hardware"] = filters["hardware"]
            elif filters.get("hardware"):
                # hardware-only filter: apply client-side for partial matching
                client_filters["hardware"] = filters["hardware"]

        # Note: disabled filter isn't directly supported by LibreNMS API
        # We'll filter client-side if needed
    return api_filters, client_filters


def read_librenms_devices_for_import(api: LibreNMSAPI, filters: dict | None, *, force_refresh: bool) -> DeviceListRead:
    """
    Return the rows of *filters*, and when LibreNMS returned them.

    A cached list keeps the time of its LibreNMS read, so a countdown of its rows starts at that read.
    """
    try:
        api_filters, client_filters = split_device_filters(filters)

        # Use caching to avoid repeated API calls
        # Include both API and client filters in cache key (deterministic, cross-process stable).
        # Use api.server_key (always resolved) rather than the raw server_key arg (may differ).
        cache_key = get_import_search_cache_key(api.server_key, api_filters, client_filters)

        # The cache is an optimization here. A backend outage must degrade to a miss, never
        # to an empty device list that reads as "no devices match your filter".
        if force_refresh:
            try:
                cache.delete(cache_key)
            except Exception:
                logger.warning("Import device cache delete failed; fetching fresh", exc_info=True)
        else:
            try:
                cached_result = cache.get(cache_key)
            except Exception:
                logger.warning("Import device cache read failed; fetching fresh", exc_info=True)
                cached_result = None
            # Redis can keep the list after the lifetime of its read.
            if cached_result is not None and not read_has_expired(
                cached_result["fetched_at"], cached_result["timeout"]
            ):
                devices = cached_result["devices"]
                fetched_at, timeout = cached_result["fetched_at"], cached_result["timeout"]
                # The dialog and the import never read a row older than a list that a search shows.
                store_device_rows(devices, fetched_at, api.server_key, timeout, replace_only=True)
                return DeviceListRead(devices, True, fetched_at, timeout)

        # A read gets the time that it was sent, so it never counts as later than an invalidation that it overlaps.
        fetched_at = fetch_time()
        success, devices = api.list_devices(api_filters if api_filters else None)

        if not success:
            # LibreNMS answers a search that matches nothing with 200 and an empty list, so a
            # failure here is never "no devices matched". Caching it as [] hid a live outage.
            raise LibreNMSUnreachable(str(devices) or "LibreNMS did not answer")
        devices = _rows_with_device_id(devices)

        # Each row that LibreNMS returned is the newest read of its device, also a row that a client filter drops.
        store_device_rows(devices, fetched_at, api.server_key, api.cache_timeout)

        # Apply client-side filters if any
        if client_filters:
            devices = _apply_client_filters(devices, client_filters)

        # Cache using configured timeout (default 300s)
        # No need to deepcopy - Django's cache backend handles serialization
        try:
            # A list of a later read stays, so the cached list and its search metadata describe one read.
            with search_entry_lock(cache_key):
                published = cache.get(cache_key)
                # The list lives only for the rest of the lifetime of its read, as its rows do.
                remaining = read_lifetime_left(fetched_at, api.cache_timeout)
                if remaining > 0 and (published is None or published["fetched_at"] <= fetched_at):
                    cache.set(
                        cache_key,
                        {"devices": devices, "fetched_at": fetched_at, "timeout": api.cache_timeout},
                        timeout=remaining,
                    )
        except Exception:
            logger.warning("Import device cache write failed; returning uncached devices", exc_info=True)

        return DeviceListRead(devices, False, fetched_at, api.cache_timeout)

    except LibreNMSUnreachable:
        raise
    except Exception:
        logger.exception("Error retrieving LibreNMS devices for import")
        raise


def _apply_client_filters(devices: List[dict], filters: dict) -> List[dict]:
    """
    Apply client-side filters to device list.

    Args:
        devices: List of device dicts from LibreNMS
        filters: Dict of filters to apply (location, type, os, hostname, sysname)

    Returns:
        Filtered list of devices
    """
    filtered = devices

    if filters.get("location"):
        location_id = str(filters["location"])
        filtered = [d for d in filtered if str(d.get("location_id", "")) == location_id]

    if filters.get("type"):
        device_type = filters["type"].lower()
        filtered = [d for d in filtered if (d.get("type") or "").lower() == device_type]

    if filters.get("os"):
        os_filter = filters["os"].lower()
        filtered = [d for d in filtered if os_filter in (d.get("os") or "").lower()]

    if filters.get("hostname"):
        hostname_filter = filters["hostname"].lower()
        filtered = [d for d in filtered if hostname_filter in (d.get("hostname") or "").lower()]

    if filters.get("sysname"):
        sysname_filter = filters["sysname"].lower()
        filtered = [d for d in filtered if sysname_filter in (d.get("sysName") or "").lower()]

    if filters.get("hardware"):
        hardware_filter = filters["hardware"].lower()
        filtered = [d for d in filtered if hardware_filter in (d.get("hardware") or "").lower()]

    return filtered
