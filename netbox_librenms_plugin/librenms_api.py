import logging
import math
import urllib.parse
from dataclasses import dataclass, replace
from uuid import uuid4

import requests
from django.core.cache import cache
from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from netbox.plugins import get_plugin_config

from netbox_librenms_plugin.constants import (
    LIBRENMS_NO_IPS_MESSAGE,
    LIBRENMS_NO_LINKS_MESSAGES,
    LIBRENMS_NO_SENSORS_MESSAGE,
    LIBRENMS_NO_VRFS_MESSAGE,
    LIBRENMS_PORTS_COLUMNS,
    RELATIONSHIP_KINDS,
)
from netbox_librenms_plugin.inventory_tree import entity_number
from netbox_librenms_plugin.librenms_ids import row_identity_matches
from netbox_librenms_plugin.server_mappings import (
    AmbiguousLibreNMSIdError,
    assign_own,
    can_store_device_mapping,
    copy_persisted_mapping,
    identity_owners,
    lock_librenms_id_assignment,
    persist_mapping,
    read_mapping,
)

# HTTP request timeout constants (in seconds)
DEFAULT_API_TIMEOUT = 10
EXTENDED_API_TIMEOUT = 20  # For endpoints that may take longer (e.g., device listing)
DEFAULT_CACHE_TIMEOUT = 300
SNMP_CREDENTIAL_FIELDS = ("community", "authname", "authpass", "cryptopass")

# Short-lived cache for get_device_info(). The device-info header is fetched on every sync-tab
# render (and again on the post-action redirect), but a device's identity/metadata is stable, so
# a brief cache removes a redundant synchronous LibreNMS round-trip from each render without
# meaningfully staling the displayed values.
DEVICE_INFO_CACHE_TIMEOUT = 60

# LibreNMS answers 404 for a device it does not have; every other fault is a lookup error.
HTTP_NOT_FOUND = 404

logger = logging.getLogger(__name__)


def librenms_id_cache_key(obj, server_key):
    """
    Return the cache key that holds the discovered LibreNMS ID of *obj* on *server_key*.

    Args:
        obj: NetBox object with model metadata and an optional primary key.
        server_key (str): The LibreNMS server key.

    Returns:
        str: The cache key.

    """
    object_id = obj.pk
    if object_id is None:
        object_id = getattr(obj, "_librenms_cache_identity", None)
        if object_id is None:
            object_id = f"unsaved-{uuid4().hex}"
            obj._librenms_cache_identity = object_id
    return f"librenms_device_id_{obj._meta.model_name}_{object_id}_{server_key}"


def bound_librenms_id(obj, server_key):
    """Return the stored LibreNMS ID of *obj*, else its cached value as stored, whatever the identity rule says."""
    librenms_id = read_mapping(obj).own_id(server_key)
    return cache.get(librenms_id_cache_key(obj, server_key)) if librenms_id is None else librenms_id


def stored_librenms_id(obj, server_key):
    """
    Return the stored or cached LibreNMS ID of *obj* on *server_key*, without discovery.

    Args:
        obj: NetBox object with a mapping or a cache identity.
        server_key (str): The LibreNMS server key.

    Returns:
        object: The stored ID, the cached value as stored, or None. A Device or VM gets no cached ID that the
            identity rule refuses, for example one that another object linked later.

    """
    from netbox_librenms_plugin.identity_rule import checked_cached_id

    checked = checked_cached_id(obj, server_key)
    return bound_librenms_id(obj, server_key) if checked is None or checked.allowed else None


def normalized_device_row(row):
    """Return the device *row* without its SNMP secrets and with the name of its location."""
    row = {key: value for key, value in row.items() if key not in SNMP_CREDENTIAL_FIELDS}
    # LibreNMS 26.5.0 and later give the location as an object.
    if isinstance(row.get("location"), dict):
        row["location"] = row["location"].get("location")
    return row


def normalized_pair_key(first_port, second_port):
    """Return one order-independent key for a port pair, or None when it names a single port."""
    from netbox_librenms_plugin.librenms_ids import normalize_librenms_port_id

    first_id = normalize_librenms_port_id(first_port.get("port_id"))
    second_id = normalize_librenms_port_id(second_port.get("port_id"))
    if first_id is None or second_id is None or first_id == second_id:
        return None
    return frozenset((first_id, second_id))


def undirected_adjacency(pair_keys) -> dict[int, list[int]]:
    """
    Expand order-independent port pairs into a symmetric ``port -> [partner, ...]`` map.

    An unclassified stack pair has no direction: LibreNMS reports that two ports are stacked and
    nothing that says which one is the composite. ifStack position does not answer it either, since
    a sub-unit sits on the low side on Junos and a LAG aggregate on either side on SR OS. So both
    ports name the other and neither claims to be the parent.

    Args:
        pair_keys (Iterable[frozenset[int]]): Two-element port-id pairs.

    Returns:
        dict[int, list[int]]: Each port's partners, sorted so two renders cannot disagree.

    """
    adjacency: dict[int, list[int]] = {}
    for pair_key in pair_keys:
        first_id, second_id = sorted(pair_key)
        adjacency.setdefault(first_id, []).append(second_id)
        adjacency.setdefault(second_id, []).append(first_id)
    for partners in adjacency.values():
        partners.sort()
    return adjacency


def _validate_api_url(url):
    """Require a well-formed HTTP or HTTPS URL for the LibreNMS API."""
    if not isinstance(url, str):
        raise ValueError("LibreNMS API URLs must use HTTP or HTTPS and include a host.")
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("LibreNMS API URLs must use HTTP or HTTPS and include a host.")
    try:
        # urlsplit() parses the port only when it is read, so an unusable one would otherwise
        # pass here, be offered in the server picker, and fail when a request is prepared.
        _ = parsed.port
    except ValueError:
        raise ValueError("LibreNMS API URLs must use a valid port.") from None
    if "?" in url or "#" in url:
        raise ValueError("LibreNMS API URLs must not include a query or fragment.")


# It names neither the owner nor the LibreNMS ID: the owner search is unrestricted.
LIBRENMS_ID_OWNED_MESSAGE = "This LibreNMS device is already assigned to another NetBox object."
ANOTHER_DEVICE_ROW = "LibreNMS did not answer with the requested device."


class LibreNMSIDConflictError(ValueError):
    """The LibreNMS device that a lookup found cannot be the looked-up NetBox object."""

    def __init__(self, message, *, conflict=None, named_message=None):
        super().__init__(message)
        # The claim searches unrestricted Device and VirtualMachine rows, so naming the owner
        # would disclose an object the viewer may not see. The plain message stays generic and
        # only a permission-checked caller upgrades it through named_message.
        self.conflict = conflict
        self.named_message = named_message or message


@dataclass(frozen=True)
class LibreNMSLookupError:
    """
    Why a LibreNMS lookup failed, when the object being absent is not the reason.

    ``status_code`` is None when nothing answered at all, so a server that reported a fault
    stays distinguishable from a server that could not be reached.
    """

    message: str
    status_code: int | None = None
    conflict: object | None = None
    named_message: str | None = None


def refused_row_error(obj, checked):
    """Return the error of a row that the rule refuses; an owned ID carries its owner for a permission-checked caller."""
    from netbox_librenms_plugin.identity_rule import Reason

    verdict = checked.verdict
    if verdict is None or verdict.reason is not Reason.IDENTITY_OWNED:
        return LibreNMSIDConflictError(checked.message)
    owners = identity_owners(verdict.server, verdict.device_id, exclude=[(type(obj), obj.pk)])
    if len(owners) != 1:
        return LibreNMSIDConflictError(checked.message)
    [owner] = owners
    label = "VM" if owner._meta.model_name == "virtualmachine" else "device"
    named = f"LibreNMS ID {verdict.device_id} is already assigned to {label} '{owner.name}'"
    return LibreNMSIDConflictError(checked.message, conflict=owner, named_message=named)


def configured_cache_timeout(server_key):
    """Return the cache lifetime configured for one LibreNMS server."""
    servers_config = get_plugin_config("netbox_librenms_plugin", "servers")
    timeout = None
    if isinstance(servers_config, dict):
        server_config = servers_config.get(server_key)
        if isinstance(server_config, dict):
            timeout = server_config.get("cache_timeout")
    if timeout is None:
        timeout = get_plugin_config("netbox_librenms_plugin", "cache_timeout", DEFAULT_CACHE_TIMEOUT)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        return DEFAULT_CACHE_TIMEOUT
    if not math.isfinite(timeout) or timeout <= 0:
        return DEFAULT_CACHE_TIMEOUT
    return max(1, int(timeout))


def build_librenms_api(server_key):
    """
    Build a :class:`LibreNMSAPI` for a server key, tolerating bad keys.

    ``LibreNMSAPI(server_key=...)`` raises ``KeyError`` for an unknown non-default
    key and ``ValueError`` when the URL/token is missing. Views take ``server_key``
    from request POST, where a stale page or tampered request can carry a key that
    no longer exists — returning ``None`` lets the caller surface a user-facing
    error instead of an unhandled 500.

    Args:
        server_key (str): The configured LibreNMS server key to build a client for.

    Returns:
        LibreNMSAPI | None: A client for *server_key*, or None when the key is
            unknown or the server is misconfigured.

    """
    try:
        return LibreNMSAPI(server_key=server_key)
    except (KeyError, ValueError):
        return None


class LibreNMSUnreachable(Exception):
    """
    The LibreNMS server did not answer, so a run that needs it cannot continue.

    Raised by the device fetch itself. LibreNMS answers a search that matches nothing
    with 200 and an empty list, so a failed fetch never means "no devices matched". The
    message carries the reason the API reported, so a caller can show it verbatim.
    """


class _TokenScopedSession(requests.Session):
    """
    Keep ``X-Auth-Token`` on the host the request was addressed to.

    ``requests`` drops only ``Authorization`` when a redirect crosses hosts and forwards every
    other header, so a LibreNMS that redirects elsewhere would hand the API token to whatever
    answered. Redirects still follow, which a reverse proxy in front of LibreNMS may rely on.
    """

    def rebuild_auth(self, prepared_request, response):
        super().rebuild_auth(prepared_request, response)
        # requests already decides this for Authorization: it strips on a host, scheme or port
        # change, allowing only the http:80 -> https:443 upgrade. Reuse that instead of keeping a
        # second, weaker copy of the rule for our own header.
        if self.should_strip_auth(response.request.url, prepared_request.url):
            prepared_request.headers.pop("X-Auth-Token", None)


# Module-level so every call shares one connection pool, and so tests have one seam to patch.
_session = _TokenScopedSession()


def librenms_inventory_rows(inventory: list[dict]) -> list[dict]:
    """
    Return the inventory rows without any field whose name starts with an underscore.

    The plugin marks its own inventory row fields with a leading underscore (for example the row key, the
    transceiver API marker and the LibreNMS port id). LibreNMS reports no such field, so a response cannot set one.
    """
    return [{key: value for key, value in item.items() if not key.startswith("_")} for item in inventory]


