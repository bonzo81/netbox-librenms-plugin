"""HTMX endpoints and POST handlers for importing LibreNMS devices."""

import json
import logging
import re
from dataclasses import astuple, replace
from urllib.parse import parse_qs, urlencode, urlparse

import netaddr
from django.contrib import messages
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied, ValidationError
from django.db import DatabaseError, DataError, IntegrityError, transaction
from django.http import HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.html import escape, format_html
from django.utils.safestring import mark_safe
from django.views import View

from netbox_librenms_plugin.constants import OOB_TYPES
from netbox_librenms_plugin.identity_replacement import (
    INTENT_FIELD,
    IdentityReplacementIntent,
    InvalidIdentityReplacementIntent,
    load_identity_replacement_intent,
    sign_identity_replacement_intent,
)
from netbox_librenms_plugin.identity_rule import (
    ANOTHER_DEVICE_ROW,
    REFUSALS,
    CheckedRow,
    Declared,
    Reason,
    RowFacts,
    lacks_address,
    log_refusal,
    merge_trigger_verdict,
    recheck,
)
from netbox_librenms_plugin.import_plan import (
    DECLARED_LABELS,
    PRESELECTED_DECLARED,
    ClusterPlacement,
    DeviceTarget,
    HostPlacement,
    ImportRowIntent,
    InvalidImportIntent,
    MatchedSitePlacement,
    VMPlacementMethod,
    compile_import_row_plan,
    parse_import_row_intent,
    parse_import_row_plan,
    partition_import_plans,
    serialize_import_plans,
)
from netbox_librenms_plugin.import_utils import (
    bulk_import_devices,
    bulk_import_vms,
    classify_bulk_precheck,
    detect_bulk_collisions,
    detect_collisions_for_device_ids,
    fetch_device_with_cache,
    forget_device_row,
    get_librenms_device_by_id,
    get_virtual_chassis_data,
    required_import_permissions,
    scope_bulk_collisions,
    scope_validation_disclosure,
    scope_validation_disclosures,
    validate_device_for_import,
    visible_object_label,
)
from netbox_librenms_plugin.import_utils.device_operations import (
    _describe_existing_librenms_link,
    attach_basis_holds,
    effective_import_device_type,
    identity_blocks_import,
    import_permission_refusal,
    import_permissions,
    import_refusal,
    match_import_device_type,
)
from netbox_librenms_plugin.import_utils.naming import _resolve_device_name
from netbox_librenms_plugin.import_utils.permissions import VM_IMPORT_PERMISSIONS
from netbox_librenms_plugin.import_utils.virtual_chassis import (
    VCNumberingError,
    load_numbering_rules,
    numbering_refusal_text,
    prepare_virtual_chassis,
    unnumbered_virtual_chassis,
)
from netbox_librenms_plugin.import_validation_helpers import (
    VM_SITE_PLACEMENT_ISSUE,
    VM_PLACEMENT_ISSUES,
    apply_cluster_to_validation,
    apply_host_to_validation,
    apply_rack_to_validation,
    apply_role_to_validation,
    merge_candidate_pks,
    remove_validation_issue,
    reset_cluster,
    set_missing_vm_placement,
)
from netbox_librenms_plugin.ip_addressing import parse_host_address
from netbox_librenms_plugin.librenms_api import LibreNMSAPI
from netbox_librenms_plugin.models import RuleConfigurationError
from netbox_librenms_plugin.platform_versions import (
    NewOSPlatform,
    PlatformFacts,
    PlatformState,
    add_platform_grant_is_constrained,
    apply_platform,
    assess_platform,
    create_os_platform,
    map_os_platform,
    named_platform,
    platform_label,
    platform_reports,
    platform_version_tracking_enabled,
    platform_visible,
    reason_text,
    target_label,
)
from netbox_librenms_plugin.serial_identity import (
    SerialRules,
    assignment_lock,
    display,
    is_sole_holder,
    lock_chassis_of,
)
from netbox_librenms_plugin.server_mappings import (
    AmbiguousLibreNMSIdError,
    ContainerStatus,
    attach_oob,
    convert_legacy,
    link_import,
    lock_librenms_id_assignment,
    merge_geometry,
    merge_links,
    persist_mapping,
    persist_merge,
    promote_to_host,
    read_mapping,
    require_merge_verdicts,
)
from netbox_librenms_plugin.server_selection import get_librenms_sync_device, parse_configured_server_key
from netbox_librenms_plugin.tables.device_status import DeviceImportTable
from netbox_librenms_plugin.transactions import (
    atomic_with_events,
    classify_conflict,
    lock_and_snapshot,
    update_existing_row,
)
from netbox_librenms_plugin.utils import (
    CREATE_MISSING_INTERFACES_PREFERENCE,
    IMPORT_CONTEXT_COLUMNS_PREFERENCE,
    INTERFACE_SYNC_OPTIONS_PREFERENCE,
    LIBRENMS_SERVER_UNCONFIGURED,
    SET_PRIMARY_IP_PREFERENCE,
    coerce_model_pk,
    coerce_positive_int,
    exception_text_for,
    resolve_naming_preferences,
    save_interface_name_preference,
    save_user_pref,
    set_device_ip_fk,
    validate_import_context_columns,
    validate_interface_sync_options,
    validation_error_detail,
)
from netbox_librenms_plugin.views.imports.offers import (
    ATTACH_BASIS_LOST,
    CONVERT_FIRST,
    DEVICE_GONE,
    FIELD_ACTIONS,
    HOST_ACTIONS,
    NOT_CHANGEABLE,
    SAME_SYNC_DEVICE,
    SERIAL_USE,
    VALUE_NOT_OFFERED,
    Action,
    Merge,
    OfferIntent,
    Promote,
    Step,
    checked_import_row,
    field_refusal,
    host_match_refusal,
    import_offers,
    needs_declared,
)
from netbox_librenms_plugin.views.imports.oob_ip import (
    OOB_IP_TEXTS,
    OobIpReason,
    address_is_free_for,
    decide_oob_ip,
    find_oob_address,
    may_add,
    usable_oob_interfaces,
)
from netbox_librenms_plugin.views.imports.serials import (
    SERIAL_MATCH_LOST,
    SerialUse,
    lock_serials,
    serial_state,
    set_row_values,
)
from netbox_librenms_plugin.views.imports.shown import (
    SHOWN_CHANGED,
    SHOWN_FIELD,
    shown_digest,
    shown_fields,
    shown_is_current,
)
from netbox_librenms_plugin.views.mixins import (
    LibreNMSAPIMixin,
    LibreNMSPermissionMixin,
    NetBoxObjectPermissionMixin,
    _htmx_error_response,
)

logger = logging.getLogger(__name__)

# A renderer that gets no row reads LibreNMS itself; a None row is a read that found no device.
_NOT_READ = object()

# The locked refusal of a serial-verified ID migration; the pre-lock check has its own text.
MIGRATION_SERIAL_NOT_SOLE_HOLDER = (
    "Serial number not confirmed: the device does not hold the LibreNMS serial, or another "
    "device holds it too. Check the force checkbox to migrate without serial verification."
)


def _import_page_url(server_key):
    """Return the cleared import page URL for one active server."""
    base_url = reverse("plugins:netbox_librenms_plugin:librenms_import")
    return f"{base_url}?{urlencode({'server_key': server_key})}"


def _invalid_import_page_url(data):
    """Return an import URL that preserves an invalid submitted server state."""
    base_url = reverse("plugins:netbox_librenms_plugin:librenms_import")
    values = data.getlist("server_key") or [""]
    return f"{base_url}?{urlencode([('server_key', value) for value in values])}"


def _attach_messages_oob(response, request):
    """
    Append a single OOB-swap toast container to an HTMX response.

    NetBox's standard ``inc/messages.html`` renders a
    ``<div id="django-messages" hx-swap-oob="true">`` with one Bootstrap toast per
    pending Django message. Including this snippet inside per-row partials causes
    problems on multi-row OOB responses because each render emits a matching
    ``id="django-messages"`` div and the LAST swap (typically empty once messages
    have been consumed by an earlier render) wipes the toasts.

    Centralising the include here guarantees a single render per HTMX response so
    toasts always make it to NetBox's afterSettle ``initMessages()`` hook.

    Args:
        response: The HTMX response whose content the toast container is appended to.
        request: The current HTTP request (source of pending Django messages).

    Returns:
        The response, unchanged when it has no byte content or nothing is queued.

    """
    if response is None or not hasattr(response, "content"):
        return response
    if not isinstance(response.content, (bytes, bytearray)):
        return response
    # Skip the OOB swap when nothing is queued: an empty #django-messages container
    # would replace (and wipe) toasts already visible on the page from an earlier action.
    # Iterating the storage marks it consumed; restore used=False after peeking so the
    # toast render below (or the page's own renderer) still emits the messages.
    storage = messages.get_messages(request)
    pending = list(storage)
    # ``get_messages`` returns a bare ``list`` (no ``.used``) when no message-storage
    # middleware ran (e.g. RequestFactory requests); a real request always has a storage
    # backend. Guard so re-marking the storage unconsumed can't AttributeError.
    if hasattr(storage, "used"):
        storage.used = False
    if not pending:
        return response
    try:
        rendered = render_to_string("inc/messages.html", request=request)
    except Exception:  # pragma: no cover - defensive: don't break HTMX response on render error
        logger.debug("Failed to render inc/messages.html for OOB toast attach", exc_info=True)
        return response
    # Compose the two trusted HTML fragments (existing response bytes + the rendered
    # inc/messages.html) through format_html()/mark_safe() — the repo's CodeQL-safe HTML
    # envelope — rather than concatenating raw bytes.
    response.content = format_html(
        "{}{}",
        mark_safe(response.content.decode(response.charset)),
        mark_safe(rendered),
    ).encode(response.charset)
    return response


# Only these two are ever posted; ``existing._meta.model_name`` produces them.
_SUPPORTED_EXISTING_OBJECT_TYPES = frozenset({"device", "virtualmachine"})
_MAPPING_ACTION_LABELS = {
    Action.LINK: "Link to LibreNMS",
    Action.UPDATE: "Update and link",
    Action.UPDATE_SERIAL: "Update serial and link",
}

# Existing-interface names that look like an OOB/management port, used to pre-select the
# OOB-attach interface suggestion. Compiled once at import; see _suggest_oob_interface().
# Derived from OOB_TYPES (the single source of truth for OOB controller types — so a new type can't
# silently drift out of the UI suggestion, as "cimc" had) plus the interface-name-only mgmt tokens.
_OOB_INTERFACE_NAME_TOKENS = (*OOB_TYPES, "mgmt", "management")
# Anchor on word boundaries with an optional trailing index, mirroring constants.OOB_TYPE_PATTERN
# (\b(...)\d*\b). Without \b the tokens matched as bare substrings, so a name merely CONTAINING a
# token (e.g. "bmcswitch-uplink", "submgmt") was wrongly pre-selected as the OOB-IP interface.
_OOB_INTERFACE_NAME_PATTERN = re.compile(
    r"\b(" + "|".join(re.escape(token) for token in _OOB_INTERFACE_NAME_TOKENS) + r")\d*\b", re.IGNORECASE
)

_TRUTHY_VALUES = {"1", "true", "on", "yes"}
_FALSY_VALUES = {"0", "false", "off", "no", ""}


def _parse_boolish(value) -> bool | None:
    """Parse common form/query boolean values. Return None when value is unset/unknown."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value

    normalized = str(value).strip().lower()
    if normalized in _TRUTHY_VALUES:
        return True
    if normalized in _FALSY_VALUES:
        return False
    return None


def _resolve_vc_detection_enabled(request) -> bool:
    """
    Resolve VC detection preference from request payloads.

    Resolution order:
    1. Explicit POST enable_vc_detection
    2. Explicit GET enable_vc_detection
    3. return_url query param fallback (POST, then GET)
    4. Default False

    Args:
        request (HttpRequest): The HTTP request that contains the preference values.

    Returns:
        bool: Whether VC detection is enabled.

    """
    for source in (request.POST, request.GET):
        parsed = _parse_boolish(source.get("enable_vc_detection"))
        if parsed is not None:
            return parsed

    for source in (request.POST, request.GET):
        return_url = source.get("return_url")
        if not return_url:
            continue
        query = parse_qs(urlparse(return_url).query)

        parsed = _parse_boolish((query.get("enable_vc_detection") or [None])[-1])
        if parsed is not None:
            return parsed

    return False


def _invalid_import_intent_response(request, device_id: int) -> HttpResponse | None:
    """Return an HTMX error for malformed row intent, or None when the intent is valid."""
    data = request.POST if request.method == "POST" else request.GET
    try:
        parse_import_row_intent(data, device_id)
    except InvalidImportIntent as exc:
        return _htmx_error_response(str(exc))
    return None


def _render_identity_replacement_confirmation(request, obj, action, force, conflict, selections) -> HttpResponse:
    """
    Offer the signed confirmation for one blocked same-server identity replacement.

    Args:
        request: The current HTMX request.
        obj: The Device or VirtualMachine whose mapping would change.
        action: The mapping action that was blocked.
        force: Whether the blocked action carried the device-type force flag.
        conflict: The :class:`SameServerIdentityConflict` of the offer.
        selections (ImportRowIntent): The choices that the open dialog was validated with.

    Returns:
        HttpResponse: The confirmation dialog, swapped over the open modal.

    """
    intent = IdentityReplacementIntent(
        user_pk=request.user.pk,
        object_type=obj._meta.model_name,
        object_pk=obj.pk,
        server_key=conflict.server_key,
        action=action,
        force=force,
        current_host_id=conflict.current_host_id,
        proposed_host_id=conflict.proposed_host_id,
    )
    use_sysname, strip_domain = resolve_naming_preferences(request)
    # Identity and labels come from the stored row, never from the posted form.
    response = render(
        request,
        "netbox_librenms_plugin/htmx/identity_replacement_confirm.html",
        {
            "intent_field": INTENT_FIELD,
            "intent_token": sign_identity_replacement_intent(intent),
            "confirm_url": request.path,
            "object_label": obj._meta.verbose_name,
            "object_name": str(obj),
            "server_key": conflict.server_key,
            "server_display_name": LibreNMSAPI.get_available_servers().get(conflict.server_key, conflict.server_key),
            "current_host_id": conflict.current_host_id,
            "proposed_host_id": conflict.proposed_host_id,
            "action_label": _MAPPING_ACTION_LABELS[action],
            "shown_fields": shown_fields(
                request.POST[SHOWN_FIELD], selections, use_sysname=use_sysname, strip_domain=strip_domain
            ),
        },
    )
    # OOB-only payload: leave the row the action was posted from untouched.
    response["HX-Reswap"] = "none"
    return response


def _rebind_or_htmx_error(view, request) -> HttpResponse | None:
    """
    Rebind ``view.librenms_api`` to the POSTed ``server_key``, failing closed.

    Base/import HTMX endpoints must re-scope the client to the tab the user acted on before any
    live lookup. Returns an :func:`_htmx_error_response` toast when the posted key is
    blank/unknown/misconfigured (so a missing or broken default can't 500 via the lazy
    ``librenms_api`` property), else ``None`` so the caller proceeds.

    Args:
        view: The view instance providing ``rebind_api_for_server``.
        request: The current request (source of the ``server_key`` POST param).

    Returns:
        HttpResponse | None: An HTMX error toast when the rebind fails closed, else ``None``.

    """
    if _rebind_configured_import_server(view, request.POST) is None:
        return _htmx_error_response("Selected LibreNMS server is no longer configured.")
    return None


def _rebind_configured_import_server(view, data) -> str | None:
    """Bind one exact configured import server without falling back."""
    parsed_server = parse_configured_server_key(data)
    if parsed_server.server_key is None:
        return None

    cached_api = getattr(view, "_librenms_api", None)
    if cached_api is not None and cached_api.server_key == parsed_server.server_key:
        return parsed_server.server_key
    return view.rebind_api_for_server(parsed_server.server_key)


def _mapping_change_is_allowed(view, model, pk) -> bool:
    """Return whether the current user may change the resolved mapping row."""
    return view.restricted_queryset(model, "change").filter(pk=pk).exists()


_MAPPING_CREATED_CONCURRENTLY = "Mapping was created concurrently. Please try again."


def _write_mapping_in_scope(view, model, lookup, duplicate_message, *, field, target, existing_mapping, create):
    """
    Run ``_write_mapping_rows`` in one atomic block, and return its error answer, or None.

    A lock conflict propagates, so the lock-conflict middleware gives the "try again" answer.
    """
    try:
        with transaction.atomic():
            return _write_mapping_rows(
                view,
                model,
                lookup,
                duplicate_message,
                field=field,
                target=target,
                existing_mapping=existing_mapping,
                create=create,
            )
    except (ValidationError, IntegrityError) as exc:
        if classify_conflict(exc):
            raise
        logger.exception("%s: failed to save mapping: %s", type(view).__name__, exc)
        return _htmx_error_response("Error saving mapping. Please try again.")


def _write_mapping_rows(view, model, lookup, duplicate_message, *, field, target, existing_mapping, create):
    """
    Point the one mapping of *lookup* at *target*, or create it with ``create()`` when it does not exist.

    Shared by the device-type and platform mapping views so the permission guarantee cannot drift
    between two copies. The duplicate check has to see every row, so it reads unlocked and by pk
    only. The row is then locked only inside the change scope (``update_existing_row``): locking
    first would let a caller pin a row it cannot see and stall concurrent work on it.

    Args:
        view: The calling view, for ``restricted_queryset`` and the permission check.
        model: The mapping model.
        lookup: Filter kwargs identifying the mapping's natural key.
        duplicate_message: Error text shown when more than one row matches.
        field (str): The mapping's target field.
        target (Model): The object that the mapping must point at.
        existing_mapping (Model | None): The mapping that the upfront read found.
        create (Callable[[], Model]): Creates the mapping.

    Returns:
        HttpResponse | None: The error answer when the caller must stop, else None.

    """
    present_pks = list(model.objects.filter(**lookup).values_list("pk", flat=True)[:2])
    if len(present_pks) > 1:
        return _htmx_error_response(duplicate_message)
    if not present_pks:
        if existing_mapping:
            # The mapping was deleted after the upfront read, so this is a create: it needs 'add'.
            view.required_object_permissions = {"POST": [("view", type(target)), ("add", model)]}
            if error := view.require_object_permissions("POST"):
                return error
        try:
            create()
        except IntegrityError:
            # A concurrent request created it: select_for_update() cannot lock an absent row.
            return _htmx_error_response(_MAPPING_CREATED_CONCURRENTLY)
        except ValidationError:
            # full_clean() on save found the row that a concurrent request committed after the read above.
            if not model.objects.filter(**lookup).exists():
                raise
            return _htmx_error_response(_MAPPING_CREATED_CONCURRENTLY)
        return None

    def point_at_target(row):
        if getattr(row, f"{field}_id") == target.pk:
            return False
        setattr(row, field, target)

    try:
        # The change scope is the permission check: a row that a concurrent request created is changed only inside it.
        update_existing_row(view.restricted_queryset(model, "change").filter(pk=present_pks[0]), point_at_target)
    except model.DoesNotExist:
        if not existing_mapping:
            return _htmx_error_response(_MAPPING_CREATED_CONCURRENTLY)
        # The row left this caller's change scope (or was deleted) after the unlocked read.
        return _htmx_error_response("Existing mapping is no longer available.")
    return None


def _lock_librenms_id_assignment_target(view, target_model, target_pk, librenms_id, server_key):
    """Lock the chassis of a Device target, one server/ID claim and the target; reject ownership across models."""
    from dcim.models import Device
    from virtualization.models import VirtualMachine as NetBoxVM

    if target_model is Device:
        lock_chassis_of(target_pk)
    try:
        locked_target, id_conflict = lock_librenms_id_assignment(
            librenms_id,
            server_key,
            owner_queryset=view.restricted_queryset(target_model, "change"),
            owner_pk=target_pk,
        )
    except ObjectDoesNotExist:
        object_label = "VM" if target_model is NetBoxVM else "Device"
        return None, _htmx_error_response(f"{object_label} no longer exists; it may have been deleted concurrently.")
    except AmbiguousLibreNMSIdError:
        return None, _htmx_error_response(
            f"LibreNMS ID {librenms_id} is ambiguous. Resolve the duplicate assignment before changing the mapping."
        )
    if id_conflict is not None:
        visible = visible_object_label(id_conflict, view.request.user)
        if visible is None:
            return None, _htmx_error_response(REFUSALS[Reason.IDENTITY_OWNED])
        object_label, conflict_name = visible
        return None, _htmx_error_response(
            f"LibreNMS ID conflict: ID {librenms_id} is already assigned to {object_label} "
            f"'{conflict_name}' (ID: {id_conflict.pk})"
        )

    return locked_target, None


def _identity_refusal_response(verdict) -> HttpResponse:
    """Log a verdict that refuses on the locked rows, and return its fixed text."""
    log_refusal(verdict)
    return _htmx_error_response(verdict.refusal)


# The link that the action was offered for is no longer there.
_IDENTITY_CHANGED = REFUSALS[Reason.IDENTITY_CHANGED]


class _OobIpRefused(Exception):
    """The attach sets no OOB IP; the savepoint around it rolls back."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def _hold_device_row(device_pk) -> None:
    """Lock the Device row *device_pk* ``FOR NO KEY UPDATE`` until the transaction ends; a deleted row locks nothing."""
    from dcim.models import Device

    list(Device.objects.select_for_update(no_key=True, of=("self",)).filter(pk=device_pk).values_list("pk"))


