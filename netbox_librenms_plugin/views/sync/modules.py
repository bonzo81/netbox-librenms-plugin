"""Sync action views for module/inventory installation from LibreNMS."""

import copy
import json
import logging
import re
from collections import ChainMap, Counter
from dataclasses import dataclass
from typing import NamedTuple
from urllib.parse import quote_plus, urlsplit

from django.contrib import messages
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import IntegrityError, models
from django.http import HttpResponse, QueryDict
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.html import escape
from django.views import View
from utilities.exceptions import AbortRequest

from netbox_librenms_plugin.constants import OOB_INVENTORY_SOURCE
from netbox_librenms_plugin.interface_diff import type_change_refusal
from netbox_librenms_plugin.import_utils.virtual_chassis import inventory_parents, inventory_row_key
from netbox_librenms_plugin.inventory_tree import entity_number, is_entity_index
from netbox_librenms_plugin.inventory_policy import load_inventory_policy
from netbox_librenms_plugin.module_writes import lock_module_write, observe_module_write
from netbox_librenms_plugin.module_grants import (
    ACTION_INSTALL_BRANCH,
    ACTION_INSTALL_MODULE,
    ACTION_INSTALL_SELECTED,
    ACTION_INSTALL_SELECTED_ROW,
    ACTION_MARK_BUILT_IN,
    ACTION_MISMATCH_PREVIEW,
    ACTION_MOVE_MODULE,
    ACTION_REPLACE_MODULE,
    ACTION_UPDATE_INTERFACE,
    ACTION_UPDATE_SERIAL,
    RENDER_PINNED,
    GrantRefusal,
    GrantRefused,
    Placement,
    installed_module_target,
    read_module_grant,
    sign_module_grant,
)
from netbox_librenms_plugin.server_mappings import (
    AmbiguousLibreNMSIdError,
    assign_port,
    claim_librenms_port_binding,
    find_port_owner,
    persist_mapping,
    read_mapping,
)
from netbox_librenms_plugin.serial_identity import (
    UNAVAILABLE_MASTER_LINK,
    assignment_fit_refusal,
    Comparison,
    HolderQuery,
    Resolution,
    ResolutionKind,
    compare,
    display,
    freshness_token,
    held_on_devices,
    is_identity,
    module_assignment,
    module_move_identity,
    module_subtree_serials,
    locked_type_context,
    relocation_conflict,
    relocations_held,
    resolve_module,
    stored_form,
    stored_form_differs,
    stored_form_refusal,
)
from netbox_librenms_plugin.server_selection import get_librenms_sync_device
from netbox_librenms_plugin.sync_cache import (
    SyncTab,
    apply_request_cache_transition,
    cached_module_inventory,
    module_inventory_oob_matches,
    module_snapshot_serial_context,
    schedule_request_cache_mutation,
)
from netbox_librenms_plugin.transactions import (
    atomic_with_events,
    classify_conflict,
    row_savepoint,
    saved_in_scope,
    update_existing_row,
)
from netbox_librenms_plugin.utils import (
    REGEX_COMPILE_ERRORS,
    acquire_advisory_transaction_lock,
    get_module_adoptable_interface_names,
    get_module_template_interface_specs,
    get_module_types_indexed,
    get_vc_member_positions,
    load_module_type_bay_types,
    is_vc_position,
    module_bay_fits,
    module_type_bay_type_ids,
    librenms_text,
    netbox_relocates_module_subtree,
    prefetch_module_bay_types,
    preload_normalization_rules,
    rewrite_interface_name_for_vc_member,
    exception_text_for,
)
from netbox_librenms_plugin.utils import coerce_positive_int as _coerce_positive_int
from netbox_librenms_plugin.views.base.modules_view import (
    BAY_HOLDER_OTHER,
    INTERFACE_MODULE_OTHER,
    MODULE_ACTION_NOT_PERMITTED,
    MODULE_SERIAL_HELD,
    MODULE_SERIAL_NO_IDENTITY,
    MODULE_SERIAL_UNCHANGED,
    MOVE_OUTSIDE_CHANGE_SCOPE,
    NO_INCOMING_SERIAL_MESSAGE,
    UNLINKED_OPTIC_REFUSAL,
    BaseModuleTableView,
    DeviceIdentity,
    ModuleDisplay,
    _get_item_port_identity,
    _is_holder,
    _normalize_librenms_text,
    _unlinked_optic_refusal,
    built_in_candidate,
    reusable_built_in_rule,
    all_trees_in_scope,
    select_module_interface,
    subtree_owns_bay,
    tree_holds,
    install_permissions,
    install_refusal,
    is_row_module,
    keyed_token,
    move_offer_token,
    move_permissions,
    move_refusal,
    module_serial_permissions,
    mismatch_preview_permissions,
    module_serial_refusal,
    permission_refusal,
    authorized_modules,
    displayable_modules,
    viewable_modules,
    replace_removable_holders,
)
from netbox_librenms_plugin.views.mixins import (
    CacheMixin,
    LibreNMSAPIMixin,
    LibreNMSPermissionMixin,
    NetBoxObjectPermissionMixin,
    SyncSubjectClaimMixin,
)
from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

logger = logging.getLogger(__name__)

# Every module action below scopes its cache reads and its LibreNMS id writes by server key.
NO_LIBRENMS_SERVER_MESSAGE = (
    "The selected LibreNMS server is not configured. Reload the page, or add the server to the plugin "
    "configuration before syncing modules."
)

# OOB-controller rows are merged into the cached snapshot for display only, and every entry point
# that can act on an inventory row rejects them. The marker itself is shared with the readers in
# constants.py; only the wording of the refusal belongs to this module.
OOB_INVENTORY_READ_ONLY_REASON = "OOB controller inventory is read-only"

# The refusals of a post that no page offers: ids that do not parse, an empty selection or a row that is no hardware.
MODULE_ID_INVALID = "Missing or invalid module ID."
MODULE_BAY_TYPE_IDS_INVALID = "Missing or invalid module bay/module type ID."
MOVE_IDS_INVALID = "Missing or invalid conflict_module_id/target_bay_id."
PARENT_INDEX_MISSING = "Missing parent inventory index."
PARENT_INDEX_INVALID = "Invalid parent inventory index."
BRANCH_EMPTY = "No installable items found in this branch."
NO_MODULES_SELECTED = "No modules selected."
SELECTION_INVALID = "Invalid selection."
NEVER_INSTALLABLE = "Nothing was changed: {reason}."
DESTINATION_UNAVAILABLE = "An inventory destination is unavailable. Refresh Modules and try again."

# A selected install runs every selected row or none of them.
SELECTED_ROWS_REFUSED_MESSAGE = (
    "Nothing was installed: the Modules table does not offer {rows} for install on the chosen member. "
    "Refresh Modules and try again."
)
# A batch install refuses the whole request when a module that it installs brings a row's bay outside the view.
CHILD_BAY_HIDDEN = "Nothing was installed: you cannot view the module bay that {row} needs."


def _modules_redirect_response(request, sync_url, server_key=None):
    """
    Return a Django redirect back to the modules tab for a classic (non-HTMX) form post.

    These module sync actions are server-scoped, so the follow-up page must stay on
    the server whose cache namespace this request just mutated/read. The active
    ``server_key`` is propagated as a ``?server_key=`` query param; when not passed
    explicitly it is read from the request (POST then GET) so every redirect site
    keeps the server context without each caller having to thread it through.

    Args:
        request: The current HTTP request (server_key source).
        sync_url (str): The base sync URL to redirect to.
        server_key: The active LibreNMS server key; read from the request when None.

    Returns:
        HttpResponse: A Django redirect to the modules tab.

    """
    if server_key is None:
        server_key = request.POST.get("server_key") or request.GET.get("server_key") or ""
    target = f"{sync_url}?tab=modules"
    if server_key:
        target += f"&server_key={quote_plus(str(server_key))}"
    target += "#librenms-module-table"
    return apply_request_cache_transition(request, redirect(target))


def _modules_action_response(request, page_device, server_key=None):
    """
    Answer a module action with the re-rendered module tab, or a redirect for a classic post.

    An HTMX action re-renders the module tab from its cache and returns that fragment, so the
    page is not reloaded: the queued messages travel with it in the out-of-band toast container.
    The table keeps the page and sort of the browser URL (``HX-Current-URL``), because the
    action URL itself carries no query string.
    ``HX-Retarget`` and ``HX-Reswap`` name ``#module-sync-content`` and ``innerHTML`` on the
    server side, so every action lands in the tab whatever the posting form declares, and the
    ``closeModal`` trigger closes the mismatch modal, which nothing else closes because the swap
    happens outside it.

    Args:
        request: The current HTTP request.
        page_device: The device whose sync page the action was posted from.
        server_key: The active LibreNMS server key; read from the request when None.

    Returns:
        HttpResponse: The module tab fragment for an HTMX post, or a Django redirect.

    """
    sync_url = reverse("plugins:netbox_librenms_plugin:device_librenms_sync", kwargs={"pk": page_device.pk})
    if not request.htmx:
        return _modules_redirect_response(request, sync_url, server_key)
    # The action URL has no query, so the table's page and sort come from the page the post was sent from.
    render_request = copy.copy(request)
    render_request.GET = QueryDict(urlsplit(request.headers.get("HX-Current-URL", "")).query)
    tab_view = DeviceModuleTableView()
    tab_view.setup(render_request, pk=page_device.pk)
    tab_view.cache_only = True
    context = tab_view.get_context_data(render_request, page_device, server_key=server_key)
    response = tab_view.render_sync_partial(
        render_request, page_device, context["server_key"], {"module_sync": context}
    )
    response["HX-Retarget"] = "#module-sync-content"
    response["HX-Reswap"] = "innerHTML"
    response["HX-Trigger"] = json.dumps({"closeModal": None})
    return apply_request_cache_transition(request, response)


def _schedule_module_cache_mutation(request, page_device, server_key):
    """Publish one module-tab transition after a committed module action."""
    schedule_request_cache_mutation(request, page_device, SyncTab.MODULES, server_key)


def _module_bind_result_changed(bind_result):
    """Return whether an interface bind or template adoption changed NetBox."""
    return bool(
        bind_result
        and bind_result.get("status") == "bound"
        and (bind_result.get("changed") or bind_result.get("adopted_count"))
    )


def _module_holder_map(device):
    """Read module ancestry from all modules on a device, independent of bay permissions."""
    from dcim.models import Module

    return dict(Module.objects.filter(device=device).values_list("pk", "module_bay__module_id"))


def _module_already_on_device(device, incoming, serial_rules, *, exclude_pk=None) -> bool:
    """
    Return whether a Module on ``device`` already holds the LibreNMS serial ``incoming``.

    Identity is device-scoped on purpose. A serial is evidence about one physical part, and
    vendors reuse a serial across unrelated parts, so a match on another device must not block a
    genuine first install here.

    Existence is read WITHOUT permission filtering. Installing needs ``add_module``, not
    ``change_module``, so a restricted queryset can come back empty for an operator who may still
    create the duplicate. Callers must report the hit without naming objects the operator cannot
    see; the transaction must already hold ``assignment_lock`` for ``incoming``.
    """
    # The lookup reads the module context after the device row lock: a type change commits first.
    context = locked_type_context(device, rules=serial_rules)
    query = HolderQuery(incoming, device.pk, context, (exclude_pk,) if exclude_pk else ())
    return held_on_devices([query], rules=serial_rules, lock=True)[0] is not None


def _get_cached_module_snapshot(sync_device, server_key, get_cache_key):
    """
    Return the cached module inventory payload of ``sync_device``, or ``None`` when it is absent or stale.

    Cache entries are namespaced by server key and include ``librenms_id``.
    When both current and cached IDs are valid positive integers, they must
    match; otherwise cached data is treated as stale. The OOB controller link must
    match too, the same check the module table makes. A malformed payload reads as
    absent. The reader deletes nothing, because another request can store a fresh
    snapshot under the key after this read.

    Args:
        sync_device (object): The NetBox device whose inventory is requested.
        server_key (str): The LibreNMS server key for the cache namespace.
        get_cache_key (Callable): The function that builds the inventory cache key.

    Returns:
        dict | None: The payload that :func:`cached_module_inventory` accepts, or ``None``.

    """
    cached_payload = cache.get(get_cache_key(sync_device, "inventory", server_key=server_key))
    if cached_module_inventory(cached_payload) is None:
        return None

    current_librenms_id = _coerce_positive_int(read_mapping(sync_device).own_id(server_key))
    cached_librenms_id = _coerce_positive_int(cached_payload.get("librenms_id"))
    if current_librenms_id is None or cached_librenms_id is None or current_librenms_id != cached_librenms_id:
        return None
    if not module_inventory_oob_matches(cached_payload, sync_device, server_key):
        return None

    return cached_payload


def _module_write_failure(exc, model, user):
    """
    Return the text of a failed module write that a page may show *user*.

    Args:
        exc (AbortRequest | ValidationError | IntegrityError): The error of the write.
        model (type[Model]): The model that NetBox validated.
        user (User | None): The viewer.

    Returns:
        str: The duplicate interface name hint, else the text from ``exception_text_for``.

    """
    # It looks for a constraint name in the text; the page gets fixed text or exception_text_for.
    # nosemgrep: caught-error-text  # noqa: ERA001
    if isinstance(exc, IntegrityError) and "dcim_interface_unique_device_name" in str(exc):
        return (
            "duplicate interface name — this module type's interface template "
            "uses the '{module}' token which resolves to the same name for all siblings. "
            "An interface naming plugin with a rewrite rule for this module type can fix this."
        )
    return exception_text_for(exc, model, user)


def _report_install_results(request, installed, skipped, failed):
    """Emit Django messages summarising an install run."""
    if installed:
        messages.success(request, f"Installed {len(installed)} module(s): {', '.join(installed)}")
    if skipped:
        messages.info(request, f"Skipped {len(skipped)}: {'; '.join(skipped)}")
    if failed:
        messages.warning(request, f"Failed {len(failed)}: {'; '.join(failed)}")


def _resolve_destination(page_device, selected_device_id, devices):
    """
    Return the posted target: the page device, or a member of its Virtual Chassis in *devices*.

    Every module view refuses an invalid target instead of falling back to the page device.

    Args:
        page_device (Device): The device whose Modules page posted the action.
        selected_device_id (str | None): The posted target; blank means the page device.
        devices (QuerySet): The devices the user may view.

    Returns:
        Device | None: The target, or None when the posted value names no valid target.

    """
    if selected_device_id in (None, ""):
        return page_device
    device_id = _coerce_positive_int(selected_device_id)
    if device_id is None:
        return None
    if device_id == page_device.pk:
        return page_device
    if not page_device.virtual_chassis_id:
        return None
    return (
        devices.filter(pk=device_id, virtual_chassis_id=page_device.virtual_chassis_id)
        .select_related("device_type__manufacturer")
        .first()
    )


@dataclass(frozen=True)
class _GrantedInventory:
    """An authenticated grant with the snapshot and the policy it was checked against."""

    grant: object
    inventory: list
    index_map: dict
    policy: object
    # The rows that can hold another row, as the table's parent walks read them.
    parents: dict

    def row(self, index):
        """Return the cached main-inventory row of a granted index."""
        item = self.index_map.get(index)
        if item is None:
            raise GrantRefused(GrantRefusal.STALE)
        if refusal := _never_installable_reason(item):
            raise _ModuleActionRefused(NEVER_INSTALLABLE.format(reason=refusal))
        return item


def _row_type_id(device, item):
    """Return the pk of the module type that the LibreNMS model of *item* resolves to on *device*, or None."""
    from netbox_librenms_plugin.utils import module_type_lookup_candidates, resolve_module_type

    matched = resolve_module_type(
        librenms_text(item.get("entPhysicalModelName")),
        get_module_types_indexed(),
        manufacturer=device.device_type.manufacturer,
        fallback_names=module_type_lookup_candidates(item),
    )
    return None if matched is None else matched.pk


def _module_type_matches(device, item, module) -> bool:
    """Return whether the LibreNMS model of *item* resolves to the type of the installed *module* on *device*."""
    return module is not None and _row_type_id(device, item) == module.module_type_id


def _holder_is_other(device, bay, holder_index, index_map, context) -> bool:
    """Return whether *bay* is in a module that ``is_row_module`` does not accept for the row *holder_index*."""
    from dcim.models import Module

    if holder_index is None:
        return False
    holder = Module.objects.filter(pk=bay.module_id).first() if bay.module_id else None
    item = index_map.get(holder_index)
    if holder is None or item is None:
        return True
    return not is_row_module(holder, _row_type_id(device, item), item.get("entPhysicalSerialNum"), context)


def _serial_refusal_level(refusal):
    """Return the message level of a module serial refusal: an unchanged serial is a state, not an error."""
    return messages.INFO if refusal == MODULE_SERIAL_UNCHANGED else messages.ERROR


def _locked_module(view, module_pk, target_device):
    """Return the Module *module_pk* in the view scope, locked; refuse a deleted module or one on another device."""
    from dcim.models import Module

    module = view.restricted_queryset(Module, "view").select_for_update(of=("self",)).filter(pk=module_pk).first()
    if module is None:
        raise _ModuleActionRefused(MODULE_GONE)
    if module.device_id != target_device.pk:
        raise ValidationError("The module changed devices. Refresh Modules and try again.")
    return module


def _require_posted_module(authorized):
    """Refuse a posted module outside *authorized* as a missing one, before the write observes or locks its device."""
    if not authorized.exists():
        raise _ModuleActionRefused(MODULE_GONE)


def _working_policy(page_device, action):
    """
    Return the inventory policy of the Modules page of *page_device*, or raise GrantRefused.

    Every writer of a module or a module interface calls it, also a writer that signs no row, so no module action
    runs under a broken rule. A bay template or a bay mapping writes no module, so its writer does not call it.

    Raises:
        GrantRefused: RULE_ERROR when a rule does not work, DESTINATION when the page device changed.

    """
    from dcim.models import Device

    from netbox_librenms_plugin.models import RuleConfigurationError

    try:
        return load_inventory_policy(page_device.pk)
    except Device.DoesNotExist as exc:
        raise GrantRefused(GrantRefusal.DESTINATION) from exc
    except RuleConfigurationError as exc:
        logger.error("Module action %s on %s refused: %s", action, page_device, exc)
        raise GrantRefused(GrantRefusal.RULE_ERROR) from exc


def _authorize_module_grant(view, page_device, server_key, action, token):
    """
    Return the posted grant of *action* with the current snapshot and policy, or raise GrantRefused.

    A writer checks the grant to plan its owner set, then checks it again after
    the owner wait and before writes. A change after the final read is not detected.

    Args:
        view (View): The writer, for its cache key.
        page_device (Device): The device whose Modules page posted the action.
        server_key (str): The posted LibreNMS server.
        action (str): The action the grant must name.
        token (str | None): The posted grant.

    Returns:
        _GrantedInventory: The grant, the cached snapshot, its index map and the policy.

    """
    from dcim.models import Device

    try:
        page_device = Device.objects.select_related("virtual_chassis").get(pk=page_device.pk)
    except Device.DoesNotExist as exc:
        raise GrantRefused(GrantRefusal.DESTINATION) from exc
    sync_device = _get_sync_device_for_inventory(page_device, server_key)
    # A rule error outranks a missing snapshot, so the rule is checked first and named.
    policy = _working_policy(page_device, action)
    try:
        serial_context = module_snapshot_serial_context(policy, sync_device)
    except Device.DoesNotExist as exc:
        raise GrantRefused(GrantRefusal.DESTINATION) from exc
    snapshot = _get_cached_module_snapshot(sync_device, server_key, view.get_cache_key)
    if snapshot is None:
        raise GrantRefused(GrantRefusal.CACHE_MISSING)
    inventory = cached_module_inventory(snapshot)
    grant = read_module_grant(token, action=action, page_device_id=page_device.pk, server_key=server_key)
    grant.check_state(inventory, policy)
    # The grant signs the rows and the policy; the merge of those rows must have used the policy's context.
    if snapshot["serial_context"] != serial_context.fingerprint:
        raise GrantRefused(GrantRefusal.SNAPSHOT)
    return _GrantedInventory(grant, inventory, _inventory_index_map(inventory), policy, inventory_parents(inventory))


# The refusals of Replace; the mismatch dialog shows the same text in place of the Replace button.
HOLDER_OWNS_BAY = (
    "Serial '{serial}' is assigned to a module that contains this bay, so removing that module would also remove "
    "this bay."
)
# Names no module: a module below a removal root can be one that the user may not view.
REMOVAL_OUTSIDE_DELETE_SCOPE = "A module that Replace would also delete is outside your delete permission."
REPLACE_SERIAL_AMBIGUOUS = (
    "Serial '{serial}' is assigned to more than one module, so the plugin cannot tell which one to remove. "
    "Resolve the conflict manually."
)
# Names no place: the holder can be a module that the user may not view.
REPLACE_HOLDER_UNAVAILABLE = (
    "Serial '{serial}' is assigned to a module that you cannot view or remove. "
    "Ask an administrator to resolve the conflict."
)
REPLACE_NO_TYPE = "The LibreNMS model matches no NetBox module type that you can use."
REPLACE_HELD_ON_DEVICE = (
    "Another module on this device can be the same part as serial '{serial}'. Reconcile the two modules first."
)
MOVE_STALE = "The modules or module bays changed. Refresh Modules and try again."
# A change constraint that admits the module only at its old place refuses the saved rows.
MOVE_SAVED_OUTSIDE_CHANGE_SCOPE = MOVE_OUTSIDE_CHANGE_SCOPE


REPLACE_SERIAL_UNAVAILABLE = "Serial '{serial}' cannot be matched: " + UNAVAILABLE_MASTER_LINK
# "It changed, refresh": the Replace refusals that only the writer meets, under its locks.
MODULE_GONE = "Module no longer exists."
MODULE_BAY_GONE = "Module bay no longer exists."
MODULE_BAY_OCCUPIED = "Module bay '{bay}' already has a module installed."
# A branch or selected install binds the row's own module when the bay already holds it.
BAY_ALREADY_OCCUPIED = "bay already occupied"
# Names no module: the user may not view the module that the bay holds.
INSTALLED_MODULE_WITHHELD = "the installed module is outside your view permission"
REPLACE_HOLDER_CHANGED = "The conflicting module changed. Refresh Modules and try again."


