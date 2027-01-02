import itertools
import logging
from urllib.parse import urlencode

from dcim.models import Device, DeviceType, Manufacturer, Platform
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils.html import escape
from django.views import View
from virtualization.models import VirtualMachine

from netbox_librenms_plugin.identity_rule import Discovery, log_refusal, recheck
from netbox_librenms_plugin.import_utils import _determine_device_name
from netbox_librenms_plugin.import_utils.disclosure import serial_conflict_text
from netbox_librenms_plugin.import_utils.naming import _name_candidates
from netbox_librenms_plugin.models import RuleConfigurationError
from netbox_librenms_plugin.import_utils.virtual_chassis import existing_member_name, stack_rows_refusal
from netbox_librenms_plugin.platform_versions import (
    FactsSource,
    NewOSPlatform,
    OutcomeStatus,
    PlatformFacts,
    apply_platform,
    map_os_platform,
    named_platform,
    platform_reports,
    platform_version_tracking_enabled,
)
from netbox_librenms_plugin.server_mappings import (
    AmbiguousLibreNMSIdError,
    ContainerStatus,
    IdentityOwned,
    convert_legacy,
    persist_mapping,
    read_mapping,
    release_server,
    require_server_key,
    set_preference,
)
from netbox_librenms_plugin.serial_identity import (
    DEVICE_TYPE_GONE,
    RETYPE_HELD,
    SerialRules,
    assignment_fit_refusal,
    assignment_lock,
    device_assignment,
    direct_serial_sync_refusal,
    display,
    is_serial_value,
    is_sole_holder,
    keeps_stored_serial,
    lock_chassis_of,
    locked_context,
    retype_conflict,
    retype_lock,
    retype_scope,
    stored_form_refusal,
    written_device_conflict,
)
from netbox_librenms_plugin.server_selection import build_server_mappings, get_librenms_sync_device, mapping_owner
from netbox_librenms_plugin.sync_cache import SyncTab
from netbox_librenms_plugin.transactions import (
    atomic_with_events,
    classify_conflict,
    run_transaction,
    update_existing_row,
)
from netbox_librenms_plugin.utils import (
    LIBRENMS_SERVER_UNCONFIGURED,
    match_librenms_hardware_to_device_type,
    resolve_naming_preferences,
    exception_text_for,
    validation_error_detail,
    write_failure_message,
)
from netbox_librenms_plugin.views.mixins import (
    LibreNMSAPIMixin,
    LibreNMSPermissionMixin,
    NetBoxObjectPermissionMixin,
    redirect_with_server_key,
    resolve_configured_server_key,
)

logger = logging.getLogger(__name__)


SYNC_OBJECT_TYPES = ("device", "vm")
_NO_LIBRENMS_NAME = "No name could be determined from LibreNMS"
# The refusals of the Sync page field writers; the Sync page shows the same text in place of the button.
FIELD_WRITE_REFUSAL = "You do not have the plugin write permission, so this page cannot sync the field."
FIELD_CHANGE_REFUSAL = "You cannot change this device, so this page cannot sync the field."
NAME_ALREADY_MATCHES = "The NetBox name already matches LibreNMS."
NO_LIBRENMS_HARDWARE = "No hardware information available in LibreNMS"
DEVICE_TYPE_ALREADY_MATCHES = "The NetBox device type already matches LibreNMS."
SERIAL_NO_IDENTITY = "The LibreNMS serial identifies no hardware."
SERIAL_ALREADY_MATCHES = "The NetBox serial already matches LibreNMS."
# The refusals that report a state, not an error; the page shows a check mark for the ALREADY_MATCHES ones.
_REFUSAL_LEVELS = {
    NAME_ALREADY_MATCHES: messages.INFO,
    DEVICE_TYPE_ALREADY_MATCHES: messages.INFO,
    SERIAL_ALREADY_MATCHES: messages.INFO,
    NO_LIBRENMS_HARDWARE: messages.WARNING,
    SERIAL_NO_IDENTITY: messages.WARNING,
}
# The refusals of the VC Serials dialog and its writer.
VC_SERIALS_WRITE_REFUSAL = "You do not have the plugin write permission, so this dialog cannot assign serials."
VC_SERIALS_PAGE_REFUSAL = "You cannot change this device, so this dialog cannot assign serials."
VC_SERIALS_NO_CHASSIS = "Device is not part of a virtual chassis"
VC_INVENTORY_UNREADABLE = "Could not read the LibreNMS inventory."
# The refusals that only a stale page or a hand-made post meets; format them with the names in braces.
DEVICE_GONE = "Device no longer exists."
VC_SERIALS_DIALOG_STALE = "The VC Serials dialog is out of date. Reload the page and try again."
VC_SERIALS_MEMBER_TWICE = "One member is selected for more than one serial. Select each member once."
VC_MEMBER_NOT_FOUND = "Device with ID {member_id} not found"
VC_SYNC_DEVICE_GONE = "The sync device of this virtual chassis no longer exists."
VC_MEMBER_LEFT = "{member} is not part of the same virtual chassis"
VC_MEMBER_SERIAL_CHANGED = "{member}: the serial changed while the dialog was open. Reload the page and try again."
NOT_MAPPING_OWNER = "The server mappings of this virtual chassis are on another member. Reload the page and try again."


# The Sync page shows the field rows only on the page of the chassis sync member.
CHASSIS_MEMBER_FIELDS_REFUSAL = (
    "This device is a member of a virtual chassis. Sync its fields on the page of the chassis sync member."
)


def chassis_member_refusal(*, is_sync_device) -> str:
    """Return why the Sync page and the name, type, serial and legacy ID writers change no member but the sync member."""
    return "" if is_sync_device else CHASSIS_MEMBER_FIELDS_REFUSAL


def field_sync_device(device, *, server_key):
    """Return the device whose LibreNMS link the Sync page fields read: for a chassis member, the chassis sync member."""
    # A legacy ID on the member must not shadow the scoped ID of another member; the helper orders them.
    return get_librenms_sync_device(device, server_key=server_key) or device


def mapping_owner_refusal(obj) -> str:
    """Return why the preferred server writer stores no preference on *obj*, a chassis member that is not the owner."""
    return "" if mapping_owner(obj).pk == obj.pk else NOT_MAPPING_OWNER


def device_field_permissions():
    """Return the object permissions of the Sync page writers of the device name, type and serial."""
    return [("change", Device)]


def vc_serials_permissions():
    """Return the object permissions of the VC Serials writer; the dialog offers its members by them."""
    return [("change", Device)]


def field_permission_refusal(*, can_write, can_change) -> str:
    """Return why the Sync page offers no field sync to the user, else ""; the writers check the same grants."""
    if not can_write:
        return FIELD_WRITE_REFUSAL
    if not can_change:
        return FIELD_CHANGE_REFUSAL
    return ""


def _permission_first(permission_refusal, field_refusal, already_matches) -> str:
    """Return the permission refusal before *field_refusal*, except for a field that matches: it needs no write."""
    return field_refusal if field_refusal == already_matches else permission_refusal or field_refusal


def device_name_refusal(*, permission_refusal, librenms_name, member_name, member_name_refusal, current_name) -> str:
    """
    Return why the name sync writes nothing, else ""; the Sync page and ``UpdateDeviceNameView`` call it.

    *librenms_name* tells whether LibreNMS reports a sysName or hostname; *member_name* is the name that the
    sync writes, or None when the member name pattern gives the member none, and *member_name_refusal* says why.
    """
    refusal = _device_name_field_refusal(librenms_name, member_name, member_name_refusal, current_name)
    return _permission_first(permission_refusal, refusal, NAME_ALREADY_MATCHES)


def _device_name_field_refusal(librenms_name, member_name, member_name_refusal, current_name) -> str:
    if not librenms_name:
        return _NO_LIBRENMS_NAME
    if member_name is None:
        return member_name_refusal
    if member_name == current_name:
        return NAME_ALREADY_MATCHES
    return ""