def _save_device(
    device, update_fields: list[str], *, checked: CheckedRow, request=None, mapping=None
) -> HttpResponse | None:
    """
    Save *update_fields* and *mapping* of *device* from the LibreNMS row *checked*; see :func:`_save_fields`.

    The identity rule decides *checked* again on the locked row, so the row that a write uses is still the
    host, or the controller, of *device*.
    """
    return _save_fields(device, update_fields, checked=checked, request=request, mapping=mapping)


@transaction.atomic
def _save_fields(device, update_fields, *, checked: CheckedRow | None, request, mapping) -> HttpResponse | None:
    """
    Save the columns *update_fields* of a Device or VirtualMachine row, returning an HttpResponse on failure or None on success.

    The call uses ``save(update_fields=...)``, which writes only those columns and ``last_updated``
    and bypasses ``full_clean()``. The row may carry pre-existing inconsistencies on *other* fields
    (e.g. a legacy ``face`` value left behind after a rack was cleared), and a validation of those
    untouched fields would block legitimate updates. The row is read again under its lock, its
    before-state is recorded, and the callers' values of *update_fields* are copied to it.
    *mapping*, a mapping change that the caller built on its locked row, is persisted in the same
    save: its identities are claimed again and their owners checked first.

    Args:
        device: The NetBox Device or VirtualMachine to persist.
        update_fields (list[str]): The columns to write, apart from the mapping.
        checked (CheckedRow | None): The LibreNMS row of *device*; None only for a merge, which has a verdict
            for each ID that it moves.
        request: The current HTTP request; when it is an HTMX request, errors are
            returned via ``_htmx_error_response()`` so modal swap/toast flows remain
            intact, otherwise plain ``HttpResponse`` status codes are used.
        mapping (MappingChange | None): The row's mapping change.

    Returns:
        HttpResponse | None: An error response on failure, or None on success.

    """

    def _err(msg: str, status: int) -> HttpResponse:
        if request is not None and request.htmx:
            return _htmx_error_response(msg)
        return HttpResponse(escape(msg), status=status)

    try:
        stored = lock_and_snapshot(type(device).objects.filter(pk=device.pk))
    except ObjectDoesNotExist:
        return _err("Could not save: the record may have been changed or deleted; refresh and retry.", 409)
    if checked is not None:
        verdict = recheck(checked, stored, values={name: getattr(device, name) for name in update_fields})
        if not verdict.allowed:
            log_refusal(verdict)
            return _err(verdict.refusal, 409)
    for name in update_fields:
        field = device._meta.get_field(name)
        setattr(stored, field.attname, getattr(device, field.attname))

    def write(row, mapping_fields=frozenset()):
        if refusal := field_refusal(row, update_fields):
            return _htmx_error_response(refusal)
        try:
            row.save(update_fields=[*update_fields, *mapping_fields, "last_updated"])
        except IntegrityError:
            logger.exception("Integrity error saving device pk=%s", getattr(device, "pk", None))
            return _err("Could not save: a database integrity constraint was violated.", 409)
        except ValidationError as exc:
            logger.warning(
                "Validation error saving %s pk=%s: %s", type(device).__name__, device.pk, validation_error_detail(exc)
            )
            user = getattr(request, "user", None)
            return _err(f"Validation error: {exception_text_for(exc, type(device), user)}", 400)
        except DataError:
            # save(update_fields=...) skips full_clean(), so an overlong/invalid value
            # from LibreNMS (e.g. a hostname past Device.name max_length) reaches the DB
            # and raises DataError. Convert it to a clean toast instead of a 500.
            logger.exception("Data error saving device pk=%s", getattr(device, "pk", None))
            return _err("Could not save: a field value is invalid (for example, too long).", 400)
        except DatabaseError as exc:
            if classify_conflict(exc):
                raise
            # Catch-all for any other backend-level failure during the UPDATE (a lock conflict goes
            # to the middleware; a connection drop, a backend that signals a 0-row forced UPDATE, etc.). Note: a
            # plain save(update_fields=...) against a concurrently-deleted row does NOT reliably
            # raise on Django 6.0 — it issues an UPDATE that affects 0 rows silently — so this is
            # a defensive backstop, not a guaranteed concurrent-delete signal. Several callers
            # don't re-lock the row first, so surface whatever does surface as a toast rather than
            # a 500. (Must follow the IntegrityError / DataError handlers above — both subclass
            # DatabaseError.)
            logger.exception("Database error saving device pk=%s", getattr(device, "pk", None))
            return _err("Could not save: the record may have been changed or deleted; refresh and retry.", 409)
        return None

    if mapping is None:
        return write(stored)
    return persist_mapping(stored, mapping, write=write)


class _MergeRefused(Exception):
    """A merge row's save refused; the response is shown after the merge group rolled back."""

    def __init__(self, response):
        super().__init__("A merge row's save refused.")
        self.response = response


def _save_merge_group(merge, *, verdicts, winner, donor, winner_sync, donor_sync, oob_ip_moved, request) -> None:
    """
    Save the locked rows of *merge*: the mappings of the two sync devices and, when it moved, the OOB IP of the pair.

    The rows belong to two chassis, so no single LibreNMS row covers them. *verdicts* must allow each ID that
    *merge* moves. Only the mapping and ``oob_ip`` are written, because the rows can hold older
    inconsistencies that have nothing to do with the merge.

    Raises:
        _MergeRefused: A row was not saved; the group rolled back.
        ValueError: *verdicts* does not cover a moved ID.

    """
    require_merge_verdicts(merge, winner_sync, verdicts)
    oob_ip_pks = {winner.pk, donor.pk} if oob_ip_moved else set()
    # The donor releases the unique oob_ip before the winner claims it. A device that is its own sync device is saved once.
    save_order = {device.pk: device for device in (donor, donor_sync, winner_sync)}
    save_order.pop(winner.pk, None)
    save_order[winner.pk] = winner

    def save_group():
        for pk, device in save_order.items():
            fields = ["oob_ip"] if pk in oob_ip_pks else []
            mapping = merge.change_for(device)
            if not fields and mapping is None:
                continue
            if error := _save_fields(device, fields, checked=None, request=request, mapping=mapping):
                raise _MergeRefused(error)

    persist_merge(merge, write=save_group)


def _save_mapping_only(row, mapping_fields):
    """Save only the mapping: an ID-only write must not gate on the row's other fields."""
    row.save(update_fields=[*mapping_fields, "last_updated"])


class DeviceImportHelperMixin:
    """Mixin providing common validation and rendering helpers for device import views."""

    def _forget_import_row(self, device_id):
        forget_device_row(device_id, self.librenms_api.server_key)

    def read_live_row(self, device_id):
        """
        Return ``(row, None)`` with the live LibreNMS row of *device_id*, or ``(None, refusal text)``.

        Only a write request drops the cached search row, which can hold older facts than this read.
        """
        if self.request.method == "POST":
            self._forget_import_row(device_id)
        found, row = self.librenms_api.get_device_info(device_id, use_cache=False)
        if not found:
            return None, "Device not found in LibreNMS." if row is None else f"{row.message} Try again."
        return row, None

    def get_live_validated_device(self, device_id, request):
        """
        Validate the live LibreNMS row for a request that comes from an open dialog.

        The target and the facts come from the same answer. A request whose dialog showed other data is refused.

        Returns:
            tuple: The LibreNMS device, the validation, the parsed intent and None; or three times None and the
                error response.

        """
        row, refusal = self.read_live_row(device_id)
        if refusal is not None:
            return None, None, None, _htmx_error_response(refusal)
        row, validation, selections = self.get_validated_device_with_selections(device_id, request, libre_device=row)
        digest = shown_digest(request, row, validation, self.librenms_api.server_key)
        if not shown_is_current(request.POST if request.method == "POST" else request.GET, digest):
            return None, None, None, _htmx_error_response(SHOWN_CHANGED)
        return row, validation, selections, None

    def get_validated_device_with_selections(
        self, device_id: int, request, *, libre_device=_NOT_READ
    ) -> tuple[dict | None, dict | None, ImportRowIntent]:
        """
        Get LibreNMS device, validate it, and apply user selections.

        Consolidates the common pattern across all device import update views.

        Args:
            device_id: LibreNMS device ID.
            request: Django request object.
            libre_device: Optional pre-fetched LibreNMS device data; None is a read that found no device.
                The LibreNMS side is invariant within a single request, so the post-commit re-validation after a
                promote/merge can pass the device fetched earlier to skip a redundant
                ``fetch_device_with_cache`` call. The NetBox-side ``validate_device_for_import``
                is still re-run so the refreshed row reflects the just-committed state.

        Returns:
            tuple: The LibreNMS device, validation, and parsed intent. The first two
                values are None when the device is not found.

        """
        # Reuse a caller-supplied device, else use cached device data from the table load
        # (both eliminate redundant API calls).
        if libre_device is _NOT_READ:
            libre_device = fetch_device_with_cache(device_id, self.librenms_api)

        if not libre_device:
            return (
                None,
                None,
                parse_import_row_intent(
                    request.POST if request.method == "POST" else request.GET,
                    device_id,
                ),
            )

        validation, selections = self.validate_and_apply_selections(device_id, request, libre_device)
        return libre_device, validation, selections

    def validate_and_apply_selections(
        self,
        device_id: int,
        request,
        libre_device: dict,
    ) -> tuple[dict, ImportRowIntent]:
        """
        Validate an already-fetched LibreNMS device and apply user selections.

        Split out of :meth:`get_validated_device_with_selections` so callers that already hold
        the LibreNMS device dict (e.g. ``AddDeviceTypeMappingView.post`` right after a mapping
        write) can re-validate without a second LibreNMS round-trip (issue #66). Re-validation
        still reflects NetBox-side changes — a freshly created ``DeviceTypeMapping``, role, etc.
        — because :func:`validate_device_for_import` reads those from the database, not from the
        cached ``libre_device``.

        Args:
            device_id (int): LibreNMS device ID.
            request: Django request object.
            libre_device (dict): Already-fetched LibreNMS device dict.

        Returns:
            tuple[dict, ImportRowIntent]: The validation and parsed row intent.

        """
        data = request.POST if request.method == "POST" else request.GET
        intent = parse_import_row_intent(data, device_id)
        requested_vm = intent.is_vm
        declared = intent.declared or PRESELECTED_DECLARED

        # VC detection runs for every non-VM import: role/rack changes and detail views need
        # VC context (served from cache when already fetched), so it's gated purely on not-a-VM.
        enable_vc = not requested_vm

        # Extract naming preferences: POST data (hx-include) → user pref → plugin settings.
        use_sysname, strip_domain = resolve_naming_preferences(request)

        validation = validate_device_for_import(
            libre_device,
            import_as_vm=requested_vm,
            api=self.librenms_api if enable_vc else None,
            include_vc_detection=enable_vc,
            use_sysname=use_sysname,
            strip_domain=strip_domain,
            server_key=self.librenms_api.server_key,
            declared=declared,
        )
        # Recompute is_vm from validate_device_for_import's own detection
        # (it may have bound an existing Device by librenms_id/hostname/IP and flipped
        # import_as_vm back to False).
        is_vm = bool(validation.get("import_as_vm"))
        if requested_vm and not is_vm:
            # The row flipped VM→Device, but the first pass skipped VC detection / chassis-fallback
            # device-type matching because VM mode was requested (api=None, include_vc_detection=
            # False). Re-validate in device mode so VC metadata and chassis device-type matching are
            # applied for the device it actually resolved to.
            validation = validate_device_for_import(
                libre_device,
                import_as_vm=False,
                api=self.librenms_api,
                include_vc_detection=True,
                use_sysname=use_sysname,
                strip_domain=strip_domain,
                server_key=self.librenms_api.server_key,
                declared=declared,
            )

        # Apply user selections without deriving the target model from placement values.
        _apply_import_intent_to_validation(validation, intent, is_vm=is_vm, user=request.user)
        validation["_import_intent"] = intent

        # Last, so nothing downstream re-adds identity or re-enables a row this viewer may not see.
        scope_validation_disclosure(validation, request.user)

        return validation, intent

    def render_device_row(self, request, libre_device: dict, validation: dict, intent: ImportRowIntent):
        """
        Render device import table row with updated validation.

        Args:
            request: Django request object.
            libre_device: LibreNMS device data.
            validation: Updated validation dict.
            intent: Explicit import-row intent.

        Returns:
            HttpResponse: The rendered device row.

        """
        libre_device["_validation"] = validation
        table = DeviceImportTable([libre_device], server_key=self.librenms_api.server_key, user=request.user)

        context = {
            "record": libre_device,
            "table": table,
            "cluster_id": intent.cluster_id,
            "role_id": intent.role_id,
            "rack_id": intent.rack_id,
            "host_device_id": intent.host_device_id,
            "object_type": intent.object_type.value,
            "vm_placement_method": (
                intent.vm_placement_method.value if intent.vm_placement_method is not None else None
            ),
        }

        return _attach_messages_oob(
            render(
                request,
                "netbox_librenms_plugin/htmx/device_import_row.html",
                context,
            ),
            request,
        )

    def render_dialog_and_row(self, request, device_id, libre_device) -> HttpResponse:
        """Render the open dialog and its table row again as OOB swaps from *libre_device*, without a LibreNMS read."""
        detail_view = DeviceValidationDetailsView()
        detail_view.setup(request, device_id=device_id)
        detail_view._librenms_api = self._librenms_api
        modal_html = detail_view._render_for_bound_server(request, device_id, libre_device).content.decode("utf-8")
        validation, intent = self.validate_and_apply_selections(device_id, request, libre_device)
        row_html = self.render_device_row(request, libre_device, validation, intent).content.decode("utf-8")
        # Both parts come from templates. A bare <tr> after a <div> is invalid HTML, and the parser would drop it.
        return HttpResponse(
            format_html(
                '<div id="htmx-modal-content" hx-swap-oob="innerHTML">{}</div><table><tbody>{}</tbody></table>',
                mark_safe(modal_html),
                mark_safe(row_html),
            ),
            content_type="text/html",
        )

    def post_commit_refresh_fallback(self, request, hx_trigger, deferred_messages=()):
        """
        Safe HTMX response when a *committed* import mutation can't reload its row.

        The OOB-attach / promote / merge handlers commit their DB mutation, clear the
        cached import row, then re-read LibreNMS to re-render the row. If that
        follow-up read fails (LibreNMS briefly unreachable, the cache was just
        cleared) the mutation has still succeeded — returning an HTMX *error* would
        tell the user the action failed and invite a retry against already-mutated
        state. Instead surface the outcome (any deferred messages plus a refresh hint)
        and return 200 with the same client trigger the success path uses, so the UI
        converges (modal refresh / close + visible toast) rather than reporting a
        false failure.

        Args:
            request: The current HTTP request.
            hx_trigger: The ``HX-Trigger`` value to send (matching the success path).
            deferred_messages: Iterable of ``(level, text)`` messages to surface.

        Returns:
            HttpResponse: A 200 response with the OOB toast container attached and
                ``HX-Reswap: none`` so the empty body doesn't blank the modal/row.

        """
        for level, text in deferred_messages:
            messages.add_message(request, level, text)
        messages.warning(
            request,
            "The action was applied, but the updated row could not be reloaded — LibreNMS may "
            "be temporarily unavailable. Refresh the page to see the latest state.",
        )
        response = HttpResponse(status=200)
        if hx_trigger:
            response["HX-Trigger"] = hx_trigger
        # The body is empty (the outcome is carried by the OOB toast + HX-Trigger). Without
        # HX-Reswap:none HTMX would still swap that empty payload into the original target,
        # blanking the modal/row even though the mutation already committed. OOB swaps apply
        # regardless, so the toast and trigger still fire. Mirrors _htmx_error_response().
        response["HX-Reswap"] = "none"
        return _attach_messages_oob(response, request)


