import dataclasses
import re
from collections import Counter
from dataclasses import asdict
from functools import cached_property

from dcim.models import Device
from django.conf import settings as django_settings
from django.contrib import messages
from django.shortcuts import redirect, render
from django.urls import reverse
from netbox.views import generic

from netbox_librenms_plugin.forms import AddToLIbreSNMPV1V2, AddToLIbreSNMPV3
from netbox_librenms_plugin.identity_rule import checked_host_row, checked_oob_row, discovery_for
from netbox_librenms_plugin.import_utils.disclosure import visible_pks
from netbox_librenms_plugin.import_utils.virtual_chassis import (
    VCNumberingError,
    extract_vc_members,
    stack_rows_refusal,
)
from netbox_librenms_plugin.librenms_api import LibreNMSLookupError, stored_librenms_id
from netbox_librenms_plugin.librenms_ids import coerce_librenms_id
from netbox_librenms_plugin.platform_versions import (
    PlatformFacts,
    assess_platform,
    members_to_change,
    platform_version_tracking_enabled,
    reason_text,
    target_label,
)
from netbox_librenms_plugin.models import RuleConfigurationError
from netbox_librenms_plugin.serial_identity import (
    Comparison,
    RETYPE_HELD,
    MemberSerials,
    ResolutionKind,
    SerialContext,
    SerialRules,
    compare,
    display,
    is_identity,
    is_serial_value,
    keeps_stored_serial,
    resolve_device,
    retype_held,
    stored_form_differs,
    stored_form_refusal,
)
from netbox_librenms_plugin.server_mappings import mapped_device_servers, read_mapping
from netbox_librenms_plugin.server_selection import (
    ServerSelectionState,
    build_server_mappings,
    mapping_owner,
    resolve_object_server,
)
from netbox_librenms_plugin.sync_cache import (
    TAB_SPECS,
    SyncCacheConsistency,
    SyncTab,
    sync_cache_browser_contract,
)
from netbox_librenms_plugin.sync_query import SyncQuery
from netbox_librenms_plugin.utils import (
    get_interface_name_field,
    get_user_pref,
    match_librenms_hardware_to_device_type,
    resolve_naming_preferences,
    save_user_pref,
)
from netbox_librenms_plugin.views.mixins import LibreNMSAPIMixin, LibreNMSPermissionMixin, NetBoxObjectPermissionMixin
from netbox_librenms_plugin.views.sync.device_fields import (
    DEVICE_TYPE_ALREADY_MATCHES,
    NAME_ALREADY_MATCHES,
    SERIAL_ALREADY_MATCHES,
    chassis_member_refusal,
    device_field_permissions,
    device_name_sync,
    device_serial_sync,
    device_type_refusal,
    field_permission_refusal,
    field_sync_device,
    vc_serials_permissions,
    vc_serials_refusal,
)

# Remembering the tab is what makes the page usable across a detour into NetBox proper:
# an operator who leaves to fix a bay mapping comes back to the tab they were working in.
SYNC_TAB_PREFERENCE = "plugins.netbox_librenms_plugin.sync_tab"

INTERFACE_NAME_SELECTOR_TABS = ("interfaces", "cables", "ipaddresses")

# Why Convert ID is disabled when several devices hold the serial; it names none of them.
LEGACY_ID_SERIAL_SHARED = (
    "More than one NetBox device holds this serial. Resolve the duplicate serial to convert the ID."
)