class _ModuleComponentAdoptionUnavailable(Exception):
    """
    Abort a module write that adopted a component outside the caller's change scope.

    Carries the component so the operator is told WHICH of the eight adoptable types they lack
    ``change`` on; without it all three handlers emitted the same untraceable sentence.

    Args:
        component_model: The component model that could not be adopted, when known.

    """

    def __init__(self, component_model=None):
        self.component_model = component_model
        self.component_label = str(component_model._meta.verbose_name) if component_model is not None else "component"
        super().__init__(f"{self.component_label} is not available for module adoption")


def _get_sync_device_for_inventory(device, server_key):
    """Return the VC sync device used for module inventory cache keys."""
    return get_librenms_sync_device(device, server_key=server_key) or device


def _module_component_specs():
    """Return the template, device relation, and model used by NetBox module replication."""
    from dcim import models as dcim_models
    from dcim.models import (
        ConsolePort,
        ConsoleServerPort,
        FrontPort,
        Interface,
        ModuleBay,
        PowerOutlet,
        PowerPort,
        RearPort,
    )

    specs = [
        ("consoleporttemplates", "consoleports", ConsolePort),
        ("consoleserverporttemplates", "consoleserverports", ConsoleServerPort),
        ("interfacetemplates", "interfaces", Interface),
        ("powerporttemplates", "powerports", PowerPort),
        ("poweroutlettemplates", "poweroutlets", PowerOutlet),
    ]
    # NetBox 4.7 replicates cooling components too.
    cooling_intake = getattr(dcim_models, "CoolingIntake", None)
    cooling_outflow = getattr(dcim_models, "CoolingOutflow", None)
    if cooling_intake is not None and cooling_outflow is not None:
        specs.append(("coolingintaketemplates", "coolingintakes", cooling_intake))
        specs.append(("coolingoutflowtemplates", "coolingoutflows", cooling_outflow))
    specs.extend(
        [
            ("rearporttemplates", "rearports", RearPort),
            ("frontporttemplates", "frontports", FrontPort),
            ("modulebaytemplates", "modulebays", ModuleBay),
        ]
    )
    return tuple(specs)


def _preload_bay_rules(devices):
    """Return the global module bay rules and the rules of the manufacturer of each of *devices*."""
    rules = preload_normalization_rules("module_bay")
    for manufacturer in {device.device_type.manufacturer for device in devices}:
        rules |= preload_normalization_rules("module_bay", manufacturer=manufacturer)
    return rules


def _restricted_module_component_querysets(view):
    """Return change-scoped querysets for every component NetBox can adopt."""
    return {model: view.restricted_queryset(model, "change") for _, _, model in _module_component_specs()}


def _module_template_adoption_name(template_attribute, template, module):
    """Return the exact name that the running NetBox version uses for adoption."""
    if template_attribute == "modulebaytemplates":
        # NetBox 4.4.0 through 4.4.7 instantiate module-bay names without resolving
        # placeholders. This template has no dependent lookup, so it is safe before save.
        return template.instantiate(device=module.device, module=module).name
    # NetBox 4.4 and 4.5 accept only the module argument. Newer releases also
    # resolve the device through module.device, so the compatible call is exact.
    return template.resolve_name(module)


def _authorize_adoptable_module_components(module, component_querysets):
    """Lock and authorize the exact standalone components NetBox can adopt."""
    expected_ids = {}

    for template_attribute, component_attribute, component_model in _module_component_specs():
        names = [
            _module_template_adoption_name(template_attribute, template, module)
            for template in getattr(module.module_type, template_attribute).all()
        ]
        if not names:
            continue

        candidates = list(
            getattr(module.device, component_attribute)
            .select_for_update(of=("self",))
            .filter(module__isnull=True, name__in=names)
        )
        candidates_by_name = {candidate.name: candidate for candidate in candidates}
        candidate_ids = {candidates_by_name[name].pk for name in names if name in candidates_by_name}
        if not candidate_ids:
            continue

        allowed = component_querysets.get(component_model)
        if allowed is None or allowed.filter(pk__in=candidate_ids).count() != len(candidate_ids):
            raise _ModuleComponentAdoptionUnavailable(component_model)
        expected_ids[component_model] = candidate_ids

    return expected_ids


def _save_module_with_expected_component_adoption(module, expected_ids):
    """Save a module and verify that NetBox adopted only the expected components."""
    from django.db.models.signals import post_save

    component_models = tuple(spec[2] for spec in _module_component_specs())
    created_ids = {model: set() for model in component_models}
    adopted_ids = {model: set() for model in component_models}

    def capture_component_save(sender, instance, created, **kwargs):
        if instance.module_id != module.pk:
            return
        if created:
            created_ids[sender].add(instance.pk)
        else:
            adopted_ids[sender].add(instance.pk)

    # The save queues events before the adoption check can refuse, so a refusal must drop them too.
    with atomic_with_events():
        module._adopt_components = True
        module.full_clean()
        for component_model in component_models:
            post_save.connect(capture_component_save, sender=component_model, weak=False)
        try:
            module.save()
        finally:
            for component_model in component_models:
                post_save.disconnect(capture_component_save, sender=component_model)

        actual_ids = {}
        for component_model in component_models:
            ids = adopted_ids[component_model] - created_ids[component_model]
            if ids:
                actual_ids[component_model] = ids
        if actual_ids != expected_ids:
            diverged = next(
                (m for m in component_models if actual_ids.get(m) != expected_ids.get(m)),
                None,
            )
            raise _ModuleComponentAdoptionUnavailable(diverged)
    return sum(len(ids) for ids in actual_ids.values())


def _save_module_with_scoped_component_adoption(module, component_querysets):
    """Authorize, lock, and save every component NetBox can adopt."""
    with atomic_with_events():
        expected_ids = _authorize_adoptable_module_components(module, component_querysets)
        return _save_module_with_expected_component_adoption(module, expected_ids)


def _adopt_existing_template_interfaces(device, module, interfaces):
    """Adopt existing standalone interfaces into an already-installed module by template name."""
    template_names = get_module_adoptable_interface_names(device, module).names
    if not template_names:
        return {
            "status": "skipped",
            "reason": "this module type has no interface templates to match against",
        }

    adoptable = list(interfaces.filter(device=device, module__isnull=True, name__in=template_names))
    if not adoptable:
        return {
            "status": "skipped",
            "reason": "no matching standalone interfaces found for this module's interface templates",
        }

    adopted_names = []
    with atomic_with_events():
        for interface in adoptable:
            interface.snapshot()
            interface.module = module
            interface.save(update_fields=["module", "last_updated"])
            adopted_names.append(interface.name)

    return {
        "status": "bound",
        "adopted_count": len(adopted_names),
        "interfaces": adopted_names,
    }


def _module_interface_update_message(bind_result, location):
    """
    Compose the success message for a bound module-interface update.

    A single ``post`` can both bind the primary LibreNMS-identified interface
    (``interface``/``port_id`` present) and adopt standalone template interfaces
    (``adopted_count``). When both happen, report both so the primary bind isn't
    silently hidden behind the adoption tally.

    Args:
        bind_result (dict): The bind outcome, read for ``interface`` and
            ``adopted_count``.
        location (str): A human-readable location for the bound interface(s).

    Returns:
        str: The composed success message.

    """
    interface_name = bind_result.get("interface")
    adopted_count = bind_result.get("adopted_count") or 0
    if bind_result.get("changed") is False and not adopted_count:
        return f"No interface changes were needed for {location}."
    if interface_name and adopted_count:
        return (
            f"Updated interface {interface_name} for {location} and "
            f"adopted {adopted_count} existing standalone interface(s)."
        )
    if adopted_count:
        return f"Updated interfaces for {location}: adopted {adopted_count} existing standalone interface(s)."
    if not interface_name:
        # Pure-adoption path (bind_item is None) where a concurrent/duplicate request already
        # adopted the interfaces, so adopted_count is 0 too: neither branch above fired. Without
        # this guard the fall-through renders "Updated interface None for ..." to the user.
        return f"No interface changes were needed for {location}."
    return f"Updated interface {interface_name} for {location}."


def _normalize_module_interface_names_for_vc_member(
    device,
    module,
    changeable_interfaces,
    deletable_interfaces,
):
    """
    Normalize module interface names to the selected VC member position.

    This handles templates with a fixed member index (e.g., Te1/{module}/1)
    when installing onto non-member-1 devices by rewriting names to the member's
    vc_position (e.g., Te3/1/1). If a standalone interface with the rewritten
    name already exists, it is adopted into the module and the newly-created
    conflicting interface is removed.

    Args:
        device (Device): The selected virtual chassis member that owns the installed module.
        module (Module): The newly installed module whose interfaces are normalized.
        changeable_interfaces (QuerySet): The permission-scoped change queryset.
        deletable_interfaces (QuerySet): The permission-scoped delete queryset.

    Returns:
        dict[str, int]: The counts of renamed, adopted, removed, and skipped interfaces.

    """
    result = {
        "renamed": 0,
        "adopted": 0,
        "removed": 0,
        "skipped": 0,
    }

    vc_position = getattr(device, "vc_position", None)
    vc_id = getattr(device, "virtual_chassis_id", None)
    if not is_vc_position(vc_position) or not isinstance(vc_id, int):
        return result
    member_positions = get_vc_member_positions(device)

    from dcim.models import Interface

    module_interfaces = list(Interface.objects.filter(device=device, module=module).order_by("pk"))
    changeable_interface_ids = set(changeable_interfaces.filter(device=device).values_list("pk", flat=True))
    deletable_interface_ids = set(deletable_interfaces.filter(device=device).values_list("pk", flat=True))

    for interface in module_interfaces:
        if interface.pk not in changeable_interface_ids:
            result["skipped"] += 1
            continue
        desired_name = rewrite_interface_name_for_vc_member(
            interface.name,
            vc_position,
            member_positions=member_positions,
        )
        if not desired_name or desired_name == interface.name:
            continue

        conflict = Interface.objects.filter(device=device, name=desired_name).exclude(pk=interface.pk).first()
        if conflict is not None:
            if getattr(conflict, "module_id", None) is None:
                if conflict.pk not in changeable_interface_ids:
                    result["skipped"] += 1
                    continue
                if interface.pk not in deletable_interface_ids:
                    result["skipped"] += 1
                    continue
                conflict.snapshot()
                conflict.module = module
                conflict.save(update_fields=["module", "last_updated"])
                result["adopted"] += 1
                try:
                    with row_savepoint():
                        interface.delete()
                    result["removed"] += 1
                except Exception as exc:
                    if classify_conflict(exc):
                        raise
                    result["skipped"] += 1
            else:
                result["skipped"] += 1
            continue

        interface.snapshot()
        interface.name = desired_name
        try:
            with row_savepoint():
                interface.full_clean()
                interface.save(update_fields=["name", "_name", "last_updated"])
            result["renamed"] += 1
        except Exception as exc:
            if classify_conflict(exc):
                raise
            result["skipped"] += 1

    return result


def _bind_written_module(device, item, module, server_key, interfaces, verb):
    """Bind the interfaces of the module that a write just *verb* to the LibreNMS ports of *item*; a failure is a note."""
    try:
        return _bind_interface_librenms_id(device, item, module.pk, server_key, interfaces)
    except Exception as exc:
        if classify_conflict(exc):
            raise
        return {"status": "failed", "reason": f"unexpected error while binding interface to {verb} module"}


def _report_write_notes(request, verb, adopted_components, vc_adjustments, bind_result):
    """Report what a successful module write also did: the components it adopted, the renames and the interface bind."""
    if adopted_components:
        messages.warning(
            request,
            "Module sync authority applied: adopted "
            f"{adopted_components} existing standalone component(s) into the module.",
        )
    vc_summary = _format_vc_adjustment_summary(vc_adjustments)
    if vc_summary:
        messages.warning(
            request,
            f"VC member interface normalization applied: {vc_summary}.",
        )
    if bind_result and bind_result.get("status") == "bound":
        messages.info(
            request,
            f"Bound {bind_result['interface']} to LibreNMS port_id {bind_result['port_id']}.",
        )
    elif bind_result and bind_result.get("status") != "bound":
        messages.warning(
            request,
            f"{verb} module, but interface binding was skipped: {bind_result.get('reason', 'unknown reason')}",
        )


def _format_vc_adjustment_summary(adjustments):
    """Format VC member interface normalization summary for UI/status messages."""
    if not adjustments:
        return ""

    parts = []
    if adjustments.get("renamed"):
        parts.append(f"renamed {adjustments['renamed']}")
    if adjustments.get("adopted"):
        parts.append(f"adopted {adjustments['adopted']}")
    if adjustments.get("removed"):
        parts.append(f"removed {adjustments['removed']}")
    if adjustments.get("skipped"):
        parts.append(f"skipped {adjustments['skipped']}")

    return ", ".join(parts)


def _select_bind_candidate(device, item, module_pk, server_key, interfaces, port_id, interface_names):
    """
    Choose the interface that a port bind writes, from the current state, and return ``(candidate, refusal)``.

    The port's owner is the evidence first, then the item's names, then the module's interfaces.
    The binder runs it before and after it locks the candidate, and both runs must choose one row.
    """
    from dcim.models import Interface

    try:
        existing_owner = find_port_owner(port_id, server=server_key)
    except AmbiguousLibreNMSIdError:
        return None, {
            "status": "conflict",
            "reason": (
                f"port_id {port_id} is ambiguous — it matches more than one interface; "
                "not reassigning. Resolve the duplicate librenms_id first."
            ),
        }
    if existing_owner is not None and not isinstance(existing_owner, Interface):
        return None, {
            "status": "conflict",
            "reason": f"port_id {port_id} already assigned to another NetBox interface owner; not reassigning",
        }
    if existing_owner is not None and not interfaces.filter(pk=existing_owner.pk).exists():
        return None, {
            "status": "skipped",
            "reason": f"matching interface is not available for port_id {port_id}",
        }
    if existing_owner is not None and existing_owner.device_id != device.pk:
        return None, {
            "status": "conflict",
            "reason": (
                f"port_id {port_id} already assigned to {existing_owner.device.name}/{existing_owner.name}; "
                "not reassigning"
            ),
        }

    candidate = existing_owner
    if candidate is None:
        # Choose from every interface, as the table does, then refuse a choice outside the caller's scope.
        device_interfaces = Interface.objects.filter(device=device)
        choice = select_module_interface(
            device,
            item,
            server_key=server_key,
            interfaces_by_name={
                interface.name: interface for interface in device_interfaces.filter(name__in=interface_names)
            },
            module_interfaces=list(device_interfaces.filter(module_id=module_pk)) if module_pk else [],
        )
        if choice.interface is not None and not interfaces.filter(pk=choice.interface.pk).exists():
            return None, {
                "status": "skipped",
                "reason": f"matching interface is not available for port_id {port_id}",
            }
        if choice.status:
            return None, {"status": choice.status, "reason": choice.reason}
        candidate = choice.interface

    if candidate is None:
        return None, {
            "status": "skipped",
            "reason": f"no matching interface found for port_id {port_id}",
        }
    return candidate, None


def _module_may_own_interface(device, module_pk, name):
    """Return whether the bind may move the interface named *name* into the module."""
    from dcim.models import Module

    module = Module.objects.select_related("module_type").get(pk=module_pk)
    return get_module_adoptable_interface_names(device, module).may_move(name)


# Its own savepoint: callers catch a non-conflict error and keep their transaction.
@row_savepoint()
def _bind_interface_librenms_id(device, item, module_pk, server_key, interfaces):
    """
    Bind LibreNMS ``port_id`` to the best matching NetBox interface.

    Applies only for inventory items carrying stable port identity metadata.
    The binding is non-destructive: if the port ID already belongs to a different
    interface, no reassignment is performed and a conflict is reported.

    Args:
        device (Device): The NetBox device that owns the interface.
        item (dict): The LibreNMS inventory item with port identity metadata.
        module_pk (int | None): The module primary key for the interface.
        server_key (str): The LibreNMS server key for the port identity.
        interfaces (QuerySet): The interfaces available to the caller.

    Returns:
        dict | None: The binding outcome, or ``None`` when the item has no port ID.

    Raises:
        LibreNMSPortBindingBusy: Another open transaction holds the claim on the port.

    """
    port_id, interface_names = _get_item_port_identity(item)
    if not port_id:
        return None

    claim_librenms_port_binding(port_id, server_key)
    candidate, refusal = _select_bind_candidate(
        device, item, module_pk, server_key, interfaces, port_id, interface_names
    )
    if refusal is not None:
        return refusal

    # The checks and the change below read the locked row: a concurrent bind may have written it since the read above.
    locked = interfaces.select_for_update(of=("self",)).filter(pk=candidate.pk, device=device).first()
    if locked is None:
        return {
            "status": "skipped",
            "reason": f"matching interface is not available for port_id {port_id}",
        }
    # The same evidence must still choose the locked row: a rename can move a name to another interface.
    current, refusal = _select_bind_candidate(device, item, module_pk, server_key, interfaces, port_id, interface_names)
    if refusal is not None:
        return refusal
    if current is None or current.pk != locked.pk:
        return {
            "status": "skipped",
            "reason": f"the matching interface for port_id {port_id} changed; refresh and retry",
        }
    candidate = locked

    set_module = False
    if module_pk:
        candidate_module_id = getattr(candidate, "module_id", None)
        if candidate_module_id and candidate_module_id != module_pk:
            return {
                "status": "conflict",
                "reason": (f"{candidate.name} already attached to module {candidate_module_id}; not reassigning"),
            }
        set_module = not candidate_module_id and _module_may_own_interface(device, module_pk, candidate.name)

    current_port_id = _coerce_positive_int(read_mapping(candidate).own_id(server_key))
    if current_port_id and current_port_id != port_id:
        return {
            "status": "conflict",
            "reason": f"{candidate.name} already mapped to port_id {current_port_id}; not overwriting",
        }

    bind_port = current_port_id != port_id
    if not (set_module or bind_port):
        return {"status": "bound", "interface": candidate.name, "port_id": port_id, "changed": False}
    candidate.snapshot()
    update_fields = []
    if set_module:
        candidate.module_id = module_pk
        update_fields.append("module")

    def save(row, mapping_fields=frozenset()):
        row.save(update_fields=[*update_fields, *mapping_fields, "last_updated"])

    if bind_port:
        persist_mapping(candidate, assign_port(candidate, server_key, port_id), write=save)
    else:
        save(candidate)
    return {"status": "bound", "interface": candidate.name, "port_id": port_id, "changed": True}


def _inventory_index_map(inventory):
    """Return the inventory rows keyed by a valid ENTITY index, as every install writer reads them."""
    return {idx: item for item in inventory if is_entity_index(idx := item.get("entPhysicalIndex"))}


def _should_attempt_bind_for_result(result):
    """Return True when a module install result carries a bindable module context."""
    if result.get("status") == "installed":
        return bool(result.get("module_pk"))
    if result.get("status") == "skipped" and result.get("module_pk"):
        return result.get("reason") == BAY_ALREADY_OCCUPIED
    return False


def _record_install_result(result, installed, skipped, failed):
    """Add one install result to the list of its status in the install summary."""
    if result["status"] == "installed":
        installed.append(result["name"])
    elif result["status"] == "skipped":
        skipped.append(f"{result['name']}: {result['reason']}")
    else:
        failed.append(f"{result['name']}: {result['reason']}")


def _record_bind_outcome(bind_result, result, skipped):
    """Report one bind attempt in the install summary, returning whether it changed NetBox."""
    if not bind_result:
        return False
    if bind_result["status"] != "bound":
        skipped.append(f"{result['name']}: {bind_result['reason']}")
        return False
    return _module_bind_result_changed(bind_result)


def _inventory_depth(granted, index):
    """Return how many ancestors the row *index* has among the parent rows; a containment loop ends the walk."""
    seen = {index}
    parent = granted.index_map.get(index, {}).get("entPhysicalContainedIn")
    while parent in granted.parents and parent not in seen:
        seen.add(parent)
        parent = granted.parents[parent].get("entPhysicalContainedIn")
    return len(seen) - 1


def _never_installable_reason(item):
    """
    Return why an inventory row can never install onto the host, or None.

    OOB-controller rows are in the snapshot for display only, and the table never renders a
    holder. A crafted POST can still name either row by its entPhysicalIndex.

    Args:
        item (dict): The cached inventory row.

    Returns:
        str | None: The skip reason, or None when the row may install.

    """
    if item.get("_source") == OOB_INVENTORY_SOURCE:
        return OOB_INVENTORY_READ_ONLY_REASON
    if _is_holder(item):
        return "not hardware"
    return None


class _ModuleActionRefused(Exception):
    """Leave a module write transaction with no write kept, with the text the page shows."""

    def __init__(self, message, level=messages.ERROR):
        self.message = message
        self.level = level
        super().__init__(message)

    def report(self, request):
        """Queue the refusal text on *request*."""
        messages.add_message(request, self.level, self.message)