def _apply_import_intent_to_validation(
    validation: dict,
    intent: ImportRowIntent,
    is_vm: bool,
    user,
) -> None:
    """
    Apply an explicit import-row intent to a validation dict.

    DeviceImportHelperMixin calls this helper for every view that validates an import row.
    It mutates validation in place with the placement, role, and rack selections.

    Args:
        validation: Validation dict from ``validate_device_for_import()``.
        intent: Parsed row state with an explicit object type and placement method.
        is_vm: True if importing as a VM. False if importing as a Device.
        user: Requesting user used to scope host Device selection.

    """
    from dcim.models import Device, DeviceRole, Rack
    from virtualization.models import Cluster

    if is_vm:
        method = intent.vm_placement_method or VMPlacementMethod.SITE
        if method is VMPlacementMethod.SITE:
            reset_cluster(validation)
            placement_found = bool(validation.get("site", {}).get("found"))
            validation["vm_placement"] = {
                "method": method.value,
                "found": placement_found,
                "host_device": None,
            }
            if placement_found:
                remove_validation_issue(validation, *VM_PLACEMENT_ISSUES)
            else:
                set_missing_vm_placement(validation, method.value, VM_SITE_PLACEMENT_ISSUE)
        elif method is VMPlacementMethod.CLUSTER:
            cluster = Cluster.objects.restrict(user, "view").filter(pk=intent.cluster_id).first()
            if cluster:
                apply_cluster_to_validation(validation, cluster)
            else:
                set_missing_vm_placement(
                    validation,
                    method.value,
                    "VM placement requires a selected cluster",
                )
        else:
            host_device = None
            if intent.host_device_id:
                host_device = (
                    Device.objects.restrict(user, "view")
                    .select_related("cluster", "site")
                    .filter(pk=intent.host_device_id)
                    .first()
                )
            if host_device:
                apply_host_to_validation(validation, host_device)
            else:
                set_missing_vm_placement(
                    validation,
                    method.value,
                    "VM placement requires a selected host device",
                )

        # Handle role selection for VM
        if intent.role_id:
            role = DeviceRole.objects.restrict(user, "view").filter(pk=intent.role_id).first()
            if role:
                apply_role_to_validation(validation, role, is_vm=True)
    else:
        # Handle role selection for device
        if intent.role_id:
            role = DeviceRole.objects.restrict(user, "view").filter(pk=intent.role_id).first()
            if role:
                apply_role_to_validation(validation, role, is_vm=False)

        # Handle rack selection (device only, optional)
        if intent.rack_id:
            rack = Rack.objects.restrict(user, "view").filter(pk=intent.rack_id).first()
            if rack:
                apply_rack_to_validation(validation, rack)


class BulkImportConfirmView(LibreNMSPermissionMixin, LibreNMSAPIMixin, View):
    """HTMX view to confirm bulk imports before execution."""

    def post(self, request):  # noqa: C901
        """Render a confirmation modal for selected devices before bulk import."""
        # Check write permission before showing import confirmation
        if error := self.require_write_permission():
            return error

        # Rebind to the POSTed server, failing closed (blank/unknown/misconfigured) so a missing
        # or broken default can't 500 via the lazy librenms_api property.
        if err := _rebind_or_htmx_error(self, request):
            return err

        # An update names its own card, because a refused card has no selection.
        device_ids = [*request.POST.getlist("select"), *request.POST.getlist("updated_card")]
        if not device_ids:
            # This is HTMX modal content (hx-target=#htmx-modal-content). htmx does not
            # swap 4xx responses by default, so a 400 here would leave the alert unrendered
            # (the JS fallback would surface the raw HTML as toast text). Return 200 so the
            # styled alert renders in-place, matching the collision interstitial below.
            return HttpResponse('<div class="alert alert-warning mb-0">Select at least one device.</div>')

        use_sysname, strip_domain = resolve_naming_preferences(request)
        vc_detection_enabled = _resolve_vc_detection_enabled(request)

        devices = []
        errors = []
        refused = []
        seen_ids = set()
        # The rows of *refused* as the collision check reads them: a refused row still claims its match.
        refused_rows = []
        serial_rules = SerialRules.load()
        numbering_rules = load_numbering_rules()

        def refuse(device_id, device_name, validation, error):
            refused.append((device_id, error))
            refused_rows.append({"device_id": device_id, "device_name": device_name, "validation": validation})

        for raw_device_id in device_ids:
            try:
                device_id = int(raw_device_id)
            except (TypeError, ValueError):
                errors.append(f"Invalid device identifier: {raw_device_id}")
                continue

            if device_id in seen_ids:
                continue
            seen_ids.add(device_id)

            # Try to use cached device data from table load or role changes
            libre_device = fetch_device_with_cache(device_id, self.librenms_api)
            if not libre_device:
                refused.append((device_id, f"Device ID {device_id}: {ANOTHER_DEVICE_ROW}"))
                continue

            try:
                intent = parse_import_row_intent(request.POST, device_id)
            except InvalidImportIntent as exc:
                refused.append((device_id, str(exc)))
                continue
            is_vm = intent.is_vm

            validation = validate_device_for_import(
                libre_device,
                import_as_vm=is_vm,
                api=self.librenms_api,
                use_sysname=use_sysname,
                strip_domain=strip_domain,
                server_key=self.librenms_api.server_key,
                declared=intent.declared,
                # Keep confirm modal aligned with import-time behavior: always
                # detect VC membership so stack members are visible before import.
                include_vc_detection=True,
                serial_rules=serial_rules,
                numbering_rules=numbering_rules,
            )
            # Mark validation with VC detection flag for proper URL generation in table
            # Bulk confirm should respect the initial filter's VC detection preference
            validation["_vc_detection_enabled"] = vc_detection_enabled

            # The validation prepared the stack the way import does: numbers, names and master.
            device_name = validation.get("resolved_name") or f"device-{device_id}"

            # An incomplete placement refuses the row after validation, so its match still counts for collisions.
            try:
                plan = compile_import_row_plan(intent)
            except InvalidImportIntent as exc:
                refuse(device_id, device_name, validation, str(exc))
                continue

            from dcim.models import DeviceRole, Rack
            from virtualization.models import Cluster

            target = plan.target
            role_id = target.role_id
            role = DeviceRole.objects.restrict(request.user, "view").filter(pk=role_id).first() if role_id else None
            if role_id and role is None:
                refuse(device_id, device_name, validation, f"Device ID {device_id} has an unavailable role selection")
                continue
            rack = None
            cluster = None
            host_device = None
            placement_method = None
            if isinstance(target, DeviceTarget):
                rack = (
                    Rack.objects.restrict(request.user, "view").filter(pk=target.rack_id).first()
                    if target.rack_id
                    else None
                )
                if target.rack_id and rack is None:
                    refuse(
                        device_id, device_name, validation, f"Device ID {device_id} has an unavailable rack selection"
                    )
                    continue
            else:
                placement_method = (
                    "site"
                    if isinstance(target.placement, MatchedSitePlacement)
                    else "cluster"
                    if isinstance(target.placement, ClusterPlacement)
                    else "host"
                )
                if isinstance(target.placement, ClusterPlacement):
                    cluster = (
                        Cluster.objects.restrict(request.user, "view").filter(pk=target.placement.cluster_id).first()
                    )
                elif isinstance(target.placement, HostPlacement):
                    from dcim.models import Device

                    host_device = (
                        Device.objects.restrict(request.user, "view")
                        .select_related("cluster")
                        .filter(pk=target.placement.host_device_id)
                        .first()
                    )

                if isinstance(target.placement, MatchedSitePlacement):
                    from dcim.models import Site

                    site_match = validation.get("site", {})
                    matched_site = site_match.get("site") if site_match.get("found") else None
                    # The writer places the VM only on a Site that the user can view, so a hidden Site matches nothing.
                    if (
                        matched_site is None
                        or not Site.objects.restrict(request.user, "view").filter(pk=matched_site.pk).exists()
                    ):
                        refuse(
                            device_id,
                            device_name,
                            validation,
                            f"Device ID {device_id} has no matching NetBox site for VM placement",
                        )
                        continue
                if isinstance(target.placement, ClusterPlacement) and cluster is None:
                    refuse(
                        device_id,
                        device_name,
                        validation,
                        f"Device ID {device_id} has an unavailable cluster selection",
                    )
                    continue
                if isinstance(target.placement, HostPlacement) and host_device is None:
                    refuse(
                        device_id,
                        device_name,
                        validation,
                        f"Device ID {device_id} has an unavailable host-device selection",
                    )
                    continue

            # The import writer refuses this row, so the form does not submit it. The text names no NetBox object.
            # The form submits the operator's selection, so that mode decides the writer; validation can switch modes.
            if is_vm:
                refusal = import_permission_refusal([p for p in VM_IMPORT_PERMISSIONS if not request.user.has_perm(p)])
            else:
                refusal = import_refusal(
                    validation,
                    device_id,
                    libre_device.get("serial"),
                    missing_permissions=[
                        perm
                        for perm in import_permissions(validation, creates_chassis=validation["creates_chassis"])
                        if not request.user.has_perm(perm)
                    ],
                    site=validation["site"].get("site"),
                    device_type=effective_import_device_type(validation["device_type"].get("device_type")),
                    role=role or validation["device_role"].get("role"),
                    serial_rules=serial_rules,
                )
            if refusal:
                refuse(device_id, device_name, validation, f"Device ID {device_id} cannot be imported: {refusal}")
                continue

            if is_vm:
                if cluster:
                    apply_cluster_to_validation(validation, cluster)
                elif host_device:
                    apply_host_to_validation(validation, host_device)

                if role:
                    apply_role_to_validation(validation, role, is_vm=True)
            else:
                if role:
                    apply_role_to_validation(validation, role, is_vm=False)

                if rack:
                    apply_rack_to_validation(validation, rack)

            devices.append(
                {
                    "device_id": device_id,
                    "device_name": device_name,
                    "validation": validation,
                    "role": role,
                    "cluster": cluster,
                    "site": validation.get("site", {}).get("site") if placement_method == "site" else None,
                    "host_device": host_device,
                    "rack": rack,
                    "is_vm": is_vm,
                    "object_type": "virtualmachine" if is_vm else "device",
                    "placement_method": placement_method,
                    "declared": plan.declared,
                    "needs_declared": lacks_address(libre_device) and not validation.get("existing_device"),
                    # A row whose stack cannot be numbered is shown with its refusal and not submitted.
                    "executable": not identity_blocks_import(validation)
                    and not (validation.get("virtual_chassis") or {}).get("numbering_error"),
                }
            )

        context = {
            "devices": devices,
            "device_count": sum(1 for entry in devices if entry["executable"]),
            "errors": errors,
            "refused": refused,
            "use_sysname": use_sysname,
            "strip_domain": strip_domain,
            "server_key": self.librenms_api.server_key,
            "vc_detection_enabled": vc_detection_enabled,
            "declared_choices": DECLARED_LABELS.items(),
        }

        # A refused row still counts: two rows that target one NetBox object get the collision answer.
        collisions = scope_bulk_collisions(detect_bulk_collisions([*devices, *refused_rows]), request.user)
        # After collision detection, which must key on the unrestricted matches to stop two rows
        # writing the same NetBox device.
        scope_validation_disclosures([entry.get("validation") for entry in devices], request.user)
        if collisions:
            # Render at 200 (not 4xx): this is an interstitial modal swapped
            # into #htmx-modal-content, exactly like the confirm step. A non-2xx
            # status makes HTMX skip the swap and route the body through
            # htmx:responseError -> showErrorToast(), which would dump the
            # collision template as raw text in a toast.
            # The update of one card shows only that card, so there the whole dialog goes out of band.
            updates_card = (request.htmx.target or "").startswith("bulk-entry-")
            return render(
                request,
                "netbox_librenms_plugin/htmx/bulk_import_collision.html",
                {"collisions": collisions, "oob": updates_card},
            )

        return render(
            request,
            "netbox_librenms_plugin/htmx/bulk_import_confirm.html",
            context,
        )


# The refusals of a bulk import post that the import page never offers: a hand-made selection or a failed run.
NO_DEVICES_SELECTED = "No devices selected"
NO_DEVICES_SELECTED_MESSAGE = "No devices selected for import"
INVALID_DEVICE_IDENTIFIER = "Invalid device identifier"
INVALID_DEVICE_IDENTIFIER_MESSAGE = "Invalid device identifier supplied"
INVALID_IMPORT_SELECTION = "Invalid import selection"
IMPORT_FAILED = "Import failed. Please check server logs."
BULK_IMPORT_FAILED = "Bulk import failed. Please check server logs."


def _bulk_import_summary(request, is_htmx, device_result, vm_result, sync_fallback_msg, precheck_skip_msg):
    """Report the outcome of a synchronous bulk import; return the toasts of the HTMX answer."""
    # Combine results
    success_count = len(device_result.get("success", [])) + len(vm_result.get("success", []))
    failed_count = len(device_result.get("failed", [])) + len(vm_result.get("failed", []))
    skipped_count = len(device_result.get("skipped", [])) + len(vm_result.get("skipped", []))

    # Build summary text once. The two response paths surface it differently and must
    # not double up: the HTMX path renders device_import_row.html (which deliberately
    # does NOT include inc/messages.html) and shows htmx_toasts via an OOB swap, so any
    # messages.* queued here would NOT be consumed and would leak onto the next full
    # page load as stale/duplicate toasts. So only queue Django messages for the
    # non-HTMX (redirect) path; the HTMX path relies solely on htmx_toasts.
    htmx_toasts = []  # [(bg_class, mdi_class, label, text), ...]

    # Surface the background→synchronous fallback to HTMX users too: the non-HTMX
    # path queued a Django message before the import ran, but the HTMX path renders
    # only htmx_toasts — without this entry the blocking synchronous run happens
    # with no explanation and the user may re-submit or assume the job system worked.
    if sync_fallback_msg is not None:
        # Informational: the fallback did the work, so a warning next to the success toast
        # reads as a failed import.
        htmx_toasts.append(("text-bg-info", "mdi-information", "Info", sync_fallback_msg))

    if success_count:
        _msg = f"Successfully imported {success_count} LibreNMS device{'s' if success_count != 1 else ''}"
        if not is_htmx:
            messages.success(request, _msg)
        htmx_toasts.append(("text-bg-success", "mdi-check-circle", "Success", _msg))
    # An imported object whose follow-up work failed, such as its virtual chassis or version platform.
    for warning in [*device_result["warnings"], *vm_result.get("warnings", [])]:
        if not is_htmx:
            messages.warning(request, warning)
        htmx_toasts.append(("text-bg-warning", "mdi-alert", "Warning", warning))

    if failed_count:
        _msg = f"Failed to import {failed_count} device{'s' if failed_count != 1 else ''}"
        if not is_htmx:
            messages.error(request, _msg)
        htmx_toasts.append(("text-bg-danger", "mdi-alert-circle", "Error", _msg))
    if skipped_count:
        _msg = f"Skipped {skipped_count} existing device{'s' if skipped_count != 1 else ''}"
        if not is_htmx:
            messages.warning(request, _msg)
        htmx_toasts.append(("text-bg-warning", "mdi-alert", "Warning", _msg))
    # Rows the collision pre-check couldn't fetch/validate were skipped (not imported) rather
    # than blocking the whole batch; surface that so the user knows which rows to retry.
    if precheck_skip_msg:
        if not is_htmx:
            messages.warning(request, precheck_skip_msg)
        htmx_toasts.append(("text-bg-warning", "mdi-alert", "Warning", precheck_skip_msg))
    return htmx_toasts