def device_name_sync(device, device_info, *, use_sysname, strip_domain, rules, permission_refusal, user) -> tuple:
    """Return the name that the name sync writes on *device*, or None, and its ``device_name_refusal`` for *user*."""
    name = _determine_device_name(device_info, use_sysname=use_sysname, strip_domain=strip_domain)
    try:
        resolved, member_name_refusal = existing_member_name(name, device, rules)
    except RuleConfigurationError as exc:
        # A member name reads the serial rules of its chassis; the text names the rule only to a viewer of the rule.
        resolved, member_name_refusal = None, exc.shown_to(user).public_message
    refusal = device_name_refusal(
        permission_refusal=permission_refusal,
        librenms_name=any(_name_candidates(device_info)),
        member_name=resolved,
        member_name_refusal=member_name_refusal,
        current_name=device.name,
    )
    return resolved, refusal


def device_type_refusal(*, permission_refusal, hardware, match, current_type, retype_refusal) -> str:
    """
    Return why the device type sync writes nothing, else ""; the Sync page and ``UpdateDeviceTypeView`` call it.

    *match* is the result of ``match_librenms_hardware_to_device_type`` for *hardware*; *retype_refusal* is
    ``RETYPE_HELD`` when the new type gives a serial a second holder, the text of a broken serial rule, or "".
    """
    refusal = _device_type_field_refusal(hardware, match, current_type, retype_refusal)
    return _permission_first(permission_refusal, refusal, DEVICE_TYPE_ALREADY_MATCHES)


def _device_type_field_refusal(hardware, match, current_type, retype_refusal) -> str:
    if not hardware:
        return NO_LIBRENMS_HARDWARE
    if match is None:
        return f"Ambiguous hardware match for '{hardware}': multiple matching mappings/device types found."
    if not match["matched"]:
        return f"No matching DeviceType found for hardware '{hardware}'"
    if current_type is not None and current_type.pk == match["device_type"].pk:
        return DEVICE_TYPE_ALREADY_MATCHES
    return retype_refusal


def device_serial_refusal(
    *, permission_refusal, incoming, fit_refusal, assignment, conflict_text, chassis_refusal=""
) -> str:
    """
    Return why a device serial write stores nothing, else ""; the Sync page and the serial writers call it.

    *assignment* is the ``device_assignment`` of *incoming*, or None before it is read. *fit_refusal* is the
    ``assignment_fit_refusal``, and *conflict_text* the text of ``assignment.conflict`` for the viewer.
    *chassis_refusal* is the ``direct_serial_sync_refusal`` of a direct device serial sync: only the VC Serials
    dialog assigns the serial of a chassis member.
    """
    # Only the VC Serials dialog assigns the serial of a chassis member.
    refusal = chassis_refusal or _device_serial_field_refusal(incoming, fit_refusal, assignment, conflict_text)
    return _permission_first(permission_refusal, refusal, SERIAL_ALREADY_MATCHES)


def _device_serial_field_refusal(incoming, fit_refusal, assignment, conflict_text) -> str:
    # A value that is not a serial, or that the database cannot hold, is refused before it locks or resolves.
    if refusal := stored_form_refusal(incoming, Device):
        return refusal
    if fit_refusal:
        return fit_refusal
    if assignment is None:
        return ""
    if assignment.conflict is not None:
        return conflict_text
    if assignment.absent:
        return SERIAL_NO_IDENTITY
    if assignment.value is None:
        return SERIAL_ALREADY_MATCHES
    return ""


def vc_serials_refusal(*, can_write, can_change, in_chassis, inventory_refusal) -> str:
    """
    Return why the VC Serials dialog assigns no serial, else ""; the dialog and ``AssignVCSerialView`` call it.

    *inventory_refusal* is why the LibreNMS inventory of the chassis gives no stack: ``stack_rows_refusal``.
    """
    if not can_write:
        return VC_SERIALS_WRITE_REFUSAL
    if not can_change:
        return VC_SERIALS_PAGE_REFUSAL
    if not in_chassis:
        return VC_SERIALS_NO_CHASSIS
    return inventory_refusal


def vc_member_refusal(member, refusal) -> str:
    """Return the text of a VC Serials refusal for one *member*: its name, then the *refusal*."""
    return f"{member.name}: {refusal}"


def _report_refusal(request, refusal, default=messages.ERROR):
    """Show a field writer refusal at the level that its constant has, else at *default*."""
    messages.add_message(request, _REFUSAL_LEVELS.get(refusal, default), refusal)


def device_serial_sync(
    device, incoming, *, rules, user, context, permission_refusal, write_set_pks=(), direct=False
) -> tuple:
    """
    Return the ``device_serial_refusal`` of *incoming* on *device* under the serial *context*, and its assignment.

    The Sync page passes the context of the device that it shows; a writer passes ``locked_context`` of its row.
    *direct* is true for the device serial row of the Sync page and its writer, not for the VC Serials dialog.
    """
    admitted = is_serial_value(incoming)
    fit = assignment_fit_refusal(incoming, Device, context) if admitted else ""
    try:
        assignment = (
            device_assignment(device, incoming, rules=rules, write_set_pks=write_set_pks, context=context)
            if admitted and not fit
            else None
        )
    except RuleConfigurationError as exc:
        # The holder lookup reads the rules of every manufacturer; a broken one stops only this serial write.
        return exc.shown_to(user).public_message, None
    conflict = assignment.conflict if assignment is not None else None
    refusal = device_serial_refusal(
        permission_refusal=permission_refusal,
        incoming=incoming,
        fit_refusal=fit,
        assignment=assignment,
        conflict_text=serial_conflict_text(conflict, display(incoming), user) if conflict is not None else "",
        chassis_refusal=direct_serial_sync_refusal(device) if direct else "",
    )
    return refusal, assignment


def _normalize_sync_object_type(value):
    """Return the canonical sync object type, or None when it is not supported."""
    if value == "virtualmachine":
        value = "vm"
    return value if value in SYNC_OBJECT_TYPES else None


def _sync_model(object_type):
    """Return the model that owns the LibreNMS mapping for one object type."""
    return VirtualMachine if object_type == "vm" else Device


def _sync_url_name(object_type):
    """Return the sync-page URL name for one object type."""
    if object_type == "vm":
        return "plugins:netbox_librenms_plugin:vm_librenms_sync"
    return "plugins:netbox_librenms_plugin:device_librenms_sync"


def _validated_sync_tab(request):
    """Return the submitted sync tab when it is one of the supported resources."""
    submitted_tab = request.POST.get("tab")
    return submitted_tab if submitted_tab in {tab.value for tab in SyncTab} else None


def _validated_active_server_key(request, field="active_server_key"):
    """Return a safe server key for preserving the active sync-page context."""
    submitted_key = request.POST.get(field, "").strip()
    if not submitted_key:
        return None
    try:
        return require_server_key(submitted_key)
    except ValueError:
        return None


def _server_mapping_redirect(object_type, pk, active_server_key=None, active_sync_tab=None):
    """Redirect a sync-page action to its validated object sync context."""
    url = reverse(_sync_url_name(object_type), kwargs={"pk": pk})
    query = {}
    if active_sync_tab:
        query["tab"] = active_sync_tab
    if active_server_key:
        query["server_key"] = active_server_key
    if query:
        url = f"{url}?{urlencode(query)}"
    return redirect(url)


def _device_sync_redirect(request, pk, server_key):
    """
    Redirect to the device sync tab, carrying the already-resolved ``server_key``.

    The four field-sync views (name/serial/type/platform) rebind the API to the POSTed server up
    front; their redirects must preserve that key so a multi-server user returns to the same
    server's tab instead of the session/default one. ``server_key`` here is the config-matched key
    from ``rebind_api_for_server`` (not a raw POST value), so it is reflected directly; a None key
    (a stale/removed server) redirects to the bare tab. ``redirect_with_server_key`` still gates the
    final URL on the open-redirect barrier (CWE-601).

    Args:
        request (HttpRequest): The current HTTP request.
        pk (int): The NetBox device primary key.
        server_key (str | None): The resolved LibreNMS server key.

    Returns:
        HttpResponseRedirect: The redirect to the device sync tab.

    """
    url = reverse("plugins:netbox_librenms_plugin:device_librenms_sync", kwargs={"pk": pk})
    return redirect_with_server_key(request, url, server_key)