class InstallModuleView(LibreNMSPermissionMixin, NetBoxObjectPermissionMixin, LibreNMSAPIMixin, CacheMixin, View):
    """Install a NetBox Module into a ModuleBay from LibreNMS inventory data."""

    @staticmethod
    def _row_install_refusal(item, context, *, held, holder_other):
        """Return the ``install_refusal`` of the granted row *item* into the posted bay and type, under *context*."""
        from dcim.models import Module

        incoming = item.get("entPhysicalSerialNum")
        # The writer refuses an occupied bay before it reads the row.
        return install_refusal(
            never_installable=_never_installable_reason(item) or "",
            unlinked_optic=bool(_unlinked_optic_refusal(item, incoming, context)),
            type_usable=True,
            bay_found=True,
            occupant_other=False,
            holder_other=holder_other,
            fit_refusal=stored_form_refusal(incoming, Module),
            held=held,
            serial=display(incoming),
        )

    def post(self, request, pk):  # noqa: C901
        from dcim.models import Device, Interface, Module, ModuleBay, ModuleType

        self.required_object_permissions = {"POST": install_permissions()}
        if error := self.require_all_permissions("POST"):
            return error

        page_device = self.restrict_object_or_404(Device, pk=pk)
        changeable_components = _restricted_module_component_querysets(self)
        changeable_interfaces = changeable_components[Interface]
        deletable_interfaces = self.restricted_queryset(Interface, "delete")
        server_key = self.resolve_posted_server_key_or_none(request.POST)
        if server_key is None:
            messages.error(request, NO_LIBRENMS_SERVER_MESSAGE)
            return _modules_action_response(request, page_device)
        target_device = _resolve_destination(
            page_device, request.POST.get("selected_device_id"), self.restricted_queryset(Device)
        )
        if target_device is None:
            messages.error(request, GrantRefusal.DESTINATION.message)
            return _modules_action_response(request, page_device, server_key)

        try:
            module_bay_id = int(request.POST.get("module_bay_id"))
            module_type_id = int(request.POST.get("module_type_id"))
        except (TypeError, ValueError):
            messages.error(request, MODULE_BAY_TYPE_IDS_INVALID)
            return _modules_action_response(request, page_device, server_key)
        # The grant signs the row whose module holds the bay, so a post without it is a stale form.
        placement = Placement(module_bay_id, None, _coerce_positive_int(request.POST.get("holder_index")))

        self.restrict_object_or_404(
            ModuleBay, pk=module_bay_id, device=target_device
        )  # verify bay belongs to selected device
        module_type = self.restrict_object_or_404(ModuleType, pk=module_type_id)
        # Carrier installs have no inventory row of their own, so they omit ent_index and need no grant.
        indexed = bool(request.POST.get("ent_index"))

        try:
            with atomic_with_events():
                bind_item = None
                incoming = None
                serial = ""
                serial_rules = None
                if indexed:
                    granted = _authorize_module_grant(
                        self, page_device, server_key, ACTION_INSTALL_MODULE, request.POST.get("inventory_binding")
                    )
                    granted.grant.require(
                        device_id=target_device.pk,
                        ent_index=request.POST.get("ent_index"),
                        action_target={**placement.action_target, "module_type_id": module_type_id},
                    )
                    bind_item = granted.row(granted.grant.ent_index)
                    incoming = bind_item.get("entPhysicalSerialNum")
                    serial_rules = granted.policy.serial_identity_rules
                    # The posted bay and type are in the user's view scope; the holder is read under the locks.
                    if refusal := self._row_install_refusal(
                        bind_item, serial_rules.for_module_target(target_device), held=False, holder_other=False
                    ):
                        raise _ModuleActionRefused(refusal)
                    serial = stored_form(incoming, Module)
                scope = lock_module_write(
                    observe_module_write(device_ids=[target_device.pk]), incoming=[incoming], rules=serial_rules
                )
                target_device = scope.devices[target_device.pk]
                scope = scope.lock_module_types([module_type.pk])
                if indexed:
                    granted = _authorize_module_grant(
                        self, page_device, server_key, ACTION_INSTALL_MODULE, request.POST.get("inventory_binding")
                    )
                else:
                    # A carrier signs no row, but a broken rule still stops it.
                    _working_policy(page_device, "install carrier")
                # Re-fetch bay under lock to prevent TOCTOU race with concurrent installs.
                locked_bay = (
                    self.restricted_queryset(ModuleBay)
                    .select_for_update(of=("self",))
                    .filter(pk=module_bay_id, device=target_device)
                    .first()
                )
                if not locked_bay:
                    raise _ModuleActionRefused(MODULE_BAY_GONE)
                if hasattr(locked_bay, "installed_module") and locked_bay.installed_module:
                    raise _ModuleActionRefused(MODULE_BAY_OCCUPIED.format(bay=locked_bay.name), messages.WARNING)
                # The bay is deliberately not named: the conflicting module may be outside
                # this operator's scope, and its existence is what blocks the install.
                serial_context = locked_type_context(target_device, rules=serial_rules) if indexed else None
                if indexed and (
                    refusal := self._row_install_refusal(
                        bind_item,
                        serial_context,
                        held=_module_already_on_device(target_device, incoming, serial_rules),
                        holder_other=_holder_is_other(
                            target_device, locked_bay, placement.parent_index, granted.index_map, serial_context
                        ),
                    )
                ):
                    raise _ModuleActionRefused(refusal)
                module = Module(
                    device=target_device,
                    module_bay=locked_bay,
                    module_type=module_type,
                    serial=serial,
                    status="active",
                )
                adopted_components = _save_module_with_scoped_component_adoption(module, changeable_components)
                vc_adjustments = _normalize_module_interface_names_for_vc_member(
                    target_device,
                    module,
                    changeable_interfaces,
                    deletable_interfaces,
                )
                # In the install's transaction: a lock conflict in the bind rolls back the install too.
                bind_result = None
                if bind_item and server_key:
                    bind_result = _bind_written_module(
                        target_device, bind_item, module, server_key, changeable_interfaces, "installed"
                    )

            messages.success(
                request, f"Installed {module_type.model} in {locked_bay.name} (serial: {serial or 'N/A'})."
            )
            _report_write_notes(request, "Installed", adopted_components, vc_adjustments, bind_result)
            _schedule_module_cache_mutation(request, page_device, server_key)
        except GrantRefused as exc:
            messages.error(request, exc.refusal.message)
        except _ModuleActionRefused as exc:
            exc.report(request)
        except _ModuleComponentAdoptionUnavailable as exc:
            messages.error(request, f"A matching {exc.component_label} is not available for module adoption.")
        except (AbortRequest, ValidationError, IntegrityError) as e:
            if classify_conflict(e):
                raise
            # It looks for a constraint name in the text; the page gets fixed text or exception_text_for.
            # nosemgrep: caught-error-text  # noqa: ERA001
            detail = _module_write_failure(e, Module, request.user)
            messages.error(request, f"Failed to install module: {detail}")

        return _modules_action_response(request, page_device, server_key)


def _resolve_install_module_type(device, item, module_types, allowed_module_type_ids):
    """Return the permitted type of a batch row; the batch reads it once, before its final grant check."""
    from netbox_librenms_plugin.utils import module_type_lookup_candidates, resolve_module_type

    if _never_installable_reason(item):
        return None
    matched = resolve_module_type(
        librenms_text(item.get("entPhysicalModelName")),
        module_types,
        manufacturer=device.device_type.manufacturer,
        fallback_names=module_type_lookup_candidates(item),
    )
    return matched if matched is not None and matched.pk in allowed_module_type_ids else None


def _occupied_bay_result(occupant, name, nameable, row_refusal, *, own):
    """Return the skip of an occupied bay: only the row's own module that the user may name binds its port."""
    # The table withholds such a row, so a module hidden since the render binds nothing.
    if not nameable.filter(pk=occupant.pk).exists():
        return {"status": "skipped", "name": name, "reason": INSTALLED_MODULE_WITHHELD}
    if reason := row_refusal(creates=False, occupant_other=not own):
        return {"status": "skipped", "name": name, "reason": reason}
    return {"status": "skipped", "name": name, "reason": BAY_ALREADY_OCCUPIED, "module_pk": occupant.pk}


class InstallBranchView(LibreNMSPermissionMixin, NetBoxObjectPermissionMixin, LibreNMSAPIMixin, CacheMixin, View):
    """Install a module and all its installable descendants from LibreNMS inventory."""

    def post(self, request, pk):
        from dcim.models import Device, Module

        self.required_object_permissions = {"POST": install_permissions()}
        if error := self.require_all_permissions("POST"):
            return error

        page_device = self.restrict_object_or_404(Device, pk=pk)
        parent_index = request.POST.get("parent_index")
        server_key = self.resolve_posted_server_key_or_none(request.POST)
        if server_key is None:
            messages.error(request, NO_LIBRENMS_SERVER_MESSAGE)
            return _modules_action_response(request, page_device)

        if not parent_index:
            messages.error(request, PARENT_INDEX_MISSING)
            return _modules_action_response(request, page_device, server_key)

        parent_index = entity_number(parent_index)
        if parent_index is None:
            messages.error(request, PARENT_INDEX_INVALID)
            return _modules_action_response(request, page_device, server_key)

        try:
            self._install_branch(request, page_device, server_key, parent_index)
        except GrantRefused as exc:
            messages.error(request, exc.refusal.message)
        except ValidationError as exc:
            if classify_conflict(exc):
                raise
            # The formatter masks database details through exception_text_for.
            # nosemgrep: caught-error-text  # noqa: ERA001
            messages.error(request, _module_write_failure(exc, Module, request.user))
        page_device.refresh_from_db()
        return _modules_action_response(request, page_device, server_key)

    @atomic_with_events()
    def _install_branch(self, request, page_device, server_key, parent_index):
        """Lock all destinations before the first install, then commit before rendering."""
        from dcim.models import Device, Interface, Module, ModuleBay, ModuleType

        module_bays = self.restricted_queryset(ModuleBay)
        changeable_components = _restricted_module_component_querysets(self)
        changeable_interfaces = changeable_components[Interface]
        deletable_interfaces = self.restricted_queryset(Interface, "delete")
        nameable = viewable_modules(self)
        page_device = self.restrict_object_or_404(Device, pk=page_device.pk)
        try:
            granted = _authorize_module_grant(
                self, page_device, server_key, ACTION_INSTALL_BRANCH, request.POST.get("inventory_binding")
            )
            grant = granted.grant.require(
                device_id=request.POST.get("selected_device_id", ""),
                ent_index=parent_index,
                action_target={"parent_index": parent_index},
            )
            # The table signed the branch it rendered; the writer runs exactly that list, in that order.
            entries = [(granted.row(row[0]), row[1]) for row in grant.rows]
        except GrantRefused as exc:
            messages.error(request, exc.refusal.message)
            return
        except _ModuleActionRefused as exc:
            exc.report(request)
            return
        if not entries:
            messages.warning(request, BRANCH_EMPTY)
            return
        targets = {
            device.pk: device
            for device in self.restricted_queryset(Device)
            .filter(pk__in={target_id for _item, target_id in entries})
            .select_related("device_type__manufacturer")
        }
        if len(targets) != len({target_id for _item, target_id in entries}):
            messages.error(request, DESTINATION_UNAVAILABLE)
            return

        scope = lock_module_write(
            observe_module_write(device_ids=targets),
            incoming=[item.get("entPhysicalSerialNum") for item, _target_id in entries],
            rules=granted.policy.serial_identity_rules,
        )
        targets = scope.devices

        # The parent-module walk keeps a row's whole attributed subtree, hidden holders too.
        member_index_maps = self._ancestry_maps(granted, set(targets))

        # Each row resolves its type once, before the final check, so the check covers the type rules too.
        module_types = get_module_types_indexed()
        allowed_module_type_ids = set(self.restricted_queryset(ModuleType).values_list("pk", flat=True))
        resolved_types = {
            index: _resolve_install_module_type(targets[target_id], item, module_types, allowed_module_type_ids)
            for (index, *_columns), (item, target_id) in zip(grant.rows, entries, strict=True)
        }
        scope = scope.lock_module_types(matched.pk for matched in resolved_types.values() if matched is not None)

        # Preload all ModuleBayMappings once to avoid N+1 per-item queries.
        # Filter by device manufacturer so vendor-scoped mappings only apply to
        # matching vendors and mismatched ones are skipped.
        from netbox_librenms_plugin.utils import load_bay_mappings

        exact_mappings, regex_mappings = load_bay_mappings()
        manufacturer_contexts = self._build_manufacturer_contexts(targets.values(), exact_mappings, regex_mappings)

        norm_rules_bay = _preload_bay_rules(targets.values())
        type_bay_types = load_module_type_bay_types()

        # The final check comes after the mapping and rule reads, so it covers the placement inputs.
        granted = _authorize_module_grant(
            self, page_device, server_key, ACTION_INSTALL_BRANCH, request.POST.get("inventory_binding")
        )

        # Install top-down: each install may create new child bays
        installed = []
        skipped = []
        failed = []
        bound_any = False
        placements = grant.placements
        installed_for = {}

        try:
            with atomic_with_events():
                holder_of_by_device = {}
                for (index, *_columns), (item, target_id) in zip(grant.rows, entries, strict=True):
                    target_device = targets[target_id]
                    if target_device.pk not in holder_of_by_device:
                        holder_of_by_device[target_device.pk] = _module_holder_map(target_device)
                    holder_of = holder_of_by_device[target_device.pk]
                    mfr_id = target_device.device_type.manufacturer_id
                    policy = manufacturer_contexts[mfr_id]
                    result = self._install_single(
                        target_device,
                        item,
                        resolved_types[index],
                        write_scope=scope,
                        placement=placements[index],
                        installed_for=installed_for,
                        naming_map=granted.parents,
                        ancestry_map=member_index_maps[target_device.pk],
                        exact_mappings=policy["exact_mappings"],
                        regex_mappings=policy["regex_mappings"],
                        norm_rules_bay=norm_rules_bay,
                        serial_rules=granted.policy.serial_identity_rules,
                        type_bay_types=type_bay_types,
                        module_bays=module_bays,
                        changeable_components=changeable_components,
                        changeable_interfaces=changeable_interfaces,
                        deletable_interfaces=deletable_interfaces,
                        nameable=nameable,
                        holder_of=holder_of,
                        user=request.user,
                    )
                    if result["status"] == "installed":
                        installed_for[index] = result["module_pk"]
                    should_bind = _should_attempt_bind_for_result(result)
                    _record_install_result(result, installed, skipped, failed)

                    if should_bind:
                        bind_result = _bind_interface_librenms_id(
                            target_device,
                            item,
                            result.get("module_pk"),
                            server_key,
                            changeable_interfaces,
                        )
                        bound_any = _record_bind_outcome(bind_result, result, skipped) or bound_any
        except _ModuleActionRefused as exc:
            exc.report(request)
            return
        except (AbortRequest, ValidationError, IntegrityError) as e:
            if classify_conflict(e):
                raise
            # It looks for a constraint name in the text; the page gets fixed text or exception_text_for.
            # nosemgrep: caught-error-text  # noqa: ERA001
            detail = _module_write_failure(e, Module, request.user)
            messages.error(request, f"Branch install failed: {detail}")
            return

        _report_install_results(request, installed, skipped, failed)
        if installed or bound_any:
            _schedule_module_cache_mutation(request, page_device, server_key)

    @staticmethod
    def _ancestry_maps(granted, target_ids):
        """
        Return, per target, the inventory rows its parent-module walk may use: the rows the signed render attributes to it.

        A pinned render attributes every row to its one member; the page render attributes rows as the table did.
        """
        policy = granted.policy
        if granted.grant.render_mode == RENDER_PINNED:
            return InstallBranchView._attributed_rows(granted, policy.member(granted.grant.device_id), [], target_ids)
        return InstallBranchView._attributed_rows(granted, policy.page_device, policy.vc_members, target_ids)

    @staticmethod
    def _attributed_rows(granted, owner, vc_members, target_ids):
        """Return, per target, the inventory rows that the render of *owner* over *vc_members* attributes to it."""
        _default, contexts = BaseModuleTableView._build_inventory_ignore_contexts(
            owner, granted.inventory, vc_members, granted.policy
        )
        return {
            device_id: {
                idx: item
                for idx, item in granted.parents.items()
                if contexts[inventory_row_key(item)]["selected_device"].pk == device_id
            }
            for device_id in target_ids
        }

    @staticmethod
    def _build_manufacturer_contexts(target_devices, exact_mappings, regex_mappings):
        """Share one bay-mapping policy for each destination manufacturer."""
        manufacturer_contexts = {}
        for device in target_devices:
            manufacturer = device.device_type.manufacturer
            if manufacturer.pk not in manufacturer_contexts:
                manufacturer_contexts[manufacturer.pk] = {
                    "exact_mappings": BaseModuleTableView._filter_mappings_by_manufacturer(
                        exact_mappings, manufacturer.pk
                    ),
                    "regex_mappings": BaseModuleTableView._filter_mappings_by_manufacturer(
                        regex_mappings, manufacturer.pk
                    ),
                    "manufacturer": manufacturer,
                }
        return manufacturer_contexts

    @staticmethod
    def _install_single(
        device,
        item,
        module_type,
        *,
        write_scope,
        placement,
        installed_for,
        naming_map,
        ancestry_map,
        module_bays,
        changeable_components,
        changeable_interfaces,
        deletable_interfaces,
        nameable,
        exact_mappings=None,
        regex_mappings=None,
        norm_rules_bay=None,
        serial_rules=None,
        holder_of=None,
        type_bay_types=None,
        user=None,
    ):
        """
        Try to install a single inventory item where the table placed it.

        Re-fetches module bays each time since parent installs create new ones.

        Args:
            device (Device): The NetBox device that receives the module.
            item (dict): The LibreNMS inventory item to install.
            module_type (ModuleType | None): The type that the batch resolved for the item before its final check.
            write_scope: The complete Device and ModuleType claims of the batch.
            placement (Placement): The bay or the providing row that the grant signs for the item.
            installed_for (dict): The pk of each module that this request installed, keyed by its row index.
            naming_map (dict): The rendered inventory items keyed by index, for the bay names.
            ancestry_map (dict): The items keyed by index that the render attributes to the device.
            module_bays (QuerySet): The module bays available to the caller.
            changeable_components (dict): The component querysets available for adoption.
            changeable_interfaces (QuerySet): The interfaces the caller can change.
            deletable_interfaces (QuerySet): The interfaces the caller can delete.
            nameable (QuerySet): The modules the caller may name; an occupant outside it binds nothing.
            exact_mappings (list | None): The optional exact module bay mappings.
            regex_mappings (list | None): The optional regular expression module bay mappings.
            norm_rules_bay (dict | None): The optional module bay normalization rules.
            serial_rules (SerialRules): The serial rules that the caller's transaction locked the serials with.
            holder_of (dict | None): Mutable module ancestry reused during a bulk install.
            type_bay_types (dict | None): Preloaded module bay types per module type, for a bulk install.
            user (User | None): The viewer of a failure reason; only a superuser gets NetBox's message.

        Returns:
            dict: The install status and its result details.

        """
        from dcim.models import Module

        model_name = librenms_text(item.get("entPhysicalModelName"))
        incoming = item.get("entPhysicalSerialNum")
        name = item.get("entPhysicalName", "") or model_name

        # The shared chokepoint of the branch and selected installs: a type added after the render can resolve, but
        # the bay is only where the table placed the row.
        never_installable = _never_installable_reason(item) or ""
        serial_context = locked_type_context(device, rules=serial_rules)
        unlinked_optic = bool(_unlinked_optic_refusal(item, incoming, serial_context))
        matched_type = None if never_installable or unlinked_optic else module_type
        matched_bay = None
        if matched_type is not None:
            write_scope.require_module_types([matched_type.pk])

            # Re-fetch module bays (parent install creates new child bays)
            bays = prefetch_module_bay_types(
                module_bays.filter(device=device).select_related("installed_module__module_type")
            )

            # Use preloaded mappings if provided, otherwise load from DB
            if exact_mappings is None or regex_mappings is None:
                from netbox_librenms_plugin.utils import load_bay_mappings

                exact_mappings, regex_mappings = load_bay_mappings()

            matched_bay = InstallBranchView._placed_bay(
                device,
                item,
                placement,
                bays,
                installed_for=installed_for,
                naming_map=naming_map,
                ancestry_map=ancestry_map,
                exact_mappings=exact_mappings,
                regex_mappings=regex_mappings,
                norm_rules_bay=norm_rules_bay,
                holder_of=holder_of,
                accepted_bay_types=module_type_bay_type_ids(matched_type, type_bay_types),
            )

        def row_refusal(*, creates, occupant_other=False, holder_other=False):
            # Only a creation stores the serial and meets a holder; an occupied bay binds its module instead.
            return install_refusal(
                never_installable=never_installable,
                unlinked_optic=unlinked_optic,
                type_usable=matched_type is not None,
                bay_found=matched_bay is not None,
                occupant_other=occupant_other,
                holder_other=holder_other,
                fit_refusal=stored_form_refusal(incoming, Module) if creates else "",
                held=creates and _module_already_on_device(device, incoming, serial_rules),
                serial=display(incoming),
            )

        # The bay is read under its lock below.
        if reason := row_refusal(creates=False):
            return {"status": "skipped", "name": name, "reason": reason}

        # Install (lock bay to prevent concurrent installs)
        try:
            # A savepoint whose events stay only when it succeeds: a failure here won't abort the parent tx.
            with row_savepoint():
                locked_bay = (
                    module_bays.select_for_update(of=("self",))
                    .select_related("installed_module")
                    .get(pk=matched_bay.pk)
                )
                if occupant := getattr(locked_bay, "installed_module", None):
                    own = is_row_module(occupant, matched_type.pk, incoming, serial_context)
                    return _occupied_bay_result(occupant, name, nameable, row_refusal, own=own)
                holder_other = bool(placement.bay_id) and _holder_is_other(
                    device, locked_bay, placement.parent_index, naming_map, serial_context
                )
                if reason := row_refusal(creates=True, holder_other=holder_other):
                    return {"status": "skipped", "name": name, "reason": reason}

                module = Module(
                    device=device,
                    module_bay=locked_bay,
                    module_type=matched_type,
                    serial=stored_form(incoming, Module),
                    status="active",
                )
                adopted_components = _save_module_with_scoped_component_adoption(module, changeable_components)
                vc_adjustments = _normalize_module_interface_names_for_vc_member(
                    device,
                    module,
                    changeable_interfaces,
                    deletable_interfaces,
                )
        except _ModuleComponentAdoptionUnavailable as exc:
            return {
                "status": "skipped",
                "name": name,
                "reason": f"a matching {exc.component_label} is not available for module adoption",
            }
        except (AbortRequest, ValidationError, IntegrityError) as e:
            if classify_conflict(e):
                raise
            # It looks for a constraint name in the text; the page gets fixed text or exception_text_for.
            # nosemgrep: caught-error-text  # noqa: ERA001
            reason = _module_write_failure(e, Module, user)
            return {"status": "failed", "name": name, "reason": reason}

        if holder_of is not None:
            holder_of[module.pk] = locked_bay.module_id

        name = f"{matched_type.model} → {matched_bay.name}"
        if adopted_components:
            name += f" (adopted {adopted_components} existing component(s))"
        vc_summary = _format_vc_adjustment_summary(vc_adjustments)
        if vc_summary:
            name += f" (vc normalize: {vc_summary})"

        return {
            "status": "installed",
            "name": name,
            "module_pk": module.pk,
            "adopted_components": adopted_components,
            "vc_adjustments": vc_adjustments,
        }

    @staticmethod
    def _placed_bay(
        device,
        item,
        placement,
        bays,
        *,
        installed_for,
        naming_map,
        ancestry_map,
        exact_mappings,
        regex_mappings,
        norm_rules_bay,
        holder_of,
        accepted_bay_types,
    ):
        """
        Return the bay where the table placed *item*, or None when the write has no such bay.

        A matched bay counts while it still fits the module type. A row whose bay comes with an ancestor row's
        module goes only into a bay of the module that this request installed for its parent row, and only when
        this request also installed the provider and the parent's module sits in the provider's. The table's bay
        decision runs over all bays of that module, as a fresh table does once the parent is installed. A decided
        bay outside the user's view refuses the request, so the request does not keep the parent without the row.

        Args:
            device (Device): The device being installed onto.
            item (dict): The LibreNMS inventory item to place.
            placement (Placement): The bay, or the provider and parent rows, that the grant signs for the item.
            bays: The device's module bays that the user may use, with ``installed_module`` selected.
            installed_for (dict): The pk of each module that this request installed, keyed by its row index.
            naming_map (dict): The rendered inventory items keyed by index, for the bay names.
            ancestry_map (dict): The items keyed by index that the render attributes to the device.
            exact_mappings (list): The exact module bay mappings.
            regex_mappings (list): The regular expression module bay mappings.
            norm_rules_bay (dict | None): The module bay normalization rules.
            holder_of (dict | None): The module ancestry of the device, updated as modules are installed.
            accepted_bay_types (frozenset): The module bay types the module type fits.

        Returns:
            ModuleBay | None: The bay to install into.

        Raises:
            _ModuleActionRefused: The decided bay of a new module is outside the user's view.

        """
        from dcim.models import ModuleBay

        if placement.bay_id:
            bay = next((bay for bay in bays if bay.pk == placement.bay_id), None)
            return bay if bay is not None and module_bay_fits(bay, accepted_bay_types) else None
        parent_module = installed_for.get(placement.parent_index)
        provider_module = installed_for.get(placement.provider_index)
        if parent_module is None or provider_module is None:
            return None
        if holder_of is None:
            holder_of = _module_holder_map(device)
        if not InstallBranchView._module_is_within(parent_module, provider_module, holder_of):
            return None
        # The decision reads every bay of the new module, as a fresh table does; the user's view then narrows it.
        module_bays = prefetch_module_bay_types(ModuleBay.objects.filter(device=device, module_id=parent_module))
        decision = BaseModuleTableView.decide_bay(
            item,
            naming_map,
            ChainMap(*({bay.name: bay} for bay in module_bays)),
            exact_mappings=exact_mappings,
            regex_mappings=regex_mappings,
            manufacturer=device.device_type.manufacturer,
            norm_rules_bay=norm_rules_bay,
            foreign_indices=naming_map.keys() - ancestry_map.keys(),
            accepted_bay_types=accepted_bay_types,
        )
        if decision.bay is None:
            return None
        if (bay := next((bay for bay in bays if bay.pk == decision.bay.pk), None)) is None:
            name = librenms_text(item.get("entPhysicalName")) or librenms_text(item.get("entPhysicalModelName"))
            raise _ModuleActionRefused(CHILD_BAY_HIDDEN.format(row=name))
        return bay

    @staticmethod
    def _module_is_within(module_id, ancestor_id, holder_of):
        """
        Report whether the module *module_id* is *ancestor_id* or sits in a bay below it.

        Args:
            module_id (int): The module to judge.
            ancestor_id (int): The module whose subtree is searched.
            holder_of (dict): Module pk -> pk of the module whose bay holds it, device-wide.

        Returns:
            bool: True when the module is the ancestor or below it.

        """
        seen = set()
        while module_id is not None and module_id not in seen:
            if module_id == ancestor_id:
                return True
            seen.add(module_id)
            module_id = holder_of.get(module_id)
        return False