class BulkImportDevicesView(LibreNMSPermissionMixin, LibreNMSAPIMixin, View):
    """Handle bulk import requests coming from the LibreNMS import table."""

    def should_use_background_job_for_import(self, request):
        """
        Determine if import operation should run as background job.

        Import jobs provide active cancellation and keep the browser responsive
        during bulk imports.

        Note: Non-superusers automatically fall back to synchronous mode because
        the /api/core/background-tasks/ endpoint requires superuser access.

        Args:
            request: Django request object containing POST data

        Returns:
            bool: True if background job should be used, False for synchronous

        """
        # Non-superusers cannot poll background-tasks API (requires IsSuperuser)
        if not request.user.is_superuser:
            return False
        return request.POST.get("use_background_job") == "on"

    def post(self, request):  # noqa: C901
        """Import selected devices from LibreNMS into NetBox."""
        # Check write permission before any import operation
        if error := self.require_write_permission():
            return error

        # HTMX responses below render device rows / OOB-toast fragments that do NOT
        # consume the Django message queue, so any messages.* queued on the HTMX path
        # would leak onto the next full page load. Queue them only for non-HTMX requests.
        # (4xx bodies below still surface on the HTMX path via the client's
        # htmx:responseError -> showErrorToast fallback.)
        is_htmx = bool(request.htmx)

        # Rebind to the POSTed server, failing closed on a blank/unknown/misconfigured key so a
        # missing or broken default can't raise a 500 via the lazy self.librenms_api property.
        if _rebind_configured_import_server(self, request.POST) is None:
            # HTMX gets a 200 OOB toast; a non-HTMX POST must get the normal
            # message + redirect flow, not a toast fragment served as a full page.
            if is_htmx:
                return _htmx_error_response(LIBRENMS_SERVER_UNCONFIGURED)
            messages.error(request, LIBRENMS_SERVER_UNCONFIGURED)
            return redirect(_invalid_import_page_url(request.POST))
        active_import_url = _import_page_url(self.librenms_api.server_key)

        device_ids = request.POST.getlist("select")
        if not device_ids:
            # HTMX gets a raw 400 (surfaced client-side via htmx:responseError →
            # showErrorToast); a non-HTMX POST gets the message + redirect flow so
            # full-page users actually see the error, not a bare 400 body.
            if is_htmx:
                return HttpResponse(NO_DEVICES_SELECTED, status=400)
            messages.error(request, NO_DEVICES_SELECTED_MESSAGE)
            return redirect(active_import_url)

        try:
            # De-duplicate on the *parsed* int, not the raw string: a POST carrying both "1" and
            # "01" coerces to the same device id, which would otherwise import it twice. dict
            # keys preserve first-seen order. Mirrors BulkImportConfirmView's seen_ids guard.
            parsed_ids = list(dict.fromkeys(int(device_id) for device_id in device_ids))
        except (TypeError, ValueError):
            if is_htmx:
                return HttpResponse(INVALID_DEVICE_IDENTIFIER, status=400)
            messages.error(request, INVALID_DEVICE_IDENTIFIER_MESSAGE)
            return redirect(active_import_url)

        use_sysname, strip_domain = resolve_naming_preferences(request)
        vc_detection_enabled = _resolve_vc_detection_enabled(request)
        sync_options = {
            "sync_interfaces": request.POST.get("sync_interfaces") == "on",
            "sync_cables": request.POST.get("sync_cables") == "on",
            "vc_detection_enabled": vc_detection_enabled,
            "use_sysname": use_sysname,
            "strip_domain": strip_domain,
        }

        try:
            import_plans = [parse_import_row_plan(request.POST, device_id) for device_id in parsed_ids]
        except InvalidImportIntent as exc:
            logger.warning("Rejecting invalid import plan: %s", exc)
            if is_htmx:
                return HttpResponse(INVALID_IMPORT_SELECTION, status=400)
            messages.error(request, INVALID_IMPORT_SELECTION)
            return redirect(active_import_url)

        device_ids_to_import, manual_mappings_per_device, vm_imports = partition_import_plans(import_plans)
        vm_ids_to_import = list(vm_imports.keys())

        # Authorize the model add/change perms BEFORE the background dispatch and the collision
        # pre-check below (mirrors ImportDevicesJob, which authorizes before its scan).
        # require_write_permission() above only checks the plugin-settings perm, while the job would
        # raise PermissionDenied only once it ran — leaving the caller with a doomed job and an
        # "Import job started" message. The pre-check likewise surfaces NetBox collision details
        # (object names + pks) in its modal. Enforce the same perm sets the import paths do, for
        # every import, before either path starts.
        required_import_perms = required_import_permissions(device_ids_to_import, vm_imports)
        missing_import_perms = [p for p in required_import_perms if not request.user.has_perm(p)]
        if deny_msg := import_permission_refusal(missing_import_perms):
            messages.error(request, deny_msg)
            if is_htmx:
                # 200 + HX-Redirect, like the other denial paths: HTMX skips the swap on non-2xx.
                return HttpResponse("", headers={"HX-Redirect": active_import_url})
            return redirect(active_import_url)

        # Check if we should use background job for import
        total_import_count = len(parsed_ids)

        # Set when a requested background import falls back to a synchronous run
        # (no RQ workers); surfaced in the HTMX summary toasts below.
        sync_fallback_msg = None

        # Decide whether to use background job
        if self.should_use_background_job_for_import(request):
            # Check if RQ workers are available
            from utilities.rqworker import get_workers_for_queue

            if get_workers_for_queue("default") > 0:
                from utilities.request import copy_safe_request

                from netbox_librenms_plugin.jobs import ImportDevicesJob

                # Enqueue background job
                job = ImportDevicesJob.enqueue(
                    user=request.user,
                    request=copy_safe_request(request),
                    import_plans=serialize_import_plans(import_plans),
                    server_key=self.librenms_api.server_key,
                    sync_options=sync_options,
                )

                logger.info(
                    f"Enqueued ImportDevicesJob {job.pk} (UUID: {job.job_id}) for user {request.user} - {total_import_count} devices/VMs"
                )

                # Show notification and redirect - matching NetBox's native pattern.
                # Build URLs via reverse() so deployments under a script prefix / custom
                # base path get working links.
                job_url = reverse("core:job", kwargs={"pk": job.pk})
                messages.info(
                    request,
                    format_html(
                        "Import job started for {} device{}. "
                        'You can monitor progress in the <a href="{}">Jobs interface</a>.',
                        total_import_count,
                        "s" if total_import_count != 1 else "",
                        job_url,
                    ),
                )

                if request.htmx:
                    # For HTMX requests, redirect to clean import page (no filters)
                    # This matches the "Clear" button behavior
                    return HttpResponse(
                        "",
                        headers={"HX-Redirect": active_import_url},
                    )
                else:
                    return redirect(active_import_url)
            else:
                # No workers available - warn user and proceed synchronously
                logger.warning("No RQ workers available for import job, falling back to synchronous import")
                # Remember the fallback for the HTMX summary toasts below: the normal import
                # page is HTMX, and without an htmx_toasts entry the user's background-import
                # request silently blocks for the whole synchronous run with no explanation
                # (only Django messages were queued, which the HTMX path never renders).
                # Outcome-neutral wording: the per-row summary toasts below report the actual
                # successes / failures / skips, so this banner must not claim every selected row
                # was imported when the synchronous run may have failed or skipped some.
                sync_fallback_msg = (
                    f"Ran directly instead of in the background: {total_import_count} selected row(s) processed. "
                    "No background worker was available."
                )
                if not is_htmx:
                    messages.info(
                        request,
                        f"Running the {total_import_count} selected row(s) directly instead of in the background. "
                        "No background worker was available.",
                    )

        # Re-run the object-collision check before any synchronous import.
        # The confirm preview is advisory. A stale confirm form or scripted POST reaches this view
        # directly, so the import path must enforce the same blockers. This runs on the SYNCHRONOUS
        # path only: it sits after the background-job dispatch above, so a batch that enqueued a job
        # doesn't pay this validation cost synchronously (ImportDevicesJob re-runs the same check).
        # Every non-empty batch runs it. A single row can never collide (collisions need two
        # distinct LibreNMS ids on one NetBox object), but the scan also fails a row closed when
        # its virtual-chassis inventory can't be read, and that check is per row.
        precheck_skip_msg = None
        # The pre-check reads each row live and adds it here; the import and the row render use that row.
        libre_devices_cache = {}
        if parsed_ids:
            collisions, unresolved = detect_collisions_for_device_ids(
                parsed_ids,
                self.librenms_api,
                libre_devices_cache=libre_devices_cache,
                sync_options=sync_options,
                # Each row validates in its actual import mode: a VM row checked in Device mode
                # would run the serial/IP matching bulk_import_vms skips and could fabricate a
                # collision that blocks a valid batch.
                vm_device_ids=vm_imports,
                user=request.user,
            )
            outcome = classify_bulk_precheck(collisions, unresolved, device_ids_to_import, vm_imports)
            if outcome.blocked:
                # Block the whole batch with the same message that ImportDevicesJob logs.
                if is_htmx:
                    # 200, like the confirm step: HTMX skips the swap on non-2xx.
                    return render(
                        request,
                        "netbox_librenms_plugin/htmx/bulk_import_collision.html",
                        {"collisions": outcome.collisions, "oob": True},
                    )
                messages.error(request, outcome.block_message)
                return redirect(active_import_url)
            if outcome.skipped_ids:
                # Skip ONLY the rows that couldn't be fetched/validated to collision-check them
                # (import the rest) rather than blocking the whole batch — a transient fetch miss on
                # one row no longer drops the entire import. Those rows are not imported (importing
                # an un-collision-checked row could bypass this guard); the skip is surfaced below.
                device_ids_to_import = outcome.importable_device_ids
                vm_imports = outcome.importable_vm_imports
                vm_ids_to_import = list(vm_imports.keys())
                precheck_skip_msg = outcome.skip_message

        # Synchronous import execution (reuses the rows of the pre-check).
        # Import devices and VMs separately
        device_result = {
            "success": [],
            "failed": [],
            "skipped": [],
            "virtual_chassis_created": 0,
            "warnings": [],
        }
        vm_result = {"success": [], "failed": [], "skipped": []}

        try:
            # Import devices if any
            if device_ids_to_import:
                device_result = bulk_import_devices(
                    device_ids=device_ids_to_import,
                    server_key=self.librenms_api.server_key,
                    sync_options=sync_options,
                    manual_mappings_per_device=manual_mappings_per_device,  # type: ignore
                    libre_devices_cache=libre_devices_cache,
                    user=request.user,  # Pass user for permission checks
                )

            # Import VMs if any
            if vm_ids_to_import:
                vm_result = bulk_import_vms(
                    vm_imports,
                    self.librenms_api,
                    sync_options,
                    libre_devices_cache,
                    user=request.user,  # Pass user for permission checks
                )

        except PermissionDenied as exc:
            # Handle permission errors with a user-friendly message
            logger.warning(f"Permission denied during import: {exc}")
            messages.error(request, str(exc))
            if request.htmx:
                return HttpResponse(
                    "",
                    headers={"HX-Redirect": active_import_url},
                )
            return redirect(active_import_url)

        except Exception:  # pragma: no cover - defensive guard
            logger.exception("Error during bulk import")
            if request.htmx:
                return HttpResponse(IMPORT_FAILED, status=500)
            messages.error(request, BULK_IMPORT_FAILED)
            return redirect(active_import_url)

        htmx_toasts = _bulk_import_summary(
            request, is_htmx, device_result, vm_result, sync_fallback_msg, precheck_skip_msg
        )

        if request.htmx:
            # Return updated rows for all imported devices using HTMX OOB swaps
            # This updates only the affected rows instead of refreshing the entire table
            updated_rows_html = []

            # Collect all successfully imported device IDs (devices + VMs)
            imported_device_ids = [item["device_id"] for item in device_result.get("success", [])] + [
                item["device_id"] for item in vm_result.get("success", [])
            ]
            # VM-success ids as a set so the per-row is_vm check below is O(1). Rebuilding the list
            # inside the loop made re-render O(n*m) for an import of n devices and m VM successes.
            imported_vm_ids = {item["device_id"] for item in vm_result.get("success", [])}

            refreshed_devices = []
            serial_rules = SerialRules.load()

            # Re-validate each imported device with fresh status.
            for device_id in imported_device_ids:
                # Fetch device from cache or API
                libre_device = fetch_device_with_cache(
                    device_id,
                    self.librenms_api,
                    libre_devices_cache=libre_devices_cache,
                )

                if libre_device:
                    # Determine if this was imported as VM or device
                    is_vm = device_id in imported_vm_ids

                    # Re-validate with fresh status (will now show as imported)
                    # Pass naming preferences so name comparison uses the same
                    # resolved name the device was imported with.
                    validation = validate_device_for_import(
                        libre_device,
                        import_as_vm=is_vm,
                        api=None,  # No VC detection needed for already-imported devices
                        include_vc_detection=False,
                        server_key=self.librenms_api.server_key,
                        use_sysname=sync_options.get("use_sysname", True),
                        strip_domain=sync_options.get("strip_domain", False),
                        serial_rules=serial_rules,
                    )
                    validation["import_as_vm"] = is_vm

                    libre_device["_validation"] = validation
                    # The row only renders: a store could recreate a shared row that another request deleted.
                    refreshed_devices.append(libre_device)

            if refreshed_devices:
                table = DeviceImportTable(
                    refreshed_devices,
                    server_key=self.librenms_api.server_key,
                    user=request.user,
                )
                context = {
                    "record": refreshed_devices[0],
                    "table": table,
                    "cluster_id": None,
                    "role_id": None,
                    "rack_id": None,
                }

                row_html = render(
                    request,
                    "netbox_librenms_plugin/htmx/device_import_row.html",
                    context,
                ).content.decode("utf-8")
                updated_rows_html.append(row_html)

            # Append all summary toasts as a single OOB swap. In the HTMX path no
            # Django messages were queued (see above), so this OOB fragment is the
            # sole carrier of the import summary.
            if htmx_toasts:
                toast_items = mark_safe(
                    "".join(
                        format_html(
                            '<div class="toast toast-dark border-0 shadow-sm mb-1" role="alert"'
                            ' aria-live="assertive" aria-atomic="true" data-bs-delay="12000">'
                            '<div class="toast-header {}">'
                            '<i class="mdi {} me-1"></i>{}'
                            '<button type="button" class="btn-close me-0 m-auto"'
                            ' data-bs-dismiss="toast" aria-label="Close"></button>'
                            "</div>"
                            '<div class="toast-body">{}</div>'
                            "</div>",
                            bg_cls,
                            icon_cls,
                            label,
                            text,
                        )
                        for bg_cls, icon_cls, label, text in htmx_toasts
                    )
                )
                updated_rows_html.append(
                    format_html(
                        '<div id="django-messages"'
                        ' class="toast-container position-fixed bottom-0 end-0 p-3"'
                        ' hx-swap-oob="true">{}</div>',
                        toast_items,
                    )
                )
            # Compose via format_html()/mark_safe() to match the repo's CodeQL-safe envelope
            # pattern (the rows are trusted Django-template output joined into the body).
            return HttpResponse(
                format_html("{}", mark_safe("\n".join(updated_rows_html))),
                headers={"HX-Trigger": '{"closeModal": null}'},
            )

        return redirect(active_import_url)


class DeviceVCDetailsView(LibreNMSPermissionMixin, LibreNMSAPIMixin, View):
    """HTMX view to show virtual chassis details."""

    def get(self, request, device_id):
        """Render virtual chassis details for a LibreNMS device."""
        if _rebind_configured_import_server(self, request.GET) is None:
            return HttpResponse(
                '<div class="alert alert-danger">Selected LibreNMS server is no longer configured.</div>',
                status=200,
            )
        libre_device = get_librenms_device_by_id(self.librenms_api, device_id)
        if not libre_device:
            # 200, not 404: this is an HTMX fragment swapped into the modal, and HTMX skips the
            # swap on a 4xx (routing the body through error handling instead), so the inline
            # alert would never render in place.
            return HttpResponse(
                format_html('<div class="alert alert-danger">{}</div>', ANOTHER_DEVICE_ROW),
                status=200,
            )

        serial_rules = SerialRules.load()
        vc_data = get_virtual_chassis_data(self.librenms_api, device_id, serial_rules=serial_rules)
        if vc_data["is_stack"]:
            # Preview the stack the way import will prepare it: for the matched DeviceType, under the row's naming.
            match = match_import_device_type(libre_device, self.librenms_api)
            device_type = effective_import_device_type(match.get("device_type") if match and match["matched"] else None)
            use_sysname, strip_domain = resolve_naming_preferences(request)
            master_name, _source = _resolve_device_name(
                libre_device,
                use_sysname=use_sysname,
                strip_domain=strip_domain,
                device_id=libre_device.get("device_id"),
            )
            try:
                vc_data = prepare_virtual_chassis(
                    vc_data,
                    device_type=device_type,
                    master_name=master_name,
                    device_serial=libre_device.get("serial"),
                    serial_rules=serial_rules,
                )
            except (VCNumberingError, RuleConfigurationError) as exc:
                vc_data = unnumbered_virtual_chassis(vc_data, numbering_refusal_text(exc))

        context = {
            "libre_device": libre_device,
            "vc_data": vc_data,
        }

        return render(
            request,
            "netbox_librenms_plugin/htmx/device_vc_details.html",
            context,
        )


def _suggest_oob_interface(device, oob_candidate, interfaces=None):
    """
    Suggest an interface (and default new-interface name) for an OOB IP.

    NetBox requires ``oob_ip`` be assigned to one of the device's interfaces, so the
    OOB-attach form lets the user pick (or create) one. This pre-selects the existing
    interface whose name looks like an OOB/management port
    (idrac/ilo/ipmi/bmc/drac/oob/mgmt), and derives a sensible default name for a new
    interface from the OOB type (e.g. ``idrac0``). The OOB IP is frequently *not*
    physically on the matched interface — operators attach it to an ``idrac0``-style
    port deliberately — so this is only a suggestion the user can override.

    Args:
        device: The NetBox device the OOB IP will be attached to.
        oob_candidate (dict): The OOB-controller candidate, read for its ``type``.
        interfaces: Optional pre-materialized iterable of the device's interfaces. When the
            caller has already evaluated ``device.interfaces.all()`` (e.g. for the
            ``oob_interfaces`` form field), pass it here to avoid a duplicate query.

    Returns:
        tuple: ``(suggested_interface_id, default_new_name)``; the id is None when no
            interface name obviously matches.

    """
    oob_type = (oob_candidate.get("type") or "oob").strip().lower() or "oob"
    default_new_name = f"{oob_type}0"
    if interfaces is None:
        interfaces = device.interfaces.all()
    for iface in interfaces:
        if _OOB_INTERFACE_NAME_PATTERN.search(iface.name or ""):
            return iface.pk, default_new_name
    return None, default_new_name


def _platform_display(platform_plan, viewer):
    """Return the words for an import row's platform plan that name only platforms *viewer* may view."""
    platform = platform_plan.get("platform")
    assessment = platform_plan.get("assessment")
    visible = platform is not None and platform_visible(platform, viewer)
    return {
        "platform_pk": platform.pk if visible else None,
        "platform": platform_label(platform, viewer) if platform is not None else "",
        "target": target_label(assessment, viewer) if assessment is not None else "",
        "reason": reason_text(assessment.reason, assessment, viewer) if assessment is not None else "",
    }