def _name_sync_redirect(request, pk, server_key):
    """Redirect to the device sync tab with the naming options of the POST, so the tab names the device as the form did."""
    use_sysname, strip_domain = resolve_naming_preferences(request)
    naming = urlencode({"use_sysname": str(use_sysname).lower(), "strip_domain": str(strip_domain).lower()})
    url = reverse("plugins:netbox_librenms_plugin:device_librenms_sync", kwargs={"pk": pk})
    return redirect_with_server_key(request, f"{url}?{naming}", server_key)


class _WriteRefused(Exception):
    """A check of the locked row refused the write; the message and its level are for the user."""

    def __init__(self, message, level=messages.ERROR):
        super().__init__(message)
        self.level = level


def _checked_row_or_redirect(view, request, pk, source, server_key, *, redirect=_device_sync_redirect):
    """
    Read the live LibreNMS row of *source* for a write to the device *pk*, and report a refusal to *request*.

    Returns:
        tuple: ``(CheckedRow, None)``, or ``(None, redirect)`` when the row is not the host of *source*.

    """
    checked = view.live_host_row(source)
    refusal = view.host_row_refusal(source, checked)
    if refusal is None:
        return checked, None
    messages.error(request, refusal)
    return None, redirect(request, pk, server_key)


def _share_locked_source(checked):
    """
    Lock the object that *checked* was read for ``FOR SHARE``, and return it as it is now.

    The user writes nothing to it, so the lock needs no permission on it.

    Raises:
        Model.DoesNotExist: The object was deleted.

    """
    model = checked.source_model
    table = connection.ops.quote_name(model._meta.db_table)
    with connection.cursor() as cursor:
        cursor.execute(f"SELECT 1 FROM {table} WHERE id = %s FOR SHARE", [checked.source_pk])
    return model.objects.get(pk=checked.source_pk)


def _require_host_row(checked, locked_source, destinations, values=None):
    """
    Decide again, on locked rows, that the checked LibreNMS row may be written to *destinations*; return the verdict.

    *values* are what the write gives *locked_source*.
    """
    verdict = recheck(checked, locked_source, destinations=destinations, values=values)
    if not verdict.allowed:
        log_refusal(verdict)
        raise _WriteRefused(verdict.refusal)
    return verdict


def _write_device_field(
    view, request, pk, server_key, field, value, action, *, checked, check=None, redirect=_device_sync_redirect
):
    """
    Write *value* to *field* of the locked device, and report a failure to *request*.

    *value* comes from *checked*, the LibreNMS row of the device. The identity rule decides that row again under
    the lock. *check*, when given, reads the locked row before the write and raises ``_WriteRefused`` to stop it.
    *redirect* builds the redirect of a failure from ``(request, pk, server_key)``.

    Returns:
        tuple: ``(old_value, None)`` after the write, or ``(None, redirect)`` when the write failed.

    """
    old_values = []

    def apply(row):
        _require_host_row(checked, row, [row], {field: value})
        if check is not None:
            check(row)
        old_values.append(getattr(row, field))
        setattr(row, field, value)

    try:
        update_existing_row(view.restricted_queryset(Device, "change").filter(pk=pk), apply)
    except Device.DoesNotExist:
        messages.error(request, DEVICE_GONE)
        return None, redirect(request, pk, server_key)
    except _WriteRefused as exc:
        messages.add_message(request, exc.level, str(exc))
        return None, redirect(request, pk, server_key)
    except (ValidationError, IntegrityError) as e:
        if classify_conflict(e):
            raise
        messages.error(request, write_failure_message(e, action, field, Device, request.user))
        return None, redirect(request, pk, server_key)
    return old_values[0], None


def _write_device_serial(view, request, pk, server_key, incoming, *, checked):
    """
    Write the LibreNMS serial *incoming* to the locked standalone device.

    *incoming* comes from *checked*, the LibreNMS row of the device. The identity rule decides it again under the lock.
    The serial identity locks come before the row lock, then the conflict check reads the locked row.

    Returns:
        tuple: ``(old serial, None)`` after the write, or ``(None, redirect)`` when nothing was written.

    """
    serial = display(incoming)
    old_values = []

    def apply(row):
        _require_host_row(checked, row, [row])
        # The Sync page read the same decision; the locked row decides it again.
        refusal, assignment = device_serial_sync(
            row,
            incoming,
            rules=serial_rules,
            user=request.user,
            context=locked_context(row, rules=serial_rules),
            permission_refusal="",
            direct=True,
        )
        if refusal:
            raise _WriteRefused(refusal, _REFUSAL_LEVELS.get(refusal, messages.ERROR))
        old_values.append(row.serial)
        row.serial = assignment.value

    try:
        with atomic_with_events():
            serial_rules = SerialRules.load()
            assignment_lock([incoming], model=Device, rules=serial_rules)
            update_existing_row(view.restricted_queryset(Device, "change").filter(pk=pk), apply)
    except Device.DoesNotExist:
        messages.error(request, DEVICE_GONE)
        return None, _device_sync_redirect(request, pk, server_key)
    except _WriteRefused as exc:
        messages.add_message(request, exc.level, str(exc))
        return None, _device_sync_redirect(request, pk, server_key)
    except (ValidationError, IntegrityError) as e:
        if classify_conflict(e):
            raise
        messages.error(
            request, write_failure_message(e, f"update serial to '{serial}'", "serial", Device, request.user)
        )
        return None, _device_sync_redirect(request, pk, server_key)
    return old_values[0], None


def _live_platform_row(view, subject, server_key):
    """
    Read the live LibreNMS row that gives *subject* its platform, through *view*'s bound server.

    A virtual chassis member uses the row of the chassis sync device for *server_key*, as the sync page does.
    The platform goes to every member of the chassis, so the sync of any member has the same result.

    Returns:
        tuple: ``(CheckedRow, PlatformFacts, FactsSource, None)``, or ``(None, None, None, text)`` for a refused row.

    """
    source = field_sync_device(subject, server_key=server_key)
    checked = view.live_host_row(source)
    refusal = view.host_row_refusal(source, checked)
    if refusal is not None:
        return None, None, None, refusal
    facts = PlatformFacts.from_librenms(checked.row.get("os"), checked.row.get("version"))
    return checked, facts, FactsSource(getattr(subject, "virtual_chassis_id", None)), None


def _add_reports(request, reports):
    for report in reports:
        messages.add_message(request, *report)


class UpdateDeviceNameView(LibreNMSPermissionMixin, NetBoxObjectPermissionMixin, LibreNMSAPIMixin, View):
    """Update NetBox device name from LibreNMS sysName."""

    required_object_permissions = {
        "POST": device_field_permissions(),
    }

    def post(self, request, pk):
        """Sync the device name from LibreNMS sysName."""
        if error := self.require_all_permissions("POST"):
            return error

        device = self.restrict_object_or_404(Device, "change", pk=pk)

        # Rebind the API client to the POSTed server before resolving the per-server librenms_id,
        # so a multi-server user acting on a non-default tab isn't routed through the globally
        # selected server (returning the wrong device's id, or none). Mirrors
        # ConvertLegacyLibreNMSIdView.
        server_key = self.rebind_api_for_posted_server(request.POST)
        if server_key is None:
            messages.error(request, LIBRENMS_SERVER_UNCONFIGURED)
            return _name_sync_redirect(request, pk, server_key)

        # The LibreNMS device that the Sync page read, scoped to the POST-rebound server.
        sync_device = field_sync_device(device, server_key=server_key)
        if refusal := chassis_member_refusal(is_sync_device=sync_device.pk == device.pk):
            messages.error(request, refusal)
            return _name_sync_redirect(request, pk, server_key)
        checked, failed = _checked_row_or_redirect(
            self, request, pk, sync_device, server_key, redirect=_name_sync_redirect
        )
        if failed is not None:
            return failed
        device_info = checked.row

        use_sysname, strip_domain = resolve_naming_preferences(request)
        serial_rules = SerialRules.load()
        resolved_name, refusal = device_name_sync(
            device,
            device_info,
            use_sysname=use_sysname,
            strip_domain=strip_domain,
            rules=serial_rules,
            permission_refusal="",
            user=request.user,
        )
        if refusal:
            _report_refusal(request, refusal, messages.WARNING)
            return _name_sync_redirect(request, pk, server_key)

        old_name, failed = _write_device_field(
            self,
            request,
            pk,
            server_key,
            "name",
            resolved_name,
            f"update device name to '{resolved_name}'",
            checked=checked,
            redirect=_name_sync_redirect,
        )
        if failed is not None:
            return failed

        messages.success(request, f"Device name updated from '{old_name}' to '{resolved_name}'")

        return _name_sync_redirect(request, pk, server_key)