class LibreNMSAPI:
    """Client to interact with the LibreNMS API and retrieve interface data for devices."""

    @staticmethod
    def _is_usable_server_config(config):
        """
        Return True only for a server mapping that ``__init__`` can bind.

        A server entry is usable only when it is a dict carrying a non-empty
        ``librenms_url`` and ``api_token``, the same fields ``__init__`` requires
        before it will build a client. Sharing this predicate keeps the server
        picker (``get_available_servers``) and the auto-default fallback from
        offering, or silently selecting, a partially configured entry that would
        immediately raise ``ValueError``.

        Args:
            config (object): The candidate server configuration.

        Returns:
            bool: True if the configuration is a usable server mapping.

        """
        if not isinstance(config, dict) or not config.get("librenms_url") or not config.get("api_token"):
            return False
        try:
            _validate_api_url(config["librenms_url"])
        except (TypeError, ValueError):
            return False
        return True

    def __init__(self, server_key=None):
        """
        Initialize LibreNMS API client with support for multiple servers.

        Args:
            server_key: Key for specific server configuration. If None, uses selected server or default.

        """
        # Track whether the caller explicitly requested a specific server. A key auto-resolved
        # from LibreNMSSettings.selected_server is NOT explicit, so a stale stored key falls back
        # to the first available server rather than hard-failing (issue #110).
        # A blank/whitespace-only string is "no key", not an explicit request: treating "" as
        # explicit would mark the auto-resolved (and possibly stale) selected_server as explicit
        # and defeat that fallback, raising KeyError instead.
        if isinstance(server_key, str):
            server_key = server_key.strip() or None
        elif server_key is not None:
            # A non-string key (e.g. a list/dict from a tampered payload) is not a valid server
            # key and is unhashable — left as-is it would raise TypeError at the `not in
            # servers_config` membership check below. Treat it as unset so it fails cleanly via
            # the same fallback path as a blank string.
            server_key = None
        explicit_server_key = server_key is not None

        # If no server_key is provided, try to get the selected server from settings
        if not server_key:
            try:
                from netbox_librenms_plugin.models import LibreNMSSettings

                settings = LibreNMSSettings.objects.first()
                if settings:
                    server_key = settings.selected_server
            except (ImportError, AttributeError):
                pass

        # Default to 'default' if still no server_key
        server_key = server_key or "default"

        # Get server configuration
        servers_config = get_plugin_config("netbox_librenms_plugin", "servers")

        # If the requested server_key doesn't exist but there are configured servers,
        # only fall back to the first available server when using the auto-default key.
        # If a specific (non-default) server_key was requested but not found, raise
        # immediately to avoid silently using the wrong LibreNMS instance.
        if servers_config and isinstance(servers_config, dict) and server_key not in servers_config:
            # Only fail closed for an *explicitly* requested non-default key (tampered or
            # stale-page input). An auto-resolved/default key falls back instead (issue #110).
            if explicit_server_key and server_key != "default":
                available = list(servers_config.keys())
                raise KeyError(
                    f"Server '{server_key}' not found in LibreNMS plugin configuration. Available servers: {available}"
                )
            # Skip partially configured entries so the auto-default doesn't land on a server
            # missing its url/token (which __init__ would reject below) while a later entry is
            # fully usable.
            first_key = next(
                (k for k, cfg in servers_config.items() if self._is_usable_server_config(cfg)),
                None,
            )
            # #110: a non-empty servers_config with no usable entry must surface a clear error
            # rather than silently falling through to a (possibly stale) legacy single-server
            # config. build_librenms_api() converts this ValueError into a clean None.
            if first_key is None:
                raise ValueError("No valid LibreNMS server configuration entries found.")
            logger.info(
                "Server '%s' not found in config, falling back to '%s'",
                server_key,
                first_key,
            )
            server_key = first_key

        self.server_key = server_key

        if servers_config and isinstance(servers_config, dict) and server_key in servers_config:
            # Multi-server configuration
            config = servers_config[server_key]
            # The fallback above only guards the key-not-found case; a present-but-malformed
            # entry (e.g. {"default": "not-a-dict"}) would otherwise raise an opaque TypeError
            # at the key reads below. Fail with a clear configuration error instead (issue #110).
            if not isinstance(config, dict):
                raise ValueError(
                    f"LibreNMS server '{server_key}' is misconfigured "
                    f"(expected a mapping, got {type(config).__name__})."
                )
            # Read with .get() rather than direct indexing: a dict-shaped but incomplete entry
            # (e.g. {"default": {}}) passes the isinstance check, so config["librenms_url"] would
            # raise an opaque KeyError instead of the ValueError contract callers rely on. The
            # url/token completeness is enforced by the single guard at the end of __init__.
            self.librenms_url = config.get("librenms_url")
            self.api_token = config.get("api_token")
            self.cache_timeout = configured_cache_timeout(server_key)
            self.verify_ssl = config.get("verify_ssl", True)
        else:
            # Fallback to legacy single-server configuration. Legacy mode has only the implicit
            # default server, so a stale/tampered request key (e.g. build_librenms_api("ghost"))
            # must not survive as self.server_key — it would otherwise become the cache/redirect
            # discriminator under an unconfigured value. Normalize to "default".
            self.server_key = "default"
            self.librenms_url = get_plugin_config("netbox_librenms_plugin", "librenms_url")
            self.api_token = get_plugin_config("netbox_librenms_plugin", "api_token")
            self.cache_timeout = configured_cache_timeout(self.server_key)
            self.verify_ssl = get_plugin_config("netbox_librenms_plugin", "verify_ssl", True)

        if not self.librenms_url or not self.api_token:
            raise ValueError(f"LibreNMS URL or API token is not configured for server '{server_key}'.")
        _validate_api_url(self.librenms_url)

        self.headers = {"X-Auth-Token": self.api_token}

    def test_connection(self):
        """
        Test connection to LibreNMS server by calling the /system endpoint.

        Returns:
            dict: System information if successful, error dict if failed

        """
        try:
            response = _session.get(
                f"{self.librenms_url}/api/v0/system",
                headers=self.headers,
                verify=self.verify_ssl,
                timeout=DEFAULT_API_TIMEOUT,
            )

            if response.status_code == 200:
                data = response.json()
                if isinstance(data, dict) and data.get("status") == "ok":
                    system = data.get("system")
                    if isinstance(system, list) and system and isinstance(system[0], dict):
                        return system[0]

            # Handle different HTTP status codes with user-friendly messages
            if response.status_code == 401:
                return {
                    "error": True,
                    "message": "Authentication failed - check API token",
                }
            elif response.status_code == 403:
                return {
                    "error": True,
                    "message": "Access forbidden - check API token permissions",
                }
            elif response.status_code == 404:
                return {
                    "error": True,
                    "message": "API endpoint not found - check LibreNMS URL",
                }
            elif response.status_code >= 500:
                return {
                    "error": True,
                    "message": "LibreNMS server error - check server status",
                }
            else:
                return {
                    "error": True,
                    "message": f"HTTP {response.status_code} - unexpected server response",
                }

        except requests.exceptions.SSLError:
            return {
                "error": True,
                "message": "SSL certificate verification failed - try setting verify_ssl to false",
            }
        except requests.exceptions.ConnectionError:
            return {
                "error": True,
                "message": "Connection failed - check server URL and network connectivity",
            }
        except requests.exceptions.Timeout:
            return {
                "error": True,
                "message": "Connection timeout - server may be slow or unreachable",
            }
        except requests.exceptions.RequestException as e:
            return {"error": True, "message": f"Unexpected error: {e}"}

    @classmethod
    def get_available_servers(cls):
        """
        Get list of available server configurations.

        Returns:
            dict: Dictionary of server keys and their display names

        """
        servers_config = get_plugin_config("netbox_librenms_plugin", "servers")

        if servers_config and isinstance(servers_config, dict):
            # Multi-server configuration
            result = {}
            for key, config in servers_config.items():
                # Only offer servers that __init__ can actually bind: a dict with a non-empty
                # librenms_url and api_token. Mirroring the constructor's validation keeps a
                # malformed (non-mapping) or partially configured entry from appearing selectable
                # and then failing the moment it is chosen.
                if not cls._is_usable_server_config(config):
                    logger.warning(
                        "Skipping unusable LibreNMS server config %r (needs a valid HTTP(S) librenms_url and a non-empty api_token).",
                        key,
                    )
                    continue
                result[key] = config.get("display_name", key)
            return result
        else:
            # Legacy single-server configuration
            legacy_url = get_plugin_config("netbox_librenms_plugin", "librenms_url")
            legacy_token = get_plugin_config("netbox_librenms_plugin", "api_token")
            legacy_config = {"librenms_url": legacy_url, "api_token": legacy_token}
            if cls._is_usable_server_config(legacy_config):
                return {"default": f"Default Server ({legacy_url})"}
            return {}

    def get_stored_librenms_id(self, obj, server_key=None):
        """
        Return the stored or cached LibreNMS ID for an object without discovery.

        This helper is safe for generic NetBox objects such as interfaces,
        where IP/hostname-based discovery would be expensive or incorrect.

        Args:
            obj: NetBox object with a librenms_id custom field or cache identity
            server_key: LibreNMS server key to read the per-server id under; defaults
                to this client's bound ``server_key``. A caller scoped to a specific
                server (e.g. the module verify path, which sets ``_active_server_key``
                but leaves the API bound to the default client) must pass its key so
                the multi-server dict CF is read under the right server rather than the
                client's default.

        Returns:
            int: LibreNMS ID if found in the custom field or cache, None otherwise

        """
        return stored_librenms_id(obj, server_key or self.server_key)

    def get_cached_librenms_ids(self, objs, server_key=None):
        """
        Return the stored or cached LibreNMS ID of each of *objs* on the server, or None.

        No identity rule covers an interface, so one cache read serves all of them; the caller passes only
        interfaces (or their display records) without a stored ID. A Device or VM goes through
        :func:`stored_librenms_id`.
        """
        from dcim.models import Device
        from virtualization.models import VirtualMachine

        server_key = server_key or self.server_key
        objs = list(objs)
        keys = {
            index: librenms_id_cache_key(obj, server_key)
            for index, obj in enumerate(objs)
            if not isinstance(obj, (Device, VirtualMachine))
        }
        cached = cache.get_many(keys.values())
        return [
            cached.get(keys[index]) if index in keys else stored_librenms_id(obj, server_key)
            for index, obj in enumerate(objs)
        ]

    def get_librenms_id(self, obj, *, store, merged=None):
        """
        Resolve the LibreNMS device ID of a Device or VM: the stored one, the cached one, or a discovered one.

        Args:
            obj: Device or VirtualMachine.
            store (bool): Whether a discovered ID is stored on *obj*, or cached for an object that stores
                no mapping. Pass True only when the user may write it (``identity_rule.can_store``).
            merged (bool | None): Whether a merge retired *obj*, from a caller that read it for a list.

        Returns:
            int | None: LibreNMS device ID, or None when LibreNMS has no row for the object.

        Raises:
            LibreNMSIDConflictError: The identity rule refuses the cached ID, or the row that LibreNMS has.

        """
        from netbox_librenms_plugin.identity_rule import checked_cached_id, discover_host

        if merged:
            return None
        found = checked_cached_id(obj, self.server_key)
        if found is None:
            librenms_id = bound_librenms_id(obj, self.server_key)
            if librenms_id is not None:
                return librenms_id
            found = discover_host(self, obj, store=store, merged=merged)
        if found.message is not None:
            raise refused_row_error(obj, found)
        return found.device_id

    @staticmethod
    def _normalize_librenms_id(value):
        """
        Coerce a raw LibreNMS ID value to int or None.

        Thin wrapper around :func:`netbox_librenms_plugin.librenms_ids.coerce_librenms_id`
        kept for back-compat with internal callers in this module.

        Args:
            value: The raw LibreNMS id value (int, digit string, or other).

        Returns:
            int | None: The coerced id, or None if it can't be coerced.

        """
        from netbox_librenms_plugin.librenms_ids import coerce_librenms_id

        return coerce_librenms_id(value)

    def _get_cache_key(self, obj, server_key=None):
        """
        Generate a unique cache key for an object.

        Args:
            obj: NetBox object with model metadata and an optional primary key
            server_key: LibreNMS server key to scope the key to; defaults to this
                client's bound ``server_key``. Pass an explicit key when reading on
                behalf of a different (scoped) server than the client is bound to.

        Returns:
            str: Cache key

        """
        return librenms_id_cache_key(
            obj, server_key if server_key is not None else getattr(self, "server_key", "default")
        )

    def _store_librenms_id(self, obj, checked):
        """
        Store the ID of a discovered row on a saved Device or VM, or cache it for another object.

        Args:
            obj: Device or VirtualMachine that the row was discovered for.
            checked (CheckedRow): The allowed discovery.

        Returns:
            Verdict: The verdict on the locked row. Nothing is stored when it refuses.

        Raises:
            LibreNMSIDConflictError: The object was deleted, or two objects claim the ID.

        """
        from netbox_librenms_plugin.identity_rule import recheck

        if not can_store_device_mapping(obj):
            cache.set(self._get_cache_key(obj), checked.device_id, timeout=self.cache_timeout)
            return checked.verdict
        with transaction.atomic():
            try:
                locked_obj, _owner = lock_librenms_id_assignment(
                    checked.device_id, self.server_key, owner_queryset=type(obj).objects.all(), owner_pk=obj.pk
                )
            except AmbiguousLibreNMSIdError as exc:
                # The ambiguity text names the unrestricted owners by pk, so it stays in the log.
                logger.warning("Ambiguous LibreNMS ID claim: %s", exc)
                raise LibreNMSIDConflictError(LIBRENMS_ID_OWNED_MESSAGE) from None
            except ObjectDoesNotExist:
                # A concurrent delete removes the row that this claim locks.
                raise LibreNMSIDConflictError("The object that was looked up in LibreNMS no longer exists.") from None
            if read_mapping(locked_obj).own_id(self.server_key) == checked.device_id:
                # A parallel request stored the same discovery first.
                checked = replace(checked, expected_binding=checked.device_id)
            verdict = recheck(checked, locked_obj)
            if verdict.allowed:
                locked_obj.snapshot()
                persist_mapping(
                    locked_obj,
                    assign_own(locked_obj, self.server_key, checked.device_id, verdict=verdict),
                    write=lambda row, fields: row.save(update_fields=[*fields, "last_updated"]),
                )
        # locked_obj is a second read of the same row; its other custom fields must not replace unsaved edits.
        if verdict.allowed:
            copy_persisted_mapping(locked_obj, obj)
        return verdict

    def _device_row(self, identifier):
        """Return the LibreNMS device row that answers to an IP address or a hostname, or None."""
        # A "?" or "#" in a name must not cut it to another identifier.
        try:
            response = _session.get(
                f"{self.librenms_url}/api/v0/devices/{urllib.parse.quote(str(identifier), safe=':')}",
                headers=self.headers,
                timeout=DEFAULT_API_TIMEOUT,
                verify=self.verify_ssl,
            )
            response.raise_for_status()
            row = response.json()["devices"][0]
        except (requests.exceptions.RequestException, ValueError, IndexError, KeyError, TypeError):
            return None
        return normalized_device_row(row) if isinstance(row, dict) else None

    def get_device_info(self, device_id, use_cache=True):
        """
        Fetch device information from LibreNMS using its primary IP.

        Successful lookups are cached briefly (``DEVICE_INFO_CACHE_TIMEOUT``) per
        server/device so the device-info header doesn't re-hit LibreNMS on every
        sync-tab render. Failures are never cached, so a transient error doesn't
        persist for the cache window.

        Args:
            device_id: LibreNMS device ID
            use_cache: When False, bypass the short read cache and fetch live data
                (still refreshing the cache on success). Import decisions pass False so a
                value just corrected in LibreNMS isn't read back stale within the cache window.

        Returns:
            tuple: ``(success, data)``. On success, ``data`` is the device dictionary. For an
                absent device (HTTP 404 only), ``data`` is ``None``. For a transport failure,
                another non-2xx response, or a 2xx body without the device row, ``data`` is a
                :class:`LibreNMSLookupError`.

        """
        cache_key = f"librenms_device_info_{self.server_key}_{device_id}"
        if use_cache:
            cached = cache.get(cache_key)
            # The one identity check covers a cached row too: a row for another device ID is read again.
            if isinstance(cached, tuple) and len(cached) == 2 and row_identity_matches(cached[1], device_id):
                return cached
        try:
            response = _session.get(
                f"{self.librenms_url}/api/v0/devices/{device_id}",
                headers=self.headers,
                timeout=DEFAULT_API_TIMEOUT,
                verify=self.verify_ssl,
            )
        except requests.exceptions.RequestException:
            # Nothing answered, so the device's existence is unknown rather than denied.
            logger.warning("LibreNMS could not be reached for device %s", device_id, exc_info=True)
            return False, LibreNMSLookupError("The LibreNMS server could not be reached.")

        if response.status_code == HTTP_NOT_FOUND:
            # The only answer that means the device is genuinely absent, so an earlier cached
            # hit is now wrong: drop it rather than serve it until the TTL expires.
            cache.delete(cache_key)
            return False, None
        # Checked explicitly rather than through raise_for_status(), which lets a terminal 3xx
        # through and would let its body be read as a device.
        if not 200 <= response.status_code < 300:
            logger.warning("LibreNMS returned HTTP %s for device %s", response.status_code, device_id)
            return False, LibreNMSLookupError(
                f"LibreNMS answered with HTTP {response.status_code} for this device.", response.status_code
            )

        try:
            body = response.json()
        except ValueError:
            # A body that is no JSON, such as a proxy page, says nothing about the device: unavailable, not cached.
            logger.warning("LibreNMS answered the request for device %s with a body that is not JSON", device_id)
            return False, LibreNMSLookupError(
                "LibreNMS answered with a body that is not JSON for this device.", response.status_code
            )
        # LibreNMS answers a missing device with a 404, so a 2xx body without the device row confirms nothing.
        devices = body.get("devices") if isinstance(body, dict) else None
        device_data = devices[0] if isinstance(devices, list) and devices else None
        if not isinstance(device_data, dict):
            # An empty list, an error body or another shape says nothing about the device: unavailable.
            logger.warning("LibreNMS answered the request for device %s without a device row", device_id)
            return False, LibreNMSLookupError(
                "LibreNMS answered without a device row for this device.", response.status_code
            )
        if not row_identity_matches(device_data, device_id):
            # A row for another device ID leaves this device's existence unknown: unavailable, and not cached.
            logger.warning("LibreNMS answered the request for device %s with another device", device_id)
            return False, LibreNMSLookupError(ANOTHER_DEVICE_ROW, response.status_code)
        result = (True, normalized_device_row(device_data))
        cache.set(cache_key, result, timeout=DEVICE_INFO_CACHE_TIMEOUT)
        return result

    def _raw_get(self, path: str, params: dict | None = None) -> tuple[int, object]:
        """
        Issue a raw GET against the LibreNMS API and return ``(status_code, body)`` verbatim.

        Unlike the typed ``get_*`` helpers this performs no shape validation or normalisation:
        it returns the parsed JSON body exactly as LibreNMS sent it so the data-shape capture
        tooling records the real wire shape. A transport error yields ``(0, None)`` and a
        non-JSON body yields ``(status_code, None)``.

        Args:
            path (str): API path relative to ``/api/v0/`` (e.g. ``"devices/1000"``).
            params (dict | None): Optional query parameters.

        Returns:
            tuple: ``(status_code, body)`` where body is the parsed JSON (dict/list/scalar) or None.

        """
        url = f"{self.librenms_url}/api/v0/{path.lstrip('/')}"
        try:
            response = _session.get(
                url,
                headers=self.headers,
                params=params or {},
                timeout=DEFAULT_API_TIMEOUT,
                verify=self.verify_ssl,
            )
        except requests.exceptions.RequestException:
            return 0, None
        try:
            body = response.json()
        except ValueError:
            body = None
        return response.status_code, body

    def get_ports(self, device_id, with_vlans=True):
        """
        Fetch ports data from LibreNMS for a device using its primary IP.

        Includes VLAN assignment data (ifVlan, ifTrunk) for interface VLAN sync.
        When with_vlans=True, includes detailed VLAN associations (tagged/untagged)
        for all ports in a single API call (requires LibreNMS 24.2.0+).

        Args:
            device_id: LibreNMS device ID
            with_vlans: Include detailed VLAN data for all ports (default: True)

        Returns:
            tuple: (success: bool, data: dict)

        """
        try:
            params = {"columns": LIBRENMS_PORTS_COLUMNS}
            if with_vlans:
                params["with"] = "vlans"

            response = _session.get(
                f"{self.librenms_url}/api/v0/devices/{device_id}/ports",
                headers=self.headers,
                params=params,
                timeout=DEFAULT_API_TIMEOUT,
                verify=self.verify_ssl,
            )
            response.raise_for_status()
            data = response.json()
            return True, data
        except requests.exceptions.HTTPError as e:
            if e.response.status_code == 404:
                return False, "Device not found in LibreNMS"
            return False, f"HTTP error: {str(e)}"
        except requests.exceptions.RequestException as e:
            return False, f"Error connecting to LibreNMS: {str(e)}"

    def get_port_stack(self, device_id: int):
        """
        Fetch ifStackTable relationships from LibreNMS for a device.

        Returns port_stack pairs showing parent/child interface relationships
        (LAG membership and sub-interface nesting).

        Args:
            device_id: LibreNMS device ID

        Returns:
            tuple: (success: bool, data: list[dict] | str)
                On success: list of {high_port_id, low_port_id, high_ifIndex, low_ifIndex} dicts
                On failure: error string

        """
        try:
            response = _session.get(
                f"{self.librenms_url}/api/v0/devices/{device_id}/port_stack",
                headers=self.headers,
                timeout=DEFAULT_API_TIMEOUT,
                verify=self.verify_ssl,
            )
            response.raise_for_status()
            data = response.json()
            # A non-object top-level payload (list, string, null) is malformed — not a valid
            # "no relationships" answer. Fail rather than silently returning (True, []), which
            # would be indistinguishable from "no relationships" and skip valid sync updates.
            if not isinstance(data, dict):
                logger.warning("Unexpected port_stack response for device %s: %r", device_id, data)
                return False, "Unexpected response format from LibreNMS (non-object payload)"
            # Honor an explicit error status *before* consuming mappings: an error payload can
            # still carry mappings (e.g. {"status": "error", "message": ..., "mappings": []}),
            # and treating that as "no relationships" would mask a real API failure and silently
            # skip valid LAG/sub-interface sync. A genuine answer has no status (or "ok").
            status = data.get("status")
            if status is not None and (not isinstance(status, str) or status.lower() != "ok"):
                # Only an absent status or a case-insensitive "ok" string is a genuine answer.
                # A non-string status (e.g. {"status": false, "mappings": []}) is malformed and
                # must fail the call, not be accepted as an empty "no relationships" result.
                message = data.get("message") or "LibreNMS reported an error fetching port stack"
                logger.warning("port_stack error status for device %s: %r", device_id, data)
                return False, str(message)
            mappings = data.get("mappings")
            # The documented success envelope always contains a list-valued mappings field,
            # including when no relationships exist. Missing, null, non-list, or mixed-list data
            # is malformed. It must not become an authoritative empty relationship snapshot.
            if not isinstance(mappings, list) or any(
                not isinstance(item, dict) or "high_port_id" not in item or "low_port_id" not in item
                for item in mappings
            ):
                logger.warning("Unexpected port_stack response for device %s: %r", device_id, data)
                return False, "Unexpected response format from LibreNMS (invalid 'mappings' payload)"
            return True, mappings
        except requests.exceptions.HTTPError as e:
            if e.response.status_code == 404:
                return False, "Device not found in LibreNMS"
            return False, f"HTTP error: {str(e)}"
        except ValueError as e:
            # response.json() raises ValueError (older requests) / JSONDecodeError on a non-JSON
            # body. requests.exceptions.JSONDecodeError subclasses BOTH ValueError and
            # RequestException, so this must precede the RequestException handler — otherwise the
            # broad handler swallows JSON decode failures and reports "Error connecting" instead.
            return False, f"Invalid JSON from LibreNMS: {str(e)}"
        except requests.exceptions.RequestException as e:
            return False, f"Error connecting to LibreNMS: {str(e)}"

    def resolve_port_relationships(  # noqa: C901
        self,
        ports: list,
        port_stack: list,
        lag_patterns: dict | None = None,
        device_os: str | None = None,
        interface_name_field: str = "ifName",
        compiled_lag_patterns: list | None = None,
        compiled_sap_patterns: list | None = None,
        bridge_patterns: dict | None = None,
        compiled_bridge_patterns: list | None = None,
    ) -> dict:
        """
        Resolve LAG, parent, and bridge relationships from LibreNMS port-stack data.

        Universal rules (vendor-agnostic, hardcoded):
          1. The LAG aggregate is normally the 'low' entry in a port_stack pair, but the
             aggregate side is determined authoritatively by _is_lag_aggregate() (ifType
             ieee8023adLag or a configured name pattern), not by position, so a pair whose
             aggregate is on the 'high' side is still mapped member->aggregate correctly.
          2. Skip a pair when a SAP pattern matches either port's ifName or ifDescr.
          3. Strip a '.N' suffix in the active name field to resolve a physical-level port.
          4. A pair in the active name field where one name is the other plus a numeric '.N'
             suffix is a parent/child pair. The child may be on either side.
          5. A configured bridge-name pattern identifies the bridge side from ifName or ifDescr.
             This classification is stable across name-field fallback, so one pair cannot be
             reinterpreted as a different relationship kind.
          6. A port with ifType 'ipForward' is an L3 interface: never a LAG member or aggregate.
             In a pair that rules 4 and 5 leave, an ipForward port with a partner of another
             ifType is a sub-interface of that partner as reported (no '.N' stripping). A pair
             of two ipForward ports stays unclassified.

        Configurable via PortStackLagPattern model:
          - Per-OS regex patterns identify LAG aggregates when ifType is not 'ieee8023adLag'.

        Args:
            ports: Port dicts from get_ports(), each with port_id, ifName, ifType keys.
            port_stack: Port stack dicts from get_port_stack(), each with
                        high_port_id and low_port_id keys.
            lag_patterns: Optional dict of {librenms_os: pattern_str} overriding DB lookup.
                          Pass an empty dict to disable name-pattern matching entirely.
                          When None (default), patterns are fetched from PortStackLagPattern,
                          scoped to device_os when that is provided.
            device_os: LibreNMS OS of the device being resolved. When set (and lag_patterns
                       is None), only that OS's pattern is loaded so a vendor-specific regex
                       can't misclassify an interface on another platform. When None, all
                       stored patterns are loaded (legacy, unscoped behaviour).
            interface_name_field: Interface-name field selected for this device
                                  ('ifName' or 'ifDescr'). Each relationship map is built from
                                  this field alone. A map this field leaves empty is taken from
                                  the other field alone.
            compiled_lag_patterns: Optional list of pre-compiled name-pattern regexes. When
                                   provided, the PortStackLagPattern DB read and per-call
                                   compile are skipped and this list is used directly, taking
                                   priority over lag_patterns/device_os.
            compiled_sap_patterns: Optional list of pre-compiled SAP-name regexes. A port_stack
                                   row whose ifName or ifDescr names a SAP describes a service,
                                   not an interface relationship, so it is skipped. Read from the
                                   rows stored for device_os only when the LAG patterns are read
                                   from there too, so a caller that supplies its own patterns
                                   stays DB-free; an empty list disables the skip.
            bridge_patterns: Optional dict of ``{librenms_os: pattern_str}`` that overrides the
                             bridge-pattern database lookup. Pass an empty dict to disable bridge
                             matching.
            compiled_bridge_patterns: Optional pre-compiled bridge-name regexes. These take
                                      priority over bridge_patterns and the database lookup.

        Returns:
            dict with keys (port_ids are canonical normalized positive ints, so every
            consumer can look up by ``normalize_librenms_port_id(...)`` without re-deriving
            str/int fallbacks):
                'lag_members':    {member_port_id: aggregate_port_id}
                'sub_interfaces': {child_port_id: parent_port_id}
                'bridge_members': {member_port_id: bridge_port_id}
                'stacked_ports':  {port_id: [partner_port_id, ...]} for each pair no rule
                                  classified (symmetric, no direction, partners sorted)
                'diagnostics':    pair counts (pairs_seen, _malformed, _unresolved_end,
                                  _skipped_sap, _usable, _unclassified), per-kind claimed,
                                  edges, conflicted and from_fallback, and the patterns in use

        """
        from netbox_librenms_plugin.constants import DEFAULT_INTERFACE_NAME_FIELD, INTERFACE_NAME_FIELDS

        # A 0-port device (e.g. an iosxr management node with an empty ifTable) can surface
        # `ports`/`port_stack` as None when a caller threads a missing or `null` payload field
        # straight in — `ports_data["ports"]` is None when the LibreNMS body carries
        # `"ports": null`, and likewise a null `mappings`. Coerce any non-list input to [] so
        # resolution is a clean no-op instead of crashing on iteration ("'NoneType' object is
        # not iterable"). A dict/str input already yields no usable entries below; normalizing
        # here keeps that behaviour while closing the None gap.
        if not isinstance(ports, list):
            ports = []
        if not isinstance(port_stack, list):
            port_stack = []
        from netbox_librenms_plugin.librenms_ids import normalize_librenms_port_id

        # Ignore malformed port items without losing valid relationships from the same payload.
        safe_ports = [port for port in ports if isinstance(port, dict)]

        # Keep nameless ports because ifType can identify a LAG aggregate without a name.
        by_id = {}
        ambiguous_port_ids = set()
        for port in safe_ports:
            port_id = normalize_librenms_port_id(port.get("port_id"))
            if port_id is None or port_id in ambiguous_port_ids:
                continue
            if port_id in by_id:
                by_id.pop(port_id)
                ambiguous_port_ids.add(port_id)
                continue
            by_id[port_id] = port
        ports_with_id = list(by_id.values())

        if compiled_lag_patterns is not None:
            compiled_patterns = compiled_lag_patterns
        elif lag_patterns is None:
            from netbox_librenms_plugin.models import PortStackLagPattern

            compiled_patterns = PortStackLagPattern.compiled_patterns_for_os(device_os)
        else:
            import re as _re

            from netbox_librenms_plugin.utils import REGEX_COMPILE_ERRORS

            compiled_patterns = []
            for pattern_str in lag_patterns.values():
                # A caller-supplied recording pattern, not a stored rule; the stored rules come in compiled.
                # nosemgrep: regex-error-must-raise
                try:
                    compiled_patterns.append(_re.compile(pattern_str))
                except (*REGEX_COMPILE_ERRORS, TypeError) as exc:
                    logger.warning("Skipping invalid LAG name pattern %r: %s", pattern_str, exc)

        if compiled_sap_patterns is None:
            if compiled_lag_patterns is None and lag_patterns is None:
                from netbox_librenms_plugin.models import PortStackLagPattern

                compiled_sap_patterns = PortStackLagPattern.compiled_sap_patterns_for_os(device_os)
            else:
                # A caller that supplies LAG patterns also supplies the SAP policy.
                compiled_sap_patterns = []

        if compiled_bridge_patterns is None:
            if bridge_patterns is None and compiled_lag_patterns is None and lag_patterns is None:
                from netbox_librenms_plugin.models import PortStackLagPattern

                compiled_bridge_patterns = PortStackLagPattern.compiled_bridge_patterns_for_os(device_os)
            elif bridge_patterns is None:
                # A caller that supplies another pattern policy stays database-free.
                compiled_bridge_patterns = []
            else:
                import re as _re

                from netbox_librenms_plugin.utils import REGEX_COMPILE_ERRORS

                compiled_bridge_patterns = []
                for pattern_str in bridge_patterns.values():
                    # A caller-supplied recording pattern, not a stored rule; the stored rules come in compiled.
                    # nosemgrep: regex-error-must-raise
                    try:
                        compiled_bridge_patterns.append(_re.compile(pattern_str))
                    except (*REGEX_COMPILE_ERRORS, TypeError) as exc:
                        logger.warning("Skipping invalid bridge name pattern %r: %s", pattern_str, exc)

        def _matches_name_patterns(name, patterns) -> bool:
            if not isinstance(name, str):
                return False
            try:
                return any(pattern.search(name) for pattern in patterns)
            except UnicodeEncodeError:
                # Recording patterns use RE2, which requires a UTF-8 subject.
                return False

        def _has_sap_name(*ports) -> bool:
            """Return whether any name on these ports matches an excluded SAP pattern."""
            names = tuple(
                name
                for port in ports
                for field in INTERFACE_NAME_FIELDS
                if isinstance(name := port.get(field), str) and name
            )
            return any(_matches_name_patterns(name, compiled_sap_patterns) for name in names)

        # Validate and remove SAP rows once so fallback cannot reconsider them. Each drop reason is
        # counted, because this loop is the only place a reported pair disappears before any rule
        # sees it, and "LibreNMS reported nothing" and "we dropped it" looked identical (#179/10).
        pair_counts = dict.fromkeys(("seen", "malformed", "unresolved_end", "sap"), 0)
        filtered_port_pairs = []
        for entry in port_stack:
            pair_counts["seen"] += 1
            if not isinstance(entry, dict):
                pair_counts["malformed"] += 1
                continue
            # Rows carry the ports_stack columns high_port_id/low_port_id; the documented port_id_high spelling is never sent.
            if "high_port_id" not in entry and "low_port_id" not in entry:
                logger.warning("Unrecognized port_stack entry shape, keys: %s", sorted(entry))
                pair_counts["malformed"] += 1
                continue
            high_id = normalize_librenms_port_id(entry.get("high_port_id"))
            low_id = normalize_librenms_port_id(entry.get("low_port_id"))
            if high_id is None or low_id is None:
                pair_counts["unresolved_end"] += 1
                continue
            high_port = by_id.get(high_id)
            low_port = by_id.get(low_id)
            if not high_port or not low_port:
                pair_counts["unresolved_end"] += 1
                continue
            if _has_sap_name(high_port, low_port):
                pair_counts["sap"] += 1
                continue
            filtered_port_pairs.append((high_port, low_port))

        def _resolve_with(field: str, excluded_pairs=None) -> dict:  # noqa: C901
            excluded_pairs = excluded_pairs or set()
            by_name: dict[str, dict] = {}
            ambiguous_names: set[str] = set()
            for port in ports_with_id:
                name = port.get(field)
                if not isinstance(name, str) or not name or name in ambiguous_names:
                    continue
                existing = by_name.get(name)
                if existing is not None and normalize_librenms_port_id(
                    existing.get("port_id")
                ) != normalize_librenms_port_id(port.get("port_id")):
                    by_name.pop(name)
                    ambiguous_names.add(name)
                    continue
                by_name[name] = port

            lag_members: dict = {}
            sub_interfaces: dict = {}
            bridge_members: dict = {}
            conflicted_lag_members: set = set()
            conflicted_sub_interfaces: set = set()
            conflicted_bridge_members: set = set()
            claimed_pairs: set[frozenset[int]] = set()
            # Which rule claimed each pair, so a map taken from the other name field cannot let a
            # pair count as claimed by a pass whose answer was thrown away.
            claimed_by_kind: dict[str, set] = {kind: set() for kind in RELATIONSHIP_KINDS}

            def _claim(kind: str, pair_key: frozenset) -> None:
                """Record that one rule accounted for this pair."""
                claimed_pairs.add(pair_key)
                claimed_by_kind[kind].add(pair_key)

            def _is_lag_aggregate(port: dict) -> bool:
                if port.get("ifType") == "ieee8023adLag":
                    return True
                name = port.get(field)
                return _matches_name_patterns(name, compiled_patterns)

            def _is_l3_interface(port: dict) -> bool:
                return port.get("ifType") == "ipForward"

            def _is_bridge(port: dict) -> bool:
                return any(
                    _matches_name_patterns(port.get(name_field), compiled_bridge_patterns)
                    for name_field in INTERFACE_NAME_FIELDS
                )

            def _relate(mapping: dict, conflicted_keys: set, key_port: dict, value_port: dict) -> None:
                """Store a normalized edge and drop keys that have conflicting targets."""
                key_id = normalize_librenms_port_id(key_port.get("port_id"))
                value_id = normalize_librenms_port_id(value_port.get("port_id"))
                if key_id is None or value_id is None or key_id in conflicted_keys:
                    return
                existing = mapping.get(key_id)
                if existing is None:
                    mapping[key_id] = value_id
                elif existing != value_id:
                    mapping.pop(key_id, None)
                    conflicted_keys.add(key_id)

            def _resolve_physical_port(port: dict) -> dict:
                """Resolve the physical-level port named by the active field."""
                name = port.get(field)
                if not isinstance(name, str):
                    return port
                base, separator, suffix = name.rpartition(".")
                if separator and suffix.isdigit():
                    return by_name.get(base, port)
                return port

            def _name_derived_parent(port: dict) -> dict | None:
                """Resolve the parent named by a numeric suffix in the active field."""
                name = port.get(field)
                if not isinstance(name, str):
                    return None
                base, separator, suffix = name.rpartition(".")
                if not separator or not suffix.isdigit():
                    return None
                candidate = by_name.get(base)
                return candidate if candidate is not port else None

            def _is_sub_unit_of(child_port: dict, parent_port: dict) -> bool:
                """Return whether the active field names child_port as a sub-unit."""
                child_name = child_port.get(field)
                parent_name = parent_port.get(field)
                if not isinstance(child_name, str) or not isinstance(parent_name, str) or not parent_name:
                    return False
                return child_name.startswith(parent_name + ".") and child_name[len(parent_name) + 1 :].isdigit()

            l3_child_ids: set = set()
            for high_port, low_port in filtered_port_pairs:
                pair_key = normalized_pair_key(high_port, low_port)
                if pair_key is None or pair_key in excluded_pairs:
                    continue
                # ifStack ordering does not determine which side is the child.
                if _is_sub_unit_of(low_port, high_port):
                    _relate(sub_interfaces, conflicted_sub_interfaces, low_port, high_port)
                    _claim("sub_interfaces", pair_key)
                    continue
                if _is_sub_unit_of(high_port, low_port):
                    _relate(sub_interfaces, conflicted_sub_interfaces, high_port, low_port)
                    _claim("sub_interfaces", pair_key)
                    continue

                low_is_bridge = _is_bridge(low_port)
                high_is_bridge = _is_bridge(high_port)
                if low_is_bridge != high_is_bridge:
                    if low_is_bridge:
                        _relate(bridge_members, conflicted_bridge_members, high_port, low_port)
                    else:
                        _relate(bridge_members, conflicted_bridge_members, low_port, high_port)
                    _claim("bridge_members", pair_key)
                    continue

                low_is_l3 = _is_l3_interface(low_port)
                high_is_l3 = _is_l3_interface(high_port)
                if low_is_l3 != high_is_l3:
                    child, parent = (low_port, high_port) if low_is_l3 else (high_port, low_port)
                    _relate(sub_interfaces, conflicted_sub_interfaces, child, parent)
                    l3_child_ids.add(normalize_librenms_port_id(child.get("port_id")))
                    _claim("sub_interfaces", pair_key)
                    continue
                if low_is_l3:
                    continue

                high_phys = _resolve_physical_port(high_port)
                low_phys = _resolve_physical_port(low_port)
                if normalize_librenms_port_id(high_phys.get("port_id")) == normalize_librenms_port_id(
                    low_phys.get("port_id")
                ):
                    continue
                if _is_l3_interface(high_phys) or _is_l3_interface(low_phys):
                    continue

                low_is_agg = _is_lag_aggregate(low_phys)
                high_is_agg = _is_lag_aggregate(high_phys)
                if low_is_agg and high_is_agg:
                    # Structural ifType disambiguates a pair where both names match a LAG pattern.
                    low_struct = low_phys.get("ifType") == "ieee8023adLag"
                    high_struct = high_phys.get("ifType") == "ieee8023adLag"
                    if low_struct and not high_struct:
                        _relate(lag_members, conflicted_lag_members, high_phys, low_phys)
                        _claim("lag_members", pair_key)
                    elif high_struct and not low_struct:
                        _relate(lag_members, conflicted_lag_members, low_phys, high_phys)
                        _claim("lag_members", pair_key)
                elif low_is_agg:
                    _relate(lag_members, conflicted_lag_members, high_phys, low_phys)
                    _claim("lag_members", pair_key)
                elif high_is_agg:
                    _relate(lag_members, conflicted_lag_members, low_phys, high_phys)
                    _claim("lag_members", pair_key)

            def _relate_name_derived_parent(port: dict) -> None:
                """Relate a port that has no parent yet to the parent its active-field name gives."""
                child_id = normalize_librenms_port_id(port.get("port_id"))
                if child_id is None or child_id in sub_interfaces or child_id in conflicted_sub_interfaces:
                    return
                parent_port = _name_derived_parent(port)
                if parent_port is None or normalize_librenms_port_id(parent_port.get("port_id")) is None:
                    return
                pair_key = normalized_pair_key(port, parent_port)
                if pair_key is None or pair_key in excluded_pairs or pair_key in claimed_pairs:
                    return
                # This walks ports_with_id, not filtered_port_pairs, so rule 2 is reapplied here.
                if _has_sap_name(port, parent_port):
                    return
                _relate(sub_interfaces, conflicted_sub_interfaces, port, parent_port)
                _claim("sub_interfaces", pair_key)

            # A name-derived edge shortens the active-field name, so these edges alone cannot form a cycle.
            for port in ports_with_id:
                _relate_name_derived_parent(port)

            def _parent_cycle_ports() -> set:
                """Return every port on a parent cycle, walking each port of the parent map once."""
                walked, on_cycles = set(), set()
                for start in sub_interfaces:
                    path, positions, node = [], {}, start
                    while node is not None and node not in walked and node not in positions:
                        positions[node] = len(path)
                        path.append(node)
                        node = sub_interfaces.get(node)
                    if node in positions:
                        on_cycles.update(path[positions[node] :])
                    walked.update(path)
                return on_cycles

            # An ipForward edge can close a parent cycle with name edges; the names are the stronger signal.
            while dropped := sorted(l3_child_ids & _parent_cycle_ports()):
                for node in dropped:
                    sub_interfaces.pop(node)
                    l3_child_ids.discard(node)
                for node in dropped:
                    _relate_name_derived_parent(by_id[node])
                    if node not in sub_interfaces:
                        conflicted_sub_interfaces.add(node)

            return {
                "lag_members": lag_members,
                "sub_interfaces": sub_interfaces,
                "bridge_members": bridge_members,
                "claimed_pairs": claimed_pairs,
                "claimed_by_kind": claimed_by_kind,
                "conflicted": {
                    "lag_members": len(conflicted_lag_members),
                    "sub_interfaces": len(conflicted_sub_interfaces),
                    "bridge_members": len(conflicted_bridge_members),
                },
            }

        if not isinstance(interface_name_field, str) or interface_name_field not in INTERFACE_NAME_FIELDS:
            interface_name_field = DEFAULT_INTERFACE_NAME_FIELD
        active = _resolve_with(interface_name_field)
        resolved = {kind: active[kind] for kind in RELATIONSHIP_KINDS}
        claims = {kind: active["claimed_by_kind"][kind] for kind in RELATIONSHIP_KINDS}
        conflicted = dict(active["conflicted"])
        from_fallback = dict.fromkeys(RELATIONSHIP_KINDS, False)

        # Take each empty map from the other field without mixing fields within a map.
        if not all(resolved.values()):
            fallback_field = next(field for field in INTERFACE_NAME_FIELDS if field != interface_name_field)
            fallback = _resolve_with(fallback_field, active["claimed_pairs"])
            for kind in RELATIONSHIP_KINDS:
                if resolved[kind] or claims[kind] or conflicted[kind]:
                    continue
                logger.debug(
                    "The %s map from %s is empty. The resolver uses %s alone.",
                    kind,
                    interface_name_field,
                    fallback_field,
                )
                resolved[kind] = fallback[kind]
                # The active pass produced no surviving edge of this kind, so its claims must not
                # mask a pair the pass that was actually adopted left unclassified.
                claims[kind] = fallback["claimed_by_kind"][kind]
                conflicted[kind] = fallback["conflicted"][kind]
                from_fallback[kind] = True

        all_pairs = {
            pair_key
            for high_port, low_port in filtered_port_pairs
            if (pair_key := normalized_pair_key(high_port, low_port)) is not None
        }
        unclassified_pairs = all_pairs.difference(*claims.values())
        return {
            **resolved,
            # A pair LibreNMS reported that no rule claimed is still a relationship: only its kind
            # and its direction are unknown. It used to be dropped here, which made a Linux bridge
            # look exactly like a device LibreNMS has no port_stack for (#179 item 10).
            "stacked_ports": undirected_adjacency(unclassified_pairs),
            "diagnostics": {
                "name_field": interface_name_field,
                "ports_seen": len(ports_with_id),
                "pairs_seen": pair_counts["seen"],
                "pairs_malformed": pair_counts["malformed"],
                "pairs_unresolved_end": pair_counts["unresolved_end"],
                "pairs_skipped_sap": pair_counts["sap"],
                "pairs_usable": len(filtered_port_pairs),
                "pairs_unclassified": len(unclassified_pairs),
                "kinds": [
                    {
                        "key": kind,
                        "claimed": len(claims[kind]),
                        "edges": len(resolved[kind]),
                        "conflicted": conflicted[kind],
                        "from_fallback": from_fallback[kind],
                    }
                    for kind in RELATIONSHIP_KINDS
                ],
                "patterns": {
                    "lag": [getattr(pattern, "pattern", "") for pattern in compiled_patterns],
                    "bridge": [getattr(pattern, "pattern", "") for pattern in compiled_bridge_patterns],
                    "sap": [getattr(pattern, "pattern", "") for pattern in compiled_sap_patterns],
                },
            },
        }

    def add_device(self, data):
        """
        Add a device to LibreNMS.

        Args:
            data: Dictionary containing device data including:
                - hostname: Device hostname or IP
                - snmp_version: SNMP version (v1, v2c, or v3)
                - force_add: Skip checks for duplicate device and SNMP reachability (optional, default False)
                - port: SNMP port (optional, defaults to config value)
                - transport: SNMP transport protocol (optional: udp, tcp, udp6, tcp6)
                - port_association_mode: Port identification method (optional: ifIndex, ifName, ifDescr, ifAlias)
                - poller_group: Poller group ID (optional, defaults to 0)
                - community: SNMP community string (for v1 or v2c)
                - authlevel, authname, authpass, authalgo, cryptopass, cryptoalgo: SNMP v3 parameters

        Returns:
            tuple: (success: bool, message: str)

        """
        payload = {
            "hostname": data["hostname"],
            "snmpver": data["snmp_version"],
            "force_add": data.get("force_add", False),
        }

        # Add optional common fields if provided
        if data.get("port"):
            payload["port"] = data["port"]
        if data.get("transport"):
            payload["transport"] = data["transport"]
        if data.get("port_association_mode"):
            payload["port_association_mode"] = data["port_association_mode"]
        if data.get("poller_group") is not None:
            payload["poller_group"] = data["poller_group"]

        if data["snmp_version"] in ("v1", "v2c"):
            payload["community"] = data["community"]
        elif data["snmp_version"] == "v3":
            payload["authlevel"] = data["authlevel"]
            payload["authname"] = data["authname"]
            # Credential keys only apply at the auth levels that use them. Omit
            # empty values instead of sending empty strings — LibreNMS rejects
            # those for noAuthNoPriv / authNoPriv add-device requests.
            for key in ("authpass", "authalgo", "cryptopass", "cryptoalgo"):
                value = data.get(key)
                if value:
                    payload[key] = value

        try:
            response = _session.post(
                f"{self.librenms_url}/api/v0/devices",
                headers=self.headers,
                json=payload,
                timeout=EXTENDED_API_TIMEOUT,
                verify=self.verify_ssl,
            )
            response.raise_for_status()
            result = response.json()
            if result.get("status") == "ok":
                return True, "Device added successfully."
            else:
                return False, result.get("message", "Unknown error.")
        except requests.exceptions.RequestException as e:
            return False, str(e)

    def update_device_field(self, device_id, field_data):
        """
        Update a specific field for a device in LibreNMS.

        Args:
            device_id: LibreNMS device ID
            field_data: Dictionary containing field name and value

            e.g {
                    "field": ["location", "override_sysLocation"],
                    "data": [device.site.name, "1"]

        Returns:
            tuple (success: bool, message: str)

        """
        try:
            response = _session.patch(
                f"{self.librenms_url}/api/v0/devices/{device_id}",
                headers=self.headers,
                json=field_data,
                timeout=DEFAULT_API_TIMEOUT,
                verify=self.verify_ssl,
            )
            response.raise_for_status()

            result = response.json()

            if result.get("status") == "ok":
                return True, "Device fields updated successfully"
            else:
                return False, result.get("message", "Unknown error occurred")
        except requests.exceptions.RequestException as e:
            error_message = str(e)
            if hasattr(e.response, "json"):
                error_details = e.response.json()
                error_message = error_details.get("message", error_message)
            return False, error_message

    def get_locations(self):
        """
        Fetch locations data from LibreNMS.

        Args:
            None

        Returns:
            tuple: (success: bool, data: dict)

        """
        try:
            response = _session.get(
                f"{self.librenms_url}/api/v0/resources/locations",
                headers=self.headers,
                timeout=EXTENDED_API_TIMEOUT,
                verify=self.verify_ssl,
            )
            response.raise_for_status()
            result = response.json()

            if "locations" in result:
                return True, result["locations"]
            else:
                return False, "No locations found or unexpected response format"
        except requests.exceptions.RequestException as e:
            error_message = str(e)
            return False, error_message

    def add_location(self, location_data):
        """
        Add a location to LibreNMS.

        Args:
            location_data: Dictionary containing location data

            e.g location_data = {
                    "location": site.name,
                    "lat": str(site.latitude),
                    "lng": str(site.longitude)
                }

        Return:
            tuple: (success: bool, message: str)

        """
        try:
            response = _session.post(
                f"{self.librenms_url}/api/v0/locations",
                headers=self.headers,
                json=location_data,
                timeout=DEFAULT_API_TIMEOUT,
                verify=self.verify_ssl,
            )
            response.raise_for_status()

            result = response.json()
            if result.get("status") == "ok":
                location_id = result["message"].split("#")[-1]
                return True, {"id": location_id, "message": result["message"]}
            else:
                return False, result.get("message") or "Unexpected response format"
        except requests.exceptions.RequestException as e:
            error_message = str(e)
            if hasattr(e.response, "json"):
                error_details = e.response.json()
                error_message = error_details.get("message", error_message)
            return False, error_message

    def update_location(self, location_name, location_data):
        """
        Update a location in LibreNMS.

        Args:
            location_name: LibreNMS Location name
            location_data: Dictionary containing location data

            e.g location_data = {
                    "lat": str(site.latitude),
                    "lng": str(site.longitude)
                }

        Returns:
            tuple: (success: bool, message: str)

        """
        try:
            encoded_location_name = urllib.parse.quote(location_name, safe="")
            response = _session.patch(
                f"{self.librenms_url}/api/v0/locations/{encoded_location_name}",
                headers=self.headers,
                json=location_data,
                timeout=DEFAULT_API_TIMEOUT,
                verify=self.verify_ssl,
            )
            response.raise_for_status()
            result = response.json()
            if result.get("status") == "ok":
                return True, result["message"]
            else:
                return False, result.get("message") or "Unexpected response format"
        except requests.exceptions.RequestException as e:
            error_message = str(e)
            if hasattr(e.response, "json"):
                error_details = e.response.json()
                error_message = error_details.get("message", error_message)
            return False, error_message

    def get_device_links(self, device_id):
        """
        Get links for a specific device from LibreNMS.

        Args:
            device_id: LibreNMS device ID.

        Returns:
            tuple: (success: bool, data: dict)

        """
        try:
            response = _session.get(
                f"{self.librenms_url}/api/v0/devices/{device_id}/links",
                headers=self.headers,
                timeout=DEFAULT_API_TIMEOUT,
                verify=self.verify_ssl,
            )
            response.raise_for_status()
            return True, response.json()
        except requests.exceptions.HTTPError as e:
            if e.response is not None and e.response.status_code == 404:
                try:
                    error_data = e.response.json()
                except ValueError:
                    error_data = {}
                message = error_data.get("message") if isinstance(error_data, dict) else None
                normalized_message = message.casefold() if isinstance(message, str) else ""
                if any(text in normalized_message for text in LIBRENMS_NO_LINKS_MESSAGES):
                    return True, {"status": "ok", "links": []}
                return False, message if isinstance(message, str) and message else str(e)
            return False, str(e)
        except requests.exceptions.RequestException as e:
            return False, str(e)

    def get_device_ips(self, device_id):
        """
        Fetch IP address data for a specific device from LibreNMS.

        Args:
            device_id: LibreNMS Device ID

        Returns:
            tuple: (success: bool, data: dict)

        """
        try:
            response = _session.get(
                f"{self.librenms_url}/api/v0/devices/{device_id}/ip",
                headers=self.headers,
                timeout=DEFAULT_API_TIMEOUT,
                verify=self.verify_ssl,
            )
            response.raise_for_status()
            data = response.json()
            addresses = data.get("addresses") if isinstance(data, dict) else None
            if not isinstance(addresses, list):
                message = data.get("message") if isinstance(data, dict) else None
                return False, message or "Unexpected response format: 'addresses' must be a list"
            return True, addresses
        except requests.exceptions.HTTPError as e:
            # LibreNMS returns this specific HTTP 404 for an existing device with no IP
            # addresses. Other 404s (for example a stale device id) remain real failures.
            if e.response is not None and e.response.status_code == 404:
                try:
                    error_data = e.response.json()
                except ValueError:
                    error_data = None
                message = error_data.get("message") if isinstance(error_data, dict) else None
                if isinstance(message, str) and LIBRENMS_NO_IPS_MESSAGE in message.lower():
                    return True, []
                return False, message or str(e)
            return False, str(e)
        except (requests.exceptions.RequestException, ValueError) as e:
            return False, str(e)

    def get_device_vrfs(self, device_id):
        """
        Return the VRFs LibreNMS holds for one device.

        ``/api/v0/routing/vrf`` serves the whole instance by default and documents a ``hostname``
        filter that accepts a device id. The filter is asked for AND the returned rows are checked
        against ``device_id``: a server that ignores the parameter would otherwise hand back every
        other device's VRF names, which a data-shape recording then publishes.

        Args:
            device_id: LibreNMS device ID.

        Returns:
            tuple: (success: bool, data: list of VRF dicts or error string)

        """
        try:
            response = _session.get(
                f"{self.librenms_url}/api/v0/routing/vrf",
                headers=self.headers,
                params={"hostname": str(device_id)},
                timeout=DEFAULT_API_TIMEOUT,
                verify=self.verify_ssl,
            )
            response.raise_for_status()
            result = response.json()
        except requests.exceptions.HTTPError as e:
            if e.response is not None and e.response.status_code == HTTP_NOT_FOUND:
                return self._classify_missing_vrfs(e)
            return False, str(e)
        except ValueError as e:
            # JSONDecodeError subclasses both ValueError and RequestException, so a parse failure
            # must be classified here or it is mislabeled as a connection problem (mirrors
            # get_port_stack).
            return False, f"Invalid JSON from LibreNMS: {str(e)}"
        except requests.exceptions.RequestException as e:
            return False, str(e)

        if not isinstance(result, dict) or result.get("status") != "ok":
            message = result.get("message") if isinstance(result, dict) else None
            return False, message or "Unexpected response format"
        rows = result.get("vrfs")
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            return False, "Unexpected response format: 'vrfs' must be a list of objects"
        if any(row.get("device_id") is None for row in rows):
            return False, "Unexpected response format: VRF rows must include 'device_id'"
        wanted = str(device_id)
        return True, [row for row in rows if str(row["device_id"]) == wanted]

    @staticmethod
    def _classify_missing_vrfs(error):
        """Tell "this instance holds no VRF table" apart from a stale device id."""
        try:
            payload = error.response.json()
        except (TypeError, ValueError):
            payload = None
        message = payload.get("message") if isinstance(payload, dict) else None
        if isinstance(message, str) and LIBRENMS_NO_VRFS_MESSAGE in message.lower():
            return True, []
        return False, message or str(error)

    def get_port_by_id(self, port_id):
        """
        Fetch specific port data from LibreNMS using port ID.

        Args:
            port_id: LibreNMS Port ID

        Returns:
            tuple: (success: bool, data: dict)

        """
        try:
            response = _session.get(
                f"{self.librenms_url}/api/v0/ports/{port_id}",
                headers=self.headers,
                timeout=DEFAULT_API_TIMEOUT,
                verify=self.verify_ssl,
            )
            response.raise_for_status()
            return True, response.json()
        except requests.exceptions.RequestException as e:
            return False, str(e)

    def get_device_inventory(self, device_id, missing_is_empty=False):
        """
        Fetch complete inventory for a device from LibreNMS.

        Useful for getting component details like chassis serial numbers for Virtual Chassis.

        Route: /api/v0/inventory/{device_id}/all

        Args:
            device_id: LibreNMS device ID
            missing_is_empty: Read a 404 as an empty inventory instead of a failure, matching
                get_inventory_filtered(). A caller that has already established the device
                exists opts in; the default stays fail-closed for a possibly stale device id.

        Returns:
            tuple: (success: bool, data: list). On success ``data`` is always a list of dicts —
                callers may rely on that and must not re-check the container/element types. The
                VALUE types inside each dict are not validated.

        Example inventory item:
            {
                "entPhysicalDescr": "Chassis Component",
                "entPhysicalClass": "chassis",
                "entPhysicalSerialNum": "ABC123456",
                "entPhysicalModelName": "EX4300-48P",
                ...
            }

        """
        try:
            response = _session.get(
                f"{self.librenms_url}/api/v0/inventory/{device_id}/all",
                headers=self.headers,
                timeout=DEFAULT_API_TIMEOUT,
                verify=self.verify_ssl,
            )
            response.raise_for_status()
            inventory_data = response.json()
            inventory = inventory_data.get("inventory") if isinstance(inventory_data, dict) else None
            if not isinstance(inventory, list) or any(not isinstance(item, dict) for item in inventory):
                msg = inventory_data.get("message", "") if isinstance(inventory_data, dict) else ""
                logger.warning(f"Unexpected inventory response for device {device_id}: {inventory_data}")
                return False, msg or "Unexpected response format: invalid 'inventory' payload"
            return True, librenms_inventory_rows(inventory)
        except requests.exceptions.HTTPError as e:
            # Opt-in only, exactly as in get_inventory_filtered: LibreNMS answers 404 for a
            # device that holds no inventory rows as well as for one it does not have.
            if missing_is_empty and e.response is not None and e.response.status_code == HTTP_NOT_FOUND:
                logger.debug(f"Device {device_id} has no inventory entries")
                return True, []
            return False, str(e)
        except (requests.exceptions.RequestException, ValueError) as e:
            return False, str(e)

    def get_device_transceivers(self, device_id):
        """
        Fetch all transceiver data for a device from LibreNMS.

        Route: /api/v0/devices/{device_id}/transceivers

        This is a separate data source from entity inventory. Some vendors
        (e.g., Nokia/SROS) don't expose SFPs via ENTITY-MIB but do report
        them through vendor-specific MIBs which LibreNMS surfaces here.

        Args:
            device_id: LibreNMS device ID

        Returns:
            tuple: (success: bool, data: list). On success ``data`` is always a list of dicts —
                callers may rely on that and must not re-check the container/element types.

        Example transceiver item:
            {
                "port_id": 519,
                "entity_physical_index": 1610899520,
                "type": "CFP2/QSFP28",
                "model": "3HE10550AARA01",
                "serial": "X42AU0D",
                "channels": 4,
                "connector": "LC",
                "wavelength": 1301,
                ...
            }

        """
        try:
            response = _session.get(
                f"{self.librenms_url}/api/v0/devices/{device_id}/transceivers",
                headers=self.headers,
                timeout=DEFAULT_API_TIMEOUT,
                verify=self.verify_ssl,
            )
            response.raise_for_status()

            try:
                data = response.json()
            except ValueError:
                return False, f"Invalid JSON in transceivers response for device {device_id}"

            if not isinstance(data, dict) or "transceivers" not in data:
                msg = data.get("message") if isinstance(data, dict) else None
                return False, msg or f"Unexpected transceivers response format for device {device_id}"

            if data.get("status") != "ok":
                msg = data.get("message") or f"LibreNMS returned status={data.get('status')!r} for device {device_id}"
                return False, msg

            transceivers = data["transceivers"]
            if not isinstance(transceivers, list):
                msg = data.get("message")
                return False, msg or f"Unexpected transceivers response format for device {device_id}"

            if any(item is None or not isinstance(item, dict) for item in transceivers):
                return False, f"Malformed transceiver entry in response for device {device_id}"

            return True, transceivers
        except requests.exceptions.RequestException as e:
            return False, str(e)

    def get_poller_groups(self):
        """
        Fetch all poller groups from LibreNMS.

        Route: /api/v0/poller_group

        Returns:
            tuple: (success: bool, data: list)

        Example poller group:
            {
                "id": 1,
                "group_name": "test",
                "descr": "test group"
            }

        """
        try:
            response = _session.get(
                f"{self.librenms_url}/api/v0/poller_group",
                headers=self.headers,
                timeout=DEFAULT_API_TIMEOUT,
                verify=self.verify_ssl,
            )
            response.raise_for_status()
            result = response.json()
            if isinstance(result, dict) and result.get("status") == "ok":
                poller_groups = result.get("get_poller_group")
                if not isinstance(poller_groups, list):
                    return False, result.get("message") or "Unexpected response format: missing 'get_poller_group' list"
                if not all(isinstance(item, dict) for item in poller_groups):
                    return False, "Unexpected response format: invalid item shape in 'get_poller_group'"
                return True, poller_groups
            if isinstance(result, dict):
                return False, result.get("message") or "Unexpected response format"
            return False, "Unexpected response format: non-object JSON"
        except (requests.exceptions.RequestException, ValueError) as e:
            return False, str(e)

    def get_inventory_filtered(
        self, device_id, ent_physical_class=None, ent_physical_contained_in=None, missing_is_empty=False
    ):
        """
        Fetch filtered inventory from LibreNMS with optional filtering.

        Uses query parameters if supported, falls back to client-side filtering.

        Route: /api/v0/inventory/{device_id}

        Args:
            device_id: LibreNMS device ID
            ent_physical_class: Filter by entPhysicalClass (e.g., 'chassis', 'stack')
            ent_physical_contained_in: Filter by entPhysicalContainedIn (0=root, 1=first level, etc.)
            missing_is_empty: Read a 404 as an empty inventory instead of a failure. LibreNMS
                answers 404 for a device that holds no inventory rows, so a caller that has
                already established the device exists opts in here.

        Returns:
            tuple: (success: bool, inventory: list)

        Example:
            >>> api.get_inventory_filtered(22, ent_physical_class='chassis', ent_physical_contained_in=1)
            (True, [{'entPhysicalClass': 'chassis', ...}, ...])

        """
        logger.debug(
            f"get_inventory_filtered: device={device_id}, "
            f"class={ent_physical_class}, contained_in={ent_physical_contained_in}"
        )
        try:
            # Build query parameters for API filtering
            params = {}
            if ent_physical_class is not None:
                params["entPhysicalClass"] = ent_physical_class
            if ent_physical_contained_in is not None:
                params["entPhysicalContainedIn"] = str(ent_physical_contained_in)

            # Try the filtered endpoint first (non-/all)
            response = _session.get(
                f"{self.librenms_url}/api/v0/inventory/{device_id}",
                headers=self.headers,
                params=params,
                timeout=DEFAULT_API_TIMEOUT,
                verify=self.verify_ssl,
            )
            response.raise_for_status()

            data = response.json()
            if isinstance(data, dict) and data.get("status") == "ok":
                inventory = data.get("inventory")
                if not isinstance(inventory, list) or any(not isinstance(item, dict) for item in inventory):
                    msg = data.get("message")
                    return False, msg or "Unexpected response format: invalid 'inventory' payload"
                logger.debug(f"API returned {len(inventory)} items")

                # If we got results or didn't specify filters, return
                if inventory or not params:
                    return True, librenms_inventory_rows(inventory)

            # If filtered endpoint returned empty but we have filters,
            # try /all endpoint and filter client-side
            if params:
                logger.debug("Filtered inventory API returned no results, falling back to client-side filtering")
                success, all_inventory = self.get_device_inventory(device_id, missing_is_empty=missing_is_empty)

                if not success:
                    return False, all_inventory

                # Apply client-side filters
                filtered = all_inventory
                if ent_physical_class:
                    filtered = [item for item in filtered if item.get("entPhysicalClass") == ent_physical_class]
                if ent_physical_contained_in is not None:
                    # One number rule: "01" and 1 name one parent, and a fraction or a bool names none.
                    contained_in = entity_number(ent_physical_contained_in)
                    filtered = [
                        item
                        for item in filtered
                        if contained_in is not None
                        and entity_number(item.get("entPhysicalContainedIn")) == contained_in
                    ]

                return True, filtered

            # LibreNMS API v0 always returns JSON objects, so data is always
            # a dict here; the isinstance guard is purely defensive.
            if isinstance(data, dict):
                return False, data.get("message") or "Unexpected response format"
            return False, "Unexpected response format"

        except requests.exceptions.HTTPError as e:
            # Opt-in only: a blanket 404 mapping would hide a stale device id from every caller.
            if missing_is_empty and e.response is not None and e.response.status_code == HTTP_NOT_FOUND:
                logger.debug(f"Device {device_id} has no inventory entries")
                return True, []
            logger.warning(f"Failed to fetch filtered inventory: {e}")
            return False, str(e)
        except (requests.exceptions.RequestException, ValueError) as e:
            logger.warning(f"Failed to fetch filtered inventory: {e}")
            return False, str(e)

    def list_devices(self, filters=None):
        """
        List all devices from LibreNMS with optional filtering.

        Route: /api/v0/devices

        Args:
            filters (dict, optional): Filter parameters:
                - type: Device type filter (e.g., 'network', 'server', 'storage')
                - location_id: Location ID filter (numeric ID from LibreNMS)
                - hostname: Hostname filter (partial match)
                - os: Operating system filter
                - version: OS version filter
                - hardware: Hardware model filter
                - features: Features filter
                - device_id: Specific device ID
                - query: Search query (searches across multiple fields)

        Returns:
            tuple: (success: bool, data: list)

        Example device:
            {
                "device_id": 1,
                "hostname": "router01.example.com",
                "sysName": "router01",
                "ip": "192.168.1.1",
                "hardware": "Cisco C9300-48P",
                "version": "IOS 16.9.4",
                "location": "Datacenter 1",
                "status": 1,
                "status_reason": "",
                "ignore": 0,
                "disabled": 0,
                "uptime": 3153600,
                "os": "ios",
                "type": "network",
                "serial": "ABC123456789",
                "icon": "cisco.svg",
                ...
            }

        """
        try:
            params = {}
            if filters:
                # Build query parameters from filters
                for key, value in filters.items():
                    if value is not None and value != "":
                        params[key] = value

            response = _session.get(
                f"{self.librenms_url}/api/v0/devices",
                headers=self.headers,
                params=params,
                timeout=EXTENDED_API_TIMEOUT,
                verify=self.verify_ssl,
            )
            response.raise_for_status()
            result = response.json()
            if isinstance(result, dict) and result.get("status") == "ok":
                devices = result.get("devices")
                if not isinstance(devices, list):
                    msg = result.get("message")
                    return False, msg or "Unexpected response format: missing 'devices' list"
                if not all(isinstance(item, dict) for item in devices):
                    return False, "Unexpected response format: invalid item shape in 'devices'"
                return True, [normalized_device_row(device) for device in devices]

            # LibreNMS API v0 always returns JSON objects, so result is always
            # a dict here; the isinstance guard is purely defensive.
            if isinstance(result, dict):
                return False, result.get("message") or "Unexpected response format"
            return False, "Unexpected response format"
        except (requests.exceptions.RequestException, ValueError) as e:
            return False, str(e)

    # =========================================================================
    # VLAN Methods
    # =========================================================================

    def get_device_vlans(self, device_id: int) -> tuple[bool, list | str]:
        """
        Fetch all VLANs configured on a device using the resources endpoint.

        This method uses /api/v0/resources/vlans which includes the vlan_id
        primary key, unlike /api/v0/devices/{device_id}/vlans which omits it.

        Route: /api/v0/resources/vlans

        Args:
            device_id: LibreNMS device ID

        Returns:
            tuple: (success: bool, data: list of VLAN dicts or error string)

        Example VLAN:
            {
                "vlan_id": 123,
                "device_id": 1,
                "vlan_vlan": 50,
                "vlan_domain": 1,
                "vlan_name": "ORG_DATA",
                "vlan_type": "ethernet",
                "vlan_state": 1
            }

        """
        try:
            response = _session.get(
                f"{self.librenms_url}/api/v0/resources/vlans",
                headers=self.headers,
                timeout=DEFAULT_API_TIMEOUT,
                verify=self.verify_ssl,
            )
            response.raise_for_status()

            result = response.json()
            if isinstance(result, dict) and result.get("status") == "ok":
                all_vlans = result.get("vlans")
                if not isinstance(all_vlans, list):
                    msg = result.get("message")
                    return False, msg or "Unexpected response format: missing 'vlans' list"
                if not all(isinstance(v, dict) for v in all_vlans):
                    return False, "Unexpected response format: invalid item shape in 'vlans'"
                # Filter VLANs by device_id since resources endpoint returns all VLANs
                device_vlans = [v for v in all_vlans if str(v.get("device_id")) == str(device_id)]
                return True, device_vlans
            if isinstance(result, dict):
                return False, result.get("message") or "Unexpected response format"
            return False, "Unexpected response format"

        except requests.exceptions.HTTPError as e:
            if e.response.status_code == 404:
                return False, "VLANs resource not found"
            return False, f"HTTP error: {str(e)}"
        except (requests.exceptions.RequestException, ValueError) as e:
            return False, f"Error connecting to LibreNMS: {str(e)}"

    def get_serial_port_sensors(self, device_id: int, sensor_types: dict | None = None) -> tuple[bool, list | str]:
        """
        Return serial-port sensor records for a single device from LibreNMS.

        Why this fetches the *instance-wide* sensor table and filters it by device,
        rather than using a per-device call: LibreNMS offers no usable per-device route
        for these sensors.

        * ``/api/v0/resources/sensors`` takes no parameters (it is documented as
          "Input: None") — it always returns every sensor on the instance.
        * ``/api/v0/devices/{id}/sensors`` is not a LibreNMS route: it falls through to the
          ``{hostname}/{type}`` graph route and answers 500.
        * ``/api/v0/devices/{id}/health/state`` (the per-device path) returns only
          ``sensor_id`` + ``desc`` — it omits ``sensor_index``, which we need to derive
          the physical port number. Recovering it would require an N+1 fan-out
          (``/health/state/{sensor_id}`` per sensor — 49 calls for a 48-port Avocent).

        So the instance-wide table is the cheapest correct source. Each user-initiated cable
        refresh filters rows to ``device_id`` before validating their serial values. Cached cable
        page renders use the stored cable snapshot and do not call this method.

        Route: /api/v0/resources/sensors

        Args:
            device_id: LibreNMS device ID.
            sensor_types: Optional explicit recognition map overriding the
                ``SerialSensorTypePattern`` table — the data-shapes replay injection point (a
                recording is replayed with the map captured alongside it, on a host whose table
                may be empty or different).

        Returns:
            tuple: (success: bool, data: list of sensor dicts or error string)

        """
        if sensor_types is None:
            from netbox_librenms_plugin.serial_utils import get_serial_sensor_type_patterns

            sensor_types = get_serial_sensor_type_patterns()
        serial_types = sensor_types
        if not serial_types:
            return True, []
        return self._fetch_serial_port_sensors(device_id, sensor_types=serial_types)

    def _fetch_serial_port_sensors(self, device_id: int, sensor_types: dict | None = None) -> tuple[bool, list | str]:
        """
        Fetch the serial-port sensors of one device from the instance-wide sensor table.

        Args:
            device_id: LibreNMS device ID. Other devices' rows are skipped before their
                serial values are validated.
            sensor_types: Optional explicit recognition map; defaults to the
                ``SerialSensorTypePattern`` table's map.

        Returns:
            tuple: (success: bool, data: list of serial sensor dicts or error string)

        """
        from netbox_librenms_plugin.serial_utils import get_serial_sensor_type_patterns

        # Recognized serial sensor types are the keys of the {type: name pattern} map; the fetch
        # filter only needs membership, so ``in`` against the dict keys is sufficient here.
        serial_types = sensor_types if sensor_types is not None else get_serial_sensor_type_patterns()

        try:
            response = _session.get(
                f"{self.librenms_url}/api/v0/resources/sensors",
                headers=self.headers,
                timeout=EXTENDED_API_TIMEOUT,
                verify=self.verify_ssl,
            )
            response.raise_for_status()

            result = response.json()
            if not isinstance(result, dict):
                return False, "Unexpected response format"
            if result.get("status") != "ok":
                return False, result.get("message") or "Unexpected response format"
            all_sensors, list_error = self._extract_sensor_list(result)
            if all_sensors is None:
                return False, list_error
            return self._select_device_serial_sensors(all_sensors, device_id, serial_types, result)

        except requests.exceptions.HTTPError as e:
            if e.response.status_code == HTTP_NOT_FOUND:
                return self._classify_missing_sensors(e)
            return False, f"HTTP error: {str(e)}"
        except ValueError as e:
            # response.json() raises ValueError / requests JSONDecodeError on a non-JSON body.
            # JSONDecodeError subclasses BOTH ValueError and RequestException, so this must precede
            # the RequestException handler — otherwise a parse failure is mislabeled "connecting"
            # (mirrors get_port_stack).
            return False, f"Invalid JSON from LibreNMS: {str(e)}"
        except requests.exceptions.RequestException as e:
            return False, f"Error connecting to LibreNMS: {str(e)}"

    @staticmethod
    def _classify_missing_sensors(error) -> tuple[bool, list | str]:
        """Tell "this instance holds no sensors" apart from "this endpoint is missing"."""
        try:
            payload = error.response.json()
        except (TypeError, ValueError):
            payload = None
        message = payload.get("message") if isinstance(payload, dict) else None
        if isinstance(message, str) and LIBRENMS_NO_SENSORS_MESSAGE in message.lower():
            return True, []
        return False, "Sensors resource endpoint not found"

    @staticmethod
    def _extract_sensor_list(result: dict):
        """Return the response's sensor list, or ``(None, message)`` when the payload is malformed."""
        # Select by key presence first, then validate the selected value. The old
        # `result.get("sensors") or result.get("resources", [])` turned a missing list
        # ({"status": "ok"}) or a falsy-but-present one ({"sensors": ""}) into [], so a
        # malformed response was reported as a successful zero-sensor result.
        if "sensors" in result:
            all_sensors = result["sensors"]
        elif "resources" in result:
            all_sensors = result["resources"]
        else:
            return None, result.get("message") or "Unexpected response format: missing sensor list"
        if not isinstance(all_sensors, list):
            return None, result.get("message") or "Unexpected response format: missing sensor list"
        return all_sensors, None

    @staticmethod
    def _sensor_deleted_flag(sensor: dict) -> str | None:
        """Return the row's deleted flag as "0"/"1", or None when it is out of contract."""
        deleted = sensor.get("sensor_deleted", 0)
        if isinstance(deleted, int) and not isinstance(deleted, bool) and deleted in (0, 1):
            return str(deleted)
        if isinstance(deleted, str) and deleted in ("0", "1"):
            return deleted
        return None

    def _select_device_serial_sensors(
        self, all_sensors: list, device_id: int, serial_types, result: dict
    ) -> tuple[bool, list | str]:
        """Narrow the instance-wide sensor table to one device's live serial rows."""
        # This is an external boundary: a list payload doesn't guarantee every item is a dict.
        # Fail closed on a malformed item instead of filtering it out — silently dropping rows
        # would make a broken response indistinguishable from "no serial sensors" and skip
        # serial sync without surfacing the error. Mirrors the per-item validation in
        # get_device_inventory().
        if any(not isinstance(s, dict) for s in all_sensors):
            logger.warning("Unexpected sensors response for %s: non-dict sensor item", self.server_key)
            return False, result.get("message") or "Unexpected response format: invalid sensor item"

        serial_sensors = []
        unreadable_sensor_types = 0
        for sensor in all_sensors:
            sensor_type = sensor.get("sensor_type")
            # A non-string sensor_type names no serial type and would raise TypeError on the
            # membership test; skip the row rather than fail every device's refresh.
            if not isinstance(sensor_type, str):
                unreadable_sensor_types += 1
                continue
            # Narrow to this device's serial subset BEFORE validating the rest of the row. This
            # endpoint returns every sensor on the instance, so a temperature probe with an
            # out-of-contract sensor_id would otherwise fail the whole serial refresh.
            if sensor_type not in serial_types or str(sensor.get("device_id")) != str(device_id):
                continue
            deleted = self._sensor_deleted_flag(sensor)
            if deleted is None:
                logger.warning("Unexpected sensors response for %s: invalid sensor_deleted", self.server_key)
                return False, result.get("message") or "Unexpected response format: invalid sensor_deleted"
            if deleted == "1":
                continue
            sensor_id = self._normalize_librenms_id(sensor.get("sensor_id"))
            if sensor_id is None:
                logger.warning("Unexpected sensors response for %s: invalid sensor_id", self.server_key)
                return False, result.get("message") or "Unexpected response format: invalid sensor_id"
            serial_sensors.append({**sensor, "sensor_id": sensor_id})
        if unreadable_sensor_types:
            logger.warning(
                "Skipped %s sensor(s) with a non-string sensor_type for %s",
                unreadable_sensor_types,
                self.server_key,
            )
        return True, serial_sensors

    def get_port_vlan_details(self, port_id: int) -> tuple[bool, dict | str]:
        """
        Fetch detailed VLAN associations for a single port.

        Required for trunk ports to get the tagged VLANs list.

        Route: /api/v0/ports/{port_id}?with=vlans

        Args:
            port_id: LibreNMS port ID

        Returns:
            tuple: (success: bool, data: port dict with vlans array or error string)

        Example port:
            {
                "port_id": 227011,
                "ifName": "Te1/1/1",
                "ifVlan": "90",
                "ifTrunk": "dot1Q",
                "vlans": [
                    {"vlan": 90, "untagged": 1, "state": "unknown"},
                    {"vlan": 50, "untagged": 0, "state": "forwarding"}
                ]
            }

        """
        try:
            response = _session.get(
                f"{self.librenms_url}/api/v0/ports/{port_id}",
                headers=self.headers,
                params={"with": "vlans"},
                timeout=DEFAULT_API_TIMEOUT,
                verify=self.verify_ssl,
            )
            response.raise_for_status()

            result = response.json()
            if not isinstance(result, dict):
                return False, "Unexpected response format"
            if result.get("status") != "ok":
                msg = result.get("message") or f"LibreNMS returned status={result.get('status')!r} for port"
                return False, msg
            port_data = result.get("port")
            if not isinstance(port_data, list):
                return False, result.get("message") or "Unexpected response format: missing 'port' list"
            if not port_data:
                return False, "Port not found"
            if not isinstance(port_data[0], dict):
                return False, "Unexpected response format: invalid 'port' entry"
            return True, port_data[0]

        except requests.exceptions.HTTPError as e:
            if e.response.status_code == 404:
                return False, "Port not found in LibreNMS"
            return False, f"HTTP error: {str(e)}"
        except (requests.exceptions.RequestException, ValueError) as e:
            return False, f"Error connecting to LibreNMS: {str(e)}"

    def parse_port_vlan_data(self, port_data: dict, interface_name_field: str = "ifName") -> dict:
        """
        Transform LibreNMS port VLAN data into normalized structure.

        Args:
            port_data: Raw port dict from LibreNMS API
            interface_name_field: Field to use for interface name ('ifName' or 'ifDescr')

        Returns:
            dict: Normalized structure with:
                - port_id: int
                - interface_name: str (value from interface_name_field)
                - ifName: str (always included for reference)
                - ifDescr: str (always included for reference)
                - mode: 'access' | 'tagged' | None
                - untagged_vlan: int | None
                - tagged_vlans: list[int]

        """
        port_id = port_data.get("port_id")
        if_name = port_data.get("ifName", "")
        if_descr = port_data.get("ifDescr", "")
        interface_name = port_data.get(interface_name_field, "") or if_name
        if_vlan = port_data.get("ifVlan", "")
        # LibreNMS reports a port without a VLAN as ifVlan 0 or "0", as well as "" or null.
        if if_vlan in (0, "0"):
            if_vlan = ""
        if_trunk = port_data.get("ifTrunk")

        # Determine 802.1Q mode
        if not if_vlan:
            mode = None
        elif if_trunk == "dot1Q":
            mode = "tagged"
        else:
            mode = "access"

        # Parse VLAN assignments from vlans array if present
        vlans_data = port_data.get("vlans", [])
        untagged_vlan = None
        tagged_vlans = []

        if isinstance(vlans_data, list) and vlans_data:
            # Parse from detailed vlans array
            for vlan_entry in vlans_data:
                if not isinstance(vlan_entry, dict):
                    continue
                vlan_id = vlan_entry.get("vlan")
                if vlan_id is None:
                    continue
                try:
                    vlan_id = int(vlan_id)
                except (ValueError, TypeError):
                    continue
                if vlan_entry.get("untagged") == 1:
                    untagged_vlan = vlan_id
                else:
                    tagged_vlans.append(vlan_id)
        elif if_vlan:
            # Fallback to ifVlan field for basic port info
            try:
                untagged_vlan = int(if_vlan)
            except (ValueError, TypeError):
                pass

        return {
            "port_id": port_id,
            "interface_name": interface_name,
            "ifName": if_name,
            "ifDescr": if_descr,
            "mode": mode,
            "untagged_vlan": untagged_vlan,
            "tagged_vlans": sorted(tagged_vlans),
        }