class DeviceValidationDetailsView(LibreNMSPermissionMixin, LibreNMSAPIMixin, DeviceImportHelperMixin, View):
    """HTMX view to show detailed validation information."""

    def get(self, request, device_id):
        """Render detailed validation information for a LibreNMS device."""
        # This modal has its own URL, so it must bind the exact server carried by the row link.
        if _rebind_configured_import_server(self, request.GET) is None:
            return HttpResponse(
                '<div class="alert alert-danger">Selected LibreNMS server is no longer configured.</div>',
                status=200,
            )
        if error := _invalid_import_intent_response(request, device_id):
            return error
        # The search row can be older than the dialog, and the offers need the facts that a write reads.
        row, refusal = self.read_live_row(device_id)
        if refusal is not None:
            # 200, not 4xx: htmx swaps no error answer, so the alert would not show in the dialog.
            return HttpResponse(format_html('<div class="alert alert-danger">{}</div>', refusal), status=200)
        return self._render_for_bound_server(request, device_id, row)

    def _render_for_bound_server(self, request, device_id, row):
        """Render the validation details of the live row *row* after a caller binds an exact server."""
        libre_device, validation, selections = self.get_validated_device_with_selections(
            device_id, request, libre_device=row
        )

        use_sysname, strip_domain = resolve_naming_preferences(request)
        # The control of the dialog answers for itself, so its forms do not repeat the answer.
        choices = replace(selections, declared=None) if needs_declared(libre_device, validation) else selections
        shown = shown_fields(
            shown_digest(request, libre_device, validation, self.librenms_api.server_key),
            choices,
            use_sysname=use_sysname,
            strip_domain=strip_domain,
        )
        context = {
            "libre_device": libre_device,
            "validation": validation,
            "use_sysname": use_sysname,
            "strip_domain": strip_domain,
            "server_key": self.librenms_api.server_key,
            "shown_fields": shown,
            "declared_label": (
                DECLARED_LABELS[selections.declared or PRESELECTED_DECLARED]
                if lacks_address(libre_device) and not validation.get("existing_device")
                else ""
            ),
            # Without it the import assigns the OS platform and reports the missing version platform.
            "can_add_platform": request.user.has_perm("dcim.add_platform"),
            "platform_add_constrained": add_platform_grant_is_constrained(request.user),
            "platform_display": _platform_display(validation.get("platform") or {}, request.user),
        }

        context |= self._offer_context(libre_device, validation, selections)
        existing = validation["existing_device"]
        # The window refuses the other rows, so the dialog does not open it for them.
        if not host_match_refusal(validation) and (existing is None or context["row_is_host"]):
            window = reverse("plugins:netbox_librenms_plugin:create_platform_from_import", args=[device_id])
            query = urlencode({"server_key": self.librenms_api.server_key, **shown})
            context["platform_window_url"] = f"{window}?{query}"
        # Add sync comparison data for existing devices
        if existing:
            context["sync_info"] = self._build_sync_info(libre_device, existing, request.user)
            context["existing_id_servers"] = self._build_id_server_info(existing)
            context["existing_device_model_name"] = existing._meta.model_name

        return render(
            request,
            "netbox_librenms_plugin/htmx/device_validation_details.html",
            context,
        )

    def _offer_context(self, libre_device, validation, selections) -> dict:
        """Return what the dialog shows of the import offers, and of the answer for a row without an address."""
        from dcim.models import Interface

        declared = selections.declared or PRESELECTED_DECLARED
        offers = import_offers(self, validation, libre_device, declared=declared)
        host_action = next((action for action in HOST_ACTIONS if action in offers), None)
        attach, keep_values = offers.get(Action.ATTACH_OOB), offers.get(Promote())
        context = {
            # Every action has a key, so a template reads None for one that the match does not have.
            "offers": {action.value: offers.get(action) for action in Action},
            "row_is_host": validation["existing_device"] is not None and offers.row_is_host,
            # A promotion takes the device type of the row, so its hardware can need a mapping too.
            "hardware_can_need_mapping": (validation["existing_device"] is not None and offers.row_is_host)
            or (keep_values is not None and not keep_values.withheld),
            "host_action": host_action,
            "host_offer": offers.get(host_action),
            "host_changes": self._host_changes(validation["existing_device"], offers.get(host_action)),
            "device_id_text": str(offers.device_id),
            "existing_link": self._shown_link(validation["existing_device"]),
            # An icon carries the text of each field, so one visible text says why the row gives no value.
            "row_refusal": offers.refused_host if any(action in offers for action in FIELD_ACTIONS) else None,
        }
        if needs_declared(libre_device, validation):
            context |= {
                "declared": declared,
                "declared_choices": tuple(DECLARED_LABELS.items()),
                "declared_url": self._declared_url(offers.device_id, validation, selections),
            }
        if attach is not None and not attach.withheld:
            interfaces = list(usable_oob_interfaces(self.request.user, attach.plan.owner))
            suggested_pk, new_name = _suggest_oob_interface(
                attach.plan.owner, {"type": attach.plan.oob_type}, interfaces=interfaces
            )
            context |= {
                "attach_link": _describe_existing_librenms_link(attach.plan.owner, self.librenms_api.server_key),
                "oob_ip": decide_oob_ip(self.request, attach.plan.owner, libre_device.get("ip")),
                "can_add_interface": may_add(self.request.user, Interface),
                "oob_interfaces": interfaces,
                "oob_suggested_interface_id": suggested_pk,
                "oob_default_new_name": new_name,
            }
        if keep_values is not None:
            context["promotion"] = self._promotion_context(offers, keep_values)
        if attach is not None and keep_values is not None:
            context |= self._role_context(validation, attach, keep_values, context.get("declared"))
        directions = [operation for operation in offers if isinstance(operation, Merge)]
        if directions:
            context |= self._merge_context(validation, offers)
        return context

    def _declared_url(self, device_id, validation, selections) -> str:
        """Return the URL of this dialog without the answer for a missing address: the control adds its value."""
        table = DeviceImportTable([], server_key=self.librenms_api.server_key, user=self.request.user)
        return table.validation_details_url(
            device_id, {**validation, "_import_intent": replace(selections, declared=None)}
        )

    @staticmethod
    def _promotion_context(offers, keep_values) -> dict:
        """Return the values that the promotion can take from LibreNMS, and why a combination is withheld."""
        combinations = [operation for operation in offers if isinstance(operation, Promote)]
        # The last combination takes every value that the promotion offers.
        every = combinations[-1]
        return {
            "offer": keep_values,
            "name": every.name,
            "device_type_pk": every.device_type_pk,
            "platform_pk": every.platform_pk,
            "refusals": {
                "".join("1" if value else "0" for value in astuple(operation)): offers[operation].text
                for operation in combinations
                if offers[operation].withheld
            },
        }

    @staticmethod
    def _role_context(validation, attach, promotion, declared) -> dict:
        """Return which of the two roles the dialog opens, and whether the user can change it there."""
        if declared is not None:
            return {"role_choice": False, "role_pane": "oob" if declared is Declared.CONTROLLER else "host"}
        role = "oob" if validation["serial_action"] == "oob_candidate" else "host"
        if attach.withheld != promotion.withheld:
            role = "host" if attach.withheld else "oob"
        return {"role_choice": True, "role_pane": role}

    @staticmethod
    def _host_changes(existing, offer) -> list[tuple]:
        """Return the label and the new value of each field that the host action changes besides the link."""
        if offer is None or offer.withheld:
            return []
        fields = offer.plan.fields
        if offer.plan.serial is not None:
            fields["serial"] = offer.plan.serial
        return [
            (existing._meta.get_field(field).verbose_name, value)
            for field, value in fields.items()
            if getattr(existing, field) != value
        ]

    def _shown_link(self, obj) -> dict | None:
        """
        Return the link of the virtual chassis of *obj* on this server, with ``through``, the other member that holds it.

        A holder that the user may not see keeps its name and its IDs: the link then only tells ``held_elsewhere``.
        """
        if obj is None:
            return None
        server_key = self.librenms_api.server_key
        link = _describe_existing_librenms_link(obj, server_key)
        if not link["held_elsewhere"]:
            return link
        holder = get_librenms_sync_device(obj, server_key=server_key)
        held = _describe_existing_librenms_link(holder, server_key)
        if (held["host_id"] or held["oob_id"]) and visible_object_label(holder, self.request.user):
            return held | {"through": holder}
        return link

    def _merge_context(self, validation, offers) -> dict:
        """Return the two directions of the merge; the first one that is possible is selected."""
        from dcim.models import Device

        candidates = Device.objects.in_bulk(merge_candidate_pks(validation))
        directions = [
            {
                "candidate": candidate,
                "link": self._shown_link(candidates.get(candidate["pk"])),
                "by_name": slot == "host_named",
                "offer": offers[Merge(candidate["pk"])],
            }
            for slot, candidate in validation["merge_candidates"].items()
        ]
        possible = next((direction for direction in directions if not direction["offer"].withheld), None)
        for direction in directions:
            direction["selected"] = direction is possible
        return {"merge_directions": directions, "can_merge": possible is not None}

    @staticmethod
    def _build_sync_info(libre_device, existing_device, actor):
        """Build sync comparison data between LibreNMS device and existing NetBox device."""
        librenms_serial = display(libre_device.get("serial")) or "-"
        librenms_os = libre_device.get("os") or "-"
        librenms_hardware = libre_device.get("hardware") or "-"

        serial = serial_state(existing_device, libre_device.get("serial"), rules=SerialRules.load(), user=actor)

        # Platform comparison
        platform_assessment = assess_platform(
            existing_device,
            PlatformFacts.from_librenms(libre_device.get("os"), libre_device.get("version")),
            tracking=platform_version_tracking_enabled(),
            actor=actor,
        )
        platform_info = {
            "librenms_os": librenms_os,
            "assessment": platform_assessment,
            "reason_text": reason_text(platform_assessment.reason, platform_assessment, actor),
            "target_label": target_label(platform_assessment, actor),
        }
        platform_synced = platform_assessment.state is PlatformState.CURRENT

        # Device type comparison (VMs don't have device_type)
        device_type_synced = True
        librenms_device_type = None
        from virtualization.models import VirtualMachine

        if not isinstance(existing_device, VirtualMachine):
            netbox_device_type = getattr(existing_device, "device_type", None)
            if librenms_hardware and librenms_hardware != "-":
                from netbox_librenms_plugin.utils import match_librenms_hardware_to_device_type

                hw_match = match_librenms_hardware_to_device_type(librenms_hardware)
                if hw_match is None:
                    device_type_synced = False
                elif hw_match.get("matched"):
                    librenms_device_type = hw_match["device_type"]
                    if netbox_device_type is None or netbox_device_type.pk != librenms_device_type.pk:
                        device_type_synced = False
                else:
                    device_type_synced = False

        all_synced = not serial.differs and platform_synced and device_type_synced

        return {
            "librenms_serial": librenms_serial,
            "serial_synced": not serial.differs,
            "serial_same": serial.same,
            "serial_unavailable": serial.unavailable,
            "platform_info": platform_info,
            "platform_synced": platform_synced,
            "librenms_hardware": librenms_hardware,
            "librenms_device_type": librenms_device_type,
            "device_type_synced": device_type_synced,
            "all_synced": all_synced,
        }

    @staticmethod
    def _build_id_server_info(existing_device):
        """
        Return per-server ID mappings for the existing device's librenms_id custom field.

        Returns a list of dicts with server_key, display_name, and device_id, with one entry
        per server the device is linked to. Returns None when the format is legacy (bare int)
        or when the field is absent/invalid.

        Args:
            existing_device (Device | VirtualMachine): The existing NetBox object.

        Returns:
            list[dict] | None: The per-server ID mappings, or None for legacy, absent, or invalid data.

        """
        from django.conf import settings

        mapping = read_mapping(existing_device)
        if mapping.container is not ContainerStatus.SCOPED:
            return None

        plugins_config = settings.PLUGINS_CONFIG.get("netbox_librenms_plugin") or {}
        servers_config = plugins_config.get("servers") or {}
        if not isinstance(servers_config, dict):
            servers_config = {}
        result = []
        for entry in mapping.servers:
            # The display ID falls back to the OOB controller's id for an OOB-only entry. An
            # OOB-only link is still a real link to this server, so surface it like the device-sync
            # modal does instead of showing "no link" (which can prompt a duplicate re-import).
            sk, did = entry.server, entry.display_id
            if did is None:
                continue
            srv_cfg = servers_config.get(sk)
            # Legacy single-server config: "default" key with no matching servers entry —
            # fall back to root-level display_name in plugins_config.
            if srv_cfg is None and sk == "default" and not servers_config:
                display_name = plugins_config.get("display_name") or sk
            else:
                if not isinstance(srv_cfg, dict):
                    srv_cfg = {}
                display_name = srv_cfg.get("display_name") or sk
            result.append({"server_key": sk, "display_name": display_name, "device_id": did})
        return result or None


class DeviceImportPlanUpdateView(LibreNMSPermissionMixin, LibreNMSAPIMixin, DeviceImportHelperMixin, View):
    """Refresh an import row after any explicit intent control changes."""

    def post(self, request, device_id):
        """Revalidate and render the row from its complete submitted intent."""
        if err := _rebind_or_htmx_error(self, request):
            return err

        try:
            libre_device, validation, intent = self.get_validated_device_with_selections(device_id, request)
        except InvalidImportIntent as exc:
            return _htmx_error_response(str(exc))

        if not libre_device:
            return _htmx_error_response(ANOTHER_DEVICE_ROW)

        return self.render_device_row(request, libre_device, validation, intent)


class DeviceConflictActionView(
    LibreNMSPermissionMixin, NetBoxObjectPermissionMixin, LibreNMSAPIMixin, DeviceImportHelperMixin, View
):
    """HTMX view to resolve device conflicts (link, update, update serial)."""

    def post(self, request, device_id):  # noqa: C901
        """Resolve a device conflict by linking, updating, or syncing serial."""
        if error := self.require_write_permission():
            return error
        if error := _invalid_import_intent_response(request, device_id):
            return error

        from dcim.models import Device

        # A signed confirmation is authoritative: the object, server, action, force flag, and both
        # host IDs are read back from it so the confirming form cannot re-aim the replacement.
        replacement_intent = None
        if raw_intent := request.POST.get(INTENT_FIELD):
            try:
                replacement_intent = load_identity_replacement_intent(raw_intent)
            except InvalidIdentityReplacementIntent as exc:
                return _htmx_error_response(str(exc))
            if replacement_intent.user_pk != request.user.pk:
                return _htmx_error_response("The replacement confirmation was issued for a different user.")

        if replacement_intent is not None:
            action = replacement_intent.action
            existing_device_id = str(replacement_intent.object_pk)
            existing_device_type = replacement_intent.object_type
            server_key_source = {"server_key": replacement_intent.server_key}
        else:
            action = request.POST.get("action")
            existing_device_id = request.POST.get("existing_device_id")
            existing_device_type = request.POST.get("existing_device_type", "device")
            server_key_source = request.POST

        # If the form submitted a specific server_key, honour it so the handler uses
        # the same server context as the import page when the user clicked the button.
        # Rebind to the POSTed server, failing closed (blank/unknown/misconfigured) so a missing
        # or broken default can't 500 via the lazy librenms_api property.
        if _rebind_configured_import_server(self, server_key_source) is None:
            return _htmx_error_response("Selected LibreNMS server is no longer configured.")

        if not action or not existing_device_id:
            return _htmx_error_response("Missing action or existing_device_id")
        if action not in self._writers:
            return _htmx_error_response(f"Unknown action: {action}")
        # The confirmation names one proposed host ID; another requested device would replace the
        # mapping with something the user never saw.
        if replacement_intent is not None and replacement_intent.proposed_host_id != device_id:
            return _htmx_error_response(
                f"The proposed LibreNMS host ID changed from {replacement_intent.proposed_host_id} "
                f"to {device_id} since the confirmation was issued. Re-run the action."
            )
        if existing_device_type not in _SUPPORTED_EXISTING_OBJECT_TYPES:
            return _htmx_error_response(f"Unsupported object type '{existing_device_type}'")

        from virtualization.models import VirtualMachine

        existing_model = VirtualMachine if existing_device_type == "virtualmachine" else Device

        # Object-level change permission for the specific model being mutated. Runs BEFORE the
        # lookup so an unauthorized caller can't probe pks, and so a caller holding no change
        # perm at all still gets the named-permission error rather than a bare "not found".
        self.required_object_permissions = {"POST": [("change", existing_model)]}
        if error := self.require_object_permissions("POST"):
            return error

        try:
            # Scope by "change": the gate above only asks the model-level perm, so a constrained
            # grant would otherwise mutate any object by raw pk.
            existing_device = self.restricted_queryset(existing_model, "change").get(pk=int(existing_device_id))
        except (existing_model.DoesNotExist, ValueError):
            return _htmx_error_response("Existing device not found")

        libre_device, validation, selections, error = self.get_live_validated_device(device_id, request)
        if error is not None:
            return error

        # Verify the POSTed existing_device_id matches the validated conflict target.
        # Require a confirmed conflict target: if validation has no existing_device, the
        # LibreNMS device was not validated against this NetBox device, so mutations are unsafe.
        validated_existing = validation.get("existing_device") if validation else None
        if validated_existing is None:
            return _htmx_error_response("Missing validated conflict target")
        if validated_existing.pk != existing_device.pk or type(validated_existing) is not type(existing_device):
            return _htmx_error_response("Device ID mismatch: existing_device_id does not match validated device")

        force = replacement_intent.force if replacement_intent is not None else request.POST.get("force") == "on"
        intent = OfferIntent(
            force=force,
            replaces_host_id=replacement_intent.current_host_id if replacement_intent is not None else None,
        )
        offer = import_offers(self, validation, libre_device, declared=selections.declared, intent=intent).requested(
            action
        )
        if offer.withheld:
            return _htmx_error_response(offer.text)
        if offer.step is Step.CONFIRM:
            return _render_identity_replacement_confirmation(
                request, existing_device, action, force, offer.conflict, selections
            )
        if error := self._writers[action](self, existing_device, action, offer.plan, intent):
            return error
        logger.info("%s on %s pk=%s from LibreNMS ID %s", action, existing_device_type, existing_device.pk, device_id)

        # Clear cached validation so re-validation picks up the changes
        forget_device_row(device_id, self.librenms_api.server_key)

        # The live row of this request: a new LibreNMS read can fail after the change committed.
        libre_device, validation, selections = self.get_validated_device_with_selections(
            device_id, request, libre_device=libre_device
        )

        response = self.render_device_row(request, libre_device, validation, selections)
        response["HX-Trigger"] = "closeModal"
        return response

    def _write_host(self, existing_device, action, plan, intent) -> HttpResponse | None:
        """Link the matched object to the row, with the fields of *action*, or return the error response."""
        from dcim.models import Device

        device_id, row = plan.checked.device_id, plan.checked.row
        is_device, incoming = isinstance(existing_device, Device), row.get("serial")
        # The lock on the server and the ID serializes writers of both models with the owner check.
        with atomic_with_events():
            serial_rules, scope = SerialRules.load(), None
            # The serial locks come before the claim and the row lock: a link also reads who holds the serial.
            if is_device:
                scope = lock_serials(
                    existing_device, incoming, rules=serial_rules, retypes=plan.device_type is not None
                )
            locked, lock_error = _lock_librenms_id_assignment_target(
                self, type(existing_device), existing_device.pk, device_id, self.librenms_api.server_key
            )
            if lock_error is not None:
                return lock_error
            if plan.serial_matched and not is_sole_holder(locked, incoming, rules=serial_rules):
                return _htmx_error_response(SERIAL_MATCH_LOST)
            verdict = recheck(plan.checked, locked)
            if not verdict.allowed:
                log_refusal(verdict)
            try:
                mapping_change = link_import(
                    locked,
                    self.librenms_api.server_key,
                    device_id,
                    configured_servers=self.librenms_api.get_available_servers(),
                    verdict=verdict,
                    confirmed_replacement_of=intent.replaces_host_id,
                )
            except ValueError as exc:
                return _htmx_error_response(str(exc))
            refusal, fields = set_row_values(
                locked,
                plan.fields,
                SERIAL_USE[action] if is_device else SerialUse.IGNORE,
                incoming,
                rules=serial_rules,
                user=self.request.user,
                serial_matched=plan.serial_matched,
                locked=True,
                scope=scope,
                planned=plan.serial,
            )
            if refusal:
                return _htmx_error_response(refusal)
            return _save_device(locked, fields, checked=plan.checked, request=self.request, mapping=mapping_change)

    def _write_fields(self, existing_device, action, plan, _intent) -> HttpResponse | None:
        """Write the name, the device type or the serial of the row, or return the error response."""
        from dcim.models import Device

        use, incoming = SERIAL_USE.get(action, SerialUse.IGNORE), plan.checked.row.get("serial")
        with atomic_with_events():
            serial_rules, scope = SerialRules.load(), None
            if isinstance(existing_device, Device):
                scope = lock_serials(
                    existing_device,
                    incoming if use is not SerialUse.IGNORE else None,
                    rules=serial_rules,
                    retypes=plan.device_type is not None,
                )
                lock_chassis_of(existing_device.pk)
            rows = self.restricted_queryset(type(existing_device), "change").select_for_update(of=("self",))
            try:
                locked = rows.get(pk=existing_device.pk)
            except ObjectDoesNotExist:
                return _htmx_error_response("Device no longer exists; it may have been deleted concurrently.")
            # The offer saw no conflict; the serial locks decide again.
            refusal, fields = set_row_values(
                locked,
                plan.fields,
                use,
                incoming,
                rules=serial_rules,
                user=self.request.user,
                serial_matched=plan.serial_matched,
                locked=True,
                scope=scope,
                planned=plan.serial,
            )
            if refusal:
                return _htmx_error_response(refusal)
            if not fields:
                return None
            return _save_device(locked, fields, checked=plan.checked, request=self.request)

    def _write_platform(self, existing_device, _action, plan, _intent) -> HttpResponse | None:
        """Apply the platform of the row, or return the error response."""
        user, model, row = self.request.user, type(existing_device), plan.checked.row
        outcome = apply_platform(
            model,
            existing_device.pk,
            PlatformFacts.from_librenms(row.get("os"), row.get("version")),
            checked=plan.checked,
            tracking=platform_version_tracking_enabled(),
            actor=user,
        )
        reports = platform_reports(outcome, model, user)
        if refusal := next((report.text for report in reports if report.level == messages.ERROR), None):
            return _htmx_error_response(refusal)
        for report in reports:
            messages.add_message(self.request, *report)
        return None

    def _migrate_id(self, existing_device, _action, plan, intent) -> HttpResponse | None:
        """Scope the legacy ID of the matched object to the server, or return the error response."""
        from dcim.models import Device

        device_id, server_key = plan.checked.device_id, self.librenms_api.server_key
        serial = plan.checked.row.get("serial")
        serial_verified = not intent.force and isinstance(existing_device, Device)
        with atomic_with_events():
            serial_rules = SerialRules.load()
            if serial_verified:
                lock_serials(existing_device, serial, rules=serial_rules, retypes=False)
            locked, lock_error = _lock_librenms_id_assignment_target(
                self, type(existing_device), existing_device.pk, device_id, server_key
            )
            if lock_error is not None:
                return lock_error
            # The locked row must be the one Device that holds the serial, also among rows the user cannot see.
            if serial_verified and not is_sole_holder(locked, serial, rules=serial_rules):
                return _htmx_error_response(MIGRATION_SERIAL_NOT_SOLE_HOLDER)
            # The value can change before the lock: another request can migrate it.
            if read_mapping(locked).legacy.queryable_id != device_id:
                return _htmx_error_response(_IDENTITY_CHANGED)
            verdict = recheck(plan.checked, locked)
            if not verdict.allowed:
                return _identity_refusal_response(verdict)
            locked.snapshot()
            mapping_change = convert_legacy(locked, server_key, verdict=verdict)
            # An older fault in another field must not block the migration, so only the mapping is saved.
            try:
                persist_mapping(locked, mapping_change, write=_save_mapping_only)
            except IntegrityError:
                logger.exception(
                    "Failed to persist migrated LibreNMS mapping for %s pk=%s", type(locked).__name__, locked.pk
                )
                return _htmx_error_response("Unable to migrate the LibreNMS mapping. Please try again.")
        return None

    _writers = {
        **dict.fromkeys(HOST_ACTIONS, _write_host),
        Action.SYNC_NAME: _write_fields,
        Action.UPDATE_TYPE: _write_fields,
        Action.SYNC_SERIAL: _write_fields,
        Action.SYNC_PLATFORM: _write_platform,
        Action.MIGRATE: _migrate_id,
    }