class UpdateDeviceSerialView(LibreNMSPermissionMixin, NetBoxObjectPermissionMixin, LibreNMSAPIMixin, View):
    """Update NetBox device serial number from LibreNMS."""

    required_object_permissions = {
        "POST": device_field_permissions(),
    }

    def post(self, request, pk):
        """Sync the device serial number from LibreNMS."""
        # Check both plugin write and NetBox object permissions
        if error := self.require_all_permissions("POST"):
            return error

        device = self.restrict_object_or_404(Device, "change", pk=pk)

        # Rebind the API client to the POSTed server before resolving the per-server librenms_id,
        # so a multi-server user acting on a non-default tab isn't routed through the globally
        # selected server (returning the wrong device's id, or none). Mirrors
        # ConvertLegacyLibreNMSIdView.
        server_key = self.rebind_api_for_posted_server(request.POST)
        if server_key is None:
            messages.error(request, LIBRENMS_SERVER_UNCONFIGURED)
            return _device_sync_redirect(request, pk, server_key)

        sync_device = field_sync_device(device, server_key=server_key)
        if refusal := chassis_member_refusal(is_sync_device=sync_device.pk == device.pk):
            messages.error(request, refusal)
            return _device_sync_redirect(request, pk, server_key)
        checked, failed = _checked_row_or_redirect(self, request, pk, sync_device, server_key)
        if failed is not None:
            return failed

        incoming = checked.row.get("serial")
        # Before the locks: the writer reads the assignment under them.
        if refusal := device_serial_refusal(
            permission_refusal="", incoming=incoming, fit_refusal="", assignment=None, conflict_text=""
        ):
            _report_refusal(request, refusal)
            return _device_sync_redirect(request, pk, server_key)
        serial = display(incoming)
        old_serial, failed = _write_device_serial(self, request, pk, server_key, incoming, checked=checked)
        if failed is not None:
            return failed

        if old_serial:
            messages.success(
                request,
                f"Device serial updated from '{old_serial}' to '{serial}'",
            )
        else:
            messages.success(request, f"Device serial set to '{serial}'")

        return _device_sync_redirect(request, pk, server_key)


class UpdateDeviceTypeView(LibreNMSPermissionMixin, NetBoxObjectPermissionMixin, LibreNMSAPIMixin, View):
    """Update NetBox DeviceType using LibreNMS hardware metadata."""

    required_object_permissions = {
        "POST": device_field_permissions(),
    }

    def post(self, request, pk):
        """Sync the device type from LibreNMS hardware info."""
        # Check both plugin write and NetBox object permissions
        if error := self.require_all_permissions("POST"):
            return error

        device = self.restrict_object_or_404(Device, "change", pk=pk)

        # Rebind the API client to the POSTed server before resolving the per-server librenms_id,
        # so a multi-server user acting on a non-default tab isn't routed through the globally
        # selected server (returning the wrong device's id, or none). Mirrors
        # ConvertLegacyLibreNMSIdView.
        server_key = self.rebind_api_for_posted_server(request.POST)
        if server_key is None:
            messages.error(request, LIBRENMS_SERVER_UNCONFIGURED)
            return _device_sync_redirect(request, pk, server_key)

        sync_device = field_sync_device(device, server_key=server_key)
        if refusal := chassis_member_refusal(is_sync_device=sync_device.pk == device.pk):
            messages.error(request, refusal)
            return _device_sync_redirect(request, pk, server_key)
        checked, failed = _checked_row_or_redirect(self, request, pk, sync_device, server_key)
        if failed is not None:
            return failed

        hardware = checked.row.get("hardware")
        match_result = match_librenms_hardware_to_device_type(hardware) if hardware else None
        # Before the locks: the locked row decides the serial holders again.
        if refusal := device_type_refusal(
            permission_refusal="",
            hardware=hardware,
            match=match_result,
            current_type=device.device_type,
            retype_refusal="",
        ):
            _report_refusal(request, refusal)
            return _device_sync_redirect(request, pk, server_key)

        device_type = match_result["device_type"]
        # The type decides the identity of the stored serials: their identity locks come before the row lock.
        serial_rules = SerialRules.load()
        scope = retype_scope(device)

        def no_new_holder(row):
            try:
                held = retype_conflict(row, device_type, rules=serial_rules, scope=scope)
            except DeviceType.DoesNotExist:
                raise _WriteRefused(DEVICE_TYPE_GONE) from None
            if refusal := device_type_refusal(
                permission_refusal="",
                hardware=hardware,
                match=match_result,
                current_type=row.device_type,
                retype_refusal=RETYPE_HELD if held else "",
            ):
                raise _WriteRefused(refusal, _REFUSAL_LEVELS.get(refusal, messages.ERROR))

        with atomic_with_events():
            retype_lock(scope, rules=serial_rules)
            lock_chassis_of(pk)
            old_device_type, failed = _write_device_field(
                self,
                request,
                pk,
                server_key,
                "device_type",
                device_type,
                f"update device type to '{device_type}'",
                checked=checked,
                check=no_new_holder,
            )
        if failed is not None:
            return failed

        messages.success(
            request,
            f"Device type updated from '{old_device_type}' to '{device_type}'",
        )

        return _device_sync_redirect(request, pk, server_key)


class UpdateDevicePlatformView(LibreNMSPermissionMixin, NetBoxObjectPermissionMixin, LibreNMSAPIMixin, View):
    """Give the device, or each member of its virtual chassis, the platform that the LibreNMS OS and version call for."""

    subject_model = Device
    sync_url_name = "plugins:netbox_librenms_plugin:device_librenms_sync"
    required_object_permissions = {
        "POST": [("change", Device)],
    }

    def post(self, request, pk):
        """Apply the platform assessment of the subject, with live LibreNMS facts."""
        if error := self.require_all_permissions("POST"):
            return error

        subject = self.restrict_object_or_404(self.subject_model, "change", pk=pk)

        # Rebind to the POSTed server so a multi-server user reads this tab's LibreNMS device.
        server_key = self.rebind_api_for_posted_server(request.POST)
        if server_key is None:
            messages.error(request, LIBRENMS_SERVER_UNCONFIGURED)
            return self._redirect(request, pk, server_key)

        checked, facts, source, lookup_failure = _live_platform_row(self, subject, server_key)
        if lookup_failure:
            messages.error(request, lookup_failure)
            return self._redirect(request, pk, server_key)
        if not facts.librenms_os:
            messages.warning(request, "No OS information available in LibreNMS")
            return self._redirect(request, pk, server_key)

        outcome = apply_platform(
            self.subject_model,
            pk,
            facts,
            checked=checked,
            tracking=platform_version_tracking_enabled(),
            actor=request.user,
            source=source,
        )
        _add_reports(request, platform_reports(outcome, self.subject_model, request.user))
        return self._redirect(request, pk, server_key)

    def _redirect(self, request, pk, server_key):
        return redirect_with_server_key(request, reverse(self.sync_url_name, kwargs={"pk": pk}), server_key)