class _SelectedRow(NamedTuple):
    """One row of a selected install: its index, inventory item, target device, authorization and placement."""

    index: int
    item: dict
    target: object
    pinned: bool
    placement: Placement


class InstallSelectedView(LibreNMSPermissionMixin, NetBoxObjectPermissionMixin, LibreNMSAPIMixin, CacheMixin, View):
    """
    Install a user-selected set of inventory items by their entPhysicalIndex values.

    Reuses InstallBranchView._install_single for each selected item so every item
    goes through the same type/bay/serial resolution pipeline as a branch install.
    Only items where a matching bay *and* module type are found will be installed;
    items with no bay or no type are silently skipped (same behaviour as branch).
    """

    def post(self, request, pk):
        from dcim.models import Device, Interface, Module, ModuleBay, ModuleType

        self.required_object_permissions = {"POST": install_permissions()}
        if error := self.require_all_permissions("POST"):
            return error

        page_device = self.restrict_object_or_404(Device, pk=pk)
        module_bays = self.restricted_queryset(ModuleBay)
        changeable_components = _restricted_module_component_querysets(self)
        changeable_interfaces = changeable_components[Interface]
        deletable_interfaces = self.restricted_queryset(Interface, "delete")
        nameable = viewable_modules(self)
        server_key = self.resolve_posted_server_key_or_none(request.POST)
        if server_key is None:
            messages.error(request, NO_LIBRENMS_SERVER_MESSAGE)
            return _modules_action_response(request, page_device)

        selected_indices = request.POST.getlist("select")
        if not selected_indices:
            messages.warning(request, NO_MODULES_SELECTED)
            return _modules_action_response(request, page_device, server_key)

        try:
            # Use dict.fromkeys to preserve order while deduplicating
            selected_list = list(dict.fromkeys(int(i) for i in selected_indices))
        except ValueError:
            messages.error(request, SELECTION_INVALID)
            return _modules_action_response(request, page_device, server_key)

        # Preload all ModuleBayMappings once to avoid N+1 per-item queries.
        # Manufacturer-scoping happens per-iteration since target_device may
        # differ across rows (VC members can have different device types).
        from netbox_librenms_plugin.utils import load_bay_mappings

        module_types = get_module_types_indexed()
        allowed_module_type_ids = set(self.restricted_queryset(ModuleType).values_list("pk", flat=True))
        all_exact, all_regex = load_bay_mappings()
        type_bay_types = load_module_type_bay_types()

        holder_of_by_device = {}
        installed, skipped, failed = [], [], []
        bound_any = False
        try:
            with atomic_with_events():
                granted = _authorize_module_grant(
                    self, page_device, server_key, ACTION_INSTALL_SELECTED, request.POST.get("inventory_binding")
                )
                granted.grant.require(device_id=page_device.pk)
                plan = self._granted_selection(request, granted, selected_list, page_device, server_key)
                scope = lock_module_write(
                    observe_module_write(device_ids=[row.target.pk for row in plan]),
                    incoming=[row.item.get("entPhysicalSerialNum") for row in plan],
                    rules=granted.policy.serial_identity_rules,
                )
                # Each row resolves its type once, before the final check, so the check covers the type rules too.
                resolved_types = {
                    (row.index, row.target.pk): _resolve_install_module_type(
                        scope.devices[row.target.pk], row.item, module_types, allowed_module_type_ids
                    )
                    for row in plan
                }
                scope = scope.lock_module_types(
                    matched.pk for matched in resolved_types.values() if matched is not None
                )
                norm_rules_bay = _preload_bay_rules(scope.devices.values())
                # The final check comes after the type and bay rule reads, so it covers the placement inputs.
                granted = _authorize_module_grant(
                    self, page_device, server_key, ACTION_INSTALL_SELECTED, request.POST.get("inventory_binding")
                )
                plan = self._granted_selection(request, granted, selected_list, page_device, server_key)
                scope.require_devices([row.target.pk for row in plan])
                # A row's bay names come from the render that authorized it: the manifest or a pinned override.
                manifest_maps = InstallBranchView._ancestry_maps(
                    granted, {row.target.pk for row in plan if not row.pinned}
                )
                pinned_maps = {
                    target_id: InstallBranchView._attributed_rows(
                        granted, granted.policy.member(target_id), [], {target_id}
                    )[target_id]
                    for target_id in {row.target.pk for row in plan if row.pinned}
                }
                installed_for = {}
                for row in plan:
                    item, target_device = row.item, scope.devices[row.target.pk]
                    mfr_id = target_device.device_type.manufacturer_id
                    if target_device.pk not in holder_of_by_device:
                        holder_of_by_device[target_device.pk] = _module_holder_map(target_device)
                    holder_of = holder_of_by_device[target_device.pk]
                    exact_mappings = BaseModuleTableView._filter_mappings_by_manufacturer(all_exact, mfr_id)
                    regex_mappings = BaseModuleTableView._filter_mappings_by_manufacturer(all_regex, mfr_id)
                    result = InstallBranchView._install_single(
                        target_device,
                        item,
                        # A row whose target changed after the type read gets no type, so it is skipped.
                        resolved_types.get((row.index, target_device.pk)),
                        write_scope=scope,
                        placement=row.placement,
                        installed_for=installed_for,
                        naming_map=granted.parents,
                        ancestry_map=(pinned_maps if row.pinned else manifest_maps)[target_device.pk],
                        exact_mappings=exact_mappings,
                        regex_mappings=regex_mappings,
                        norm_rules_bay=norm_rules_bay,
                        serial_rules=granted.policy.serial_identity_rules,
                        type_bay_types=type_bay_types,
                        module_bays=module_bays,
                        changeable_components=changeable_components,
                        changeable_interfaces=changeable_interfaces,
                        deletable_interfaces=deletable_interfaces,
                        nameable=nameable,
                        holder_of=holder_of,
                        user=request.user,
                    )
                    if result["status"] == "installed":
                        installed_for[row.index] = result["module_pk"]
                    should_bind = _should_attempt_bind_for_result(result)
                    _record_install_result(result, installed, skipped, failed)

                    if should_bind:
                        bind_result = _bind_interface_librenms_id(
                            target_device,
                            item,
                            result.get("module_pk"),
                            server_key,
                            changeable_interfaces,
                        )
                        bound_any = _record_bind_outcome(bind_result, result, skipped) or bound_any
        except GrantRefused as exc:
            messages.error(request, exc.refusal.message)
            return _modules_action_response(request, page_device, server_key)
        except _ModuleActionRefused as exc:
            exc.report(request)
            return _modules_action_response(request, page_device, server_key)
        except (AbortRequest, ValidationError, IntegrityError) as e:
            if classify_conflict(e):
                raise
            # It looks for a constraint name in the text; the page gets fixed text or exception_text_for.
            # nosemgrep: caught-error-text  # noqa: ERA001
            detail = _module_write_failure(e, Module, request.user)
            messages.error(request, f"Install failed: {detail}")
            return _modules_action_response(request, page_device, server_key)

        _report_install_results(request, installed, skipped, failed)
        if installed or bound_any:
            _schedule_module_cache_mutation(request, page_device, server_key)
        return _modules_action_response(request, page_device, server_key)

    def _granted_selection(self, request, granted, selected_list, page_device, server_key):
        """
        Return a ``_SelectedRow`` for each selected index, or refuse the whole request.

        A posted override, which a verify request signed for the row and its target, authorizes the
        row on any target, the manifest target too: the row then shows the verified render. Without an
        override, the row installs only onto the target the manifest signed and offered for it.
        ``pinned`` is True when the override, not the manifest, authorized the row, and the placement
        comes from the grant that authorized it.
        """
        from dcim.models import Device

        manifest = {row[0]: (row[1], row[2]) for row in granted.grant.rows}
        placements = granted.grant.placements
        plan, refused = [], []
        for index in selected_list:
            entry = manifest.get(index)
            posted = request.POST.get(f"device_selection_{index}")
            target_id = entry[0] if entry and posted in (None, "") else _coerce_positive_int(posted)
            if entry is None or target_id is None:
                refused.append(index)
                continue
            override_token = request.POST.get(f"selection_grant_{index}")
            pinned = bool(override_token) or not (target_id == entry[0] and entry[1])
            placement = placements[index]
            if pinned:
                try:
                    override = read_module_grant(
                        override_token,
                        action=ACTION_INSTALL_SELECTED_ROW,
                        page_device_id=page_device.pk,
                        server_key=server_key,
                    )
                    override.require(device_id=target_id, ent_index=index)
                    if override.render_mode != RENDER_PINNED:
                        raise GrantRefused(GrantRefusal.STALE)
                    override.check_state(granted.inventory, granted.policy)
                except GrantRefused:
                    refused.append(index)
                    continue
                placement = Placement.from_target(override.action_target)
            plan.append((index, target_id, pinned, placement))
        # A parent install creates the bays of its children, so a row runs after every selected ancestor.
        plan.sort(key=lambda entry: _inventory_depth(granted, entry[0]))
        if refused:
            names = [str(granted.index_map.get(index, {}).get("entPhysicalName") or index) for index in refused]
            raise _ModuleActionRefused(SELECTED_ROWS_REFUSED_MESSAGE.format(rows=", ".join(names)))
        target_ids = {target_id for _index, target_id, _pinned, _placement in plan}
        targets = {
            device.pk: device
            for device in self.restricted_queryset(Device)
            .filter(pk__in=target_ids)
            .select_related("device_type__manufacturer")
        }
        if len(targets) != len(target_ids):
            raise GrantRefused(GrantRefusal.DESTINATION)
        return [
            _SelectedRow(index, granted.row(index), targets[target_id], pinned, placement)
            for index, target_id, pinned, placement in plan
        ]


class UpdateModuleSerialView(
    LibreNMSPermissionMixin,
    NetBoxObjectPermissionMixin,
    LibreNMSAPIMixin,
    CacheMixin,
    SyncSubjectClaimMixin,
    View,
):
    """Update the serial number of an already-installed module from LibreNMS inventory data."""

    SYNC_SUBJECT_MODEL_LABEL = "dcim.device"
    DROP_SYNC_SUBJECT_CLAIM_WITHOUT_SERVER = True

    def post(self, request, pk):
        from dcim.models import Device, Module

        self.required_object_permissions = {"POST": module_serial_permissions()}
        if error := self.require_all_permissions("POST"):
            return error

        page_device = self.restrict_object_or_404(Device, pk=pk)
        server_key = self.resolve_posted_server_key_or_none(request.POST)
        if server_key is None:
            messages.error(request, NO_LIBRENMS_SERVER_MESSAGE)
            return _modules_action_response(request, page_device)
        target_device = _resolve_destination(
            page_device, request.POST.get("selected_device_id"), self.restricted_queryset(Device)
        )
        if target_device is None:
            messages.error(request, GrantRefusal.DESTINATION.message)
            return _modules_action_response(request, page_device, server_key)

        try:
            module_id = int(request.POST.get("module_id"))
        except (TypeError, ValueError):
            messages.error(request, MODULE_ID_INVALID)
            return _modules_action_response(request, page_device, server_key)
        # The grant signs the row whose module holds the bay, so a post without it is a stale form.
        holder_index = _coerce_positive_int(request.POST.get("holder_index"))

        try:
            with atomic_with_events():
                granted = _authorize_module_grant(
                    self, page_device, server_key, ACTION_UPDATE_SERIAL, request.POST.get("inventory_binding")
                )
                granted.grant.require(device_id=target_device.pk, ent_index=request.POST.get("ent_index", ""))
                librenms_item = granted.row(granted.grant.ent_index)
                incoming = librenms_item.get("entPhysicalSerialNum")
                serial_rules = granted.policy.serial_identity_rules
                posted = self.restricted_queryset(Module, "change").filter(pk=module_id, device=target_device)
                _require_posted_module(posted)
                # Before the locks the write knows the type, the identity and the fit; the other facts are read under them.
                context = serial_rules.for_module_target(target_device)
                # The permission gate above refused a user without the update's permissions.
                if refusal := module_serial_refusal(
                    permission_refusal="",
                    serial=display(incoming),
                    type_matches=_module_type_matches(target_device, librenms_item, posted.first()),
                    holder_other=False,
                    incoming_identity=is_identity(incoming, context),
                    fit_refusal=assignment_fit_refusal(incoming, Module, context),
                    changes=True,
                    held=False,
                ):
                    raise _ModuleActionRefused(refusal, _serial_refusal_level(refusal))
                scope = lock_module_write(
                    observe_module_write(device_ids=[target_device.pk], module_ids=[module_id]),
                    incoming=[incoming],
                    rules=serial_rules,
                )
                granted = _authorize_module_grant(
                    self, page_device, server_key, ACTION_UPDATE_SERIAL, request.POST.get("inventory_binding")
                )
                target_device = scope.devices[target_device.pk]
                module = (
                    self.restricted_queryset(Module, "change")
                    .select_for_update(of=("self",))
                    .select_related("module_type", "module_bay")
                    .filter(pk=module_id, device=target_device)
                    .first()
                )
                if not module:
                    raise _ModuleActionRefused(MODULE_GONE)
                granted.grant.require(
                    action_target=installed_module_target(module.pk, module.module_bay_id, holder_index)
                )
                serial = display(incoming)
                context = locked_type_context(target_device, rules=serial_rules)
                fit_refusal = assignment_fit_refusal(incoming, Module, context)
                # A stored form that names the same hardware is rewritten as the LibreNMS text.
                assignment = None if fit_refusal else module_assignment(module, incoming, rules=serial_rules)
                if refusal := module_serial_refusal(
                    permission_refusal="",
                    serial=serial,
                    type_matches=_module_type_matches(target_device, librenms_item, module),
                    holder_other=_holder_is_other(
                        target_device, module.module_bay, holder_index, granted.index_map, context
                    ),
                    # An update never clears a stored serial because LibreNMS reports none.
                    incoming_identity=is_identity(incoming, context),
                    fit_refusal=fit_refusal,
                    changes=assignment is not None
                    and (assignment.value is not None or assignment.conflict is not None),
                    held=assignment is not None and assignment.conflict is not None,
                ):
                    raise _ModuleActionRefused(refusal, _serial_refusal_level(refusal))
                module.snapshot()
                module.serial = assignment.value
                module.full_clean()
                module.save(update_fields=["serial", "last_updated"])
            shown = ModuleDisplay(self, bay_ids=[module.module_bay_id], type_ids=[module.module_type_id])
            messages.success(
                request,
                f"Updated serial for {shown.name('type', module.module_type_id)} in "
                f"{shown.name('bay', module.module_bay_id)} to '{serial}'.",
            )
            if server_key:
                _schedule_module_cache_mutation(request, page_device, server_key)
        except GrantRefused as exc:
            messages.error(request, exc.refusal.message)
        except _ModuleActionRefused as exc:
            exc.report(request)
        except (AbortRequest, ValidationError, IntegrityError) as e:
            if classify_conflict(e):
                raise
            # It looks for a constraint name in the text; the page gets fixed text or exception_text_for.
            # nosemgrep: caught-error-text  # noqa: ERA001
            detail = _module_write_failure(e, Module, request.user)
            messages.error(request, f"Failed to update serial: {detail}")

        return _modules_action_response(request, page_device, server_key)