class AddDeviceTypeMappingView(
    LibreNMSPermissionMixin, NetBoxObjectPermissionMixin, LibreNMSAPIMixin, DeviceImportHelperMixin, View
):
    """HTMX view to create a DeviceTypeMapping from the import validation modal."""

    def post(self, request, device_id):
        """Create a DeviceTypeMapping linking the LibreNMS hardware string to a NetBox DeviceType."""
        from netbox_librenms_plugin.models import DeviceTypeMapping

        # Check plugin write permission early (cheap, no API call needed).
        if error := self.require_write_permission():
            return error
        if error := _invalid_import_intent_response(request, device_id):
            return error

        # Rebind to the POSTed server, failing closed (blank/unknown/misconfigured) so a missing
        # or broken default can't 500 via the lazy librenms_api property.
        if err := _rebind_or_htmx_error(self, request):
            return err

        from dcim.models import DeviceType

        # The dialog renders again from this row, so it is as live as the row that the dialog opened with.
        libre_device, _validation, _selections, error = self.get_live_validated_device(device_id, request)
        if error is not None:
            return error

        mapping_hardware, error = self._mapping_hardware(libre_device)
        if error is not None:
            return error

        device_type_id = request.POST.get("device_type_id", "").strip()
        if not device_type_id:
            return _htmx_error_response("Please select a device type before submitting.")

        try:
            device_type_id = int(device_type_id)
        except (ValueError, TypeError):
            return _htmx_error_response("Invalid device type selection.")

        # Reject ambiguous state up front: multiple case-variant rows for the same hardware
        # string mean .first() would silently mutate an arbitrary one and leave the duplicate
        # unresolved. Fetch [:2] once and reuse it for both the ambiguity check and the
        # existing-mapping resolution rather than a separate count() + first() (two queries for
        # the same filter). Key on the NORMALISED hardware string (what's actually stored), not
        # the raw value. Mirrors AddPlatformMappingView and the locked read below.
        upfront_rows = list(DeviceTypeMapping.objects.filter(librenms_hardware__iexact=mapping_hardware)[:2])
        if len(upfront_rows) > 1:
            return _htmx_error_response(
                "Multiple mappings exist for this hardware string. Remove duplicates before updating."
            )
        # Resolve the existing mapping first so we only require the permission
        # actually needed: "add" for a new mapping, "change" for an update.
        existing_mapping = upfront_rows[0] if upfront_rows else None
        if existing_mapping:
            self.required_object_permissions = {"POST": [("view", DeviceType), ("change", DeviceTypeMapping)]}
        else:
            self.required_object_permissions = {"POST": [("view", DeviceType), ("add", DeviceTypeMapping)]}
        if error := self.require_object_permissions("POST"):
            return error
        if existing_mapping and not _mapping_change_is_allowed(self, DeviceTypeMapping, existing_mapping.pk):
            return _htmx_error_response("Existing mapping is no longer available.")

        try:
            device_type = self.restricted_queryset(DeviceType).get(pk=device_type_id)
        except DeviceType.DoesNotExist:
            return _htmx_error_response("Selected device type not found.")

        # Key on the NORMALISED hardware string (mapping_hardware), as the upfront read does.
        if error := _write_mapping_in_scope(
            self,
            DeviceTypeMapping,
            {"librenms_hardware__iexact": mapping_hardware},
            "Multiple mappings exist for this hardware string. Remove duplicates before updating.",
            field="netbox_device_type",
            target=device_type,
            existing_mapping=existing_mapping,
            create=lambda: DeviceTypeMapping.objects.create(
                librenms_hardware=mapping_hardware.lower(), netbox_device_type=device_type
            ),
        ):
            return error

        return self.render_dialog_and_row(request, device_id, libre_device)

    @staticmethod
    def _mapping_hardware(libre_device) -> tuple[str | None, HttpResponse | None]:
        """Return the mapping key of the live hardware, or the error response."""
        hardware = (libre_device.get("hardware") or "").strip()
        if not hardware or hardware == "-":
            return None, _htmx_error_response("Device has no hardware string — cannot create mapping.")

        # Key the mapping on the NORMALISED hardware string. match_librenms_hardware_to_device_type
        # normalises via the device_type rules before the DeviceTypeMapping lookup, so a mapping
        # saved under the raw value (e.g. "WS-C9300" when a rule strips it to "C9300") would never
        # be found by the revalidation below. Strip the rule output too: DeviceTypeMapping.clean()
        # strips before save, so an untrimmed key (e.g. " C9300 ") would miss the stored "c9300"
        # mapping and take the add path, then fail uniqueness validation generically on save.
        from netbox_librenms_plugin.utils import apply_normalization_rules

        mapping_hardware = (apply_normalization_rules(value=hardware, scope="device_type") or "").strip()
        if not mapping_hardware or mapping_hardware == "-":
            return None, _htmx_error_response("Device hardware normalised to an empty value — cannot create mapping.")
        return mapping_hardware, None


def _host_match_error(validation) -> HttpResponse | None:
    refusal = host_match_refusal(validation)
    return _htmx_error_response(refusal) if refusal else None


class CreatePlatformFromImportView(
    LibreNMSPermissionMixin, NetBoxObjectPermissionMixin, LibreNMSAPIMixin, DeviceImportHelperMixin, View
):
    """HTMX view to create or reuse the named OS platform, assign it to the matched object, and add its mapping."""

    def get(self, request, device_id):
        """Render the shared create-platform form fragment for the import HTMX modal."""
        from dcim.models import Manufacturer

        if error := _invalid_import_intent_response(request, device_id):
            return error

        # Rebind to the POSTed server, failing closed on a blank/unknown/misconfigured key so a
        # missing or broken default can't raise a 500 via the lazy self.librenms_api property.
        if _rebind_configured_import_server(self, request.GET) is None:
            return _htmx_error_response("Selected LibreNMS server is no longer configured.")

        libre_device, validation, selections, error = self.get_live_validated_device(device_id, request)
        if error is None:
            error = _host_match_error(validation)
        if error is None and validation["existing_device"] is not None:
            _checked, error = self._checked_target(validation, libre_device, device_id, selections)
        if error is not None:
            return error

        librenms_os = (libre_device.get("os") or "").strip().lower()
        manufacturers = list(Manufacturer.objects.all().order_by("name"))

        existing = validation["existing_device"]
        device_type = getattr(existing, "device_type", None)
        use_sysname, strip_domain = resolve_naming_preferences(request)

        return render(
            request,
            "netbox_librenms_plugin/htmx/create_platform_modal.html",
            {
                "librenms_os": librenms_os,
                "platform_name": librenms_os,
                "manufacturers": manufacturers,
                "form_action": request.path,
                "device_pk": existing.pk if existing is not None else None,
                "selected_manufacturer_pk": device_type.manufacturer_id if device_type is not None else None,
                "server_key": self.librenms_api.server_key,
                "use_htmx": True,
                "shown_fields": shown_fields(
                    request.GET[SHOWN_FIELD], selections, use_sysname=use_sysname, strip_domain=strip_domain
                ),
                # Enable the "map to existing platform" section of the combined modal.
                "libre_device": libre_device,
                "current_platform": existing.platform if existing is not None else None,
                "tracked_version": platform_version_tracking_enabled()
                and bool(PlatformFacts.from_librenms(libre_device.get("os"), libre_device.get("version")).version),
                "librenms_version": libre_device.get("version"),
            },
        )

    def post(self, request, device_id):
        """Create or reuse the named OS platform, assign it, add the optional mapping, and swap the row."""
        if error := self.require_write_permission():
            return error
        if error := _invalid_import_intent_response(request, device_id):
            return error

        # Rebind to the POSTed server, failing closed (blank/unknown/misconfigured) so a missing
        # or broken default can't 500 via the lazy librenms_api property.
        if err := _rebind_or_htmx_error(self, request):
            return err

        # The local checks come first, so a user without the platform permission causes no LibreNMS request.
        if error := self._require_create_permissions(request, None):
            return error
        platform_name = (request.POST.get("platform_name") or "").strip()
        if not platform_name:
            return _htmx_error_response("Platform name is required.")
        manufacturer, error = self._posted_manufacturer(request)
        if error:
            return error

        live_device, target, checked, error = self._live_target(request, device_id)
        if error is not None:
            return error
        target_model = None if target is None else type(target)
        facts = PlatformFacts.from_librenms(live_device.get("os"), live_device.get("version"))

        tracking = platform_version_tracking_enabled()
        named = NewOSPlatform(
            platform_name,
            facts.librenms_os,
            manufacturer=manufacturer,
            reported_version=facts.version,
        )
        if target_model is None:
            outcome = create_os_platform(named, facts, tracking=tracking, actor=request.user)
        else:
            outcome = apply_platform(
                target_model,
                target.pk,
                facts,
                checked=checked,
                tracking=tracking,
                actor=request.user,
                new_os_platform=named,
            )
        reports = platform_reports(outcome, target_model, request.user, named=True)
        if refusal := next((report.text for report in reports if report.level == messages.ERROR), None):
            return _htmx_error_response(refusal)
        logger.info(
            "CreatePlatformFromImportView: platform '%s' for LibreNMS device_id=%s: %s",
            platform_name,
            device_id,
            outcome.status,
        )
        for report in reports:
            messages.add_message(request, *report)
        if _parse_boolish(request.POST.get("create_mapping")) is True and facts.librenms_os:
            messages.add_message(
                request, *map_os_platform(facts.librenms_os, outcome.assessment.os_platform, request.user)
            )

        return self.render_dialog_and_row(request, device_id, live_device)

    def _live_target(self, request, device_id):
        """
        Read the live row, and find and check the object that it matches.

        Returns:
            tuple: The live row, the matched object and its checked row (both None without a match), and the
                error response or None.

        """
        try:
            live_device, validation, selections, error = self.get_live_validated_device(device_id, request)
        except Exception as exc:
            if classify_conflict(exc):
                raise
            logger.exception(
                "CreatePlatformFromImportView: failed to resolve assignment target for device_id=%s",
                device_id,
            )
            return (
                None,
                None,
                None,
                _htmx_error_response("Unable to confirm the target object for platform assignment."),
            )
        if error is None:
            error = _host_match_error(validation)
        target = None if error is not None else validation["existing_device"]
        if target is None:
            return live_device, None, None, error
        if error := self._require_create_permissions(request, type(target)):
            return live_device, target, None, error
        return live_device, target, *self._checked_target(validation, live_device, device_id, selections)

    def _checked_target(self, validation, row, device_id, selections):
        """Return the checked *row* for the object that it matches, and the error response when it is not its host."""
        target = validation["existing_device"]
        checked = checked_import_row(self, target, row, device_id, declared=selections.declared)
        refusal = self.host_row_refusal(target, checked)
        return checked, _htmx_error_response(refusal) if refusal else None

    def _require_create_permissions(self, request, target_model):
        """Return the error of a missing permission; the gate mirrors the sync page's Create & Sync."""
        from dcim.models import Manufacturer, Platform

        platform_name = (request.POST.get("platform_name") or "").strip()
        # A platform with this name is reused as it is: it needs "view", not "add".
        exists = (
            bool(platform_name) and named_platform(platform_name, request.POST.get("manufacturer") or "") is not None
        )
        perms = [("view", Platform) if exists else ("add", Platform)]
        if target_model is not None:
            perms.append(("change", target_model))
        # A posted manufacturer is resolved by its id through a restricted queryset.
        if (request.POST.get("manufacturer") or "").strip():
            perms.append(("view", Manufacturer))
        # "add PlatformMapping" is checked at the optional mapping write, not here.
        self.required_object_permissions = {"POST": perms}
        return self.require_object_permissions("POST")

    def _posted_manufacturer(self, request):
        """Return ``(manufacturer, None)``, or ``(None, error)`` for a posted id that the user cannot use."""
        from dcim.models import Manufacturer

        manufacturer_id = (request.POST.get("manufacturer") or "").strip()
        if not manufacturer_id:
            return None, None
        try:
            return self.restricted_queryset(Manufacturer).get(pk=int(manufacturer_id)), None
        except (Manufacturer.DoesNotExist, ValueError, TypeError):
            # A stale or tampered id is refused, never dropped to None.
            return None, _htmx_error_response("Selected manufacturer not found.")