class UpdateVMPlatformView(UpdateDevicePlatformView):
    """Give the virtual machine the platform that its LibreNMS OS (and version, when tracked) calls for."""

    subject_model = VirtualMachine
    sync_url_name = "plugins:netbox_librenms_plugin:vm_librenms_sync"
    required_object_permissions = {
        "POST": [("change", VirtualMachine)],
    }


class CreateAndAssignPlatformView(LibreNMSPermissionMixin, NetBoxObjectPermissionMixin, LibreNMSAPIMixin, View):
    """Create the OS platform the user names, and assign it (or its version platform) to the device or its chassis."""

    subject_model = Device
    sync_url_name = "plugins:netbox_librenms_plugin:device_librenms_sync"
    required_object_permissions = {
        "POST": [
            ("change", Device),
            ("add", Platform),
        ],
    }

    def post(self, request, pk):
        """Create the named OS platform (or reuse one with that name), then assign the subject its platform."""
        create_mapping = bool(request.POST.get("create_mapping"))
        # A stray space must not force the create path past the case-insensitive name match.
        platform_name = (request.POST.get("platform_name") or "").strip()
        # A platform with this name is reused as it is: it needs "view", not "add".
        existing_platform = None
        if platform_name:
            existing_platform = named_platform(platform_name, request.POST.get("manufacturer") or "")

        required = [("change", self.subject_model)]
        if existing_platform is None:
            required.append(("add", Platform))
        else:
            required.append(("view", Platform))
        # A posted manufacturer is resolved by its id through a restricted queryset.
        if (request.POST.get("manufacturer") or "").strip():
            required.append(("view", Manufacturer))
        # "add PlatformMapping" is checked at the optional mapping write, not here.
        self.required_object_permissions = {"POST": required}

        if error := self.require_all_permissions("POST"):
            return error

        if existing_platform is not None:
            existing_platform = self.restricted_queryset(Platform).filter(pk=existing_platform.pk).first()
            if existing_platform is None:
                messages.error(request, "Selected platform is not available.")
                return self._sync_redirect(request, pk, self._active_key())

        subject = self.restrict_object_or_404(self.subject_model, "change", pk=pk)
        # Rebinding keeps the redirect on the active server and binds the live read below.
        server_key = self.rebind_api_for_posted_server(request.POST)

        if not platform_name:
            messages.error(request, "Platform name is required")
            return self._sync_redirect(request, pk, self._active_key())

        manufacturer = None
        manufacturer_id = (request.POST.get("manufacturer") or "").strip()
        if manufacturer_id:
            try:
                manufacturer = self.restricted_queryset(Manufacturer).get(pk=manufacturer_id)
            except (Manufacturer.DoesNotExist, ValueError):
                messages.error(request, "Selected manufacturer is not available.")
                return self._sync_redirect(request, pk, self._active_key())

        # The OS and version come from LibreNMS, never from the posted form.
        checked, facts, source, lookup_failure = self._bound_live_row(subject, server_key)
        if lookup_failure:
            messages.error(request, lookup_failure)
            return self._sync_redirect(request, pk, self._active_key())

        # The posted OS and version are what the page showed; a different one makes the create stale.
        named = NewOSPlatform(
            platform_name,
            request.POST.get("librenms_os") or "",
            manufacturer=manufacturer,
            reported_version=request.POST.get("librenms_version") or "",
        )
        outcome = apply_platform(
            self.subject_model,
            pk,
            facts,
            checked=checked,
            tracking=platform_version_tracking_enabled(),
            actor=request.user,
            new_os_platform=named,
            source=source,
        )
        _add_reports(request, platform_reports(outcome, self.subject_model, request.user, named=True))
        if outcome.status not in (OutcomeStatus.APPLIED, OutcomeStatus.UNCHANGED):
            return self._sync_redirect(request, pk, self._active_key())
        if create_mapping and facts.librenms_os:
            messages.add_message(
                request, *map_os_platform(facts.librenms_os, outcome.assessment.os_platform, request.user)
            )
        return self._sync_redirect(request, pk, self._active_key())

    def _active_key(self):
        return getattr(getattr(self, "_librenms_api", None), "server_key", None)

    def _bound_live_row(self, subject, server_key):
        """Return the subject's live row from the posted server, or why it cannot be used; never another server."""
        if server_key is None:
            return None, None, None, LIBRENMS_SERVER_UNCONFIGURED
        return _live_platform_row(self, subject, server_key)

    def _sync_redirect(self, request, pk, fallback_server_key=None):
        """
        Redirect to the subject's sync tab, preserving the POST-scoped server_key.

        When the form omits server_key, *fallback_server_key* (the active API server) keeps the
        server context. The key is reflected only when it matches a configured server, and the
        redirect is gated by ``redirect_with_server_key`` (the CWE-601 barrier).
        """
        url = reverse(self.sync_url_name, kwargs={"pk": pk})
        requested = (request.POST.get("server_key") or "").strip() or (fallback_server_key or "").strip()
        server_key = resolve_configured_server_key(requested)
        return redirect_with_server_key(request, url, server_key)


class CreateAndAssignVMPlatformView(CreateAndAssignPlatformView):
    """Create the OS platform the user names (and its version platform when tracked) and assign it to the VM."""

    subject_model = VirtualMachine
    sync_url_name = "plugins:netbox_librenms_plugin:vm_librenms_sync"
    required_object_permissions = {
        "POST": [
            ("change", VirtualMachine),
            ("add", Platform),
        ],
    }