class UpdateModuleInterfaceView(
    LibreNMSPermissionMixin, NetBoxObjectPermissionMixin, LibreNMSAPIMixin, CacheMixin, View
):
    """Associate a matching NetBox interface with an already-installed module."""

    def post(self, request, pk):
        from dcim.models import Device, Interface, Module

        self.required_object_permissions = {"POST": [("view", Device), ("view", Module), ("change", Interface)]}
        if error := self.require_all_permissions("POST"):
            return error

        # Resolve the page device first: every early exit below re-renders that device's module tab.
        page_device = self.restrict_object_or_404(Device, pk=pk)
        server_key = self.resolve_posted_server_key_or_none(request.POST)
        if server_key is None:
            messages.error(request, NO_LIBRENMS_SERVER_MESSAGE)
            return _modules_action_response(request, page_device)
        try:
            module_id = int(request.POST.get("module_id"))
        except (TypeError, ValueError):
            messages.error(request, MODULE_ID_INVALID)
            return _modules_action_response(request, page_device, server_key)

        target_device = _resolve_destination(
            page_device, request.POST.get("selected_device_id"), self.restricted_queryset(Device)
        )
        if target_device is None:
            messages.error(request, GrantRefusal.DESTINATION.message)
            return _modules_action_response(request, page_device, server_key)
        changeable_interfaces = self.restricted_queryset(Interface, "change")
        module = self.restrict_object_or_404(Module, "view", pk=module_id, device=target_device)

        bind_result = None
        adoption_failed = False
        try:
            # One transaction: a lock conflict in the bind or the adoption rolls back both, and their events.
            with atomic_with_events():
                granted = _authorize_module_grant(
                    self, page_device, server_key, ACTION_UPDATE_INTERFACE, request.POST.get("inventory_binding")
                )
                granted.grant.require(device_id=target_device.pk, ent_index=request.POST.get("ent_index", ""))
                scope = lock_module_write(
                    observe_module_write(device_ids=[target_device.pk], observed_ids=[module.pk]),
                    rules=granted.policy.serial_identity_rules,
                )
                granted = _authorize_module_grant(
                    self, page_device, server_key, ACTION_UPDATE_INTERFACE, request.POST.get("inventory_binding")
                )
                target_device = scope.devices[target_device.pk]
                # The checks and the bind read the module under its row lock, so its bay and serial stay as checked.
                module = _locked_module(self, module.pk, target_device)
                granted.grant.require(action_target=installed_module_target(module.pk, module.module_bay_id))
                bind_item = granted.row(granted.grant.ent_index)
                self._require_row_module(target_device, module, bind_item, granted.policy.serial_identity_rules)
                bind_result, adoption_failed = self._bind_and_adopt(
                    target_device, module, bind_item, server_key, changeable_interfaces
                )
        except ValidationError as exc:
            if classify_conflict(exc):
                raise
            # The formatter masks database details through exception_text_for.
            # nosemgrep: caught-error-text  # noqa: ERA001
            messages.error(request, _module_write_failure(exc, Module, request.user))
            return _modules_action_response(request, page_device, server_key)
        except GrantRefused as exc:
            messages.error(request, exc.refusal.message)
            return _modules_action_response(request, page_device, server_key)
        except _ModuleActionRefused as exc:
            exc.report(request)
            return _modules_action_response(request, page_device, server_key)
        if adoption_failed:
            messages.warning(
                request,
                "Primary interface binding succeeded, but adopting standalone "
                "template interfaces failed; see server logs for details.",
            )

        if bind_result is None:
            messages.error(request, "No LibreNMS interface identity is available for this row.")
        elif bind_result.get("status") == "bound":
            shown = ModuleDisplay(self, bay_ids=[module.module_bay_id], type_ids=[module.module_type_id])
            location = f"{shown.name('type', module.module_type_id)} in {shown.name('bay', module.module_bay_id)}"
            messages.success(request, _module_interface_update_message(bind_result, location))
            if _module_bind_result_changed(bind_result):
                _schedule_module_cache_mutation(request, page_device, server_key)
        else:
            messages.warning(
                request,
                f"Could not update interface association: {bind_result.get('reason', 'unknown reason')}",
            )

        return _modules_action_response(request, page_device, server_key)

    @staticmethod
    def _require_row_module(target_device, module, bind_item, serial_rules):
        """Refuse the bind unless *module* is the module of the granted row *bind_item*; the table withholds it too."""
        serial_context = locked_type_context(target_device, rules=serial_rules)
        incoming = bind_item.get("entPhysicalSerialNum")
        if _unlinked_optic_refusal(bind_item, incoming, serial_context):
            raise _ModuleActionRefused(UNLINKED_OPTIC_REFUSAL)
        if not is_row_module(module, _row_type_id(target_device, bind_item), incoming, serial_context):
            raise _ModuleActionRefused(INTERFACE_MODULE_OTHER)

    @staticmethod
    def _bind_and_adopt(target_device, module, bind_item, server_key, changeable_interfaces):
        """Bind the row's LibreNMS port and adopt the module's standalone template interfaces; return the outcome."""
        bind_result = None
        adoption_failed = False
        # The missing-server guard above already returned, so a resolved primary is always bound.
        try:
            bind_result = _bind_interface_librenms_id(
                target_device,
                bind_item,
                module.pk,
                server_key,
                changeable_interfaces,
            )
        except Exception as exc:
            if classify_conflict(exc):
                raise
            logger.exception(
                "Unexpected error binding interface to module (device %s, module %s)",
                target_device.pk,
                module.pk,
            )
            bind_result = {
                "status": "failed",
                "reason": "unexpected error while associating interface to installed module",
            }
        else:
            # The port_id bind only associates the single LibreNMS-identified interface, but a
            # module can also own template interfaces (e.g. breakout children like c2/1) that
            # remain standalone and independently keep the row's "Update Interface" action on
            # (see _count_adoptable_template_interfaces). Adopt those too when the bind found
            # nothing to do (None) or succeeded (bound). Otherwise an already-bound interface
            # makes the bind a no-op, the adoption is skipped, and the button never clears.
            # A hard conflict/skip is left untouched so we don't mutate past an unresolved issue.
            if bind_result is None or bind_result.get("status") == "bound":
                try:
                    with atomic_with_events():
                        adopt_result = _adopt_existing_template_interfaces(
                            target_device,
                            module,
                            changeable_interfaces,
                        )
                except Exception as exc:
                    if classify_conflict(exc):
                        raise
                    logger.exception(
                        "Unexpected error adopting standalone template interfaces (device %s, module %s)",
                        target_device.pk,
                        module.pk,
                    )
                    # The adoption's savepoint keeps the primary bind: that interface is bound
                    # regardless, and reporting "failed" would make a retry look like a fresh
                    # conflict. Only the bind-less path downgrades to a hard failure.
                    if bind_result is None:
                        bind_result = {
                            "status": "failed",
                            "reason": "unexpected error while associating interface to installed module",
                        }
                    else:
                        adoption_failed = True
                else:
                    if bind_result is None:
                        bind_result = adopt_result
                    elif adopt_result.get("status") == "bound":
                        bind_result = {
                            "status": "bound",
                            "interface": bind_result.get("interface"),
                            # Keep the primary bind's port_id so the merged result still
                            # carries the bound interface's LibreNMS identity, not just the
                            # adoption tally.
                            "port_id": bind_result.get("port_id"),
                            "changed": bind_result.get("changed", False),
                            "adopted_count": (bind_result.get("adopted_count") or 0)
                            + (adopt_result.get("adopted_count") or 0),
                        }
        return bind_result, adoption_failed


def _module_interface_type_targets(device, module):
    """Return typed interface-template targets keyed by predicted interface name."""
    return {
        name: template_type
        for name, template_type in get_module_template_interface_specs(device, module)
        if template_type
    }


def _module_interface_skip_message(names, singular_reason, plural_reason):
    """Compose one warning naming the interfaces an apply left alone."""
    if len(names) == 1:
        return f"Skipped 1 interface because {singular_reason}: {names[0]}."
    return f"Skipped {len(names)} interfaces because {plural_reason}: {', '.join(names)}."


def _module_interface_success_message(count):
    """Compose the success message for applied interface types."""
    noun = "type" if count == 1 else "types"
    interface_noun = "interface" if count == 1 else "interfaces"
    possessive = "its" if count == 1 else "their"
    template_noun = "template" if count == 1 else "templates"
    return f"Updated the {noun} of {count} {interface_noun} from {possessive} module {template_noun}."


def _apply_module_interface_type(interface, template_type, current_type, offered_template_type):
    """Apply one offered template type and return its outcome and ``TypeRefusal`` (None unless it is refused)."""
    if interface.type != current_type:
        return "interface_changed", None
    if template_type != offered_template_type:
        return "template_changed", None
    if not template_type or interface.type == template_type:
        return "not_different", None

    refusal = type_change_refusal(interface, template_type)
    if refusal is not None:
        return "validation_failed", refusal
    interface.snapshot()
    interface.type = template_type
    interface.save(update_fields=["type", "last_updated"])
    return "updated", None


def module_interface_type_preview_permissions():
    """Return the (action, model) grants that the interface type preview needs."""
    from dcim.models import Device, Interface, Module

    return [("view", Device), ("view", Module), ("view", Interface)]


class ModuleInterfaceTypePreviewView(LibreNMSPermissionMixin, NetBoxObjectPermissionMixin, LibreNMSAPIMixin, View):
    """Render the current module interface type differences."""

    def get(self, request, pk):
        from dcim.models import Device, Interface, Module

        self.required_object_permissions = {"GET": module_interface_type_preview_permissions()}
        if error := self.require_object_permissions("GET"):
            return error

        page_device = self.restrict_object_or_404(Device, pk=pk)
        server_key = self.resolve_posted_server_key_or_none(request.GET)
        if server_key is None:
            return HttpResponse(NO_LIBRENMS_SERVER_MESSAGE, status=400)
        target_device = _resolve_destination(
            page_device, request.GET.get("selected_device_id"), self.restricted_queryset(Device)
        )
        if target_device is None:
            return HttpResponse(GrantRefusal.DESTINATION.message, status=400)

        try:
            module_id = int(request.GET.get("module_id"))
        except (TypeError, ValueError):
            return HttpResponse("Missing or invalid module_id.", status=400)

        module = self.restrict_object_or_404(
            Module,
            "view",
            select_related=("module_type", "module_bay", "device"),
            pk=module_id,
            device=target_device,
        )
        template_types = _module_interface_type_targets(target_device, module)
        interfaces = (
            self.restricted_queryset(Interface).filter(module=module, name__in=template_types).order_by("name", "pk")
        )
        mismatches = [
            {
                "interface": interface,
                "template_type": template_types[interface.name],
                "template_type_label": Interface(type=template_types[interface.name]).get_type_display(),
            }
            for interface in interfaces
            if interface.type != template_types[interface.name]
        ]

        return render(
            request,
            "netbox_librenms_plugin/htmx/module_interface_type_modal.html",
            {
                "device_pk": page_device.pk,
                "module": module,
                # The Module scope does not include its ModuleType, so the type is named only to its viewer.
                "module_type_name": ModuleDisplay(self, type_ids=[module.module_type_id]).name(
                    "type", module.module_type_id
                ),
                "mismatches": mismatches,
                "server_key": server_key,
                "selected_device_id": target_device.pk,
            },
        )


class _InterfaceChangeScopeViolation(Exception):
    """Abort a type update that leaves the caller's change permission scope."""


class ApplyModuleInterfaceTypesView(
    LibreNMSPermissionMixin, NetBoxObjectPermissionMixin, LibreNMSAPIMixin, CacheMixin, View
):
    """Apply selected module interface-template types after checking preview state."""

    def _assert_updated_interface_change_scope(self, interface, outcome):
        if outcome == "updated" and not saved_in_scope(interface, self.request.user, "change"):
            raise _InterfaceChangeScopeViolation(interface.name)

    def post(self, request, pk):  # noqa: C901
        from dcim.models import Device, Interface, Module

        self.required_object_permissions = {"POST": [("view", Device), ("view", Module), ("change", Interface)]}
        if error := self.require_all_permissions("POST"):
            return error

        page_device = self.restrict_object_or_404(Device, pk=pk)
        server_key = self.resolve_posted_server_key_or_none(request.POST)
        if server_key is None:
            messages.error(request, NO_LIBRENMS_SERVER_MESSAGE)
            return _modules_action_response(request, page_device)

        target_device = _resolve_destination(
            page_device, request.POST.get("selected_device_id"), self.restricted_queryset(Device)
        )
        if target_device is None:
            messages.error(request, GrantRefusal.DESTINATION.message)
            return _modules_action_response(request, page_device, server_key)

        try:
            module_id = int(request.POST.get("module_id"))
            interface_ids = {int(interface_id) for interface_id in request.POST.getlist("interface_id")}
        except (TypeError, ValueError):
            messages.error(request, "Missing or invalid module or interface ID.")
            return _modules_action_response(request, page_device, server_key)

        module = self.restrict_object_or_404(Module, "view", pk=module_id, device=target_device)
        if not interface_ids:
            messages.warning(request, "No interfaces were selected.")
            return _modules_action_response(request, page_device, server_key)

        outcomes = {
            "updated": [],
            "interface_changed": [],
            "template_changed": [],
            "not_different": [],
        }
        validation_failures = []
        try:
            with atomic_with_events():
                scope = lock_module_write(observe_module_write(device_ids=[target_device.pk], observed_ids=[module.pk]))
                target_device = scope.devices[target_device.pk]
                _working_policy(page_device, "apply module interface types")
                module = _locked_module(self, module.pk, target_device)
                template_types = _module_interface_type_targets(target_device, module)
                interfaces = list(
                    self.restricted_queryset(Interface, "change")
                    .select_for_update(of=("self",))
                    .filter(module=module, pk__in=interface_ids)
                    .order_by("name", "pk")
                )
                unavailable_count = len(interface_ids) - len(interfaces)
                for interface in interfaces:
                    template_type = template_types.get(interface.name)
                    outcome, reason = _apply_module_interface_type(
                        interface,
                        template_type,
                        request.POST.get(f"current_type_{interface.pk}"),
                        request.POST.get(f"template_type_{interface.pk}"),
                    )
                    self._assert_updated_interface_change_scope(interface, outcome)
                    if reason is not None:
                        validation_failures.append((interface.name, reason))
                    else:
                        outcomes[outcome].append(interface.name)
        except ValidationError as exc:
            if classify_conflict(exc):
                raise
            # The formatter masks database details through exception_text_for.
            # nosemgrep: caught-error-text  # noqa: ERA001
            messages.error(request, _module_write_failure(exc, Module, request.user))
            return _modules_action_response(request, page_device, server_key)
        except _InterfaceChangeScopeViolation as exc:
            messages.error(
                request,
                f"No interface types were changed. The updated interface is outside your change permission scope: {exc}.",
            )
            return _modules_action_response(request, page_device, server_key)
        except GrantRefused as exc:
            messages.error(request, exc.refusal.message)
            return _modules_action_response(request, page_device, server_key)
        except _ModuleActionRefused as exc:
            exc.report(request)
            return _modules_action_response(request, page_device, server_key)

        updated_names = outcomes["updated"]
        if updated_names:
            _schedule_module_cache_mutation(request, page_device, server_key)
            messages.success(request, _module_interface_success_message(len(updated_names)))
        if changed_names := outcomes["interface_changed"]:
            messages.warning(
                request,
                _module_interface_skip_message(
                    changed_names,
                    "it changed after the preview",
                    "they changed after the preview",
                ),
            )
        if changed_template_names := outcomes["template_changed"]:
            messages.warning(
                request,
                _module_interface_skip_message(
                    changed_template_names,
                    "its template type changed after the preview",
                    "their template types changed after the preview",
                ),
            )
        if no_longer_different_names := outcomes["not_different"]:
            messages.warning(
                request,
                _module_interface_skip_message(
                    no_longer_different_names,
                    "its template no longer requires a type change",
                    "their templates no longer require a type change",
                ),
            )
        for interface_name, refusal in validation_failures:
            messages.warning(request, f"Skipped {interface_name} because {refusal.text_for(request.user).rstrip('.')}.")
        if unavailable_count:
            if unavailable_count == 1:
                detail = "1 selected interface because it is unavailable for this module"
            else:
                detail = f"{unavailable_count} selected interfaces because they are unavailable for this module"
            messages.warning(request, f"Skipped {detail}.")

        # No inventory binding token is needed: object IDs identify the targets, and current types guard the race.
        return _modules_action_response(request, page_device, server_key)


def _replacement_type_usable(view, matched_type):
    """Return whether Replace may install *matched_type*: a type resolved and inside the user's view scope."""
    from dcim.models import ModuleType

    return matched_type is not None and view.restricted_queryset(ModuleType).filter(pk=matched_type.pk).exists()


def replace_permissions():
    """Return the object permissions of Replace; the table offers the mismatch dialog's Replace by them."""
    from dcim.models import Device, Interface, Module, ModuleType

    return [
        ("view", Device),
        ("view", ModuleType),
        ("add", Module),
        ("change", Module),
        ("delete", Module),
        ("add", Interface),
        ("change", Interface),
        ("delete", Interface),
    ]


def replace_refusal(
    *,
    permission_refusal,
    holder_other,
    serial,
    holder: ResolutionKind,
    holder_removable,
    holder_owns_bay,
    type_usable,
    fit_refusal,
    trees_deletable,
    held,
) -> str:
    """
    Return why Replace writes nothing, else ""; ``ModuleMismatchPreviewView`` and ``ReplaceModuleView`` call it.

    *holder_other* says that the bay is in a module that ``is_row_module`` does not accept for the parent row.
    *holder* is the kind of the lookup of the incoming *serial* among the other Modules. *holder_removable* says
    that the user may view and delete a Unique holder, and *holder_owns_bay* that it contains the bay. *trees_deletable*
    says that the delete scope covers every module that Replace removes, and *held* that another Module on the
    device can be the same part.
    """
    if permission_refusal:
        return permission_refusal
    if holder_other:
        return BAY_HOLDER_OTHER
    if holder is ResolutionKind.UNAVAILABLE:
        return REPLACE_SERIAL_UNAVAILABLE.format(serial=serial)
    if holder is ResolutionKind.AMBIGUOUS:
        return REPLACE_SERIAL_AMBIGUOUS.format(serial=serial)
    if holder is ResolutionKind.UNIQUE and not holder_removable:
        return REPLACE_HOLDER_UNAVAILABLE.format(serial=serial)
    if holder_owns_bay:
        return HOLDER_OWNS_BAY.format(serial=serial)
    if not type_usable:
        return REPLACE_NO_TYPE
    if fit_refusal:
        return fit_refusal
    if not trees_deletable:
        return REMOVAL_OUTSIDE_DELETE_SCOPE
    if held:
        return REPLACE_HELD_ON_DEVICE.format(serial=serial)
    return ""


def _resolve_replacement_holder(incoming, serial_context, *, rules, exclude_pk):
    if not is_identity(incoming, serial_context):
        return Resolution(ResolutionKind.ABSENT)
    return resolve_module(incoming, rules=rules, exclude_pks=[exclude_pk])


def _serial_holder_token(elsewhere):
    """Return a positive int for the other module that holds the incoming serial: none, several, or its row and place."""
    held = elsewhere.object
    place = [held.pk, held.device_id, held.module_bay_id] if held is not None else []
    return keyed_token([elsewhere.kind.value, *place])


def _removal_note(view, trees, shown):
    """Return what the dialog states about the modules of *trees* that a write deletes; it names only viewable ones."""
    # The trees can overlap: the installed module can hold the serial holder.
    nodes = {node.pk: node for tree in trees for node in tree}
    pks = set(nodes)
    shown.prefetch(module_ids=pks)
    # The types come from the trees that the grant signs, so the dialog names the types that the write checks.
    type_ids = [nodes[pk].module_type_id for pk in sorted(pks) if shown.shows("module", pk)]
    shown.prefetch(type_ids=type_ids)
    names = [shown.name("type", type_id) for type_id in type_ids]
    return {"count": len(pks), "names": names, "hidden": len(pks) - len(names)}


def _removal_trees_token(module, elsewhere, trees):
    """Return a positive int for the modules and types that a replace deletes: the *trees* of *module* and the holder."""
    roots = [module.pk] if elsewhere.object is None else [module.pk, elsewhere.object.pk]
    return keyed_token([[[node.pk, node.module_type_id] for node in trees[root]] for root in roots])


def _replace_target(module, replacement_type, serial_context, elsewhere, trees, holder_index):
    """
    Return what a replace grant signs: the module, type, bay and serial the preview showed, and the type it resolved.

    It also signs the row of the bay's holder module (*holder_index*), the holder of the incoming serial and the
    modules below both, from the observed *trees* by root pk. The replace then deletes only the modules that the
    preview showed.
    """
    target = {
        **installed_module_target(module.pk, module.module_bay_id, holder_index),
        "module_type_id": module.module_type_id,
        # A rule edit or a serial edit after the preview refuses the grant.
        "module_serial_token": freshness_token(module.serial, serial_context),
        "serial_holder_token": _serial_holder_token(elsewhere),
        # A module added below a removal tree after the preview refuses the grant.
        "removal_trees_token": _removal_trees_token(module, elsewhere, trees),
    }
    if replacement_type is not None:
        target["replacement_module_type_id"] = replacement_type.pk
    return target