class AddAsOOBView(
    LibreNMSPermissionMixin, NetBoxObjectPermissionMixin, LibreNMSAPIMixin, DeviceImportHelperMixin, View
):
    """HTMX view to link a LibreNMS OOB controller device to an existing NetBox Device."""

    def post(self, request, device_id):  # noqa: C901
        """Attach a LibreNMS OOB identity to the matched NetBox device."""
        if error := self.require_write_permission():
            return error
        if error := _invalid_import_intent_response(request, device_id):
            return error

        from dcim.models import Device, VirtualChassis

        existing_device_id = request.POST.get("existing_device_id")
        if not existing_device_id:
            return _htmx_error_response("Missing existing_device_id")

        # Rebind to the POSTed server, failing closed (blank/unknown/misconfigured) so a missing
        # or broken default can't 500 via the lazy librenms_api property.
        if err := _rebind_or_htmx_error(self, request):
            return err

        # Gate before the lookup (see DeviceConflictActionView.post).
        self.required_object_permissions = {"POST": [("change", Device)]}
        if error := self.require_object_permissions("POST"):
            return error

        try:
            # Scope by "change" so a constrained grant can't attach an OOB link by raw pk.
            existing_device = self.restricted_queryset(Device, "change").get(pk=int(existing_device_id))
        except (Device.DoesNotExist, ValueError):
            return _htmx_error_response("Existing device not found")

        libre_device, validation, selections, error = self.get_live_validated_device(device_id, request)
        if error is not None:
            return error

        # The dialog shows the match of the live row, and the posted Device must still be that match.
        matched = validation.get("existing_device")
        if matched is None or type(matched) is not Device or matched.pk != existing_device.pk:
            return _htmx_error_response("Device ID mismatch: existing_device_id does not match validated device")
        offer = import_offers(self, validation, libre_device, declared=selections.declared).requested(Action.ATTACH_OOB)
        if offer.withheld:
            return _htmx_error_response(offer.text)

        server_key = self.librenms_api.server_key
        librenms_id = device_id
        # The link of a chassis lives on one member, which can be another one than the matched Device.
        sync_device, checked, oob_type = offer.plan.owner, offer.plan.checked, offer.plan.oob_type
        oob_ip_str = libre_device.get("ip") or None

        with atomic_with_events():
            matched_pk = existing_device.pk
            serial_rules = SerialRules.load()
            if validation.get("existing_match_type") == "serial":
                lock_serials(existing_device, libre_device.get("serial"), rules=serial_rules, retypes=False)
            # The matched member stays as it is too; a serial writer locks a member before its master.
            hold_matched = matched_pk != sync_device.pk
            matched_is_master = hold_matched and VirtualChassis.objects.filter(master_id=matched_pk).exists()
            if hold_matched and not matched_is_master:
                _hold_device_row(matched_pk)
            sync_device, lock_error = _lock_librenms_id_assignment_target(
                self, Device, sync_device.pk, librenms_id, server_key
            )
            if lock_error is not None:
                return lock_error

            if matched_is_master:
                _hold_device_row(matched_pk)

            # A legacy ID that another request wrote before the lock is valid on every server, so it converts first.
            locked_mapping = read_mapping(sync_device)
            if locked_mapping.legacy.is_legacy:
                return _htmx_error_response(CONVERT_FIRST)

            verdict = recheck(checked, sync_device)
            if not verdict.allowed:
                return _identity_refusal_response(verdict)
            # The rule compares the ID; the stored type of the same controller can still differ.
            if locked_mapping.has_oob(server_key) and (locked_mapping.server(server_key).oob_type or "") != oob_type:
                return _htmx_error_response("OOB link was modified concurrently; refresh and retry.")
            if matched_pk == sync_device.pk:
                matched = sync_device
            else:
                matched = self.restricted_queryset(Device, "change").filter(pk=matched_pk).first()
            if matched is None or not attach_basis_holds(
                matched, libre_device, validation, server_key, selections.declared, serial_rules=serial_rules
            ):
                return _htmx_error_response(ATTACH_BASIS_LOST)
            owner = get_librenms_sync_device(matched, server_key=server_key) or matched
            if owner.pk != sync_device.pk:
                return _htmx_error_response(_IDENTITY_CHANGED)

            try:
                mapping_change = attach_oob(sync_device, server_key, librenms_id, oob_type=oob_type, verdict=verdict)
            except ValueError as exc:
                return _htmx_error_response(f"Invalid OOB data: {exc}")

            # The link is saved with the device below, also when the OOB IP is not set.
            update_fields, deferred_messages = self._set_oob_ip(request, sync_device, oob_ip_str)

            if err := _save_device(
                sync_device, update_fields, checked=checked, request=request, mapping=mapping_change
            ):
                # _save_device returns an error response (it doesn't raise), so returning
                # here would exit the atomic block normally and COMMIT the Interface/IP
                # rows created above by _set_oob_ip(). Mark the transaction rollback-only
                # so those side effects are discarded too.
                transaction.set_rollback(True)
                return err

        logger.info(
            "Linked OOB device (LibreNMS ID %d, type %s) to '%s' (server: %s)",
            librenms_id,
            oob_type,
            sync_device.name,
            server_key,
        )

        forget_device_row(device_id, server_key)

        libre_device, validation, selections = self.get_validated_device_with_selections(device_id, request)
        if not libre_device:
            # The OOB attach already committed; don't report failure on a post-commit reload
            # miss. Surface the deferred outcome messages and ask the client to refresh.
            return self.post_commit_refresh_fallback(
                request,
                json.dumps({"validationRefresh": {"deviceId": device_id}}),
                deferred_messages,
            )

        # Transaction committed and the row response is about to render — now it is safe
        # to surface the deferred OOB messages. Queuing them earlier would leak them onto
        # the next full-page load if the revalidation above bailed with an HTMX error
        # (which never consumes the message queue).
        for level, text in deferred_messages:
            messages.add_message(request, level, text)

        response = self.render_device_row(request, libre_device, validation, selections)
        # Keep the validation modal open and refresh its contents in place so
        # the user can confirm the new OOB attachment without losing context.
        response["HX-Trigger"] = json.dumps({"validationRefresh": {"deviceId": device_id}})
        return response

    def _set_oob_ip(self, request, device, address) -> tuple[list[str], list[tuple]]:
        """
        Set the OOB IP of the locked *device* to the row address *address* on the interface that the form names.

        The caller saves the changed columns, and queues the messages after its commit. A refusal keeps the link and
        rolls back the interface that the request created.

        Returns:
            tuple: The changed columns of *device*, and the level and the text of each message.

        """
        from ipam.models import IPAddress

        decision = decide_oob_ip(request, device, address)
        if decision.reason in (OobIpReason.NO_ADDRESS, OobIpReason.ALREADY_SET):
            return [], []
        refusal = decision.text
        if decision.reason is None:
            try:
                with atomic_with_events():
                    interface, reason = self._resolve_oob_interface(request, device)
                    if interface is None and reason is None:
                        text = "OOB linked. Choose an interface in the OOB form to also set the device's OOB IP."
                        return [], [(messages.INFO, text)]
                    if reason is None:
                        oob_ip, reason = self._attach_oob_ip(request, address, interface)
                    if reason is not None:
                        raise _OobIpRefused(reason)
            except _OobIpRefused as refused:
                refusal = OOB_IP_TEXTS[refused.reason]
            except ValidationError as exc:
                refusal = exception_text_for(exc, IPAddress, request.user)
            else:
                column = set_device_ip_fk(device, "oob_ip", oob_ip, save=False)
                return [column], [(messages.INFO, f"Set OOB IP {address} on interface {interface.name}.")]
        return [], [(messages.WARNING, f"OOB linked, but OOB IP {address} not set: {refusal}")]

    @staticmethod
    def _resolve_oob_interface(request, device):
        """
        Resolve (or create) the interface the OOB IP should attach to.

        Reads ``oob_interface_id`` from the OOB-attach form: an interface PK, or the
        sentinel ``"__new__"`` to create one named ``oob_new_interface_name``.

        The caller runs inside ``transaction.atomic()``. Only the locked row decides
        between reuse and create, so the ``add`` permission is checked here.

        Args:
            request: The current HTTP request (source of the interface selection).
            device: The device the interface belongs to.

        Returns:
            tuple: ``(interface, None)`` on success, ``(None, None)`` when no
                selection was made, or ``(None, reason)`` with the :class:`OobIpReason`
                that refuses the selection.

        """
        from dcim.models import Interface
        from django.core.exceptions import ValidationError

        iface_id = (request.POST.get("oob_interface_id") or "").strip()
        if iface_id == "__new__":
            name = (request.POST.get("oob_new_interface_name") or "").strip()
            if not name:
                return None, None
            # Lock the candidate so a concurrent create/delete can't flip add-vs-reuse
            # between this check and the create below.
            # Scope BEFORE locking: locking first lets a caller hold a row it cannot even see and
            # stall concurrent work on it. Lock only within the caller's scope.
            existing = (
                usable_oob_interfaces(request.user, device)
                # of=("self",): restrict() joins the permission tables, and a bare
                # select_for_update() would try to lock those joined rows too.
                .select_for_update(of=("self",))
                .filter(name=name)
                .first()
            )
            if existing is not None:
                return existing, None
            # The name may still be taken by a row outside that scope; refuse rather than race the
            # create below into an IntegrityError. `.exists()` reads no row data and takes no lock.
            if Interface.objects.filter(device=device, name=name).exists():
                return None, OobIpReason.INTERFACE_UNAVAILABLE
            if not may_add(request.user, Interface):
                return None, OobIpReason.ADD_INTERFACE
            # Nested savepoint: catching IntegrityError without one would poison the outer
            # transaction. A concurrent create of the same (device, name) — guarded by the
            # dcim_interface_unique_device_name constraint — means we just reuse the winner.
            try:
                with transaction.atomic():
                    iface = Interface(device=device, name=name, type="other")
                    # Validate field formats/length (an invalid/oversized name would otherwise
                    # raise ValidationError/DataError and surface as a 500). Skip the uniqueness
                    # check — the DB constraint + IntegrityError branch below handle the race.
                    iface.full_clean(validate_unique=False)
                    iface.save()
                    return iface, None
            except (ValidationError, DataError):
                return None, OobIpReason.INTERFACE_NAME
            except IntegrityError:
                # Lock the row we hand back: the OOB-IP assignment is generic-relational,
                # not FK-protected, so a concurrent delete before the IP save would orphan
                # oob_ip on a missing interface. select_for_update blocks that delete.
                existing = (
                    usable_oob_interfaces(request.user, device)
                    .select_for_update(of=("self",))
                    .filter(name=name)
                    .first()
                )
                # The winner of the race can sit outside the caller's scope, which is the
                # same refusal as the pre-create check above.
                return (existing, None) if existing is not None else (None, OobIpReason.INTERFACE_UNAVAILABLE)
        if iface_id:
            # Same pk rule as every other client-supplied id: ASCII digits, positive, in range.
            iface_pk = coerce_model_pk(iface_id)
            if iface_pk is None:
                return None, None
            try:
                # Lock the reused row too (same orphan-on-concurrent-delete reasoning).
                # Scoped like every other client-supplied id: the device filter proves where the
                # interface sits, not that the caller's grant covers it.
                interface = usable_oob_interfaces(request.user, device).select_for_update(of=("self",)).get(pk=iface_pk)
                return interface, None
            except Interface.DoesNotExist:
                return None, OobIpReason.INTERFACE_UNAVAILABLE
        return None, None

    @staticmethod
    def _attach_oob_ip(request, ip_str, interface):
        """
        Resolve the OOB :class:`IPAddress` for *ip_str* assigned to *interface*.

        Reuses an existing global-table record for the host (matched via ``net_host``
        so any prefix length is accepted; VRF rows are never touched) and re-homes it
        to *interface*, unless it is already assigned to a *different* device's object.
        Otherwise creates a global ``/32`` (IPv4) or ``/128`` (IPv6).

        Args:
            request: The current HTTP request (used for permission checks).
            ip_str (str): The OOB IP address to resolve.
            interface: The interface the address should be assigned to.

        Returns:
            tuple: ``(ip, None)`` on success, or ``(None, reason)`` with an :class:`OobIpReason`.

        """
        from ipam.models import IPAddress

        try:
            parsed = parse_host_address(ip_str)
        except ValueError:
            return None, OobIpReason.INVALID

        # Lock the candidate row(s) — the caller runs inside transaction.atomic() — so a
        # concurrent attach can't flip the assignment between this ownership check and
        # the save. NetBox places no unique constraint on IPAddress.address, so the
        # create path stays best-effort: this narrows the TOCTOU window, it can't close it.
        # Scope BEFORE locking: locking first lets a caller hold a row it cannot even see and
        # stall concurrent work on it. So the unlocked row decides first, and then the lock is
        # taken inside the caller's change scope.
        existing, reason = find_oob_address(request.user, interface.device, parsed)
        if reason is not None:
            return None, reason
        if existing is not None:

            def rehome(row):
                # Re-verify from the locked row: a concurrent attach could have claimed it since the read above.
                if not address_is_free_for(row, interface.device):
                    raise _OobIpRefused(OobIpReason.ADDRESS_TAKEN)
                if row.assigned_object == interface:
                    return False
                row.assigned_object = interface

            try:
                return (
                    update_existing_row(
                        IPAddress.objects.restrict(request.user, "change").filter(pk=existing.pk), rehome
                    ),
                    None,
                )
            except IPAddress.DoesNotExist:
                # Another request deleted the row, or moved it out of the caller's change grant.
                return None, OobIpReason.CHANGE_ADDRESS
            except _OobIpRefused as refused:
                return None, refused.reason

        mask = "/128" if parsed.version == 6 else "/32"
        # Nested savepoint: the caller runs inside transaction.atomic(), and catching
        # IntegrityError from create() without one would leave the outer transaction
        # rollback-only (poisoned), breaking the later _save_device() call.
        try:
            with transaction.atomic():
                return (
                    IPAddress.objects.create(
                        address=netaddr.IPNetwork(f"{parsed}{mask}"), assigned_object=interface, status="active"
                    ),
                    None,
                )
        except IntegrityError:
            return None, OobIpReason.ADDRESS_TAKEN


class PromoteToHostView(
    LibreNMSPermissionMixin, NetBoxObjectPermissionMixin, LibreNMSAPIMixin, DeviceImportHelperMixin, View
):
    """
    Promote a LibreNMS host to the primary link of an existing NetBox device.

    The existing NetBox device's current ``librenms_id.{server_key}.id`` is moved into
    the ``oob`` slot (preserving its bare-int to dict-form transition), and the incoming
    LibreNMS device id becomes the new host id. No new NetBox device is created. This
    is a reassignment, not an import.
    """

    def post(self, request, device_id):  # noqa: C901
        if error := self.require_write_permission():
            return error
        if error := _invalid_import_intent_response(request, device_id):
            return error

        from dcim.models import Device

        existing_device_id = request.POST.get("existing_device_id")
        if not existing_device_id:
            return _htmx_error_response("Missing existing_device_id")

        # Fail closed on a blank/unknown/misconfigured key (the mixin validates the default too)
        # so a broken default can't 500 via the lazy self.librenms_api property later.
        if _rebind_configured_import_server(self, request.POST) is None:
            return _htmx_error_response("Selected LibreNMS server is no longer configured.")

        # Gate before the lookup (see DeviceConflictActionView.post).
        self.required_object_permissions = {"POST": [("change", Device)]}
        if error := self.require_object_permissions("POST"):
            return error

        try:
            # Scope by "change" so a constrained grant can't re-point another device's linkage.
            existing_device = self.restricted_queryset(Device, "change").get(pk=int(existing_device_id))
        except (Device.DoesNotExist, ValueError):
            return _htmx_error_response("Existing device not found")

        # Optional per-field overrides from the pre-promote pick modal.
        # All three default to "keep current"; only applied when the POST
        # carries an explicit non-empty value.
        override_name = (request.POST.get("override_name") or "").strip() or None
        override_dt_id = (request.POST.get("override_device_type_id") or "").strip() or None
        override_platform_id = (request.POST.get("override_platform_id") or "").strip() or None

        requested = Promote(
            name=override_name,
            device_type_pk=coerce_model_pk(override_dt_id) if override_dt_id else None,
            platform_pk=coerce_model_pk(override_platform_id) if override_platform_id else None,
        )
        # A malformed pk must not read as "keep the current value".
        if bool(override_dt_id) != bool(requested.device_type_pk) or bool(override_platform_id) != bool(
            requested.platform_pk
        ):
            return _htmx_error_response(VALUE_NOT_OFFERED)

        libre_device, validation, selections, error = self.get_live_validated_device(device_id, request)
        if error is not None:
            return error

        validated_existing = validation.get("existing_device")
        if validated_existing is None:
            return _htmx_error_response("Missing validated conflict target for promotion")
        if validated_existing.pk != existing_device.pk:
            return _htmx_error_response("Device ID mismatch: existing_device_id does not match validation result")

        offer = import_offers(self, validation, libre_device, declared=selections.declared).requested(requested)
        if offer.withheld:
            return _htmx_error_response(offer.text)
        plan = offer.plan
        new_host_id, server_key = device_id, self.librenms_api.server_key

        with atomic_with_events():
            # The promotion rests on a serial match: the serial identity lock comes before the claim and the row lock.
            # A type override decides the identity of the stored serials too.
            serial_rules = SerialRules.load()
            incoming = libre_device.get("serial")
            scope = lock_serials(existing_device, incoming, rules=serial_rules, retypes=plan.device_type is not None)
            existing_device, lock_error = _lock_librenms_id_assignment_target(
                self,
                Device,
                existing_device.pk,
                new_host_id,
                server_key,
            )
            if lock_error is not None:
                return lock_error
            if not is_sole_holder(existing_device, incoming, rules=serial_rules):
                return _htmx_error_response(SERIAL_MATCH_LOST)
            if read_mapping(existing_device).legacy.is_legacy:
                return _htmx_error_response(CONVERT_FIRST)

            verdicts = [recheck(row, existing_device) for row in (plan.checked, plan.checked_old)]
            if refused := next((verdict for verdict in verdicts if not verdict.allowed), None):
                return _identity_refusal_response(refused)
            try:
                # The incoming LibreNMS device becomes the host; the previous one moves to the OOB slot.
                mapping_change = promote_to_host(
                    existing_device,
                    server_key,
                    new_host_id,
                    expected_host=plan.old_host_id,
                    oob_type=plan.oob_type,
                    verdicts=verdicts,
                )
            except ValueError as exc:
                return _htmx_error_response(f"Invalid promotion data: {exc}")

            # Promotion re-points the LibreNMS host/OOB linkage only. NetBox
            # requires primary_ip4/6 and oob_ip to be assigned to one of the
            # device's interfaces, so those relationships are set from the
            # interface-assigned IP-sync flow — not from auto-created global
            # records here.
            # Each field that the user did not choose keeps its value in NetBox.
            refusal, fields = set_row_values(
                existing_device,
                plan.fields,
                SerialUse.COMPARE,
                incoming,
                rules=serial_rules,
                user=request.user,
                serial_matched=True,
                locked=True,
                scope=scope,
            )
            if refusal:
                return _htmx_error_response(refusal)
            if err := _save_device(
                existing_device, fields, checked=plan.checked, request=request, mapping=mapping_change
            ):
                return err

        logger.info(
            "Promoted LibreNMS host (id %d) to '%s' on server %s; demoted previous link (id %d, type %s) to OOB slot",
            new_host_id,
            existing_device.name,
            server_key,
            plan.old_host_id,
            plan.oob_type,
        )

        forget_device_row(device_id, server_key)

        # Reuse the LibreNMS device already fetched above (invariant within this request); only the
        # NetBox-side validation needs to re-run to reflect the just-committed promotion/merge.
        libre_device, validation, selections = self.get_validated_device_with_selections(
            device_id, request, libre_device=libre_device
        )
        if not libre_device:
            # Promotion already committed; a post-commit reload miss must not report failure.
            return self.post_commit_refresh_fallback(
                request, json.dumps({"validationRefresh": {"deviceId": device_id}})
            )

        response = self.render_device_row(request, libre_device, validation, selections)
        # Keep the underlying validation modal open and re-fetch its content so
        # the user can see the device's new link state (host id + OOB slot)
        # without losing context. The JS handler in librenms_import.js fires a
        # fresh GET to the validation URL using the row's existing details
        # button.
        response["HX-Trigger"] = json.dumps({"validationRefresh": {"deviceId": device_id}})
        return response