class AssignVCSerialView(LibreNMSPermissionMixin, NetBoxObjectPermissionMixin, LibreNMSAPIMixin, View):
    """Assign serial numbers to each virtual chassis member."""

    required_object_permissions = {
        "POST": vc_serials_permissions(),
    }

    def post(self, request, pk):
        """Sync serial numbers to virtual chassis member devices."""
        # Check both plugin write and NetBox object permissions
        if error := self.require_all_permissions("POST"):
            return error

        device = self.restrict_object_or_404(Device, "change", pk=pk)
        # The modal posts the tab's server scope, so return the user to that same server and tab
        # instead of the session/default one.
        active_server_key = _validated_active_server_key(request, "server_key")
        active_sync_tab = _validated_sync_tab(request)

        # The permission checks above ran; the dialog reads the same decision with the grants of the user.
        in_chassis = device.virtual_chassis_id is not None
        inventory_refusal, checked = self._checked_stack_row(device, request.POST) if in_chassis else ("", None)
        if refusal := vc_serials_refusal(
            can_write=True, can_change=True, in_chassis=in_chassis, inventory_refusal=inventory_refusal
        ):
            messages.error(request, refusal)
            return _server_mapping_redirect("device", pk, active_server_key, active_sync_tab)

        rows = _posted_vc_serial_rows(request.POST)
        if rows is None:
            messages.error(request, VC_SERIALS_DIALOG_STALE)
            return _server_mapping_redirect("device", pk, active_server_key, active_sync_tab)

        # One transaction for all members: a lock conflict rolls back every member, and the runner retries once.
        assignments_made, errors = run_transaction(lambda: self._assign_serials(device, rows, checked))

        if assignments_made > 0:
            messages.success(
                request,
                f"Successfully assigned {assignments_made} serial number(s) to VC members",
            )

        if errors:
            for error in errors:
                messages.error(request, error)

        if assignments_made == 0 and not errors:
            messages.info(request, "No serial assignments were made")

        return _server_mapping_redirect("device", pk, active_server_key, active_sync_tab)

    def _checked_stack_row(self, device, data):
        """Return why the chassis of *device* gives no stack on the posted server, else "", and the checked LibreNMS row."""
        server_key = self.rebind_api_for_posted_server(data)
        if server_key is None:
            return LIBRENMS_SERVER_UNCONFIGURED, None
        # The dialog reads the inventory of the chassis sync device; a read check must not store a discovered ID.
        source = field_sync_device(device, server_key=server_key)
        checked = self.live_host_row(source, discovery=Discovery.NONE)
        if refusal := self.host_row_refusal(source, checked):
            return refusal, None
        success, inventory = self.librenms_api.get_device_inventory(checked.device_id, missing_is_empty=True)
        if not success:
            return VC_INVENTORY_UNREADABLE, None
        return stack_rows_refusal(inventory), checked

    def _assign_serials(self, device, rows, checked):
        """Run one attempt: write each posted member serial; return the count of writes and the error texts."""
        try:
            # A refusal rolls back only this savepoint, so the runner still sees a lock conflict that a member caught.
            with atomic_with_events():
                return self._write_serials(device, rows, checked), []
        except _SerialsRefused as exc:
            return 0, exc.errors

    def _write_serials(self, device, rows, checked):
        """
        Write each posted member serial of the LibreNMS row *checked*; return the count of writes.

        Raises:
            _SerialsRefused: A member refuses its serial; the caller rolls back every member.

        """
        errors = []
        targets = []
        for raw_serial, member_id in rows:
            try:
                targets.append((int(member_id), raw_serial))
            except ValueError:
                errors.append(VC_MEMBER_NOT_FOUND.format(member_id=member_id))
        write_set_pks = [member_pk for member_pk, _raw_serial in targets]
        if len(set(write_set_pks)) < len(write_set_pks):
            # A later row would overwrite an earlier one, and the success count would count both rows.
            raise _SerialsRefused([*errors, VC_SERIALS_MEMBER_TWICE])
        serial_rules = SerialRules.load()
        unchanged = self._unchanged_member_pks(targets)
        # One set of serial identity locks for every row that writes, before any member row lock.
        assignment_lock(
            [raw_serial for member_pk, raw_serial in targets if member_pk not in unchanged],
            model=Device,
            rules=serial_rules,
        )
        # Every member that the attempt writes must be in this chassis, so one chassis lock covers them.
        lock_chassis_of(device.pk)
        if refusal := vc_serials_refusal(
            can_write=True,
            can_change=True,
            in_chassis=Device.objects.filter(pk=device.pk, virtual_chassis_id=device.virtual_chassis_id).exists(),
            inventory_refusal="",
        ):
            raise _SerialsRefused([*errors, refusal])
        try:
            source = _share_locked_source(checked)
        except Device.DoesNotExist:
            raise _SerialsRefused([VC_SYNC_DEVICE_GONE]) from None
        saved = []
        for member_pk, raw_serial in targets:
            try:
                if member := self._assign_member_serial(
                    device,
                    member_pk,
                    raw_serial,
                    serial_rules,
                    write_set_pks,
                    checked,
                    source,
                    unchanged=member_pk in unchanged,
                ):
                    saved.append((member, raw_serial))
            except Device.DoesNotExist:
                errors.append(VC_MEMBER_NOT_FOUND.format(member_id=member_pk))
            except _WriteRefused as exc:
                errors.append(str(exc))
        # The final serials of the set: a swap among the members is valid, two members with one identity are not.
        written_pks = {member.pk for member, _raw_serial in saved}
        for member, raw_serial in saved:
            serial = display(raw_serial)
            # The other written members hold the serial only in this post, so a stored holder is named first.
            others = written_pks - {member.pk}
            if (stored := written_device_conflict(member, rules=serial_rules, exclude_pks=others)) is not None:
                errors.append(vc_member_refusal(member, serial_conflict_text(stored, serial, self.request.user)))
            elif (posted := written_device_conflict(member, rules=serial_rules)) is not None:
                # A holder that committed between the two reads is a stored holder, not a member of the post.
                # An Unavailable read has no matches, so it keeps its own reason.
                if posted.matches and all(row.pk in others for row in posted.matches):
                    errors.append(vc_member_refusal(member, _posted_serial_refusal(posted, serial)))
                else:
                    errors.append(vc_member_refusal(member, serial_conflict_text(posted, serial, self.request.user)))
        if errors:
            raise _SerialsRefused(errors)
        return len(saved)

    def _unchanged_member_pks(self, targets):
        """Return the pks of the posted members that store their posted serial already, read without a lock."""
        stored = dict(
            self.restricted_queryset(Device, "change")
            .filter(pk__in=[member_pk for member_pk, _raw_serial in targets])
            .values_list("pk", "serial")
        )
        return {
            member_pk
            for member_pk, raw_serial in targets
            if member_pk in stored and keeps_stored_serial(stored[member_pk], raw_serial, Device)
        }

    def _assign_member_serial(
        self, device, member_id, raw_serial, serial_rules, write_set_pks, checked, source, *, unchanged=False
    ):
        """
        Write *raw_serial* to the locked member *member_id* of the chassis of *device*; return the saved member.

        The serial comes from *checked*, the LibreNMS row of the locked sync device *source*.
        An *unchanged* member took no identity lock, so a serial that changed since the read refuses.

        Raises:
            _WriteRefused: The member refuses the serial; the message is for the user.

        """
        locked = []
        saved = []

        def apply(member):
            locked.append(member)
            if member.virtual_chassis_id != device.virtual_chassis_id:
                raise _WriteRefused(VC_MEMBER_LEFT.format(member=member.name))
            if unchanged and not keeps_stored_serial(member.serial, raw_serial, Device):
                raise _WriteRefused(VC_MEMBER_SERIAL_CHANGED.format(member=member.name))
            _require_host_row(checked, source, [member])
            refusal, assignment = device_serial_sync(
                member,
                raw_serial,
                rules=serial_rules,
                user=self.request.user,
                context=locked_context(member, rules=serial_rules),
                permission_refusal="",
                write_set_pks=write_set_pks,
            )
            # A member that stores the serial already gets no write and no error.
            if refusal == SERIAL_ALREADY_MATCHES:
                return False
            if refusal:
                raise _WriteRefused(vc_member_refusal(member, refusal))
            member.serial = assignment.value
            saved.append(member)
            return None

        try:
            # Scoped like the page device: the member's pk comes from the POST, so the same-VC
            # check alone would let a constrained grant write a serial onto a member it does not cover.
            update_existing_row(self.restricted_queryset(Device, "change").filter(pk=member_id), apply)
        except (ValidationError, IntegrityError) as e:
            raise _WriteRefused(
                write_failure_message(e, f"set serial on {locked[0].name}", "serial", Device, self.request.user)
            ) from e
        return saved[0] if saved else None


def _posted_serial_refusal(conflict, serial):
    """Return the refusal text of a serial that *conflict* finds only on members that the same post wrote."""
    # A written member is in the user's change scope, and the disclosure rules name an object in that scope.
    names = ", ".join(f"member '{row.name}'" for row in conflict.matches)
    return f"Serial conflict: '{serial}' is selected for this member and for {names}. Select it for one member only."


class _SerialsRefused(Exception):
    """A member of the VC Serials post refused its serial, so no member is written; the texts are for the user."""

    def __init__(self, errors):
        super().__init__(errors)
        # A refused LibreNMS row gives each member the same text.
        self.errors = list(dict.fromkeys(errors))


_SERIAL_MISMATCH_MESSAGE = (
    "Serial number not confirmed: the device does not hold the LibreNMS serial, or another device holds it too. "
    "Cannot convert the legacy ID."
)


def _posted_vc_serial_rows(data):
    """
    Return ``[(LibreNMS serial, member id)]`` for each row of the VC Serials dialog that assigns a serial, in order.

    Each row posts ``member_id_N`` and the raw LibreNMS serial ``librenms_serial_N``. A row without
    the raw serial is malformed, so None refuses the post.
    """
    rows = []
    for index in itertools.count(1):
        if f"member_id_{index}" not in data:
            return rows
        if f"librenms_serial_{index}" not in data:
            return None
        # A selected member is written or refused, also for a placeholder serial.
        if member_id := data[f"member_id_{index}"]:
            rows.append((data[f"librenms_serial_{index}"], member_id))


def _has_removable_mapping(mapping, server_key):
    """Return whether *server_key* has an entry, or a readable legacy value that ``default`` serves."""
    return mapping.server(server_key) is not None or (server_key == "default" and mapping.legacy.is_legacy)