class ModuleMismatchPreviewView(
    LibreNMSPermissionMixin, NetBoxObjectPermissionMixin, LibreNMSAPIMixin, CacheMixin, View
):
    """
    Return the modal body HTML fragment for the module replace/move dialog.

    Loads the installed module and the corresponding LibreNMS inventory item from
    cache, detects type/serial mismatch and serial conflicts, then renders the
    comparison template so the user can choose between Replace, Move, or
    Update Serial Only.
    """

    def get(self, request, pk):
        from dcim.models import Device, Module, ModuleBay

        self.required_object_permissions = {"GET": mismatch_preview_permissions()}
        if error := self.require_object_permissions("GET"):
            return error

        page_device = self.restrict_object_or_404(Device, pk=pk)
        server_key = self.resolve_posted_server_key_or_none(request.GET)
        if server_key is None:
            return HttpResponse(NO_LIBRENMS_SERVER_MESSAGE, status=400)
        target_device = _resolve_destination(
            page_device, request.GET.get("selected_device_id"), self.restricted_queryset(Device)
        )
        if target_device is None:
            return HttpResponse(GrantRefusal.DESTINATION.message, status=400)

        try:
            module_id = int(request.GET.get("module_id"))
        except (TypeError, ValueError):
            module_id = None
        ent_index_int = entity_number(request.GET.get("ent_index"))
        if module_id is None or ent_index_int is None:
            return HttpResponse("Missing or invalid module_id/ent_index.", status=400)

        # The modal names the installed module's bay, so the bay must be in view scope too.
        installed_module = self.restrict_object_or_404(
            Module,
            select_related=("module_type", "module_bay", "device"),
            pk=module_id,
            device=target_device,
            pk__in=displayable_modules(self).values("pk"),
        )

        # The preview signs the replace and serial actions, so it needs the table's own grant for this row.
        holder_index = _coerce_positive_int(request.GET.get("holder_index"))
        action_target = installed_module_target(installed_module.pk, installed_module.module_bay_id, holder_index)
        try:
            granted = _authorize_module_grant(
                self, page_device, server_key, ACTION_MISMATCH_PREVIEW, request.GET.get("inventory_binding")
            )
            grant = granted.grant.require(
                device_id=target_device.pk, ent_index=ent_index_int, action_target=action_target
            )
            librenms_item = granted.row(grant.ent_index)
        except GrantRefused as exc:
            return HttpResponse(exc.refusal.message, status=400)
        except _ModuleActionRefused as exc:
            return HttpResponse(exc.message, status=400)

        from netbox_librenms_plugin.utils import module_type_lookup_candidates, resolve_module_type

        manufacturer = target_device.device_type.manufacturer
        librenms_model = librenms_text(librenms_item.get("entPhysicalModelName")) or "-"
        incoming = librenms_item.get("entPhysicalSerialNum")
        librenms_serial = display(incoming)
        serial_rules = granted.policy.serial_identity_rules
        serial_context = serial_rules.for_module_target(target_device)
        holder_other = _holder_is_other(
            target_device, installed_module.module_bay, holder_index, granted.index_map, serial_context
        )

        # Detect type mismatch
        module_types = get_module_types_indexed()
        matched_type = resolve_module_type(
            librenms_model if librenms_model != "-" else "",
            module_types,
            manufacturer=manufacturer,
            fallback_names=module_type_lookup_candidates(librenms_item),
        )

        type_mismatch = matched_type is not None and installed_module.module_type_id != matched_type.pk
        # type_matched: the LibreNMS model RESOLVED to the installed module's type (directly or via a
        # ModuleTypeMapping). Distinct from "not type_mismatch", which also covers an UNRECOGNISED model
        # (matched_type is None). The modal uses this to badge the LibreNMS model when its display string
        # differs from the NetBox type but is a confirmed match (the common serial-mismatch case).
        type_matched = matched_type is not None and installed_module.module_type_id == matched_type.pk
        installed_serial = display(installed_module.serial)
        # The serial rules of the target decide: a stored form that names the same hardware is no mismatch.
        serial_mismatch = (
            not type_mismatch
            and is_identity(incoming, serial_context)
            and compare(installed_module.serial, incoming, serial_context) is not Comparison.SAME
        )

        # Check whether the LibreNMS serial already exists at a different location
        serial_conflict = None
        elsewhere = _resolve_replacement_holder(
            incoming, serial_context, rules=serial_rules, exclude_pk=installed_module.pk
        )
        if elsewhere.kind is ResolutionKind.UNIQUE:
            # The dialog names the Device and the bay of a holder only when the user may view all three.
            serial_conflict = (
                displayable_modules(self)
                .filter(pk=elsewhere.object.pk)
                .select_related("module_type", "module_bay", "device")
                .first()
            )

        # One read of each removal tree serves the dialog and the Replace grant, so the grant signs what the dialog shows.
        removal_trees = {installed_module.pk: module_subtree_serials(installed_module.pk)}
        if elsewhere.object is not None:
            removal_trees[elsewhere.object.pk] = module_subtree_serials(elsewhere.object.pk)
        installed_tree = removal_trees[installed_module.pk]
        holder_trees = [] if serial_conflict is None else [removal_trees[serial_conflict.pk]]
        # Replace would delete the bay, and Move would put the holder into a bay of its own subtree.
        serial_conflict_owns_bay = serial_conflict is not None and subtree_owns_bay(
            holder_trees[0], installed_module.module_bay.module_id
        )
        deletable = self.restricted_queryset(Module, "delete")
        # Move deletes the installed tree first; Replace deletes it and the holder's tree.
        shown = ModuleDisplay(
            self,
            bay_ids=[installed_module.module_bay_id, getattr(serial_conflict, "module_bay_id", None)],
            type_ids=[installed_module.module_type_id],
        )
        move_removal = _removal_note(self, [installed_tree], shown)
        replace_removal = _removal_note(self, [installed_tree, *holder_trees], shown)
        # The serial update and Replace refuse beside a legacy row on the device; each excludes what it removes.
        replace_removes = tuple(node.pk for tree in [installed_tree, *holder_trees] for node in tree)
        held_for_update, held_for_replace = held_on_devices(
            [
                HolderQuery(incoming, target_device.pk, serial_context, (installed_module.pk,)),
                HolderQuery(incoming, target_device.pk, serial_context, replace_removes),
            ],
            rules=serial_rules,
        )
        # The serial update and Replace change the installed module, so the writers' change scope decides both offers.
        changeable = self.restricted_queryset(Module, "change").filter(pk=installed_module.pk).exists()
        serial_refusal = module_serial_refusal(
            permission_refusal=permission_refusal(request.user, module_serial_permissions(), in_scope=changeable),
            serial=librenms_serial,
            type_matches=type_matched,
            holder_other=holder_other,
            incoming_identity=is_identity(incoming, serial_context),
            fit_refusal=assignment_fit_refusal(incoming, Module, serial_context),
            changes=serial_mismatch or stored_form_differs(installed_module.serial, incoming, serial_context),
            held=held_for_update is not None,
        )
        return render(
            request,
            "netbox_librenms_plugin/htmx/module_mismatch_modal.html",
            {
                "device_pk": pk,
                "installed_module": installed_module,
                "bay_name": shown.name("bay", installed_module.module_bay_id),
                "installed_type_name": shown.name("type", installed_module.module_type_id),
                "installed_type_url": shown.url("type", installed_module.module_type_id),
                "target_bay_id": installed_module.module_bay_id,
                "installed_serial": installed_serial,
                "librenms_model": librenms_model,
                "librenms_serial": librenms_serial,
                "type_mismatch": type_mismatch,
                "type_matched": type_matched,
                "serial_mismatch": serial_mismatch,
                # The serial update and Replace store the LibreNMS text, so a serial that does not fit offers neither.
                "serial_fit_refusal": stored_form_refusal(incoming, Module),
                "serial_refusal": serial_refusal,
                # A holder, a serial without identity or a permission needs its own note; other alerts name the rest.
                "serial_note_refusal": serial_refusal
                if serial_refusal
                in (
                    MODULE_ACTION_NOT_PERMITTED,
                    MODULE_SERIAL_HELD.format(serial=librenms_serial),
                    MODULE_SERIAL_NO_IDENTITY.format(serial=librenms_serial),
                    NO_INCOMING_SERIAL_MESSAGE,
                )
                else "",
                "replace_refusal": replace_refusal(
                    permission_refusal=permission_refusal(request.user, replace_permissions(), in_scope=changeable),
                    holder_other=holder_other,
                    serial=librenms_serial,
                    holder=elsewhere.kind,
                    # The offer reads the writer's own scope, so it offers no Replace that the writer refuses.
                    holder_removable=serial_conflict is not None
                    and replace_removable_holders(self).filter(pk=serial_conflict.pk).exists(),
                    holder_owns_bay=serial_conflict_owns_bay,
                    type_usable=_replacement_type_usable(self, matched_type),
                    fit_refusal=stored_form_refusal(incoming, Module),
                    trees_deletable=all_trees_in_scope(deletable, [installed_tree, *holder_trees]),
                    held=held_for_replace is not None,
                ),
                "serial_conflict": serial_conflict,
                "serial_conflict_bay": ""
                if serial_conflict is None
                else shown.name("bay", serial_conflict.module_bay_id),
                # A Move posts the pks of the holder and this bay, and first deletes the module tree in this bay.
                "can_move_from": serial_conflict is not None
                and self.restricted_queryset(ModuleBay).filter(pk=installed_module.module_bay_id).exists()
                and not move_refusal(
                    permission_refusal=permission_refusal(request.user, move_permissions()),
                    relocates=netbox_relocates_module_subtree(),
                    holder_other=holder_other,
                    identity=module_move_identity(incoming, serial_conflict.serial, serial_context),
                    into_own_subtree=serial_conflict_owns_bay,
                    tree_movable=all_trees_in_scope(authorized_modules(self, "change"), holder_trees),
                    occupant_holds_module=tree_holds(installed_tree, serial_conflict.pk),
                    occupant_deletable=all_trees_in_scope(deletable, [installed_tree]),
                    relocation_held=serial_conflict.device_id != target_device.pk
                    and bool(
                        relocations_held(
                            {serial_conflict.pk: holder_trees[0]},
                            serial_context,
                            target_device.pk,
                            rules=serial_rules,
                            exclude_pks=[node.pk for node in installed_tree],
                        )
                    ),
                ),
                "move_token": move_offer_token(
                    serial_conflict,
                    installed_module.module_bay_id,
                    installed_tree,
                    incoming,
                    granted.policy.fingerprint,
                )
                if serial_conflict is not None
                else "",
                "move_removal": move_removal,
                "replace_removal": replace_removal,
                "ent_index": ent_index_int,
                "holder_index": holder_index or "",
                "server_key": server_key or "",
                "selected_device_id": target_device.pk,
                "serial_inventory_binding": self._derived_grant(grant, ACTION_UPDATE_SERIAL),
                "move_inventory_binding": self._derived_grant(
                    grant,
                    ACTION_MOVE_MODULE,
                    action_target=Placement(installed_module.module_bay_id, None, holder_index).action_target,
                ),
                "replace_inventory_binding": self._derived_grant(
                    grant,
                    ACTION_REPLACE_MODULE,
                    action_target=_replace_target(
                        installed_module, matched_type, serial_context, elsewhere, removal_trees, holder_index
                    ),
                ),
            },
        )

    @staticmethod
    def _derived_grant(grant, action, action_target=None):
        """Sign a modal action with the page, target, snapshot, policy and render mode of the preview grant."""
        return sign_module_grant(
            page_device_id=grant.page_device_id,
            device_id=grant.device_id,
            server_key=grant.server_key,
            action=action,
            ent_index=grant.ent_index,
            action_target=action_target or grant.action_target,
            inventory_digest=grant.inventory_digest,
            policy_fingerprint=grant.policy_fingerprint,
            render_mode=grant.render_mode,
        )


class VCNormalizationReportView(LibreNMSPermissionMixin, NetBoxObjectPermissionMixin, View):
    """Render a copyable markdown report describing a VC name-rewrite no-op for issue filing."""

    def get(self, request, pk):
        from dcim.models import Device, Module, ModuleBay

        from netbox_librenms_plugin.utils import (
            build_vc_normalization_report,
            detect_vc_normalization_noop,
        )

        self.required_object_permissions = {"GET": [("view", Device), ("view", Module)]}
        if error := self.require_object_permissions("GET"):
            return error

        try:
            module_id = int(request.GET.get("module_id"))
        except (TypeError, ValueError):
            return HttpResponse("Missing or invalid module_id.", status=400)

        page_device = self.restrict_object_or_404(Device, pk=pk)
        target_device = _resolve_destination(
            page_device, request.GET.get("selected_device_id"), self.restricted_queryset(Device)
        )
        if target_device is None:
            return HttpResponse(GrantRefusal.DESTINATION.message, status=400)

        # The table offers no report for a module in a bay outside the view scope, and the report names the bay.
        module = self.restrict_object_or_404(
            Module,
            select_related=("module_type", "module_type__manufacturer", "module_bay", "device"),
            pk=module_id,
            device=target_device,
            module_bay__in=self.restricted_queryset(ModuleBay),
        )

        diagnostic = detect_vc_normalization_noop(target_device, module)
        if diagnostic is None:
            return HttpResponse(
                "No VC name-rewrite no-op detected for this module — nothing to report.",
                status=400,
            )

        device_type_id = target_device.device_type_id
        shown = ModuleDisplay(
            self,
            bay_ids=[module.module_bay_id],
            type_ids=[module.module_type_id],
            device_type_ids=[device_type_id],
        )
        diagnostic["device_type_model"] = shown.name("device_type", device_type_id)
        diagnostic["module_type_model"] = shown.name("type", module.module_type_id)
        diagnostic["module_bay_name"] = shown.name("bay", module.module_bay_id)
        return render(
            request,
            "netbox_librenms_plugin/htmx/vc_normalization_report.html",
            {
                "report_markdown": build_vc_normalization_report(diagnostic),
            },
        )


class ReplaceModuleView(LibreNMSPermissionMixin, LibreNMSAPIMixin, NetBoxObjectPermissionMixin, CacheMixin, View):
    """
    Replace the installed module in a bay with fresh data from LibreNMS inventory.

    Deletes the currently installed module (and optionally removes a conflicting
    module with the same serial from another location), then installs a new module
    from cached LibreNMS inventory data.
    """

    def post(self, request, pk):  # noqa: C901
        from dcim.models import Device, Interface, Module, ModuleBay

        self.required_object_permissions = {"POST": replace_permissions()}
        if error := self.require_all_permissions("POST"):
            return error

        page_device = self.restrict_object_or_404(Device, pk=pk)
        changeable_components = _restricted_module_component_querysets(self)
        changeable_interfaces = changeable_components[Interface]
        deletable_interfaces = self.restricted_queryset(Interface, "delete")
        server_key = self.resolve_posted_server_key_or_none(request.POST)
        if server_key is None:
            messages.error(request, NO_LIBRENMS_SERVER_MESSAGE)
            return _modules_action_response(request, page_device)
        target_device = _resolve_destination(
            page_device, request.POST.get("selected_device_id"), self.restricted_queryset(Device)
        )
        if target_device is None:
            messages.error(request, GrantRefusal.DESTINATION.message)
            return _modules_action_response(request, page_device, server_key)

        try:
            module_id = int(request.POST.get("module_id"))
        except (TypeError, ValueError):
            messages.error(request, MODULE_ID_INVALID)
            return _modules_action_response(request, page_device, server_key)

        # Replace installs into the bay of the module, so a bay outside the view scope refuses it.
        installed_module = self.restrict_object_or_404(
            Module,
            "change",
            select_related=("module_type", "module_bay"),
            pk=module_id,
            device=target_device,
            pk__in=self.restricted_queryset(Module, "delete").values("pk"),
            module_bay__in=self.restricted_queryset(ModuleBay),
        )
        # The grant signs the row whose module holds the bay, so a post without it is a stale form.
        holder_index = _coerce_positive_int(request.POST.get("holder_index"))

        from netbox_librenms_plugin.utils import module_type_lookup_candidates, resolve_module_type

        manufacturer = target_device.device_type.manufacturer
        try:
            conflict_removed_msg = None
            conflict_device = None
            bind_result = None
            adopted_components = 0
            vc_adjustments = {"renamed": 0, "adopted": 0, "removed": 0, "skipped": 0}
            with atomic_with_events():
                granted = _authorize_module_grant(
                    self, page_device, server_key, ACTION_REPLACE_MODULE, request.POST.get("inventory_binding")
                )
                granted.grant.require(device_id=target_device.pk, ent_index=request.POST.get("ent_index", ""))
                librenms_item = granted.row(granted.grant.ent_index)
                model_name = librenms_text(librenms_item.get("entPhysicalModelName"))
                incoming = librenms_item.get("entPhysicalSerialNum")
                serial_rules = granted.policy.serial_identity_rules
                removals = {installed_module.pk: module_subtree_serials(installed_module.pk)}
                held = _resolve_replacement_holder(
                    incoming, serial_rules.for_module_target(target_device), rules=serial_rules, exclude_pk=module_id
                )
                previous = held.object
                # A holder in the writer's view scope refuses before the write walks it or locks its Device.
                # A hidden holder keeps the stale-grant answer after the lock, so the refusal does not disclose it.
                visible = previous is not None and authorized_modules(self, "view").filter(pk=previous.pk).exists()
                removable = visible and replace_removable_holders(self).filter(pk=previous.pk).exists()
                if previous is not None and (removable or not visible):
                    removals[previous.pk] = module_subtree_serials(previous.pk)
                # Before the locks the write knows only the holder; the other facts are read under the locks.
                # The permission gate above refused a user without the Replace permissions.
                if refusal := replace_refusal(
                    permission_refusal="",
                    holder_other=False,
                    serial=display(incoming),
                    holder=held.kind if held.kind is ResolutionKind.UNAVAILABLE or visible else ResolutionKind.NO_MATCH,
                    holder_removable=removable,
                    holder_owns_bay=removable
                    and subtree_owns_bay(removals[previous.pk], installed_module.module_bay.module_id),
                    type_usable=True,
                    fit_refusal="",
                    trees_deletable=True,
                    held=False,
                ):
                    raise _ModuleActionRefused(refusal)
                scope = lock_module_write(
                    observe_module_write(device_ids=[target_device.pk], subtree_roots=removals),
                    incoming=[incoming],
                    rules=serial_rules,
                )
                target_device = scope.devices[target_device.pk]
                manufacturer = target_device.device_type.manufacturer
                matched_type = resolve_module_type(
                    model_name,
                    get_module_types_indexed(),
                    manufacturer=manufacturer,
                    fallback_names=module_type_lookup_candidates(librenms_item),
                )
                type_usable = _replacement_type_usable(self, matched_type)
                fit_refusal = stored_form_refusal(incoming, Module)
                scope = scope.lock_module_types([matched_type.pk] if type_usable else [])
                granted = _authorize_module_grant(
                    self, page_device, server_key, ACTION_REPLACE_MODULE, request.POST.get("inventory_binding")
                )
                # Re-fetch with row lock to prevent concurrent modifications
                installed_module = (
                    self.restricted_queryset(Module, "change")
                    .select_for_update(of=("self",))
                    .filter(
                        pk=module_id,
                        device=target_device,
                        pk__in=self.restricted_queryset(Module, "delete").values("pk"),
                        module_bay__in=self.restricted_queryset(ModuleBay),
                    )
                    .select_related("module_type", "module_bay")
                    .first()
                )
                if not installed_module:
                    raise _ModuleActionRefused(MODULE_GONE)

                # Read bay/type from locked row to avoid stale snapshot
                target_bay = installed_module.module_bay
                shown = ModuleDisplay(self, bay_ids=[target_bay.pk], type_ids=[installed_module.module_type_id])
                old_type_name = shown.name("type", installed_module.module_type_id)
                old_bay_name = shown.name("bay", target_bay.pk)
                serial_context = locked_type_context(target_device, rules=serial_rules)
                new_module = expected_component_ids = None
                if type_usable and not fit_refusal:
                    serial = stored_form(incoming, Module)
                    new_module = Module(
                        device=target_device,
                        module_bay=target_bay,
                        module_type=matched_type,
                        serial=serial,
                        status="active",
                    )
                    expected_component_ids = _authorize_adoptable_module_components(
                        new_module,
                        changeable_components,
                    )
                # Resolve before locking a conflict row. An unplanned owner refuses
                # the write instead of extending the Device set after component locks.
                conflict_module = None
                elsewhere = _resolve_replacement_holder(
                    incoming, serial_context, rules=serial_rules, exclude_pk=module_id
                )
                if elsewhere.kind is ResolutionKind.UNIQUE:
                    scope.require_devices([elsewhere.object.device_id])
                    if elsewhere.object.pk not in removals:
                        raise _ModuleActionRefused(REPLACE_HOLDER_CHANGED)
                # The locked module and the locked holder of the incoming serial must be the ones the preview showed.
                granted.grant.require(
                    action_target=_replace_target(
                        installed_module, matched_type, serial_context, elsewhere, removals, holder_index
                    )
                )
                if elsewhere.kind is ResolutionKind.UNIQUE:
                    conflict_module = (
                        replace_removable_holders(self)
                        .filter(pk=elsewhere.object.pk)
                        .select_for_update(of=("self",))
                        .select_related("module_type", "module_bay", "device")
                        .first()
                    )

                _require_unchanged_module_subtrees(removals)
                removed = tuple(node.pk for subtree in removals.values() for node in subtree)
                (held_here,) = held_on_devices(
                    [HolderQuery(incoming, target_device.pk, serial_context, removed)], rules=serial_rules
                )
                if refusal := replace_refusal(
                    permission_refusal="",
                    holder_other=_holder_is_other(
                        target_device, target_bay, holder_index, granted.index_map, serial_context
                    ),
                    serial=display(incoming),
                    holder=elsewhere.kind,
                    holder_removable=conflict_module is not None,
                    holder_owns_bay=conflict_module is not None
                    and subtree_owns_bay(removals[conflict_module.pk], target_bay.module_id),
                    type_usable=type_usable,
                    fit_refusal=fit_refusal,
                    # The delete cascades through both trees, so the delete scope must cover every module in them.
                    trees_deletable=all_trees_in_scope(self.restricted_queryset(Module, "delete"), removals.values()),
                    held=held_here is not None,
                ):
                    raise _ModuleActionRefused(refusal)

                # Remove the serial-conflicting module from its current location.
                if conflict_module:
                    c_model = shown.name("type", conflict_module.module_type_id)
                    conflict_device = conflict_module.device
                    # The delete scope does not include view scope, so name the place only when the viewer may see it.
                    if shown.shows("module", conflict_module.pk):
                        c_place = f"{conflict_device.name}/{shown.name('bay', conflict_module.module_bay_id)}"
                        conflict_removed_msg = f"Removed {c_model} from {c_place}."
                    else:
                        conflict_removed_msg = f"Removed {c_model} from its other location."
                    conflict_module.delete()

                # Delete the currently installed module in the target bay
                installed_module.delete()

                # Install fresh module from LibreNMS data
                adopted_components = _save_module_with_expected_component_adoption(
                    new_module,
                    expected_component_ids,
                )
                vc_adjustments = _normalize_module_interface_names_for_vc_member(
                    target_device,
                    new_module,
                    changeable_interfaces,
                    deletable_interfaces,
                )
                # In the replace's transaction: a lock conflict in the bind rolls back the replace too.
                if server_key:
                    bind_result = _bind_written_module(
                        target_device, librenms_item, new_module, server_key, changeable_interfaces, "replaced"
                    )

            if conflict_removed_msg:
                messages.info(request, conflict_removed_msg)
            messages.success(
                request,
                f"Replaced {old_type_name} with {matched_type.model} in {old_bay_name}"
                + (f" (serial: {serial})" if serial else "")
                + ".",
            )
            _report_write_notes(request, "Replaced", adopted_components, vc_adjustments, bind_result)
            _schedule_module_cache_mutation(request, page_device, server_key)
        except GrantRefused as exc:
            messages.error(request, exc.refusal.message)
        except _ModuleActionRefused as exc:
            exc.report(request)
        except _ModuleComponentAdoptionUnavailable as exc:
            messages.error(request, f"A matching {exc.component_label} is not available for module adoption.")
        except (AbortRequest, ValidationError, IntegrityError) as e:
            if classify_conflict(e):
                raise
            # It looks for a constraint name in the text; the page gets fixed text or exception_text_for.
            # nosemgrep: caught-error-text  # noqa: ERA001
            detail = _module_write_failure(e, Module, request.user)
            messages.error(request, f"Replace failed: {detail}")

        return _modules_action_response(request, page_device, server_key)


def _require_unchanged_module_subtrees(observed):
    """Refuse deletion when the claimed module identities no longer describe the removal trees."""
    if any(module_subtree_serials(root) != tree for root, tree in observed.items()):
        raise ValidationError("The modules to remove changed. Refresh Modules and try again.")


def _parse_move_ids(post):
    """Return (module, target bay, optional occupant) IDs from a move form, or None when a required one is invalid."""
    try:
        conflict_module_id = int(post.get("conflict_module_id"))
        target_bay_id = int(post.get("target_bay_id"))
    except (TypeError, ValueError):
        return None
    raw_module_id = post.get("module_id")
    try:
        module_id = int(raw_module_id) if raw_module_id else None
    except (TypeError, ValueError):
        module_id = None
    return conflict_module_id, target_bay_id, module_id