class BaseLibreNMSSyncView(
    LibreNMSPermissionMixin, LibreNMSAPIMixin, NetBoxObjectPermissionMixin, generic.ObjectListView
):
    """Base view for LibreNMS sync information."""

    queryset = None  # Will be set in subclasses
    model = None  # Will be set in subclasses
    tab = None  # Will be set in subclasses
    template_name = "netbox_librenms_plugin/librenms_sync_base.html"
    # Render server key resolved in get(); read by get_context_data for the migrated-mode banner.
    # None until get() runs (e.g. a direct get_context_data() call), then active_server_key is used.
    _scoped_render_server_key = None
    # The checked LibreNMS row of the lookup device, read once per page; None when get() read no row.
    _host_row = None
    # The checked LibreNMS row of the controller that the lookup device stores, or None as above.
    _oob_row = None

    @cached_property
    def serial_rules(self):
        """Return the serial rules of this request, read once."""
        return SerialRules.load()

    def _serial_context(self, obj) -> SerialContext:
        """Return the serial context of *obj*, a VM has the global one; a broken rule gives an Unavailable context."""
        try:
            if obj._meta.model_name != "device":
                return self.serial_rules.for_device_type(None)
            return self.serial_rules.for_device(obj)
        except RuleConfigurationError as exc:
            # Only the serial decisions stop; the reason names the rule only to a viewer of the rule.
            return SerialContext(None, (), unavailable=exc.shown_to(self.request.user).public_message)

    def _serial_matches(self, obj, incoming) -> bool:
        """Return whether the stored serial of *obj* names the hardware that LibreNMS reports."""
        if obj is None:
            return False
        return compare(obj.serial, incoming, self._serial_context(obj)) is Comparison.SAME

    def _legacy_id_serial_check(self, device, incoming) -> tuple[bool, str]:
        """Return whether the legacy ID conversion may run (*device* holds the serial alone), and a reason to show."""
        # A list or an object is no serial, and the resolver can not look it up.
        if not is_serial_value(incoming):
            return False, ""
        if unavailable := self._serial_context(device).unavailable:
            return False, unavailable
        try:
            holders = resolve_device(incoming, rules=self.serial_rules)
        except RuleConfigurationError as exc:
            # The text names the rule only to a viewer of the rule.
            return False, exc.shown_to(self.request.user).public_message
        if holders.kind is ResolutionKind.UNAVAILABLE:
            # The reason names no candidate: the lookup is unrestricted.
            return False, holders.reason
        if holders.kind is ResolutionKind.AMBIGUOUS:
            return False, LEGACY_ID_SERIAL_SHARED
        # The same decision as is_sole_holder, which the conversion POST reads.
        holder = holders.object
        return holder is not None and holder.pk == device.pk, ""

    def _permitted_pks(self, permissions, **lookup) -> set:
        """Return the pks that *lookup* selects among the objects that each of a writer's *permissions* allows."""
        pks = None
        for action, model in permissions:
            allowed = set(self.restricted_queryset(model, action).filter(**lookup).values_list("pk", flat=True))
            pks = allowed if pks is None else pks & allowed
        return pks or set()

    def _retype_refusal(self, obj, match) -> str:
        """Return why the device type writer refuses the type of *match* on *obj* for its serials, else ""."""
        if not match or not match["matched"] or obj.device_type_id == match["device_type"].pk:
            return ""
        try:
            return RETYPE_HELD if retype_held(obj, match["device_type"], rules=self.serial_rules) else ""
        except RuleConfigurationError as exc:
            # The writer stops on the same rule; the text names the rule only to a viewer of the rule.
            return exc.shown_to(self.request.user).public_message

    def get_object(self, pk):
        """Retrieve the object the user may view (same seam as the base table views)."""
        # The plugin gate is model-level only, so scope the lookup or any pk is reachable.
        return self.restrict_object_or_404(self.model, pk=pk)

    def get(self, request, pk, context=None):
        """Handle GET request for the LibreNMS sync view."""
        obj = self.get_object(pk)

        bound_server_key = getattr(getattr(self, "_librenms_api", None), "server_key", None)
        selection = resolve_object_server(
            obj,
            request.GET.get("server_key"),
            installation_default_key=bound_server_key,
        )
        self._server_selection = selection
        if (
            selection.state == ServerSelectionState.RESOLVED
            and selection.requested_key is None
            and selection.active_key
            and selection.active_key != selection.installation_default_key
        ):
            query = request.GET.copy()
            query["server_key"] = selection.active_key
            return redirect(f"{request.path}?{query.urlencode()}")
        if selection.state != ServerSelectionState.RESOLVED:
            return self._render_server_selection_blocked(request, obj, selection)

        # Scope the page header (device info, VC inventory serials, active-server highlight) to the
        # same ?server_key the embedded tabs rebind to. Without this the orchestrator reads the
        # session/default server while a ?server_key load renders the tab tables for another server
        # — an internally inconsistent page. A blank/absent key keeps the session/default client, so
        # single-server and default renders are unchanged.
        if selection.state == ServerSelectionState.RESOLVED and selection.active_key:
            from netbox_librenms_plugin.librenms_api import build_librenms_api

            bound_api = getattr(self, "_librenms_api", None)
            if bound_api is None or bound_api.server_key != selection.active_key:
                self._librenms_api = build_librenms_api(selection.active_key)
            _scoped_key, unresolved = selection.active_key, self._librenms_api is None
        else:
            _scoped_key, unresolved = self.resolve_get_render_server_key(request)
        # Stash the resolved render key so get_context_data builds the migrated-mode banner under
        # the SAME namespace as the header/tabs. On the unresolved (stale ?server_key) path the
        # rebind declines and self.librenms_api.server_key falls back to "default" — using that for
        # the marker lookup would hide a real migration (marker under the requested server) or show
        # a spurious one (unrelated "default" marker). _scoped_key keeps the page self-consistent.
        self._scoped_render_server_key = _scoped_key

        # The resolve can decline WITHOUT binding a client: a blank/absent key with a
        # misconfigured default (build_librenms_api(None) → None), or an unresolved
        # ?server_key on a fresh view. Everything below (and get_context_data) reads the
        # lazy self.librenms_api property, which would reconstruct LibreNMSAPI() and
        # re-raise the very KeyError/ValueError the helper just swallowed — an unhandled
        # 500 for every device page. Bind the default via the fail-closed factory. If even
        # that can't build: for a blank/absent key (the page IS the default server's view)
        # degrade to a minimal render with an error banner; for an unresolved ?server_key
        # continue instead — that path already fails closed (librenms_id=None) and must
        # still render its degraded page (e.g. the migrated banner scoped to the requested
        # key), which an early return here would suppress.
        if getattr(self, "_librenms_api", None) is None:
            from netbox_librenms_plugin.librenms_api import build_librenms_api

            default_api = build_librenms_api(None)
            if default_api is not None:
                self._librenms_api = default_api
            elif not unresolved:
                messages.error(
                    request,
                    "LibreNMS server is not configured correctly (missing URL or API token). "
                    "Check the plugin settings.",
                )
                return render(
                    request,
                    self.template_name,
                    {
                        "object": obj,
                        "tab": self.tab,
                        "has_librenms_id": False,
                        "found_in_librenms": False,
                        "librenms_device_details": {},
                        "platform_info": {},
                    },
                )

        # For Virtual Chassis members, always delegate to get_librenms_sync_device() so
        # self._librenms_lookup_device and self.librenms_id are consistent with the
        # helper-based VC status computed in get_context_data().  A legacy bare-int mapping
        # on the viewed member must not shadow an explicit per-server mapping on another
        # member — get_librenms_sync_device() applies the full priority order.
        # The field writers read the same device through field_sync_device().
        librenms_lookup_device = obj if unresolved else field_sync_device(obj, server_key=self.librenms_api.server_key)

        # Store for use in get_context_data (badge generation needs the same object)
        self._librenms_lookup_device = librenms_lookup_device
        # Store the unresolved flag so get_context_data's VC-status block can fail closed the
        # same way this method does. Without it that block would recompute the sync-device
        # linkage against the default-bound client (the rebind declined) and leak the default
        # server's mapping onto a page whose header/tabs are failing closed for the gone server.
        self._server_key_unresolved = unresolved

        from netbox_librenms_plugin.utils import build_migrated_context

        migrated_context = build_migrated_context(obj, _scoped_key)
        if unresolved or migrated_context["migrated_to_marker"]:
            # ?server_key named a server that no longer resolves; the rebind declined and left the
            # default/session client bound. Fail closed — render the header with no mapping rather
            # than attributing the default server's librenms_id to the requested (gone) server. The
            # embedded tabs each rebind and render empty for the same unresolved key.
            self.librenms_id = None
        else:
            self._host_row = self._read_host_row(librenms_lookup_device)
            self._oob_row = checked_oob_row(self.librenms_api, librenms_lookup_device, live=False)
            # A failed read answers nothing about the link, so the page keeps its ID and its tabs.
            self.librenms_id = coerce_librenms_id(
                stored_librenms_id(librenms_lookup_device, self.librenms_api.server_key)
            )

        context = self.get_context_data(request, obj)

        # A filter only decides what a table shows, so only a full page load answers an invalid one
        # with 400. An htmx tab swap keeps its status, and every tab renders as usual.
        tab_contexts = [(spec, context.get(spec.context_name)) for spec in TAB_SPECS.values()]
        invalid_filter = any(
            isinstance(tab_context, dict)
            and tab_context.get(spec.table_context_key) is not None
            and tab_context.get("filters") is not None
            and not tab_context["filters"].is_valid
            for spec, tab_context in tab_contexts
        )
        status = 400 if invalid_filter and not request.htmx else 200
        return render(request, self.template_name, context, status=status)

    def _read_host_row(self, lookup_device):
        """Read and check the LibreNMS row of *lookup_device*; a user who may change it stores a discovered ID."""
        return checked_host_row(
            self.librenms_api,
            lookup_device,
            live=False,
            discovery=discovery_for(self.request.user, lookup_device),
        )

    @property
    def _refused_verdict(self):
        """The verdict that refuses the host row of this page, or None."""
        verdict = self._host_row.verdict if self._host_row is not None else None
        return None if verdict is None or verdict.allowed else verdict

    @property
    def _found_but_not_linked(self):
        """Whether LibreNMS has the device of an object that this user may not link."""
        return self.librenms_id is None and self._host_row is not None and self._host_row.host_id is not None

    @property
    def _controller_rows_only(self):
        """Whether only a stored controller supplies rows, which it does for every user."""
        device = getattr(self, "_librenms_lookup_device", None)
        if self._host_row is None or self.librenms_id is not None or device._meta.model_name != "device":
            return False
        return read_mapping(device).oob_id(self.librenms_api.server_key) is not None

    def _identity_context(self, lookup_device):
        """Return the banner context: each refused row of the page, or that nobody linked the host row."""
        # The page reads both rows, or none.
        rows = (self._host_row, self._oob_row)
        banners = self.identity_banners(lookup_device, lambda: rows) if None not in rows else []
        return {
            "found_but_not_linked": self._found_but_not_linked,
            "controller_rows_only": self._controller_rows_only,
            "host_row_refused": self._refused_verdict is not None,
            "identity_banners": banners,
        }

    @staticmethod
    def _shown_mappings(mappings, owner_pk):
        """Return *mappings* without their LibreNMS IDs and links when the viewer may not see the owner."""
        if owner_pk is not None or mappings is None:
            return mappings
        hidden = {"device_id": None, "device_url": None}
        return [
            dataclasses.replace(mapping, **hidden) if dataclasses.is_dataclass(mapping) else {**mapping, **hidden}
            for mapping in mappings
        ]

    def _visible_mapping_owner_pk(self, obj, owner):
        """Return the pk of the mapping owner *owner* when the viewer may view or change it, else None."""
        if owner.pk == obj.pk or visible_pks(type(owner), [owner.pk], self.request.user):
            return owner.pk
        return None

    def _mapping_table_context(self, obj, owner, selection):
        """Return the form context of the server mapping table of *owner*; its pk only for a viewer who may see it."""
        can_change = (
            self.has_write_permission() and self.restricted_queryset(type(owner), "change").filter(pk=owner.pk).exists()
        )
        return {
            "mapping_owner_pk": self._visible_mapping_owner_pk(obj, owner),
            "can_manage_server_mappings": can_change,
            "can_manage_server_preference": (
                can_change and selection is not None and selection.has_multiple_usable_mappings
            ),
        }

    def _render_server_selection_blocked(self, request, obj, selection):
        """Render the object page shell without constructing or querying an API client."""
        from netbox_librenms_plugin.utils import build_migrated_context

        applicable_tabs = SyncCacheConsistency(obj).applicable_tabs()
        applicable_tab_names = {tab.value for tab in applicable_tabs}
        requested_tab = request.GET.get("tab") or SyncTab.INTERFACES.value
        active_sync_tab = requested_tab if requested_tab in applicable_tab_names else SyncTab.INTERFACES.value
        self._librenms_lookup_device = selection.mapping_owner
        table_context = self._mapping_table_context(obj, selection.mapping_owner, selection)
        self._server_key_unresolved = True
        self._scoped_render_server_key = selection.active_key
        self.librenms_id = None
        return render(
            request,
            self.template_name,
            {
                "object": obj,
                "tab": self.tab,
                "active_sync_tab": active_sync_tab,
                "server_switch_query": SyncQuery.from_request(request).server_switch_query(active_sync_tab),
                "server_key": selection.active_key,
                "all_server_mappings": self._shown_mappings(selection.mappings, table_context["mapping_owner_pk"]),
                "server_selection_state": selection.state,
                "server_selection_error": selection.error,
                "server_selection_warning": selection.warning,
                "server_selection_active_name": selection.active_display_name,
                "server_selection_preferred_key": selection.preferred_key,
                "server_selection_has_usable_mapping": selection.has_usable_mapping,
                **table_context,
                "server_selection_blocked": True,
                "has_librenms_id": False,
                "found_in_librenms": False,
                "librenms_device_details": {},
                "platform_info": {},
                "has_write_permission": self.has_write_permission(),
                "object_model_name": obj._meta.model_name,
                **build_migrated_context(obj, selection.active_key),
            },
        )

    def get_context_data(self, request, obj):
        """Get the context data for the LibreNMS sync view."""
        # Get context from parent classes (including LibreNMSAPIMixin)
        context = super().get_context_data()
        coordinator = SyncCacheConsistency(obj)
        # Only the cable tab can work without a host link.
        applicable_tabs = (SyncTab.CABLES,) if self._controller_rows_only else coordinator.applicable_tabs()
        applicable_tab_names = {tab.value for tab in applicable_tabs}
        default_sync_tab = applicable_tabs[0].value
        posted_sync_tab = request.GET.get("tab")
        remembered_sync_tab = get_user_pref(request, SYNC_TAB_PREFERENCE)
        requested_sync_tab = posted_sync_tab or remembered_sync_tab or default_sync_tab
        active_sync_tab = requested_sync_tab if requested_sync_tab in applicable_tab_names else default_sync_tab
        # Remember only a tab the operator actually asked for. A fallback render must not
        # overwrite the choice, and an unchanged choice must not cost a write per page view.
        if posted_sync_tab in applicable_tab_names and active_sync_tab != remembered_sync_tab:
            save_user_pref(request, SYNC_TAB_PREFERENCE, active_sync_tab)
        sync_tab_urls = {}
        for sync_tab in applicable_tabs:
            query = request.GET.copy()
            query["tab"] = sync_tab.value
            # The tab link adds the selected name field itself, so a copy here would grow per click.
            query.pop("interface_name_field", None)
            sync_tab_urls[sync_tab.value] = f"{request.path}?{query.urlencode()}"

        # Add our specific context
        context.update(
            {
                "object": obj,
                "tab": self.tab,
                "active_sync_tab": active_sync_tab,
                "server_switch_query": SyncQuery.from_request(request).server_switch_query(active_sync_tab),
                "sync_tab_urls": sync_tab_urls,
                "interface_name_selector_visible": active_sync_tab in INTERFACE_NAME_SELECTOR_TABS,
                # self.librenms_id is normalised to a positive int or None at assignment
                # (see post()), so `is not None` is correct here — 0/negatives never reach it.
                "has_librenms_id": self.librenms_id is not None,
            }
        )

        # Skip the VC-status block on an unresolved ?server_key: get() failed closed (librenms_id
        # None, client left on the default server), so resolving the linkage here against the
        # default server would leak a mapping for a server the page is otherwise reporting as gone.
        if (
            not getattr(self, "_server_key_unresolved", False)
            and hasattr(obj, "virtual_chassis")
            and obj.virtual_chassis
        ):
            # The sync member that get() read: the page data, the refusal and its link name one member.
            librenms_sync_device = self._librenms_lookup_device

            # Determine sync device status
            sync_device_has_librenms_id = False
            sync_device_has_primary_ip = False

            if librenms_sync_device:
                sync_device_has_librenms_id = (
                    read_mapping(librenms_sync_device).own_id(self.librenms_api.server_key) is not None
                )
                sync_device_has_primary_ip = bool(librenms_sync_device.primary_ip)

            context.update(
                {
                    "is_vc_member": True,
                    # The page object's own mapping, not the sync owner's.
                    "object_has_recorded_mapping": read_mapping(obj).has_recorded_state,
                    "sync_device_has_primary_ip": sync_device_has_primary_ip,
                    "sync_device_has_librenms_id": sync_device_has_librenms_id,
                    # field_sync_device() of the writers, from the read in get(): the refusal and its link agree.
                    "chassis_member_refusal": chassis_member_refusal(
                        is_sync_device=(librenms_sync_device or obj).pk == obj.pk
                    ),
                    # The only sync member the page names and links: one that the viewer may view or change.
                    "viewable_sync_device": (
                        librenms_sync_device
                        if librenms_sync_device and visible_pks(Device, [librenms_sync_device.pk], request.user)
                        else None
                    ),
                }
            )

        render_server_key = self._scoped_render_server_key or self.active_server_key
        sync_cache_status = None
        if render_server_key and render_server_key in mapped_device_servers(obj, active_server=render_server_key):
            sync_cache_status = coordinator.status_for_request(
                request,
                render_server_key,
                active_tab=SyncTab(active_sync_tab),
            )

        librenms_info = self.get_librenms_device_info(obj)

        interface_context = self.get_interface_context(request, obj)
        cable_context = self.get_cable_context(request, obj)
        ip_context = self.get_ip_context(request, obj)
        vlan_context = self.get_vlan_context(request, obj)
        module_context = self.get_module_context(request, obj)

        interface_name_field = get_interface_name_field(request, obj)

        # Get platform info for display and sync
        platform_info = self._get_platform_info(librenms_info, obj, request.user)

        # Get manufacturers for platform creation modal
        from dcim.models import Manufacturer

        manufacturers = Manufacturer.objects.all().order_by("name")

        # Detect legacy bare-int librenms_id format for conversion badge
        _lookup_device = getattr(self, "_librenms_lookup_device", obj)
        librenms_id_is_legacy = bool(_lookup_device) and read_mapping(_lookup_device).legacy.is_legacy

        # The legacy ID gate compares the serial of the mapping owner, which can differ from the page device.
        # VMs have no serial field in NetBox; skip the gate so the Convert ID button is enabled.
        _lookup_is_vm = _lookup_device._meta.model_name == "virtualmachine" if _lookup_device else False
        # The conversion requires the sole holder of the serial, as the POST does; the badge compares the pair.
        librenms_id_serial_confirmed, librenms_id_convert_refusal = (
            self._legacy_id_serial_check(_lookup_device, librenms_info["librenms_serial"])
            if librenms_id_is_legacy and not _lookup_is_vm
            else (librenms_id_is_legacy, "")
        )
        device_info_unavailable = librenms_info.get("device_info_unavailable", False)
        show_add_device = not librenms_info["found_in_librenms"] and not device_info_unavailable
        selection = getattr(self, "_server_selection", None)
        lookup_device_shown = self._visible_mapping_owner_pk(obj, _lookup_device or obj) is not None
        if not lookup_device_shown:
            librenms_info["librenms_device_details"]["librenms_device_url"] = None
        # The mapping table and its forms read one owner, which can differ from the sync member of the active server.
        table_owner = selection.mapping_owner if selection is not None else mapping_owner(obj)
        table_context = self._mapping_table_context(obj, table_owner, selection)

        context.update(
            {
                "interface_sync": interface_context,
                "cable_sync": cable_context,
                "ip_sync": ip_context,
                "vlan_sync": vlan_context,
                "module_sync": module_context,
                "has_write_permission": self.has_write_permission(),
                # Active server key, so the create-platform modal (included without `only`, hence
                # inheriting this context) forwards it as a hidden field — otherwise
                # CreateAndAssignPlatformView redirects back to the default-server tab, dropping
                # the non-default server context the user was acting on. Use the resolved render
                # key, NOT the lazy librenms_api property: on the stale-?server_key path with a
                # misconfigured default no client is bound, so the property would reconstruct
                # LibreNMSAPI() and 500 the degraded render; the render key also keeps the page's
                # forms scoped to the requested (gone) server so they fail closed server-side.
                "server_key": render_server_key,
                # Scope the poller-group choices to the same render key the hidden field carries:
                # they used to come from the installation default on every page, so a non-default
                # tab offered groups that belong to another server.
                "v1v2form": AddToLIbreSNMPV1V2(prefix="v1v2", server_key=render_server_key)
                if show_add_device
                else None,
                "v3form": AddToLIbreSNMPV3(prefix="v3", server_key=render_server_key) if show_add_device else None,
                # None also for a link of a chassis member that the viewer may not see.
                "librenms_device_id": self.librenms_id if lookup_device_shown else None,
                **self._identity_context(_lookup_device or obj),
                "found_in_librenms": librenms_info.get("found_in_librenms"),
                "device_info_unavailable": device_info_unavailable,
                "librenms_device_details": librenms_info.get("librenms_device_details"),
                "mismatched_device": librenms_info.get("mismatched_device"),
                "librenms_lookup_error": librenms_info.get("librenms_lookup_error"),
                **librenms_info["librenms_device_details"],
                "interface_name_field": interface_name_field,
                "platform_info": platform_info,
                "vc_inventory_serials": librenms_info["librenms_device_details"].get("vc_inventory_serials", []),
                "manufacturers": manufacturers,
                # Same safe accessor as "server_key" above — only the is_active highlight needs it.
                "all_server_mappings": self._shown_mappings(
                    selection.mappings
                    if selection is not None
                    else self._build_all_server_mappings(
                        table_owner, self._scoped_render_server_key or self.active_server_key
                    ),
                    table_context["mapping_owner_pk"],
                ),
                "server_selection_state": selection.state if selection is not None else None,
                "server_selection_error": selection.error if selection is not None else None,
                "server_selection_warning": selection.warning if selection is not None else None,
                "server_selection_active_name": selection.active_display_name if selection is not None else None,
                "server_selection_preferred_key": selection.preferred_key if selection is not None else None,
                **table_context,
                "librenms_id_is_legacy": librenms_id_is_legacy,
                "librenms_id_serial_confirmed": librenms_id_serial_confirmed,
                "librenms_id_convert_refusal": librenms_id_convert_refusal,
                "object_model_name": obj._meta.model_name,
                # Build migrated mode from obj (the viewed device), NOT a re-resolved sync/lookup
                # device, so the full page and the HTMX tab partials — which also pass obj — stay
                # consistent. The merge stamps the _migrated_to marker on whichever device holds the
                # LibreNMS link (get_librenms_sync_device): that IS obj for a non-VC device or the
                # link-holding VC member (the common case); for a non-sync VC member the marker lands
                # on the sync sibling, whose sync page is where its migrated controls surface.
                # Use the resolved render key (not the lazy librenms_api property, which re-derives
                # the global default and mis-namespaces the marker on the stale-?server_key path).
                **self._build_migrated_context(obj, self._scoped_render_server_key or self.active_server_key),
            }
        )

        if sync_cache_status is not None:
            object_type = obj._meta.model_name
            for sync_tab in applicable_tabs:
                if sync_cache_status[sync_tab.value]["snapshot_available"]:
                    continue
                spec = TAB_SPECS[sync_tab]
                tab_context = context.get(spec.context_name)
                if isinstance(tab_context, dict):
                    context[spec.context_name] = {
                        **tab_context,
                        spec.table_context_key: None,
                        "cache_expiry": None,
                    }
            context.update(
                {
                    "sync_cache_status": sync_cache_status,
                    "sync_cache_contract": sync_cache_browser_contract(applicable_tabs),
                    "sync_cache_status_url": reverse(
                        "plugins:netbox_librenms_plugin:sync_cache_status",
                        kwargs={"object_type": object_type, "pk": obj.pk},
                    ),
                    "sync_cache_fragment_urls": {
                        tab.value: reverse(
                            "plugins:netbox_librenms_plugin:sync_cache_fragment",
                            kwargs={"object_type": object_type, "pk": obj.pk, "tab": tab.value},
                        )
                        for tab in applicable_tabs
                    },
                }
            )

        return context

    @staticmethod
    def _build_migrated_context(obj, server_key):
        """
        Build Stage 2b "donor migrated mode" context.

        When ``migrated_to_marker`` is set, all sync action buttons should be hidden
        and per-row "Move to winner" actions should be shown instead. Delegates to
        :func:`utils.build_migrated_context` so the full page and the HTMX tab partials
        share one implementation.

        Args:
            obj: The donor device to build migrated-mode context for.
            server_key: The LibreNMS server key the marker is namespaced under.

        Returns:
            dict: ``{migrated_to_marker, migrated_to_winner}`` — the marker dict
                ``{device_id, server_key, at}`` (or None), and the winner
                :class:`Device` (or None if deleted since the marker was written).

        """
        from netbox_librenms_plugin.utils import build_migrated_context

        return build_migrated_context(obj, server_key)

    @staticmethod
    def _build_all_server_mappings(obj, active_server_key):
        """
        Build a list of all LibreNMS server mappings for the given device.

        Each entry describes one server<->ID mapping stored in the ``librenms_id``
        custom field:

        * ``server_key``    – the key as stored in the CF dict.
        * ``display_name``  – human-readable name from PLUGINS_CONFIG, or the key.
        * ``librenms_url``  – base URL of that server (``None`` when not configured).
        * ``device_id``     – the integer device ID on that server.
        * ``device_url``    – direct URL to the device page on that server (or ``None``).
        * ``is_configured`` – True when the server key exists in current plugin config.
        * ``is_active``     – True when this is the currently active server.
        * ``is_selectable`` – True when the user can switch the page to that server.
        * ``is_oob_only``   – True when the mapping was surfaced via an OOB-only linkage
          (no host ``id``, only a nested ``oob.id``).

        Returns ``None`` for legacy bare-int format (no per-server info to show)
        and ``None`` when the CF is absent/invalid.

        Args:
            obj (Device or VirtualMachine): The NetBox object with the LibreNMS mappings.
            active_server_key (str): The key for the active LibreNMS server.

        Returns:
            list[dict] or None: The server mappings, or None when no mapping information is available.

        """
        plugins_cfg = getattr(django_settings, "PLUGINS_CONFIG", {}).get("netbox_librenms_plugin", {})
        mappings = build_server_mappings(obj, active_server_key, plugin_config=plugins_cfg)
        return [asdict(mapping) for mapping in mappings] or None

    def _read_device_info(self):
        """Return ``(row, lookup_error)`` of the host device, from the read of this page when there is one."""
        checked = self._host_row
        if checked is not None:
            # The identity banner shows a refusal; only another failure is a failed lookup.
            failed = checked.message is not None and self._refused_verdict is None
            return checked.row, LibreNMSLookupError(checked.message) if failed else None
        if self.librenms_id is None:
            return None, None
        success, answer = self.librenms_api.get_device_info(self.librenms_id)
        if isinstance(answer, LibreNMSLookupError):
            return None, answer
        return answer if success else None, None

    def get_librenms_device_info(self, obj):
        """Get the LibreNMS device information for the given object; the field rows read the writers' decisions."""
        found_in_librenms = False
        mismatched_device = False
        device_info_unavailable = False
        librenms_serial = None
        librenms_device_details = {
            "librenms_device_url": None,
            "librenms_device_hardware": "-",
            "librenms_device_serial": "-",
            "serial_matches": False,
            "serial_stored_form_differs": False,
            "serial_sync_offered": False,
            "librenms_device_os": "-",
            "librenms_device_version": "-",
            "librenms_device_features": "-",
            "librenms_device_location": "-",
            "librenms_device_hardware_match": None,
            "vc_inventory_serials": [],
            "vc_inventory_unavailable": False,
            "vc_inventory_refusal": "",
        }

        # A lookup that failed for its own reason must not be reported as a missing device.
        device_info, lookup_error = self._read_device_info()
        if self.librenms_id is not None:
            # isinstance(dict) guard: a truthy non-dict payload (string/list) would 500 on the
            # device_info.get(...) calls below; fall back to the default details block instead
            # of trusting the answer alone (issue #100).
            if isinstance(device_info, dict):
                # Get NetBox device details
                netbox_ip = str(obj.primary_ip.address.ip).lower() if obj.primary_ip else None
                netbox_name = obj.name

                # Get LibreNMS device details
                librenms_sysname = device_info.get("sysName")
                librenms_ip = device_info.get("ip")

                # Extract new fields; use `or "-"` so null/empty from LibreNMS renders as "-"
                raw_hardware = device_info.get("hardware")
                hardware = raw_hardware or "-"
                librenms_serial = device_info.get("serial")
                serial = display(librenms_serial) or "-"
                os_name = device_info.get("os") or "-"
                version = device_info.get("version") or "-"
                features = device_info.get("features") or "-"

                # Try to match hardware to NetBox DeviceType
                hardware_match = match_librenms_hardware_to_device_type(raw_hardware) if raw_hardware else None

                # The field rows offer a sync only when the writer's decision allows it.
                is_device = obj._meta.model_name == "device"
                permission_refusal = (
                    field_permission_refusal(
                        can_write=self.has_write_permission(),
                        can_change=obj.pk in self._permitted_pks(device_field_permissions(), pk=obj.pk),
                    )
                    if is_device
                    else ""
                )
                use_sysname, strip_domain = resolve_naming_preferences(self.request)
                resolved_name, name_refusal = device_name_sync(
                    obj,
                    device_info,
                    use_sysname=use_sysname,
                    strip_domain=strip_domain,
                    rules=self.serial_rules,
                    permission_refusal=permission_refusal,
                    user=self.request.user,
                )
                type_refusal = (
                    device_type_refusal(
                        permission_refusal=permission_refusal,
                        hardware=raw_hardware,
                        match=hardware_match,
                        current_type=obj.device_type,
                        retype_refusal=self._retype_refusal(obj, hardware_match),
                    )
                    if is_device
                    else ""
                )
                serial_refusal, _assignment = (
                    device_serial_sync(
                        obj,
                        librenms_serial,
                        rules=self.serial_rules,
                        user=self.request.user,
                        context=self._serial_context(obj),
                        permission_refusal=permission_refusal,
                        # Only the VC Serials dialog assigns the serial of a chassis member.
                        direct=True,
                    )
                    if is_device
                    else ("", None)
                )

                # Update device details regardless of match
                librenms_device_details.update(
                    {
                        "librenms_device_url": f"{self.librenms_api.librenms_url}/device/device={self.librenms_id}/",
                        "librenms_device_hardware": hardware,
                        "librenms_device_serial": serial,
                        "serial_matches": self._serial_matches(obj, librenms_serial),
                        "serial_unavailable": self._serial_context(obj).unavailable,
                        # A serial without an identity matches nothing, so the page shows no mismatch for it.
                        "serial_admitted": is_identity(librenms_serial, self._serial_context(obj)),
                        # A legacy stored form names the same hardware; the update action writes the LibreNMS text.
                        "serial_stored_form_differs": obj._meta.model_name == "device"
                        and stored_form_differs(obj.serial, librenms_serial, self._serial_context(obj)),
                        "serial_refusal": serial_refusal,
                        "serial_synced": serial_refusal == SERIAL_ALREADY_MATCHES,
                        "device_type_refusal": type_refusal,
                        "device_type_synced": type_refusal == DEVICE_TYPE_ALREADY_MATCHES,
                        "name_refusal": name_refusal,
                        "name_synced": name_refusal == NAME_ALREADY_MATCHES,
                        # The rename form posts the naming options of this preview, so it writes the same name.
                        "name_use_sysname": use_sysname,
                        "name_strip_domain": strip_domain,
                        "librenms_device_os": os_name,
                        "librenms_device_version": version,
                        "librenms_device_features": features,
                        "librenms_device_location": device_info.get("location") or "-",
                        "librenms_device_ip": librenms_ip,
                        "sysName": librenms_sysname,
                        "resolved_name": resolved_name,
                        "librenms_device_hostname": device_info.get("hostname") or "-",
                        "librenms_device_hardware_match": hardware_match,
                    }
                )

                # For Virtual Chassis, fetch inventory
                if hasattr(obj, "virtual_chassis") and obj.virtual_chassis:
                    try:
                        serials = self._get_vc_inventory_serials(obj)
                    except VCNumberingError as exc:
                        # The dialog offers no member for an inventory that import refuses as a stack.
                        serials = []
                        librenms_device_details["vc_inventory_refusal"] = str(exc)
                    librenms_device_details["vc_inventory_serials"] = serials or []
                    librenms_device_details["vc_inventory_unavailable"] = serials is None
                # The serial row and its stored-form badge offer Sync to NetBox on one condition.
                librenms_device_details["serial_sync_offered"] = (
                    is_device and not serial_refusal and not librenms_device_details["vc_inventory_serials"]
                )

                # Device was retrieved successfully via librenms_id — trust the ID
                found_in_librenms = True

                # Normalise the NetBox name once for comparisons
                netbox_name_norm = netbox_name.lower() if netbox_name else None
                if netbox_name_norm:
                    # Strip VC member suffix like " (1)" before comparing
                    netbox_name_norm = re.sub(r"\s*\(\d+\)$", "", netbox_name_norm)

                # Also strip the VC member naming pattern from settings
                # (e.g. "-M2", " (2)", "-SW3") to recover the base device name
                netbox_name_vc_stripped = None
                if netbox_name_norm:
                    netbox_name_vc_stripped = self._strip_vc_pattern(netbox_name_norm)

                # Collect all NetBox identity values to compare against
                netbox_dns_name = (
                    obj.primary_ip.dns_name.lower() if obj.primary_ip and obj.primary_ip.dns_name else None
                )
                netbox_identities = {
                    v
                    for v in [
                        netbox_name_norm,
                        netbox_ip,
                        netbox_dns_name,
                        netbox_name_vc_stripped,
                    ]
                    if v
                }

                # Collect all LibreNMS identity values, including
                # domain-stripped short names (e.g. "sw01.example.net" → "sw01")
                librenms_hostname = device_info.get("hostname")
                librenms_values = []
                for val in [librenms_sysname, librenms_hostname, librenms_ip]:
                    if val:
                        lower_val = val.lower()
                        librenms_values.append(lower_val)
                        # Add short name (strip domain) if it looks like an FQDN
                        short = lower_val.split(".")[0]
                        if short != lower_val:
                            librenms_values.append(short)
                librenms_identities = set(librenms_values)

                # A device is considered matched when ANY NetBox identity
                # appears in the LibreNMS identities.  This covers:
                #   - NetBox name == sysName or hostname
                #   - NetBox primary IP == LibreNMS hostname (added by IP)
                #   - NetBox DNS name == sysName or hostname (FQDN match)
                if netbox_identities & librenms_identities:
                    mismatched_device = False
                else:
                    mismatched_device = True

                librenms_device_details["netbox_dns_name"] = netbox_dns_name or "-"

        # A refused or read-only discovery found a row, so the page must not offer to add the device.
        found_unlinked = self.librenms_id is None and self._host_row is not None and self._host_row.verdict is not None
        if lookup_error is not None or found_unlinked:
            device_info_unavailable = True

        if lookup_error is not None:
            # The template renders .message directly, so scope the conflict owner's name in here
            # rather than leaving every render site to remember it.
            lookup_error = dataclasses.replace(lookup_error, message=self.scoped_lookup_message(lookup_error))

        return {
            "found_in_librenms": found_in_librenms,
            "device_info_unavailable": device_info_unavailable,
            "librenms_device_details": librenms_device_details,
            # The untouched payload value: a numeric 0 is a serial, and the display fallback "-" is not.
            "librenms_serial": librenms_serial,
            "mismatched_device": mismatched_device,
            "librenms_lookup_error": lookup_error,
        }

    def get_interface_context(self, request, obj):
        """
        Get the context data for interface sync.

        Subclasses should override this method.

        Args:
            request (HttpRequest): The current request.
            obj (Device or VirtualMachine): The NetBox object to synchronize.

        """
        return None

    def get_cable_context(self, request, obj):
        """
        Get the context data for cable sync.

        Subclasses should override this method if applicable.

        Args:
            request (HttpRequest): The current request.
            obj (Device or VirtualMachine): The NetBox object to synchronize.

        """
        return None

    def get_ip_context(self, request, obj):
        """
        Get the context data for IP address sync.

        Subclasses should override this method.

        Args:
            request (HttpRequest): The current request.
            obj (Device or VirtualMachine): The NetBox object to synchronize.

        """
        return None

    def get_vlan_context(self, request, obj):
        """
        Get the context data for VLAN sync.

        Subclasses should override this method.

        Args:
            request (HttpRequest): The current request.
            obj (Device or VirtualMachine): The NetBox object to synchronize.

        """
        return None

    def get_module_context(self, request, obj):
        """
        Get the context data for module sync.

        Subclasses should override this method if applicable (e.g. VMs return None).

        Args:
            request (HttpRequest): The current request.
            obj (Device or VirtualMachine): The NetBox object to synchronize.

        """
        return None

    @staticmethod
    def _strip_vc_pattern(name):
        """
        Strip the VC member naming suffix from a device name.

        Uses the vc_member_name_pattern from LibreNMSSettings to build a
        regex that removes the suffix.  For example, with the default
        pattern ``-M{position}`` and name ``switch01-m2``, this returns
        ``switch01``.

        Args:
            name (str): The device name.

        Returns:
            str or None: The stripped name, or None if it equals the original
                (i.e. no suffix was found).

        """
        try:
            from netbox_librenms_plugin.models import LibreNMSSettings

            settings = LibreNMSSettings.objects.first()
            pattern = (
                settings.vc_member_name_pattern
                if settings and isinstance(settings.vc_member_name_pattern, str)
                else "-M{position}"
            )
            if not isinstance(pattern, str):
                pattern = "-M{position}"

            # Turn the pattern into a regex by replacing placeholders
            # {position} → \d+   {serial} → .+
            regex_suffix = re.escape(pattern)
            regex_suffix = regex_suffix.replace(re.escape("{position}"), r"\d+")
            regex_suffix = regex_suffix.replace(re.escape("{serial}"), r".+")

            stripped = re.sub(regex_suffix + "$", "", name, flags=re.IGNORECASE)
            return stripped if stripped != name else None
        except Exception:
            return None

    def _get_vc_inventory_serials(self, obj):
        """
        Fetch inventory serials for Virtual Chassis members.

        The members come from :func:`extract_vc_members`, the same definition that import
        detection uses, so a Junos VC lists its FPC members and not the root chassis.

        Args:
            obj: NetBox device object (VC member)

        Returns:
            list | None: None if the read failed, or a list of:
                {
                    'description': 'Member component description',
                    'serial': 'the LibreNMS serial, as the dialog shows it',
                    'librenms_serial': 'trimmed raw serial, as the dialog posts it',
                    'model': 'model name',
                    'assigned_member': Device object or None (if serial matches existing assignment)
                    'holder_visible': whether the user may view or change the assigned member
                    'member_options': the members that the user may change (and so may see), which the row offers
                    'assign_refusal': why the dialog assigns no serial on this page, or ""
                    'selected_member': the assigned member when the user may change it, no other row
                        has it too and the writer can store the serial, else None
                    'shared_holder': whether another row has the same assigned member
                    'fit_refusal': why the writer cannot store the serial, or ""
                }

        Raises:
            VCNumberingError: The inventory repeats an ENTITY index, or the stack root or a member row has none.

        """
        success, inventory = self.librenms_api.get_device_inventory(self.librenms_id, missing_is_empty=True)
        if not success:
            return None

        # Each member reads its own serial context, so load the rows that decide it with the members.
        vc_members = obj.virtual_chassis.members.select_related("device_type", "virtual_chassis__master__device_type")

        # Each member's own Device serial context admits and compares: a masterless member keeps its own rules.
        members_by_serial = MemberSerials(vc_members, self._serial_context)

        # The form posts every preselected member, and the writer refuses a member outside the change scope.
        changeable = self._permitted_pks(vc_serials_permissions(), virtual_chassis_id=obj.virtual_chassis_id)

        # The dialog names only the members that the user may see: view or change.
        visible = visible_pks(type(obj), [member.pk for member in vc_members], self.request.user)
        # The writer checks the plugin write permission, then changes the page device, so either refusal offers no member.
        assign_refusal = vc_serials_refusal(
            can_write=self.has_write_permission(),
            can_change=obj.pk in changeable,
            in_chassis=obj.virtual_chassis_id is not None,
            inventory_refusal=stack_rows_refusal(inventory),
        )
        # The writer rolls back the whole post for a member outside the change scope, so the dialog offers none.
        assignable = (
            [member for member in vc_members if member.pk in changeable and member.pk in visible]
            if not assign_refusal
            else []
        )

        result = []
        # Like admits(), the stack holds when the rules of any member explain it; the dialog shows the LibreNMS text.
        for component in extract_vc_members(inventory, members_by_serial.contexts()):
            if not members_by_serial.admits(component["serial"]):
                continue
            # A serial that two members share assigns neither.
            holders = members_by_serial.find(component["serial"])
            assigned_member = holders[0] if len(holders) == 1 else None

            result.append(
                {
                    "description": component["description"] or "-",
                    "serial": display(component["serial"]),
                    "librenms_serial": display(component["serial"]),
                    "model": component["model"] or "-",
                    "assigned_member": assigned_member,
                    "holder_visible": assigned_member is not None and assigned_member.pk in visible,
                    # The writer refuses a member whose own rules give the serial no identity, and rolls back the post.
                    "member_options": [
                        member
                        for member in assignable
                        if is_identity(component["serial"], self._serial_context(member))
                    ],
                    "assign_refusal": assign_refusal,
                }
            )

        # Two rows that preselect one member make the writer refuse the whole post, so neither row preselects it.
        holder_rows = Counter(item["assigned_member"].pk for item in result if item["assigned_member"] is not None)
        for item in result:
            holder = item["assigned_member"]
            item["shared_holder"] = holder is not None and holder_rows[holder.pk] > 1
            # A row that selects a member for a serial that does not fit makes the writer roll back the whole post.
            item["fit_refusal"] = stored_form_refusal(item["librenms_serial"], type(obj))
            # A preselected row must post no change: any write it makes can refuse and roll back the other rows.
            preselect = (
                holder is not None
                and holder.pk in changeable
                and not item["shared_holder"]
                and keeps_stored_serial(holder.serial, item["librenms_serial"], type(obj))
            )
            item["selected_member"] = holder if preselect else None

        return result

    def _get_platform_info(self, librenms_info, obj, actor):
        """
        Return the platform row of the sync page: the LibreNMS facts and their platform assessment.

        Args:
            librenms_info: Dictionary with LibreNMS device info.
            obj: The NetBox Device or VirtualMachine.
            actor: The user who reads the page; the assessment checks whether they may add platforms.

        Returns:
            dict: ``librenms_os`` and ``librenms_version`` (raw, ``-`` when absent), ``assessment``
                (PlatformAssessment), and ``reason_text`` and ``target_label`` (words that name only
                platforms the actor may view). A virtual chassis member also gets ``chassis_members``
                and ``chassis_pending``: the counts of the members the actor may view, and of those
                that the platform sync changes.

        """
        details = librenms_info["librenms_device_details"]
        librenms_os = details.get("librenms_device_os", "-")
        librenms_version = details.get("librenms_device_version", "-")
        assessment = assess_platform(
            obj,
            PlatformFacts.from_librenms(librenms_os, librenms_version),
            tracking=platform_version_tracking_enabled(),
            actor=actor,
        )
        info = {
            "librenms_os": librenms_os,
            "librenms_version": librenms_version,
            "assessment": assessment,
            "reason_text": reason_text(assessment.reason, assessment, actor),
            "target_label": target_label(assessment, actor),
        }
        chassis_id = getattr(obj, "virtual_chassis_id", None)
        if chassis_id is not None:
            members = list(type(obj).objects.restrict(actor, "view").filter(virtual_chassis_id=chassis_id))
            info["chassis_members"] = len(members)
            info["chassis_pending"] = len(members_to_change(assessment, members))
        return info