def _save_mapping_fields(row, fields):
    """Validate only the mapping storage that *fields* names, then save only it: other fields may be invalid."""
    row.clean_fields(exclude={field.name for field in row._meta.fields if field.name not in fields})
    row.save(update_fields=[*fields, "last_updated"])


class RemoveServerMappingView(LibreNMSPermissionMixin, NetBoxObjectPermissionMixin, View):
    """Remove a single server entry from the device's (or VM's) librenms_id custom field dict."""

    required_object_permissions = {
        "POST": [("change", Device), ("change", VirtualMachine)],
    }

    def _get_object(self, object_type, pk):
        """Return the Device or VirtualMachine for the given pk."""
        model = _sync_model(object_type)
        return self.restrict_object_or_404(model, "change", pk=pk), model

    def post(self, request, pk):
        # Scope required permissions to the specific model being modified before checking.
        raw_object_type = request.POST.get("object_type", "device")
        object_type = _normalize_sync_object_type(raw_object_type)
        if object_type is None:
            return HttpResponse(f"Invalid object_type: {escape(raw_object_type)}", status=400)
        target_model = _sync_model(object_type)
        self.required_object_permissions = {"POST": [("change", target_model)]}

        if error := self.require_all_permissions("POST"):
            return error

        active_sync_tab = _validated_sync_tab(request)
        active_server_key = _validated_active_server_key(request)
        # A chassis member can store an orphan entry that the owner lacks, so the post removes the entry of *obj*.
        obj, model = self._get_object(object_type, pk)
        server_key = request.POST.get("server_key", "").strip()

        if not server_key:
            messages.error(request, "No server_key provided.")
            return _server_mapping_redirect(object_type, pk, active_server_key, active_sync_tab)
        try:
            server_key = require_server_key(server_key)
        except ValueError as exc:
            messages.error(request, str(exc))
            return _server_mapping_redirect(object_type, pk, active_server_key, active_sync_tab)

        if not _has_removable_mapping(read_mapping(obj), server_key):
            messages.warning(request, f"No mapping found for server '{server_key}'.")
            return _server_mapping_redirect(object_type, pk, active_server_key, active_sync_tab)

        # Refuse to remove mappings for servers that are still configured in the plugin.
        # Only orphaned (unconfigured) mappings may be removed via this endpoint.
        # Guard both multi-server mode (servers dict) and legacy single-server mode
        # (top-level librenms_url in plugin config, which implicitly defines "default")
        # but only when no servers section is configured (pure legacy mode).
        from django.conf import settings as django_settings

        plugins_cfg = django_settings.PLUGINS_CONFIG.get("netbox_librenms_plugin", {})
        configured_servers = plugins_cfg.get("servers") or {}
        if not isinstance(configured_servers, dict):
            configured_servers = {}
        legacy_url_configured = bool(plugins_cfg.get("librenms_url"))
        if server_key in configured_servers or (
            legacy_url_configured and not configured_servers and server_key == "default"
        ):
            messages.error(
                request,
                f"Cannot remove mapping for configured server '{server_key}'. "
                "Remove the server from plugin configuration first, then retry.",
            )
            return _server_mapping_redirect(object_type, pk, active_server_key, active_sync_tab)

        with transaction.atomic():
            try:
                obj_locked = self.restricted_queryset(model, "change").select_for_update(of=("self",)).get(pk=pk)
            except model.DoesNotExist:
                messages.error(request, f"{model.__name__} no longer exists.")
                return _server_mapping_redirect(object_type, pk, active_server_key, active_sync_tab)
            # Re-check after acquiring lock; mirror the pre-transaction protection logic
            _is_protected = server_key in configured_servers or (
                legacy_url_configured and not configured_servers and server_key == "default"
            )
            if _has_removable_mapping(read_mapping(obj_locked), server_key) and not _is_protected:
                obj_locked.snapshot()
                # A legacy value has no server entry, so removing it leaves an empty mapping.
                change = release_server(obj_locked, server_key, clear_preference=False)
                # The count reads the mapping after the removal, so a preference for the removed server goes.
                usable_count = sum(
                    mapping.is_selectable for mapping in build_server_mappings(obj_locked, mapping=change.after)
                )
                if usable_count <= 1:
                    change = release_server(obj_locked, server_key, clear_preference=True)
                try:
                    persist_mapping(obj_locked, change, write=_save_mapping_fields)
                except ValidationError as exc:
                    transaction.set_rollback(True)
                    logger.exception(
                        "Validation error removing LibreNMS mapping for server %r: %s",
                        server_key,
                        validation_error_detail(exc),
                    )
                    messages.error(
                        request,
                        f"Validation error removing LibreNMS mapping: {exception_text_for(exc, model, request.user)}",
                    )
                    return _server_mapping_redirect(object_type, pk, active_server_key, active_sync_tab)
                removed = True
            else:
                removed = False

        # After the commit: a lock conflict at COMMIT must not leave a success message behind.
        if removed:
            messages.success(request, f"Removed LibreNMS mapping for server '{server_key}'.")
        else:
            messages.warning(request, f"Mapping for server '{server_key}' was already removed.")
        return _server_mapping_redirect(object_type, pk, active_server_key, active_sync_tab)


class SetPreferredServerView(LibreNMSPermissionMixin, NetBoxObjectPermissionMixin, View):
    """Store the preferred server on a Device or VirtualMachine mapping owner."""

    required_object_permissions = {
        "POST": [("change", Device), ("change", VirtualMachine)],
    }

    def _redirect(self, object_type, pk, active_server_key=None, active_sync_tab=None):
        return _server_mapping_redirect(object_type, pk, active_server_key, active_sync_tab)

    def post(self, request, pk):
        raw_object_type = request.POST.get("object_type", "device")
        object_type = _normalize_sync_object_type(raw_object_type)
        if object_type is None:
            return HttpResponse(f"Invalid object_type: {escape(raw_object_type)}", status=400)

        model = _sync_model(object_type)
        self.required_object_permissions = {"POST": [("change", model)]}
        if error := self.require_all_permissions("POST"):
            return error

        active_sync_tab = _validated_sync_tab(request)
        try:
            requested_key = require_server_key(request.POST.get("server_key", ""))
        except ValueError as exc:
            messages.error(request, str(exc))
            # The later branches keep the user's server context; this one must too, or a
            # malformed submission drops a non-default page back to the default server.
            return self._redirect(object_type, pk, _validated_active_server_key(request), active_sync_tab)
        submitted_active_key = request.POST.get("active_server_key", "").strip() or None

        with transaction.atomic():
            owner = get_object_or_404(
                self.restricted_queryset(model, "change").select_for_update(of=("self",)),
                pk=pk,
            )
            if refusal := mapping_owner_refusal(owner):
                messages.error(request, refusal)
                return self._redirect(object_type, pk, _validated_active_server_key(request), active_sync_tab)
            mappings = build_server_mappings(owner)
            selectable_keys = {mapping.server_key for mapping in mappings if mapping.is_selectable}
            active_server_key = submitted_active_key if submitted_active_key in selectable_keys else None
            if len(selectable_keys) <= 1:
                messages.error(request, "A preferred server requires at least two usable object mappings.")
                return self._redirect(object_type, pk, active_server_key, active_sync_tab)
            if requested_key not in selectable_keys:
                messages.error(request, "The preferred server is not a usable mapping for this object.")
                return self._redirect(object_type, pk, active_server_key, active_sync_tab)

            owner.snapshot()
            try:
                persist_mapping(owner, set_preference(owner, requested_key), write=_save_mapping_fields)
            except ValidationError as exc:
                transaction.set_rollback(True)
                logger.warning(
                    "Validation error saving the preferred LibreNMS server %r: %s",
                    requested_key,
                    validation_error_detail(exc),
                )
                messages.error(
                    request,
                    f"Validation error changing preferred server: {exception_text_for(exc, model, request.user)}",
                )
                return self._redirect(object_type, pk, active_server_key, active_sync_tab)

        messages.success(request, f"Preferred LibreNMS server changed to '{requested_key}'.")
        return self._redirect(object_type, pk, active_server_key, active_sync_tab)