class MergeNetBoxDevicesView(
    LibreNMSPermissionMixin, NetBoxObjectPermissionMixin, LibreNMSAPIMixin, DeviceImportHelperMixin, View
):
    """
    Merge two existing NetBox devices that represent the same physical box.

    The user (via radio buttons in the validation modal) picks which device is
    the **winner** (kept) and which is the **donor** (absorbed). The donor's
    LibreNMS link state under the active ``server_key`` is merged into the
    winner; the donor's active link is then cleared and a ``_migrated_to``
    marker is written.  Interfaces, cables and primary IPs are NOT moved —
    those stay on the donor for the user to re-home incrementally via the
    Stage-2b "Migrated to X" tab.
    """

    def post(self, request, device_id):  # noqa: C901
        if error := self.require_write_permission():
            return error
        if error := _invalid_import_intent_response(request, device_id):
            return error

        from dcim.models import Device

        # Fail closed on a blank/unknown/misconfigured key (the mixin validates the default too)
        # so a broken default can't 500 via the lazy self.librenms_api property later.
        if _rebind_configured_import_server(self, request.POST) is None:
            return _htmx_error_response("Selected LibreNMS server is no longer configured.")

        winner_pk_raw = request.POST.get("winner_pk")
        if not winner_pk_raw:
            return _htmx_error_response("Missing winner_pk")
        try:
            winner_pk = int(winner_pk_raw)
        except (TypeError, ValueError):
            return _htmx_error_response("Invalid winner_pk")

        libre_device, validation, selections, error = self.get_live_validated_device(device_id, request)
        if error is not None:
            return error

        # Gate before the offer, which decides on the objects: this one names the missing permission.
        self.required_object_permissions = {"POST": [("change", Device)]}
        if error := self.require_object_permissions("POST"):
            return error

        offer = import_offers(self, validation, libre_device, declared=selections.declared).requested(Merge(winner_pk))
        if offer.withheld:
            return _htmx_error_response(offer.text)
        winner, donor, checked_moves = offer.plan.winner, offer.plan.donor, offer.plan.checked_moves
        checked_pair = (offer.plan.winner_sync.pk, offer.plan.donor_sync.pk)
        # The "oob_named" candidate is the one that holds the serial, apart from the hostname match.
        serial_peer_pk = coerce_positive_int((validation["merge_candidates"].get("oob_named") or {}).get("pk"))
        changeable = self.restricted_queryset(Device, "change")
        server_key = self.librenms_api.server_key

        def _database_failure_response():
            logger.exception(
                "MergeNetBoxDevicesView: database failure merging winner=%s donor=%s",
                winner.pk,
                donor.pk,
            )
            transaction.set_rollback(True)
            return _htmx_error_response("Cannot merge because the database operation failed. Please retry.")

        # LibreNMS treats a Virtual Chassis as one logical device, so the host/OOB link lives on the
        # single sync member (get_librenms_sync_device) — which may differ from the winner/donor the
        # user selected when a candidate matched a NON-sync VC member by serial/hostname. Merge the
        # link state on the sync devices: writing it to a non-sync member would either split-brain a
        # VC that already has a linked member, or leave the donor's real link (on its sync sibling)
        # uncleared where every reader still resolves and finds it. For non-VC devices these resolve
        # back to the same rows, so the common path is unchanged. The oob_ip transfer and the
        # candidate-match check deliberately stay on the user-selected winner/donor: oob_ip is a
        # per-device FK on those rows, not a VC link.
        with transaction.atomic():
            # Lock the selected winner/donor AND every current member of their virtual chassis, in
            # deterministic pk order to avoid deadlocks, BEFORE resolving the sync device:
            # get_librenms_sync_device scans every VC member's librenms_id custom field, so resolving
            # it from unlocked rows would let a concurrent VC edit (a member joining/leaving, or the
            # id moving between members) shift the sync member to a row we never locked — splitting
            # the link across the VC. Non-VC merges add no members, so they lock the same two rows.
            serial_rules = SerialRules.load()
            assignment_lock([libre_device.get("serial")], model=Device, rules=serial_rules)
            try:
                lock_pks = {winner.pk, donor.pk}
                for candidate in (winner, donor):
                    vc = getattr(candidate, "virtual_chassis", None)
                    if vc:
                        lock_pks.update(vc.members.values_list("pk", flat=True))
                lock_pks = sorted(lock_pks)
                locked = list(Device.objects.select_for_update().filter(pk__in=lock_pks).order_by("pk"))
            except DatabaseError as exc:
                if classify_conflict(exc):
                    raise
                return _database_failure_response()
            if len(locked) != len(lock_pks):
                return _htmx_error_response(DEVICE_GONE)
            locked_by_pk = {d.pk: d for d in locked}
            winner = locked_by_pk[winner.pk]
            donor = locked_by_pk[donor.pk]
            hostname_match_pk = winner.pk if serial_peer_pk == donor.pk else donor.pk
            if serial_peer_pk not in (winner.pk, donor.pk) or not is_sole_holder(
                locked_by_pk[serial_peer_pk],
                libre_device.get("serial"),
                rules=serial_rules,
                exclude_pks=[hostname_match_pk],
            ):
                return _htmx_error_response(SERIAL_MATCH_LOST)

            # Resolve the sync devices from the now-locked, current state.
            try:
                winner_sync = get_librenms_sync_device(winner, server_key=server_key) or winner
                donor_sync = get_librenms_sync_device(donor, server_key=server_key) or donor
            except DatabaseError as exc:
                if classify_conflict(exc):
                    raise
                return _database_failure_response()
            # Fail closed if a concurrent VC change added a member after we snapshotted lock_pks and
            # the resolved sync device wasn't among the locked rows — never write the link to an
            # unlocked row; the operator can retry.
            if winner_sync.pk not in locked_by_pk or donor_sync.pk not in locked_by_pk:
                return _htmx_error_response("Virtual chassis membership changed during the merge; please retry.")
            winner_sync = locked_by_pk[winner_sync.pk]
            donor_sync = locked_by_pk[donor_sync.pk]
            # The sync devices are DERIVED (a VC sibling of the selected winner/donor), not the pks
            # scoped above, and the save block below writes their custom_field_data. Authorize them
            # too, or a grant covering only the selected pair mutates the link-holding sibling.
            sync_pks = {winner_sync.pk, donor_sync.pk}
            try:
                changeable_sync_pks = set(changeable.filter(pk__in=sync_pks).values_list("pk", flat=True))
            except DatabaseError as exc:
                if classify_conflict(exc):
                    raise
                return _database_failure_response()
            if changeable_sync_pks != sync_pks:
                return _htmx_error_response(NOT_CHANGEABLE)
            if any(read_mapping(device).legacy.is_legacy for device in (winner_sync, donor_sync)):
                return _htmx_error_response(CONVERT_FIRST)
            if winner_sync.pk == donor_sync.pk:
                return _htmx_error_response(SAME_SYNC_DEVICE)
            trigger = merge_trigger_verdict(
                RowFacts.from_row(libre_device), (winner, donor), server_key, declared=selections.declared
            )
            if not trigger.allowed:
                return _htmx_error_response(trigger.refusal)

            # merge_links() and set_device_ip_fk() raise ValueError on corrupt link shapes or an
            # ownership violation. The locked OOB-IP reads can also raise DatabaseError (for
            # example, a lock timeout). Guard the whole group: none of it persists anything (the
            # save block is below), so every failure must return a safe toast and roll back
            # rather than bubbling up as a 500.
            try:
                moves = merge_geometry(winner_sync, donor_sync, server_key).moves
                if (winner_sync.pk, donor_sync.pk) != checked_pair or set(moves) != set(checked_moves):
                    return _htmx_error_response(_IDENTITY_CHANGED)
                verdicts = [recheck(checked, winner_sync) for checked in checked_moves.values()]
                if refused := next((verdict for verdict in verdicts if not verdict.allowed), None):
                    return _identity_refusal_response(refused)
                # The donor's link clears and its migration marker lands on the donor sync device:
                # the marker must live where the link it supersedes lives.
                merge = merge_links(winner_sync, donor_sync, server_key, verdicts=verdicts)
                summary = merge.summary

                # Transfer OOB IP relationship if winner has none and donor has one — but
                # only when the underlying IP already sits on a winner-owned interface.
                # NetBox requires Device.oob_ip be assigned to one of that device's own
                # interfaces, and this merge intentionally leaves interfaces on the donor.
                # Since the persist below uses save(update_fields=...) which skips
                # full_clean(), blindly moving oob_ip would silently leave the winner
                # pointing at a donor interface. Leave it on the donor until the IP/interface
                # is re-homed (via the migrate "move IP/interface" actions).
                oob_ip_transferred = False
                if donor.oob_ip_id and not winner.oob_ip_id:
                    # Lock the IP row AND its owning interface before reading the assignment and
                    # transferring. The Device-row lock above does NOT stabilize the interface's
                    # device_id, so without these locks a concurrent interface move between the
                    # check and commit could leave winner.oob_ip pointing at an interface no longer
                    # on the winner — the invalid state set_device_ip_fk()'s contract requires the
                    # caller to lock against, exactly as migrate._reconcile_donor_device_ip_fks does.
                    from dcim.models import Interface
                    from ipam.models import IPAddress

                    locked_oob_ip = self.relock_scoped_row(IPAddress, pk=donor.oob_ip_id)
                    oob_assigned = locked_oob_ip.assigned_object if locked_oob_ip is not None else None
                    if isinstance(oob_assigned, Interface):
                        locked_iface = self.relock_scoped_row(Interface, pk=oob_assigned.pk)
                        if locked_iface is not None and locked_iface.device_id == winner.pk:
                            # Refresh the cached GenericForeignKey on locked_oob_ip to the freshly
                            # locked interface: set_device_ip_fk() re-reads locked_oob_ip.assigned_object
                            # for its ownership check, but the GFK cache still holds the pre-lock
                            # snapshot (the FK id fields didn't change, so Django won't re-query). A
                            # concurrent move ONTO the winner landing between the assigned_object read
                            # above and this lock would otherwise pass the locked-row gate here and then
                            # be spuriously rejected against the stale device_id — mirrors the
                            # freshen-after-lock pattern in migrate._reconcile_donor_device_ip_fks.
                            locked_oob_ip.assigned_object = locked_iface
                            # set_device_ip_fk() re-checks the address is on a winner interface
                            # (verified above under lock) and assigns without saving — the batched
                            # donor-then-winner save below preserves the release-before-claim
                            # ordering the UNIQUE oob_ip FK requires.
                            set_device_ip_fk(winner, "oob_ip", locked_oob_ip, save=False)
                            set_device_ip_fk(donor, "oob_ip", None, save=False)
                            oob_ip_transferred = True
            except ValueError as exc:
                # Nothing was persisted yet, but locks were taken under this atomic block — roll
                # back defensively before returning the fail-closed toast.
                transaction.set_rollback(True)
                return _htmx_error_response(str(exc))
            except DatabaseError as exc:
                if classify_conflict(exc):
                    raise
                return _database_failure_response()

            try:
                _save_merge_group(
                    merge,
                    verdicts=verdicts,
                    winner=winner,
                    donor=donor,
                    winner_sync=winner_sync,
                    donor_sync=donor_sync,
                    oob_ip_moved=oob_ip_transferred,
                    request=request,
                )
            except _MergeRefused as merge_refused:
                logger.error(
                    "MergeNetBoxDevicesView: failed to persist merge winner=%s donor=%s",
                    winner.pk,
                    donor.pk,
                )
                transaction.set_rollback(True)
                return merge_refused.response

        logger.info(
            "Merged NetBox device '%s' (pk=%d) into '%s' (pk=%d) on server %s. Summary: %s; oob_ip_transferred=%s",
            donor.name,
            donor.pk,
            winner.name,
            winner.pk,
            server_key,
            summary,
            oob_ip_transferred,
        )

        forget_device_row(device_id, server_key)

        # Reuse the LibreNMS device already fetched above (invariant within this request); only the
        # NetBox-side validation needs to re-run to reflect the just-committed promotion/merge.
        libre_device, validation, selections = self.get_validated_device_with_selections(
            device_id, request, libre_device=libre_device
        )
        if not libre_device:
            # Merge already committed; a post-commit reload miss must not report failure
            # (the donor is already absorbed — a retry would target stale/invalid state).
            return self.post_commit_refresh_fallback(request, "closeModal")

        response = self.render_device_row(request, libre_device, validation, selections)
        response["HX-Trigger"] = "closeModal"
        return response


class SaveUserPrefView(LibreNMSPermissionMixin, View):
    """Save a user preference via POST. Used by JS toggle handlers."""

    # A fetch() caller reads the answer, so the middleware answers with a JSON error.
    answers_json = True

    ALLOWED_PREFS = {
        "import_columns": IMPORT_CONTEXT_COLUMNS_PREFERENCE,
        "use_sysname": "plugins.netbox_librenms_plugin.use_sysname",
        "strip_domain": "plugins.netbox_librenms_plugin.strip_domain",
        "set_primary_ip": SET_PRIMARY_IP_PREFERENCE,
        "create_missing_interfaces": CREATE_MISSING_INTERFACES_PREFERENCE,
        "interface_name_field": "plugins.netbox_librenms_plugin.interface_name_field",
        "interface_sync_options": INTERFACE_SYNC_OPTIONS_PREFERENCE,
    }

    def post(self, request):
        """Persist a user preference toggle value."""
        try:
            data = json.loads(request.body)
        except (json.JSONDecodeError, ValueError):
            return JsonResponse({"error": "Invalid JSON"}, status=400)
        # json.loads can return any JSON type (list, str, number, null); a non-object payload would
        # AttributeError on data.get() below. Reject it as a 400 rather than 500.
        if not isinstance(data, dict):
            return JsonResponse({"error": "Invalid JSON payload"}, status=400)

        key = data.get("key")
        value = data.get("value")
        # The page and its count of choices; the save ignores a choice older than the stored one of that page.
        client_id, sequence = data.get("client_id"), data.get("sequence")
        order = None
        if client_id is not None or sequence is not None:
            if (
                not isinstance(client_id, str)
                or not 0 < len(client_id) <= 64
                or isinstance(sequence, bool)
                or not isinstance(sequence, int)
                or sequence < 0
            ):
                return JsonResponse({"error": "Invalid save order"}, status=400)
            order = (client_id, sequence)

        # ALLOWED_PREFS is a dict, so an unhashable key from the JSON body raises rather than
        # missing; the envelope check above stops one level short of this.
        if not isinstance(key, str) or key not in self.ALLOWED_PREFS:
            return JsonResponse({"error": "Invalid preference key"}, status=400)

        if key == "interface_name_field":
            raw_platform_id = data.get("platform_id")
            platform_id = coerce_model_pk(raw_platform_id)
            if raw_platform_id is not None and platform_id is None:
                return JsonResponse({"error": "Invalid platform ID"}, status=400)
            if not save_interface_name_preference(request, value, platform_id):
                return JsonResponse({"error": "Invalid interface name field"}, status=400)
            return JsonResponse({"status": "ok"})

        if key == "import_columns":
            validated_columns = validate_import_context_columns(value)
            if validated_columns is None:
                return JsonResponse({"error": "Invalid import columns"}, status=400)
            value = list(validated_columns)

        if key in ("set_primary_ip", "create_missing_interfaces") and not isinstance(value, bool):
            return JsonResponse({"error": "Invalid preference value"}, status=400)

        if key == "interface_sync_options":
            value = validate_interface_sync_options(value)
            if value is None:
                return JsonResponse({"error": "Invalid interface sync options"}, status=400)

        save_user_pref(request, self.ALLOWED_PREFS[key], value, order=order)
        return JsonResponse({"status": "ok"})


class AddPlatformMappingView(
    LibreNMSPermissionMixin, NetBoxObjectPermissionMixin, LibreNMSAPIMixin, DeviceImportHelperMixin, View
):
    """HTMX view to create a PlatformMapping from the import validation modal."""

    def post(self, request, device_id):
        """Create a PlatformMapping linking the LibreNMS OS string to a NetBox Platform."""
        if error := self.require_write_permission():
            return error
        if error := _invalid_import_intent_response(request, device_id):
            return error

        from dcim.models import Platform

        from netbox_librenms_plugin.models import PlatformMapping

        # Rebind to the POSTed server, failing closed (blank/unknown/misconfigured) so a missing
        # or broken default can't 500 via the lazy librenms_api property.
        if err := _rebind_or_htmx_error(self, request):
            return err

        # The dialog renders again from this row, so it is as live as the row that the dialog opened with.
        libre_device, _validation, _selections, error = self.get_live_validated_device(device_id, request)
        if error is not None:
            return error

        librenms_os = (libre_device.get("os") or "").strip()
        if not librenms_os or librenms_os == "-":
            return _htmx_error_response("Device has no OS string — cannot create mapping.")

        platform_id = request.POST.get("platform_id", "").strip()
        if not platform_id:
            return _htmx_error_response("Please select a platform before submitting.")

        try:
            platform_id = int(platform_id)
        except (ValueError, TypeError):
            return _htmx_error_response("Invalid platform selection.")

        # Fetch [:2] once and reuse it for both the ambiguity check and the existing-mapping
        # resolution rather than a separate count() + first() (two queries for the same filter).
        # Mirrors AddDeviceTypeMappingView and the locked read below.
        upfront_rows = list(PlatformMapping.objects.filter(librenms_os__iexact=librenms_os)[:2])
        if len(upfront_rows) > 1:
            return _htmx_error_response(
                "Multiple mappings exist for this OS string. Remove duplicates before updating."
            )
        existing_mapping = upfront_rows[0] if upfront_rows else None
        self.required_object_permissions = {
            "POST": [
                ("view", Platform),
                ("change", PlatformMapping) if existing_mapping else ("add", PlatformMapping),
            ]
        }
        if error := self.require_object_permissions("POST"):
            return error
        if existing_mapping and not _mapping_change_is_allowed(self, PlatformMapping, existing_mapping.pk):
            return _htmx_error_response("Existing mapping is no longer available.")

        try:
            platform = self.restricted_queryset(Platform).get(pk=platform_id)
        except Platform.DoesNotExist:
            return _htmx_error_response("Selected platform not found.")

        if error := _write_mapping_in_scope(
            self,
            PlatformMapping,
            {"librenms_os__iexact": librenms_os},
            "Multiple mappings exist for this OS string. Remove duplicates before updating.",
            field="netbox_platform",
            target=platform,
            existing_mapping=existing_mapping,
            create=lambda: PlatformMapping.objects.create(librenms_os=librenms_os.lower(), netbox_platform=platform),
        ):
            return error

        return self.render_dialog_and_row(request, device_id, libre_device)