class MoveModuleView(
    LibreNMSPermissionMixin,
    NetBoxObjectPermissionMixin,
    LibreNMSAPIMixin,
    CacheMixin,
    View,
):
    """
    Move an existing module from its current location to a target bay.

    Handles the case where a module (identified by serial) has been physically
    moved from one slot to another — possibly on a different device.  Updates
    the module_bay (and device when moving cross-device) rather than deleting
    and recreating, preserving the module's history.
    """

    SYNC_SUBJECT_MODEL_LABEL = "dcim.device"
    DROP_SYNC_SUBJECT_CLAIM_WITHOUT_SERVER = True

    def _authorize_move(self, request, page_device, server_key, target_device, placement):
        """Return the posted Move grant and the serial of its row, checked against the current snapshot and policy."""
        granted = _authorize_module_grant(
            self, page_device, server_key, ACTION_MOVE_MODULE, request.POST.get("inventory_binding")
        )
        granted.grant.require(
            device_id=target_device.pk,
            ent_index=request.POST.get("ent_index", ""),
            action_target=placement.action_target,
        )
        return granted, granted.row(granted.grant.ent_index).get("entPhysicalSerialNum")

    def post(self, request, pk):  # noqa: C901
        from dcim.models import Device, Module, ModuleBay

        self.required_object_permissions = {"POST": move_permissions()}
        if error := self.require_all_permissions("POST"):
            return error

        page_device = self.restrict_object_or_404(Device, pk=pk)
        server_key = self.resolve_posted_server_key_or_none(request.POST)
        if server_key is None:
            messages.error(request, NO_LIBRENMS_SERVER_MESSAGE)
            return _modules_action_response(request, page_device)
        target_device = _resolve_destination(
            page_device, request.POST.get("selected_device_id"), self.restricted_queryset(Device)
        )
        if target_device is None:
            messages.error(request, GrantRefusal.DESTINATION.message)
            return _modules_action_response(request, page_device, server_key)

        # The rendered control is advisory; a scripted POST never reads it. The other facts are read under the locks.
        # The permission gate above refused a user without the Move permissions.
        if refusal := move_refusal(
            permission_refusal="",
            relocates=netbox_relocates_module_subtree(),
            holder_other=False,
            identity=Comparison.SAME,
            into_own_subtree=False,
            tree_movable=True,
            occupant_holds_module=False,
            occupant_deletable=True,
            relocation_held=False,
        ):
            messages.error(request, refusal)
            return _modules_action_response(request, page_device, server_key)

        if (move_ids := _parse_move_ids(request.POST)) is None:
            messages.error(request, MOVE_IDS_INVALID)
            return _modules_action_response(request, page_device, server_key)
        conflict_module_id, target_bay_id, module_id = move_ids
        # The grant signs the row whose module holds the bay, so a post without it is a stale form.
        placement = Placement(target_bay_id, None, _coerce_positive_int(request.POST.get("holder_index")))

        self.restrict_object_or_404(ModuleBay, pk=target_bay_id, device=target_device)

        occupant_removed_msg = from_device = from_bay = None
        shown = ModuleDisplay(self, bay_ids=[target_bay_id])

        movable = authorized_modules(self, "change").filter(pk=conflict_module_id)
        same_device_move = movable.filter(device=target_device).exists()
        same_device_empty_bay = same_device_move and not Module.objects.filter(module_bay_id=target_bay_id).exists()

        def move(module):
            nonlocal occupant_removed_msg, from_device, from_bay
            if (same_device_move and module.device_id != target_device.pk) or (
                same_device_empty_bay and Module.objects.filter(module_bay=target_bay).exists()
            ):
                raise _ModuleActionRefused(MOVE_STALE)
            # The grant reads the current snapshot again under the locks; the row's serial is the one the offer compared.
            granted, incoming = self._authorize_move(request, page_device, server_key, target_device, placement)
            # The offer signed the module it moves, the bay it fills, the occupant tree it deletes, the serial that it
            # compared and the policy it compared under; a post without the offer's token moves nothing.
            token = move_offer_token(module, target_bay.pk, removing, incoming, granted.policy.fingerprint)
            if request.POST.get("move_token") != str(token):
                raise _ModuleActionRefused(MOVE_STALE)
            moved_tree = module_subtree_serials(module.pk)
            # Remove whatever is currently in the target bay (if provided and different).
            # Scoped by "delete": the device and bay filters prove where the row sits, not that
            # the grant covers it, and the gate asked has_perm without an instance.
            occupant = None
            if module_id and module_id != module.pk:
                occupant = (
                    self.restricted_queryset(Module, "delete")
                    .select_for_update(of=("self",))
                    .filter(pk=module_id, device=target_device, module_bay=target_bay)
                    .first()
                )
                # The offer signed this occupant; an empty bay or another occupant is not what it showed.
                if occupant is None:
                    raise _ModuleActionRefused(MOVE_STALE)
                _require_unchanged_module_subtrees({occupant.pk: removing})
            # The destination's current rules decide whether the stored serial is still the signed LibreNMS one.
            destination = serial_rules.for_module_target(target_device)
            if refusal := move_refusal(
                permission_refusal="",
                relocates=True,
                holder_other=_holder_is_other(
                    target_device, target_bay, placement.parent_index, granted.index_map, destination
                ),
                identity=module_move_identity(incoming, module.serial, destination),
                into_own_subtree=subtree_owns_bay(moved_tree, target_bay.module_id),
                tree_movable=all_trees_in_scope(authorized_modules(self, "change"), [moved_tree]),
                occupant_holds_module=occupant is not None and tree_holds(removing, module.pk),
                occupant_deletable=occupant is None
                or all_trees_in_scope(self.restricted_queryset(Module, "delete"), [removing]),
                # Another device's rules decide the moved serials; a change of the subtree since the read refuses too.
                relocation_held=module.device_id != target_device.pk
                and relocation_conflict(
                    module,
                    target_device,
                    moving,
                    rules=serial_rules,
                    scope=scope,
                    exclude_pks=[node.pk for node in removing] if occupant is not None else (),
                ),
            ):
                raise _ModuleActionRefused(refusal)
            # The offer named this module as the one holder of the serial; a holder added since withholds it.
            holder = resolve_module(incoming, rules=serial_rules, exclude_pks=[occupant.pk] if occupant else [])
            if holder.kind is not ResolutionKind.UNIQUE or holder.object.pk != module.pk:
                raise _ModuleActionRefused(MOVE_STALE)
            if occupant is not None:
                occupant_type = shown.name("type", occupant.module_type_id)
                occupant_removed_msg = f"Removed {occupant_type} from {shown.name('bay', target_bay.pk)}."
                occupant.delete()
            from_device = module.device.name
            from_bay = shown.name("bay", module.module_bay_id)
            module.module_bay = target_bay
            module.device = target_device

        occupant_id = (
            self.restricted_queryset(Module, "delete")
            .filter(pk=module_id, device=target_device, module_bay_id=target_bay_id)
            .exclude(pk=conflict_module_id)
            .values_list("pk", flat=True)
            .first()
        )
        removing = module_subtree_serials(occupant_id)
        try:
            with atomic_with_events():
                _require_posted_module(movable)
                # A refresh since the offer changes the snapshot, so the grant refuses the Move.
                granted, _incoming = self._authorize_move(request, page_device, server_key, target_device, placement)
                serial_rules = granted.policy.serial_identity_rules
                moving = () if same_device_move else module_subtree_serials(conflict_module_id)
                scope = lock_module_write(
                    observe_module_write(
                        device_ids=[target_device.pk],
                        subtree_roots=[occupant_id] if same_device_move else [conflict_module_id, occupant_id],
                        observed_ids=[conflict_module_id] if same_device_move else [],
                    ),
                    rules=serial_rules,
                )
                target_device = scope.devices[target_device.pk]
                # Lock target bay to prevent concurrent modifications
                target_bay = (
                    self.restricted_queryset(ModuleBay)
                    .select_for_update(of=("self",))
                    .filter(pk=target_bay_id, device=target_device)
                    .first()
                )
                if not target_bay:
                    raise _ModuleActionRefused(MODULE_BAY_GONE)

                # Scoped like the primary lookup: this module's device and bay are reassigned, and
                # its pk comes straight from the POST, so an unscoped read would move a module the
                # user's grant does not cover. The module is locked before the occupant.
                try:
                    conflict_module = update_existing_row(
                        movable.select_related("module_type", "module_bay", "device"),
                        move,
                    )
                except Module.DoesNotExist:
                    raise _ModuleActionRefused(MODULE_GONE) from None
                # A change constraint can name the old place, so the saved rows must still be in scope.
                if not all_trees_in_scope(
                    authorized_modules(self, "change"), [module_subtree_serials(conflict_module.pk)]
                ):
                    raise _ModuleActionRefused(MOVE_SAVED_OUTSIDE_CHANGE_SCOPE)

            if occupant_removed_msg:
                messages.info(request, occupant_removed_msg)
            moved_msg = f"Moved {shown.name('type', conflict_module.module_type_id)}"
            if from_device != target_device.name:
                moved_msg += f" from {from_device}"
            moved_msg += f"/{from_bay} to {shown.name('bay', target_bay.pk)}."
            messages.success(request, moved_msg)
            _schedule_module_cache_mutation(request, page_device, server_key)
        except GrantRefused as exc:
            messages.error(request, exc.refusal.message)
        except _ModuleActionRefused as exc:
            exc.report(request)
        except (AbortRequest, ValidationError, IntegrityError) as e:
            if classify_conflict(e):
                raise
            # It looks for a constraint name in the text; the page gets fixed text or exception_text_for.
            # nosemgrep: caught-error-text  # noqa: ERA001
            detail = _module_write_failure(e, Module, request.user)
            messages.error(request, f"Move failed: {detail}")

        return _modules_action_response(request, page_device, server_key)


class AddBayTemplateView(
    LibreNMSPermissionMixin,
    NetBoxObjectPermissionMixin,
    LibreNMSAPIMixin,
    SyncSubjectClaimMixin,
    View,
):
    """
    Create a missing ModuleBayTemplate on a Device Type or Module Type.

    GET renders a pre-filled modal fragment that targets ``#htmx-modal-content``;
    POST creates the bay template and returns the user to the modules tab.
    """

    SYNC_SUBJECT_MODEL_LABEL = "dcim.device"
    DROP_SYNC_SUBJECT_CLAIM_WITHOUT_SERVER = True

    TARGET_KINDS = ("device_type", "module_type")

    def _resolve_target(self, target_kind, target_pk):
        """Load the DeviceType or ModuleType the new bay template will attach to."""
        from dcim.models import DeviceType, ModuleType

        if target_kind == "device_type":
            return self.restrict_object_or_404(DeviceType, pk=target_pk)
        if target_kind == "module_type":
            return self.restrict_object_or_404(ModuleType, pk=target_pk)
        return None

    @staticmethod
    def _device_manufacturer(device):
        """Return the device's Manufacturer (or None) for vendor-scoped mapping defaults."""
        device_type = getattr(device, "device_type", None)
        return getattr(device_type, "manufacturer", None) if device_type else None

    @staticmethod
    def _instantiate_template_on_existing(bay_template, target_kind, instances):
        """
        Materialize a saved ``ModuleBayTemplate`` on every existing target instance.

        NetBox auto-creates bays from templates only when a Device/Module is
        first created. A template added later is invisible to existing
        instances until manually instantiated. ``target_kind`` selects the
        scope: device-type templates are instantiated on every Device of that
        type; module-type templates are instantiated on every installed Module
        of that type. Pre-existing bays with the resolved name (under the same
        device/module scope) are skipped so re-adding a template after a
        partial manual fix is safe.

        Args:
            bay_template (ModuleBayTemplate): The saved module bay template to instantiate.
            target_kind (str): The target type, either ``device_type`` or ``module_type``.
            instances: The existing instances whose complete Device scope is locked.

        Returns:
            int: The number of module bays created on existing instances.

        """
        from dcim.models import ModuleBay

        instantiated = 0
        if target_kind == "device_type":
            for device in instances:
                bay = bay_template.instantiate(device=device)
                if ModuleBay.objects.filter(device=device, module__isnull=True, name=bay.name).exists():
                    continue
                bay.full_clean()
                bay.save()
                instantiated += 1
        elif target_kind == "module_type":
            for module in instances:
                bay = bay_template.instantiate(device=module.device, module=module)
                if ModuleBay.objects.filter(device=module.device, module=module, name=bay.name).exists():
                    continue
                bay.full_clean()
                bay.save()
                instantiated += 1
        return instantiated

    @staticmethod
    def _derive_mapping_pattern(librenms_name, netbox_name):
        r"""
        Derive a regex ``ModuleBayMapping`` rule from two example names.

        Both names are tokenised into alternating literal and digit-run
        segments. Each *distinct* digit value on the LibreNMS side becomes
        a numbered capture group; subsequent occurrences of the same value
        emit back-references, so ``"0/FT0"`` produces ``r"^(\\d+)/FT\\1$"``
        — matching only when both fan-tray digits agree. The NetBox
        replacement preserves the operator-chosen literals verbatim and
        back-references the LibreNMS group whose value matches each digit
        run on the NetBox side.

        Returns ``None`` when:
          * either name is empty,
          * the LibreNMS name has no digit run at all,
          * the NetBox name contains a digit value that does not appear in
            the LibreNMS name (we'd be inventing a value we can't extract),
          * the resulting pattern fails to compile or does not round-trip
            (``compile.fullmatch`` + ``compile.sub`` must reproduce the
            exact NetBox name).

        Examples::

            ('Sfm 1', 'SFM 1')        -> r'^Sfm (\\d+)$'      → r'SFM \\1'
            ('0/FT0', 'Fan Tray 0')   -> r'^(\\d+)/FT\\1$'    → r'Fan Tray \\1'
            ('TenGigE0/0/0/0', same)  -> r'^TenGigE(\\d+)/\\1/\\1/\\1$'
                                       → r'TenGigE\\1/\\1/\\1/\\1'
            ('0/FT0', 'Fan Tray 1')   -> None  (libre has no '1')
            ('Slot A', 'Slot A')      -> None  (no digit run)
        """
        if not librenms_name or not netbox_name:
            return None
        token_re = re.compile(r"(\d+|\D+)")
        libre_tokens = token_re.findall(librenms_name)
        nb_tokens = token_re.findall(netbox_name)

        digit_groups = {}
        pattern_parts = ["^"]
        for tok in libre_tokens:
            if tok.isdigit():
                if tok in digit_groups:
                    pattern_parts.append(rf"\{digit_groups[tok]}")
                else:
                    idx = len(digit_groups) + 1
                    digit_groups[tok] = idx
                    pattern_parts.append(r"(\d+)")
            else:
                pattern_parts.append(re.escape(tok))
        pattern_parts.append("$")
        if not digit_groups:
            return None

        replacement_parts = []
        for tok in nb_tokens:
            if tok.isdigit():
                if tok not in digit_groups:
                    return None
                replacement_parts.append(rf"\{digit_groups[tok]}")
            else:
                replacement_parts.append(tok.replace("\\", r"\\"))

        librenms_pattern = "".join(pattern_parts)
        netbox_replacement = "".join(replacement_parts)
        # The pattern is derived from two bay names, not stored, so a failure only means no suggestion.
        # nosemgrep: regex-error-must-raise
        try:
            compiled = re.compile(librenms_pattern)
        except REGEX_COMPILE_ERRORS:
            return None
        if not compiled.fullmatch(librenms_name):
            return None
        # The replacement is derived from two bay names, not stored, so a failure only means no suggestion.
        # nosemgrep: regex-error-must-raise
        try:
            if compiled.sub(netbox_replacement, librenms_name) != netbox_name:
                return None
        except re.error:
            return None
        return {
            "kind": "regex",
            "librenms_pattern": librenms_pattern,
            "netbox_replacement": netbox_replacement,
            "digit_count": len(digit_groups),
        }

    @staticmethod
    def _existing_regex_mapping_covers(librenms_name, librenms_class, manufacturer):
        """
        Return whether an existing regex ModuleBayMapping already matches the requested scope.

        The function checks ``librenms_name`` for the given manufacturer or global scope.
        It iterates regex rows in Python. The row count is small (one per
        bay-family), so this is cheap, and Postgres cannot compare its
        re-flavoured patterns server-side anyway.

        Args:
            librenms_name (str): The LibreNMS bay name to match.
            librenms_class (str): The LibreNMS inventory class to match.
            manufacturer (Manufacturer | None): The optional manufacturer scope.

        Returns:
            bool: Whether an existing regular expression mapping covers the name and scope.

        """
        from netbox_librenms_plugin.models import ModuleBayMapping

        if not librenms_name:
            return False
        qs = ModuleBayMapping.objects.filter(
            librenms_class=librenms_class or "",
            is_regex=True,
        )
        if manufacturer is not None:
            qs = qs.filter(models.Q(manufacturer=manufacturer) | models.Q(manufacturer__isnull=True))
        else:
            qs = qs.filter(manufacturer__isnull=True)
        # A blank regex row has no pattern, as the bay lookup holds.
        return any(
            mapping._compiled_pattern is not None and mapping._compiled_pattern.fullmatch(librenms_name)
            for mapping in qs
        )

    @staticmethod
    def _existing_bay_mapping(librenms_name, librenms_class, manufacturer):
        """
        Return whether a ModuleBayMapping already covers the requested name, class, and scope.

        The scope is the given manufacturer (vendor-scoped) or global (manufacturer is null).
        This function checks only exact mappings. It intentionally ignores regex mappings
        because the per-row suggestion is for one specific name and we do not
        want to second-guess broader patterns the operator already wrote.

        Args:
            librenms_name (str): The LibreNMS bay name to match.
            librenms_class (str): The LibreNMS inventory class to match.
            manufacturer (Manufacturer | None): The optional manufacturer scope.

        Returns:
            bool: Whether an existing exact mapping covers the name, class, and scope.

        """
        from netbox_librenms_plugin.models import ModuleBayMapping

        if not librenms_name:
            return False
        qs = ModuleBayMapping.objects.filter(
            librenms_name=librenms_name,
            librenms_class=librenms_class or "",
            is_regex=False,
        )
        if manufacturer is not None:
            qs = qs.filter(models.Q(manufacturer=manufacturer) | models.Q(manufacturer__isnull=True))
        else:
            qs = qs.filter(manufacturer__isnull=True)
        return qs.exists()

    def _map_existing_bay(self, request, pk):
        """Reuse the mapping proposal with a visible, empty bay on this device."""
        from dcim.models import Device, ModuleBay

        from netbox_librenms_plugin.models import ModuleBayMapping

        self.required_object_permissions = {
            request.method: [("view", Device), ("view", ModuleBay), ("add", ModuleBayMapping)]
        }
        if error := self.require_all_permissions(request.method):
            return error
        device = self.restrict_object_or_404(Device, pk=pk)
        # A name that another bay of the device carries, a module's bay too, would leave the row ambiguous.
        name_counts = Counter(ModuleBay.objects.filter(device=device).values_list("name", flat=True))
        available_bay_names = sorted(
            name
            for name in set(
                ModuleBay.objects.restrict(request.user, "view")
                .filter(device=device, module__isnull=True, installed_module__isnull=True)
                .values_list("name", flat=True)
            )
            if name_counts[name] == 1
        )
        inputs = request.POST if request.method == "POST" else request.GET
        librenms_name = inputs.get("librenms_name", "").strip()
        librenms_class = inputs.get("librenms_class", "").strip()
        if not librenms_name:
            return HttpResponse("LibreNMS inventory name is required.", status=400)
        manufacturer = self._device_manufacturer(device)
        if request.method == "POST":
            name = inputs.get("name", "")
            if name not in available_bay_names:
                return HttpResponse("Select a visible, empty bay on this device.", status=400)
            mapping_kind = inputs.get("mapping_kind", "exact")
            if mapping_kind not in ("exact", "regex"):
                return HttpResponse("Invalid mapping kind.", status=400)
            pattern = self._derive_mapping_pattern(librenms_name, name) if mapping_kind == "regex" else None
            if mapping_kind == "regex" and pattern is None:
                return HttpResponse("These names do not support the proposed regex mapping.", status=400)
            server_key = self.resolve_posted_server_key_or_none(request.POST)
            mapping = ModuleBayMapping(
                librenms_name=pattern["librenms_pattern"] if pattern else librenms_name,
                librenms_class=librenms_class,
                netbox_bay_name=pattern["netbox_replacement"] if pattern else name,
                is_regex=pattern is not None,
                manufacturer=manufacturer,
            )
            try:
                with atomic_with_events():
                    mapping.full_clean()
                    mapping.save()
            except (ValidationError, IntegrityError) as exc:
                # It looks for a constraint name in the text; the page gets fixed text or exception_text_for.
                # nosemgrep: caught-error-text  # noqa: ERA001
                detail = _module_write_failure(exc, ModuleBayMapping, request.user)
                messages.error(request, f"Failed to add bay mapping: {detail}")
            else:
                messages.success(request, f"Added bay mapping for '{librenms_name}' to '{name}'.")
                if server_key:
                    _schedule_module_cache_mutation(request, device, server_key)
            return _modules_action_response(request, device, server_key)

        # Step one picks the bay; step two settles the mapping kind for THAT bay. The kind used
        # to be derived from the alphabetically first offered bay, so an unrelated bay decided
        # it for every other one: on an MX304 "LCMIC1" derives nothing from "Routing Engine 0",
        # which forced the exact default onto the whole Routing Engine family.
        # Not stripped: the POST matches the submitted name against the stored bay names as-is,
        # so a bay stored with surrounding whitespace must survive step two unchanged.
        chosen_name = inputs.get("name", "")
        # A bay filled since the modal opened is no longer offered, so return a fresh chooser
        # rather than reviewing a mapping onto a bay that can no longer be saved.
        on_kind_step = inputs.get("step") == "kind" and chosen_name in available_bay_names
        mapping_pattern = self._derive_mapping_pattern(librenms_name, chosen_name) if on_kind_step else None
        return render(
            request,
            "netbox_librenms_plugin/htmx/add_bay_template_modal.html",
            {
                "device_pk": pk,
                "mapping_only": True,
                "mapping_step": "kind" if on_kind_step else "bay",
                "chosen_name": chosen_name if on_kind_step else "",
                # A single offered bay is not a guess, so preselect it. With several, the
                # operator picks: choosing for them is what proposed an unrelated bay before.
                "preselected_name": available_bay_names[0] if len(available_bay_names) == 1 else "",
                "available_bay_names": available_bay_names,
                "librenms_name": librenms_name,
                "librenms_class": librenms_class,
                "manufacturer_label": str(manufacturer) if manufacturer else "",
                "offer_mapping_checkbox": bool(available_bay_names),
                "mapping_pattern": mapping_pattern,
                "mapping_default_kind": "regex" if mapping_pattern else "exact",
                "server_key": request.GET.get("server_key", ""),
            },
        )

    def get(self, request, pk):
        if request.GET.get("mode") == "map_existing":
            return self._map_existing_bay(request, pk)

        from dcim.models import Device, DeviceType, ModuleBay, ModuleBayTemplate, ModuleType

        target_kind = request.GET.get("target_kind", "")
        if target_kind not in self.TARGET_KINDS:
            return HttpResponse("Invalid target_kind.", status=400)
        target_model = DeviceType if target_kind == "device_type" else ModuleType

        # Read-only modal render — only require plugin view permission and
        # NetBox add-permission on ModuleBayTemplate so users without it never
        # see a form they cannot submit. POST also instantiates live ModuleBay
        # rows via _instantiate_template_on_existing(), so require add_modulebay
        # here too to keep the GET/POST permission contract aligned.
        self.required_object_permissions = {
            "GET": [
                ("view", Device),
                ("view", target_model),
                ("add", ModuleBayTemplate),
                ("add", ModuleBay),
            ]
        }
        if error := self.require_all_permissions("GET"):
            return error

        device = self.restrict_object_or_404(Device, pk=pk)

        try:
            target_pk = int(request.GET.get("target_pk", ""))
        except (TypeError, ValueError):
            return HttpResponse("Missing or invalid target_pk.", status=400)
        target = self._resolve_target(target_kind, target_pk)

        librenms_name = request.GET.get("librenms_name", "")
        librenms_class = request.GET.get("librenms_class", "")
        suggested_name = request.GET.get("suggested_name", "")
        manufacturer = self._device_manufacturer(device)
        mapping_exists = self._existing_bay_mapping(
            librenms_name, librenms_class, manufacturer
        ) or self._existing_regex_mapping_covers(librenms_name, librenms_class, manufacturer)
        # Offer the auto-mapping option only when we have a LibreNMS name to
        # map *from* and there's no existing mapping covering it.  Permission
        # to add the mapping itself is also required — users without it would
        # only see the checkbox return a permission error on POST.

        can_add_mapping = request.user.has_perm("netbox_librenms_plugin.add_modulebaymapping")
        offer_mapping_checkbox = bool(librenms_name) and not mapping_exists and can_add_mapping
        # Pattern preview against the *current* suggested NetBox name. The
        # template re-runs this on every keystroke client-side; the
        # server-side derivation is for the initial render + POST-time check.
        mapping_pattern = (
            self._derive_mapping_pattern(librenms_name, suggested_name) if offer_mapping_checkbox else None
        )

        context = {
            "device_pk": pk,
            "target_kind": target_kind,
            "target_pk": target_pk,
            "target_label": str(target),
            "suggested_name": suggested_name,
            "suggested_position": request.GET.get("suggested_position", ""),
            "suggested_label": request.GET.get("suggested_label", ""),
            "librenms_name": librenms_name,
            "librenms_class": librenms_class,
            "manufacturer_label": str(manufacturer) if manufacturer else "",
            "offer_mapping_checkbox": offer_mapping_checkbox,
            "mapping_exists": mapping_exists,
            "mapping_pattern": mapping_pattern,
            "mapping_default_kind": "regex" if mapping_pattern else "exact",
            "server_key": request.GET.get("server_key", ""),
        }
        return render(request, "netbox_librenms_plugin/htmx/add_bay_template_modal.html", context)

    def post(self, request, pk):  # noqa: C901
        if request.POST.get("mode") == "map_existing":
            return self._map_existing_bay(request, pk)

        from dcim.models import Device, DeviceType, ModuleBay, ModuleBayTemplate, ModuleType

        from netbox_librenms_plugin.models import ModuleBayMapping

        target_kind = request.POST.get("target_kind", "")
        if target_kind not in self.TARGET_KINDS:
            # The modal echoes target_kind from its GET render, so a bad value is a tampered request: refuse it like get().
            return HttpResponse("Invalid target_kind.", status=400)
        target_model = DeviceType if target_kind == "device_type" else ModuleType

        # POST creates the template AND instantiates live ModuleBay rows on
        # existing devices/modules via _instantiate_template_on_existing(), so
        # gate on add_modulebay in addition to add_modulebaytemplate.
        self.required_object_permissions = {
            "POST": [
                ("view", Device),
                ("view", target_model),
                ("add", ModuleBayTemplate),
                ("add", ModuleBay),
            ]
        }
        if error := self.require_all_permissions("POST"):
            return error

        device = self.restrict_object_or_404(Device, pk=pk)
        server_key = self.resolve_posted_server_key_or_none(request.POST)

        try:
            target_pk = int(request.POST.get("target_pk", ""))
        except (TypeError, ValueError):
            messages.error(request, "Missing or invalid target_pk for bay template.")
            return _modules_action_response(request, device, server_key)

        name = (request.POST.get("name") or "").strip()
        if not name:
            messages.error(request, "Bay template name is required.")
            return _modules_action_response(request, device, server_key)
        position = (request.POST.get("position") or "").strip()
        label = (request.POST.get("label") or "").strip()
        description = (request.POST.get("description") or "").strip()

        # Optional auto-mapping inputs (echoed from the GET-rendered modal).
        librenms_name = (request.POST.get("librenms_name") or "").strip()
        librenms_class = (request.POST.get("librenms_class") or "").strip()
        also_create_mapping = request.POST.get("also_create_mapping") == "1"
        mapping_kind = request.POST.get("mapping_kind", "exact")
        if mapping_kind not in ("exact", "regex"):
            mapping_kind = "exact"

        target = self._resolve_target(target_kind, target_pk)
        kwargs = {
            "name": name,
            "position": position,
            "label": label,
            "description": description,
        }
        if target_kind == "device_type":
            kwargs["device_type"] = target
        else:
            kwargs["module_type"] = target

        # Only add a mapping when the user actually picked a different
        # NetBox bay name — if the names match, no mapping is needed.
        will_add_mapping = (
            also_create_mapping
            and librenms_name
            and librenms_name != name
            and request.user.has_perm("netbox_librenms_plugin.add_modulebaymapping")
        )
        manufacturer = self._device_manufacturer(device) if will_add_mapping else None
        # Resolve regex pattern + replacement when the user opted in.
        mapping_libre_value = librenms_name
        mapping_netbox_value = name
        mapping_is_regex = False
        if will_add_mapping and mapping_kind == "regex":
            pattern = self._derive_mapping_pattern(librenms_name, name)
            if pattern is None:
                # Server-side rule didn't fire — fall back to exact rather than
                # writing an unverified regex from client input.
                mapping_kind = "exact"
            else:
                mapping_libre_value = pattern["librenms_pattern"]
                mapping_netbox_value = pattern["netbox_replacement"]
                mapping_is_regex = True
        if will_add_mapping:
            if mapping_is_regex:
                race = self._existing_regex_mapping_covers(librenms_name, librenms_class, manufacturer)
            else:
                race = self._existing_bay_mapping(librenms_name, librenms_class, manufacturer)
            if race:
                # Race: a mapping was added between modal render and submit.
                will_add_mapping = False

        try:
            mapping_created = False
            instantiated_count = 0
            with atomic_with_events():
                from dcim.models import Module

                if target_kind == "device_type":
                    instances = list(Device.objects.filter(device_type=target).order_by("pk"))
                    observation = observe_module_write(device_ids=[instance.pk for instance in instances])
                else:
                    instances = list(Module.objects.filter(module_type=target).order_by("pk"))
                    observation = observe_module_write(observed_ids=[instance.pk for instance in instances])
                scope = lock_module_write(observation)
                scope = scope.lock_template_type(target_kind, target.pk)
                if target_kind == "device_type":
                    current = list(Device.objects.filter(device_type=target).order_by("pk"))
                else:
                    current = list(Module.objects.filter(module_type=target).select_related("device").order_by("pk"))
                if [instance.pk for instance in current] != [instance.pk for instance in instances]:
                    raise ValidationError("The bay template instances changed. Refresh Modules and try again.")
                scope.require_devices(
                    [instance.pk if target_kind == "device_type" else instance.device_id for instance in current]
                )
                bay_template = ModuleBayTemplate(**kwargs)
                bay_template.full_clean()
                bay_template.save()
                # Query after save: a non-participating writer may have committed a new instance.
                if target_kind == "device_type":
                    current = list(Device.objects.filter(device_type=target).order_by("pk"))
                else:
                    current = list(Module.objects.filter(module_type=target).select_related("device").order_by("pk"))
                scope.require_devices(
                    [instance.pk if target_kind == "device_type" else instance.device_id for instance in current]
                )
                scope.validate()
                if [instance.pk for instance in current] != [instance.pk for instance in instances]:
                    raise ValidationError("The bay template instances changed. Refresh Modules and try again.")
                instantiated_count = self._instantiate_template_on_existing(bay_template, target_kind, current)
                if will_add_mapping:
                    mapping = ModuleBayMapping(
                        librenms_name=mapping_libre_value,
                        librenms_class=librenms_class,
                        netbox_bay_name=mapping_netbox_value,
                        is_regex=mapping_is_regex,
                        manufacturer=manufacturer,
                    )
                    mapping.full_clean()
                    mapping.save()
                    mapping_created = True
            instantiate_note = ""
            if instantiated_count:
                noun = "device" if target_kind == "device_type" else "module"
                plural = "" if instantiated_count == 1 else "s"
                instantiate_note = f" Bay added to {instantiated_count} existing {noun}{plural}."
            if mapping_created:
                vendor_note = f" (scoped to {manufacturer})" if manufacturer else " (global)"
                kind_note = "regex " if mapping_is_regex else ""
                messages.success(
                    request,
                    f"Added bay template '{name}' to {target} and {kind_note}ModuleBayMapping "
                    f"'{mapping_libre_value}' → '{mapping_netbox_value}'{vendor_note}.{instantiate_note}",
                )
            else:
                messages.success(request, f"Added bay template '{name}' to {target}.{instantiate_note}")
            if server_key:
                _schedule_module_cache_mutation(request, device, server_key)
        except (ValidationError, IntegrityError) as e:
            if classify_conflict(e):
                raise
            # It looks for a constraint name in the text; the page gets fixed text or exception_text_for.
            # nosemgrep: caught-error-text  # noqa: ERA001
            detail = _module_write_failure(e, ModuleBayTemplate, request.user)
            messages.error(request, f"Failed to add bay template: {detail}")

        return _modules_action_response(request, device, server_key)