class ConvertLegacyLibreNMSIdView(LibreNMSPermissionMixin, NetBoxObjectPermissionMixin, LibreNMSAPIMixin, View):
    """
    Convert a legacy bare-integer librenms_id to the server-scoped JSON dict format.

    Only allowed when the NetBox serial matches the LibreNMS serial, so the
    association can be verified before scoping the ID to the active server.
    """

    required_object_permissions = {
        "POST": [("change", Device), ("change", VirtualMachine)],
    }

    def _get_model_and_object(self, object_type, pk):
        model = _sync_model(object_type)
        return model, self.restrict_object_or_404(model, "change", pk=pk)

    def _sync_url(self, object_type, pk):
        url = reverse(_sync_url_name(object_type), kwargs={"pk": pk})
        # Propagate the active multi-server server_key so redirects land on the server the user was
        # working in. Source it here (re-match against the trusted config, with a bound-API
        # fallback), then delegate the redirect to the shared redirect_with_server_key — like the
        # sibling _sync_redirect / _failure_redirect — so the open-redirect barrier
        # (url_has_allowed_host_and_scheme, sink inside the validated branch — CWE-601) lives in one
        # place and can't drift between the two server_key-preserving redirects.
        request = getattr(self, "request", None)
        if request is None:
            return redirect(url)
        requested = (request.POST.get("server_key") or request.GET.get("server_key") or "").strip()
        # Re-source the matched key from the trusted config rather than echoing the raw request
        # value. A stale/unconfigured POST key (server removed since the page loaded, or tampered)
        # resolves to None here — so it must NOT short-circuit the fallback below.
        server_key = resolve_configured_server_key(requested)
        if not server_key:
            # POST omitted server_key OR sent an unconfigured one — fall back to the active API
            # server the action ran against so a non-default-server user isn't dropped onto the
            # default tab. Prefer the already-bound _librenms_api; when nothing is bound (e.g. a
            # fail-closed rebind returned None on a missing/misconfigured default) leave server_key
            # unset so the redirect lands on the bare sync tab, rather than re-running the lazy
            # self.librenms_api construction the rebind deliberately avoided (it can raise, or
            # silently resolve to a different first-configured server → wrong tab).
            bound = getattr(self, "_librenms_api", None)
            fallback = (getattr(bound, "server_key", "") or "").strip() if bound is not None else ""
            server_key = resolve_configured_server_key(fallback)
        return redirect_with_server_key(request, url, server_key)

    def post(self, request, pk):  # noqa: C901
        raw_object_type = request.POST.get("object_type", "device")
        object_type = _normalize_sync_object_type(raw_object_type)
        if object_type is None:
            return HttpResponse(f"Invalid object_type: {escape(raw_object_type)}", status=400)

        target_model = _sync_model(object_type)
        self.required_object_permissions = {"POST": [("change", target_model)]}
        if error := self.require_all_permissions("POST"):
            return error

        model, obj = self._get_model_and_object(object_type, pk)
        # Rebind the API client to the POST-scoped server before any lookup/migration so the
        # legacy-ID conversion is verified (get_device_info), conflict-checked and written
        # (convert_legacy and its persistence) under the same server
        # namespace the user is acting on — otherwise a multi-server page could check server A
        # while redirecting back to server B and write the mapping under the wrong key.
        server_key = self.rebind_api_for_posted_server(request.POST)
        if server_key is None:
            messages.error(request, LIBRENMS_SERVER_UNCONFIGURED)
            return self._sync_url(object_type, pk)
        # The Sync page offers the conversion with the field rows, on the page of the chassis sync member only.
        if refusal := chassis_member_refusal(is_sync_device=field_sync_device(obj, server_key=server_key).pk == obj.pk):
            messages.error(request, refusal)
            return self._sync_url(object_type, pk)

        # Verify the device actually has a legacy bare-int librenms_id. The reader's wide rule
        # accepts exactly the values the "Convert ID" badge shows, so " 42 " is no dead end.
        mapping = read_mapping(obj)
        if mapping.container in (ContainerStatus.SCOPED, ContainerStatus.ABSENT):
            messages.warning(request, "librenms_id is already in the server-scoped JSON format.")
            return self._sync_url(object_type, pk)
        if not mapping.legacy.is_legacy:
            messages.error(request, "librenms_id is not a valid integer; cannot convert.")
            return self._sync_url(object_type, pk)
        librenms_id = mapping.legacy.readable_id

        # The conversion binds the ID to one server, so the row must be this object there.
        checked = self.live_host_row(obj, discovery=Discovery.NONE)
        if refusal := self.host_row_refusal(obj, checked):
            messages.error(request, refusal)
            return self._sync_url(object_type, pk)

        # VMs have no serial field in NetBox; skip the serial gate for them.
        is_vm = object_type == "vm"
        serial_rules = SerialRules.load()
        incoming_serial = checked.row.get("serial")
        if not is_vm and not is_sole_holder(obj, incoming_serial, rules=serial_rules):
            messages.error(request, _SERIAL_MISMATCH_MESSAGE)
            return self._sync_url(object_type, pk)

        def convert(locked):
            # Re-check preconditions on the locked row (another admin may have
            # changed cf_value or serial between the initial read and the lock).
            locked_mapping = read_mapping(locked)
            if locked_mapping.container in (ContainerStatus.SCOPED, ContainerStatus.ABSENT):
                raise _WriteRefused("librenms_id is already in the server-scoped JSON format.", messages.WARNING)
            if not locked_mapping.legacy.is_legacy:
                raise _WriteRefused("librenms_id changed before lock was acquired; aborting.")
            locked_id = locked_mapping.legacy.readable_id
            if locked_id != librenms_id:
                raise _WriteRefused("Device data changed before lock was acquired; aborting conversion.")
            # The serial gate again under the identity lock, with the chassis that the locked row reads now.
            if not is_vm and not is_sole_holder(locked, incoming_serial, rules=serial_rules):
                raise _WriteRefused(_SERIAL_MISMATCH_MESSAGE)
            verdict = _require_host_row(checked, locked, [locked])
            change = convert_legacy(locked, server_key, verdict=verdict)
            if not change.changed:
                raise _WriteRefused("librenms_id is already in the server-scoped JSON format.", messages.WARNING)
            # The save claims the ID and reads its owners on both models.
            return change

        try:
            with atomic_with_events():
                if not is_vm:
                    # The serial identity locks come before the row lock.
                    assignment_lock([incoming_serial], model=model, rules=serial_rules)
                update_existing_row(self.restricted_queryset(model, "change").filter(pk=pk), convert)
        except model.DoesNotExist:
            messages.error(request, f"{model.__name__} no longer exists.")
            return self._sync_url(object_type, pk)
        except _WriteRefused as exc:
            messages.add_message(request, exc.level, str(exc))
            return self._sync_url(object_type, pk)
        except IdentityOwned as exc:
            # The owner comes from an unrestricted search, so the message names neither it nor its model.
            messages.error(request, f"{exc} Cannot convert the legacy ID for server '{server_key}'.")
            return self._sync_url(object_type, pk)
        except AmbiguousLibreNMSIdError:
            messages.error(
                request,
                f"librenms_id {librenms_id} is ambiguous — it matches more than one object; "
                "cannot convert. Resolve the duplicate assignment first.",
            )
            return self._sync_url(object_type, pk)
        except ValidationError as exc:
            if classify_conflict(exc):
                raise
            failure = write_failure_message(exc, "save converted librenms_id", "custom_field_data", model, request.user)
            messages.error(request, failure)
            return self._sync_url(object_type, pk)
        except IntegrityError as exc:
            logger.exception("Failed saving converted librenms_id for %s/%s", object_type, pk)
            messages.error(
                request, f"Failed to save converted librenms_id: {exception_text_for(exc, model, request.user)}"
            )
            return self._sync_url(object_type, pk)

        messages.success(
            request,
            f"Converted legacy librenms_id {librenms_id} → {{'{server_key}': {librenms_id}}}.",
        )
        return self._sync_url(object_type, pk)