@dataclass(frozen=True)
class _BuiltInPlan:
    """What "Mark built-in" writes: maybe the model as the part number of one device type, and the rule."""

    target: object
    # The target's device type as the policy loaded it.
    device_type: object
    manufacturer_id: int
    model: str
    records_part_number: bool
    rule: object
    ent_index: int

    def still_holds(self, device_type) -> bool:
        """Return whether the locked *device_type* is still in the state the plan was made for."""
        if device_type.manufacturer_id != self.manufacturer_id:
            return False
        if self.records_part_number:
            return not (device_type.part_number or "").strip()
        held = {(name or "").strip().casefold() for name in (device_type.model, device_type.part_number)}
        return self.model.casefold() in held


class _MarkBuiltInOutOfScope(Exception):
    """Roll back a mark whose saved rows leave the caller's permission scope."""


class MarkBuiltInView(LibreNMSPermissionMixin, NetBoxObjectPermissionMixin, LibreNMSAPIMixin, CacheMixin, View):
    """
    Mark a chassis-level unit as built into its device type.

    GET renders the confirm modal. POST records the unit's model as the part number of the target device type
    when the device type does not hold it yet, and makes sure that an enabled, unfiltered
    ``model_matches_device_type`` transparent rule covers the device type's manufacturer. The candidate test is
    ``built_in_candidate``.
    """

    def _permissions(self, plan=None):
        """Return the object permissions of the action: each write of the plan adds its own."""
        from dcim.models import Device, DeviceType

        from netbox_librenms_plugin.models import InventoryIgnoreRule

        required = [("view", Device)]
        if plan is not None:
            if plan.records_part_number:
                required.append(("change", DeviceType))
            required.append(("change" if plan.rule else "add", InventoryIgnoreRule))
        return required

    def _plan(self, page_device, server_key, data, *, write):
        """
        Return the plan of a granted row, or raise GrantRefused or _ModuleActionRefused.

        The grant binds the snapshot and the policy, which holds every rule and the model and part number of each
        device type, so the candidate test below sees what the table saw. The bay is matched again.
        """
        from dcim.models import Device

        target = _resolve_destination(page_device, data.get("selected_device_id"), self.restricted_queryset(Device))
        if target is None:
            raise GrantRefused(GrantRefusal.DESTINATION)
        if write:
            # One writer per manufacturer at a time, so two marks cannot both create the rule.
            acquire_advisory_transaction_lock(
                f"netbox-librenms-plugin:built-in-rule:{target.device_type.manufacturer_id}"
            )
        granted = _authorize_module_grant(
            self, page_device, server_key, ACTION_MARK_BUILT_IN, data.get("inventory_binding")
        )
        grant = granted.grant.require(device_id=target.pk, ent_index=data.get("ent_index", ""))
        member = granted.policy.member(target.pk)
        device_type = member.device_type
        grant.require(action_target={"device_type_id": device_type.pk})
        item = granted.row(grant.ent_index)
        ancestry = InstallBranchView._ancestry_maps(granted, {member.pk})[member.pk]
        has_bay = self._matches_a_bay(member, item, granted.parents, granted.parents.keys() - ancestry.keys())
        identity = DeviceIdentity.of(
            member,
            granted.policy.device_serial_context(member),
            granted.policy.serial_identity_rules.for_module_target(member),
        )
        candidate = built_in_candidate(item, granted.parents, identity, has_bay=has_bay)
        if candidate is None:
            raise GrantRefused(GrantRefusal.STALE)
        if candidate.records_part_number and (device_type.part_number or "").strip():
            name = ModuleDisplay(self, device_type_ids=[device_type.pk]).name("device_type", device_type.pk)
            raise _ModuleActionRefused(f"Device type {name} already has a part number. Add an Inventory Rule instead.")
        return _BuiltInPlan(
            target=target,
            device_type=device_type,
            manufacturer_id=device_type.manufacturer_id,
            model=candidate.model,
            records_part_number=candidate.records_part_number,
            rule=reusable_built_in_rule(granted.policy.rules_for(device_type.manufacturer)),
            ent_index=grant.ent_index,
        )

    @staticmethod
    def _matches_a_bay(device, item, index_map, foreign_indices):
        """
        Return whether *item* matches a bay of *device* now, with the table's bay decision on the table's scope.

        The policy fingerprint signs the bay mappings but not the module bays, and a new bay keeps the cached
        snapshot, so the bay that the table found is decided again here.
        """
        from dcim.models import ModuleBay

        from netbox_librenms_plugin.utils import (
            load_bay_mappings,
            module_type_lookup_candidates,
            preload_normalization_rules,
            resolve_module_type,
        )

        manufacturer = device.device_type.manufacturer
        matched_type = resolve_module_type(
            _normalize_librenms_text(item.get("entPhysicalModelName")),
            get_module_types_indexed(),
            manufacturer=manufacturer,
            norm_rules=preload_normalization_rules("module_type", manufacturer=manufacturer),
            fallback_names=module_type_lookup_candidates(item),
        )
        exact_mappings, regex_mappings = load_bay_mappings()
        bays = prefetch_module_bay_types(
            ModuleBay.objects.filter(device=device).select_related("installed_module__module_type")
        )
        decision = BaseModuleTableView.decide_bay(
            item,
            index_map,
            BaseModuleTableView._all_bays_scope(*BaseModuleTableView._partition_bays(bays)),
            exact_mappings=exact_mappings,
            regex_mappings=regex_mappings,
            manufacturer=manufacturer,
            norm_rules_bay=preload_normalization_rules("module_bay", manufacturer=manufacturer),
            foreign_indices=foreign_indices,
            accepted_bay_types=module_type_bay_type_ids(matched_type, load_module_type_bay_types()),
        )
        # An ambiguous bay places no install, but it names a bay, as the table counts it.
        return decision.bay is not None or decision.ambiguous

    def get(self, request, pk):
        from dcim.models import Device

        from netbox_librenms_plugin.models import InventoryIgnoreRule

        self.required_object_permissions = {"GET": self._permissions()}
        if error := self.require_all_permissions("GET"):
            return error
        page_device = self.restrict_object_or_404(Device, pk=pk)
        server_key = self.resolve_posted_server_key_or_none(request.GET)
        if server_key is None:
            return HttpResponse(NO_LIBRENMS_SERVER_MESSAGE, status=400)
        try:
            plan = self._plan(page_device, server_key, request.GET, write=False)
        except GrantRefused as exc:
            return HttpResponse(exc.refusal.message, status=400)
        except _ModuleActionRefused as exc:
            return HttpResponse(escape(exc.message), status=400)
        self.required_object_permissions = {"GET": self._permissions(plan)}
        if error := self.require_object_permissions("GET"):
            return error
        # The write locks the reused rule through the change scope, so the modal shows only a rule in that scope.
        rules = self.restricted_queryset(InventoryIgnoreRule, "change")
        if plan.rule is not None and not rules.filter(pk=plan.rule.pk).exists():
            return HttpResponse("The rule that covers this device type is outside your permission scope.", status=403)
        # The dialog can open without a grant on the device type, when the mark leaves it unchanged.
        shown = ModuleDisplay(self, device_type_ids=[plan.device_type.pk])
        return render(
            request,
            "netbox_librenms_plugin/htmx/mark_built_in_modal.html",
            {
                "device_pk": page_device.pk,
                "device_type_name": shown.name("device_type", plan.device_type.pk),
                "device_type_url": shown.url("device_type", plan.device_type.pk),
                "manufacturer": plan.device_type.manufacturer,
                "model": plan.model,
                "records_part_number": plan.records_part_number,
                "rule": plan.rule,
                "server_key": server_key,
                "selected_device_id": plan.target.pk,
                "ent_index": plan.ent_index,
                "inventory_binding": request.GET.get("inventory_binding", ""),
            },
        )

    def _write(self, plan):
        """Lock the target and its device type, write the plan in the caller's transaction, and return the rule."""
        from dcim.models import Device, DeviceType

        from netbox_librenms_plugin.models import BUILT_IN_UNITS_RULE, InventoryIgnoreRule

        # A device type reassignment locks only the device row, so lock it first and check it still has the type.
        target = self.relock_scoped_row(Device, pk=plan.target.pk)
        if target is None or target.device_type_id != plan.device_type.pk:
            raise GrantRefused(GrantRefusal.STALE)
        # The device type comes from the target device, which the request resolved through its scope.
        locked = self.relock_scoped_row(DeviceType, pk=plan.device_type.pk)
        if locked is None or not plan.still_holds(locked):
            raise GrantRefused(GrantRefusal.STALE)
        if plan.records_part_number:

            def apply(row):
                row.part_number = plan.model

            update_existing_row(self.restricted_queryset(DeviceType, "change").filter(pk=locked.pk), apply)
            # A constrained grant decides on the saved row; a denial rolls the whole mark back.
            if not saved_in_scope(locked, self.request.user, "change"):
                raise _MarkBuiltInOutOfScope
        if plan.rule is not None:
            # A rule edit after the policy read must not leave a mark that no rule covers.
            rule = (
                self.restricted_queryset(InventoryIgnoreRule, "change")
                .select_for_update(of=("self",))
                .filter(pk=plan.rule.pk)
                .first()
            )
            if rule is None:
                raise _MarkBuiltInOutOfScope
            if not rule.hides_built_in_units or rule.manufacturer_id not in {None, plan.manufacturer_id}:
                raise GrantRefused(GrantRefusal.STALE)
            return rule
        rule = InventoryIgnoreRule(**BUILT_IN_UNITS_RULE, manufacturer_id=plan.manufacturer_id)
        try:
            rule.full_clean()
        except ValidationError as exc:
            detail = exception_text_for(exc, InventoryIgnoreRule, self.request.user)
            raise _ModuleActionRefused(f"Failed to mark the unit built-in: {detail}") from exc
        rule.save()
        if not saved_in_scope(rule, self.request.user, "add"):
            raise _MarkBuiltInOutOfScope
        return rule

    def post(self, request, pk):
        from dcim.models import Device, DeviceType

        self.required_object_permissions = {"POST": self._permissions()}
        if error := self.require_all_permissions("POST"):
            return error
        page_device = self.restrict_object_or_404(Device, pk=pk)
        server_key = self.resolve_posted_server_key_or_none(request.POST)
        if server_key is None:
            messages.error(request, NO_LIBRENMS_SERVER_MESSAGE)
            return _modules_action_response(request, page_device)

        try:
            with atomic_with_events():
                plan = self._plan(page_device, server_key, request.POST, write=True)
                self.required_object_permissions = {"POST": self._permissions(plan)}
                if error := self.require_object_permissions("POST"):
                    return error
                rule = self._write(plan)
        except GrantRefused as exc:
            messages.error(request, exc.refusal.message)
        except _ModuleActionRefused as exc:
            exc.report(request)
        except (_MarkBuiltInOutOfScope, DeviceType.DoesNotExist):
            messages.error(request, "Nothing was changed: the result is outside your permission scope.")
        except (ValidationError, IntegrityError) as exc:
            if classify_conflict(exc):
                raise
            messages.error(
                request, f"Failed to mark the unit built-in: {exception_text_for(exc, DeviceType, request.user)}"
            )
        else:
            recorded = (
                f"Recorded {plan.model} as the part number of the device type. " if plan.records_part_number else ""
            )
            messages.success(request, f"{recorded}The rule '{rule.name}' hides the built-in units of {plan.model}.")
            _schedule_module_cache_mutation(request, page_device, server_key)
        return _modules_action_response(request, page_device, server_key)
