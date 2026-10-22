import copy

from dcim.models import Device, Interface
from django.core.cache import cache
from django.http import JsonResponse
from django.views import View
from ipam.models import VLAN, VLANGroup
from utilities.permissions import get_permission_for_model
from utilities.views import ViewTab, register_model_view

from netbox_librenms_plugin.constants import PERM_VIEW_PLUGIN, is_supported_interface_name_field
from netbox_librenms_plugin.inventory_tree import entity_index
from netbox_librenms_plugin.interface_rules import interface_rules_for_request
from netbox_librenms_plugin.interface_relationships import (
    build_candidate_relationship_context,
    build_relationship_maps,
    resolve_relationship_row,
)
from netbox_librenms_plugin.librenms_ids import normalize_librenms_port_id
from netbox_librenms_plugin.module_grants import ACTION_VERIFY_MODULE, GrantRefusal, GrantRefused, read_module_grant
from netbox_librenms_plugin.server_selection import get_librenms_sync_device
from netbox_librenms_plugin.sync_query import SyncQuery
from netbox_librenms_plugin.tables.cables import (
    LibreNMSCableTable,
    VCCableTable,
)
from netbox_librenms_plugin.tables.interfaces import (
    LibreNMSInterfaceTable,
    VCInterfaceTable,
)
from netbox_librenms_plugin.tables.modules import LibreNMSModuleTable, VCModuleTable
from netbox_librenms_plugin.utils import (
    build_migrated_context,
    cache_remaining_ttl,
    coerce_model_pk,
    get_interface_name_field,
    get_interface_port_identity_sets,
    get_missing_vlan_warning,
    get_tagged_vlan_css_class,
    get_untagged_vlan_css_class,
    get_vlan_sync_css_class,
    is_valid_ports_payload,
    normalize_vlan_vid,
    render_vlan_sync_action,
    resolve_interface_row_device,
)

from ..base.cables_view import BaseCableTableView
from ..base.interfaces_view import BaseInterfaceTableView
from ..base.ip_addresses_view import BaseIPAddressTableView
from ..base.librenms_sync_view import BaseLibreNMSSyncView
from ..base.modules_view import BaseModuleTableView
from ..base.vlan_table_view import BaseVLANTableView
from ..mixins import (
    CacheMixin,
    LibreNMSAPIMixin,
    LibreNMSPermissionMixin,
    NetBoxObjectPermissionMixin,
    VlanAssignmentMixin,
    extract_cached_ports,
    groupless_vlan_q,
    parse_request_json,
    preferred_groupless_vlans,
)


@register_model_view(Device, name="librenms_sync", path="librenms-sync")
class DeviceLibreNMSSyncView(BaseLibreNMSSyncView):
    """Device detail tab showing LibreNMS sync information."""

    queryset = Device.objects.all()
    model = Device
    tab = ViewTab(label="LibreNMS Sync", permission=PERM_VIEW_PLUGIN)

    def get_interface_context(self, request, obj):
        """Return interface sync context for the device."""
        interface_name_field = get_interface_name_field(request, obj)
        interface_table_view = DeviceInterfaceTableView()
        interface_table_view.request = copy.copy(request)
        return interface_table_view.get_context_data(request, obj, interface_name_field)

    def get_cable_context(self, request, obj):
        """Return cable sync context for the device."""
        cable_table_view = DeviceCableTableView()
        cable_table_view.request = copy.copy(request)
        return cable_table_view.get_context_data(request, obj)

    def get_ip_context(self, request, obj):
        """Return IP address sync context for the device."""
        ipaddress_table_view = DeviceIPAddressTableView()
        ipaddress_table_view.request = copy.copy(request)
        return ipaddress_table_view.get_context_data(request, obj)

    def get_vlan_context(self, request, obj):
        vlan_table_view = DeviceVLANTableView()
        vlan_table_view.request = copy.copy(request)
        return vlan_table_view.get_vlan_context(request, obj)

    def get_module_context(self, request, obj):
        """Return module sync context for the device."""
        module_table_view = DeviceModuleTableView()
        module_table_view.request = copy.copy(request)
        return module_table_view.get_context_data(request, obj)


class DeviceInterfaceTableView(BaseInterfaceTableView):
    """Interface synchronization table for Devices."""

    model = Device

    def get_interfaces(self, obj):
        """Return all interfaces for the device."""
        return obj.interfaces.all()

    def get_table(self, data, obj, interface_name_field, vlan_groups=None):
        """Return the appropriate interface table, selecting VC variant if needed."""
        server_key = self.librenms_api.server_key
        if hasattr(obj, "virtual_chassis") and obj.virtual_chassis:
            table = VCInterfaceTable(
                data,
                device=obj,
                interface_name_field=interface_name_field,
                vlan_groups=vlan_groups,
                server_key=server_key,
                user=self.request.user,
            )
        else:
            table = LibreNMSInterfaceTable(
                data,
                device=obj,
                interface_name_field=interface_name_field,
                vlan_groups=vlan_groups,
                server_key=server_key,
                user=self.request.user,
            )
        table.htmx_url = f"{self.request.path}?tab=interfaces" + (f"&server_key={server_key}" if server_key else "")
        return table


class SingleInterfaceVerifyView(
    LibreNMSPermissionMixin,
    NetBoxObjectPermissionMixin,
    LibreNMSAPIMixin,
    VlanAssignmentMixin,
    CacheMixin,
    View,
):
    """Verify single interface data for a device via cached LibreNMS payload."""

    # A fetch() caller reads the answer, so the middleware answers with a JSON error.
    answers_json = True

    # Read-only verify endpoint: require object-view permission (mirrors SingleModuleVerifyView).
    required_object_permissions = {"POST": [("view", Device)]}

    def _resolve_origin_device(self, data, selected_device):
        """Resolve and validate the interface page's origin device."""
        raw_origin_device_id = data.get("origin_device_id")
        if raw_origin_device_id is None:
            return selected_device, None

        origin_device_id = coerce_model_pk(raw_origin_device_id)
        if origin_device_id is None:
            return None, JsonResponse(
                {"status": "error", "message": "A valid origin device ID is required."},
                status=400,
            )
        origin_device = self.restrict_object_or_404(Device, pk=origin_device_id)
        same_device = origin_device.pk == selected_device.pk
        same_chassis = (
            origin_device.virtual_chassis_id is not None
            and origin_device.virtual_chassis_id == selected_device.virtual_chassis_id
        )
        if not same_device and not same_chassis:
            return None, JsonResponse(
                {"status": "error", "message": "The interface page and selected device do not match."},
                status=400,
            )
        return origin_device, None

    def post(self, request):
        """Verify interface data against cached LibreNMS ports for a device."""
        # Bind the request so require_object_permissions_json() (which reads self.request)
        # works even when post() is invoked directly rather than through dispatch().
        self.request = request

        # Gate before resolving the device: a read-only verify endpoint, this only needs
        # dcim.view_device (model-level, like SingleModuleVerifyView). Checking first means a
        # user without it can't probe device IDs by observing 404-vs-200 from get_object_or_404.
        if error := self.require_object_permissions_json("POST"):
            return error

        data, err = parse_request_json(request)
        if err:
            return err
        selected_device_id = coerce_model_pk(data.get("device_id"))
        posted_name_field = data.get("interface_name_field")

        if selected_device_id is None:
            return JsonResponse({"status": "error", "message": "No device ID provided"}, status=400)
        # Only honour a CONFIGURED string server_key (mirrors the cable/IP verify siblings):
        # the raw value scopes cache reads and the per-server cf lookups below, so a forged
        # key must not address another server's namespace — and a non-string value (e.g. a
        # JSON list) is unhashable, so cf_dict.get(server_key) would TypeError-500 this
        # endpoint. Anything unrecognized falls back to the degrading active-server resolve.
        server_key = self.resolve_requested_server_key(data)

        # Restrict the lookup to the caller's viewable devices: the gate above only checked the
        # model-level view_device perm, so a site-scoped grant would otherwise read another
        # device's cached verify payload by raw pk.
        selected_device = self.restrict_object_or_404(Device, pk=selected_device_id)
        interface_name_field = (
            posted_name_field
            if is_supported_interface_name_field(posted_name_field)
            else get_interface_name_field(request, selected_device)
        )
        origin_device, origin_error = self._resolve_origin_device(data, selected_device)
        if origin_error:
            return origin_error

        # Normalise to the VC sync device so cache keys match what the sync view stored
        if selected_device.virtual_chassis:
            primary_device = get_librenms_sync_device(selected_device, server_key=server_key)
            if primary_device is None:
                return JsonResponse(
                    {"status": "error", "message": "No sync device found for virtual chassis"}, status=404
                )
        else:
            primary_device = selected_device

        ports_cache_key = self.get_cache_key(primary_device, "ports", server_key)
        # Shape-guard the cached entry: a truthy but malformed snapshot must degrade to the
        # "Interface data not found" 404 below, not AttributeError-500 on .get("ports").
        cached_data = extract_cached_ports(cache.get(ports_cache_key), ports_cache_key)

        # Validate the shape before reading it: a truthy but malformed cache value (non-dict, or a
        # dict without a list "ports") would otherwise raise on .get(...). Treat it as a cache miss
        # and fall through to the controlled "not found" response, matching the base table view.
        if is_valid_ports_payload(cached_data):
            ports = cached_data.get("ports", [])
            unique_host_port_ids, unambiguous_name_port_ids = get_interface_port_identity_sets(
                ports, interface_name_field
            )
            # Prefer the stable port_id the client posts (data-port-id on the row): display
            # names can collide (an OOB controller can reuse a host interface name), so a
            # name-only match can recompute and patch the wrong cached row. Exclude OOB rows
            # from both paths so a host row is never shadowed by a same-named controller port.
            posted_port_id = normalize_librenms_port_id(data.get("port_id"))
            if posted_port_id is None:
                return JsonResponse(
                    {"status": "error", "message": "A valid LibreNMS port ID is required."},
                    status=404,
                )
            if posted_port_id not in unique_host_port_ids:
                return JsonResponse(
                    {"status": "error", "message": "Interface data is ambiguous. Refresh and retry."},
                    status=404,
                )
            # A supplied stable port_id is authoritative: match only by it. If it misses, do not
            # fall back to a display name that another host or OOB row can reuse.
            port_data = next(
                (p for p in ports if normalize_librenms_port_id(p.get("port_id")) == posted_port_id),
                None,
            )

            if port_data:
                # Scope the IPAM reads to the caller: the gate above only checked view_device, and
                # the response serializes VLAN ids plus each group's id, name and scope.
                vlan_groups = self.get_vlan_groups_for_device(selected_device, user=request.user)
                vlan_lookup_maps = self._build_vlan_lookup_maps(
                    vlan_groups, devices=[selected_device], user=request.user
                )
                vlan_group_overrides = cache.get(self.get_vlan_overrides_key(primary_device, server_key)) or {}
                # Set before the selection call: it validates overrides against this row's groups.
                port_data["vlan_groups"] = vlan_groups
                self._add_vlan_group_selection(
                    port_data,
                    vlan_lookup_maps,
                    selected_device,
                    vlan_group_overrides,
                )
                self._add_missing_vlans_info(port_data, vlan_lookup_maps)
                # The caller keeps its existing VC member selector. The verify response only
                # repaints comparison and relationship cells, so it does not need another
                # member dropdown in the JSON payload.
                table = LibreNMSInterfaceTable(
                    [],
                    device=selected_device,
                    interface_name_field=interface_name_field,
                    vlan_groups=vlan_groups,
                    server_key=server_key,
                    user=request.user,
                )
                # Mirror the main table render: a migrated donor's verify response must not
                # re-introduce a per-row relationship sync button (which posts directly).
                table.migrated_to_marker = bool(
                    build_migrated_context(origin_device, server_key).get("migrated_to_marker")
                )
                # The verify request carries the page query, so a repainted Rebind posts back to the same view.
                table.sync_query = SyncQuery.from_request(request)
                raw_port_id = port_data.get("port_id")
                port_id = normalize_librenms_port_id(raw_port_id)
                if port_id is not None:
                    port_data["port_id"] = port_id
                name_fallback_allowed = port_id in unambiguous_name_port_ids
                relationship_maps = build_relationship_maps(cached_data)
                candidate_port_ids = [raw_port_id]
                candidate_names = [port_data.get(interface_name_field)] if name_fallback_allowed else []
                for related_port_id in (
                    relationship_maps.lag_members.get(port_id),
                    relationship_maps.sub_interfaces.get(port_id),
                    relationship_maps.bridge_members.get(port_id),
                ):
                    related_port = relationship_maps.ports_by_id.get(related_port_id)
                    if related_port is None:
                        continue
                    candidate_port_ids.append(related_port.get("port_id", related_port_id))
                    if related_port_id in unambiguous_name_port_ids:
                        candidate_names.append(related_port.get(interface_name_field))
                relationship_context = build_candidate_relationship_context(
                    selected_device,
                    server_key,
                    request.user,
                    self.has_write_permission(),
                    candidate_port_ids,
                    candidate_names,
                )
                resolve_relationship_row(
                    relationship_context,
                    port_data,
                    selected_device,
                    interface_name_field,
                    unique_host_port_ids,
                    unambiguous_name_port_ids,
                    relationship_maps,
                )
                self._enrich_interface_names(
                    request,
                    origin_device,
                    selected_device,
                    ports,
                    posted_port_id,
                    interface_name_field,
                    server_key,
                    snapshot_complete=not cached_data.get("oob_incomplete"),
                )
                # The selected member owns the row now, so the rules read its platform.
                port_data["rule_decision"] = interface_rules_for_request(request).check_interface_write(
                    port_data, platform_id=selected_device.platform_id
                )
                formatted_row = table.format_interface_data(port_data, selected_device)
                return JsonResponse({"status": "success", "formatted_row": formatted_row})

        return JsonResponse({"status": "error", "message": "Interface data not found"}, status=404)

    def _enrich_interface_names(
        self,
        request,
        origin_device,
        selected_device,
        ports,
        posted_port_id,
        interface_name_field,
        server_key,
        *,
        snapshot_complete,
    ):
        """Use the table naming computation with this row's explicitly selected member."""
        view = DeviceInterfaceTableView()
        view.setup(request, pk=origin_device.pk)
        view.rebind_api_for_server(server_key)
        members = (
            list(origin_device.virtual_chassis.members.all()) if origin_device.virtual_chassis_id else [origin_device]
        )
        interfaces_by_device = {
            member.pk: view._build_interface_lookup_maps(member, metadata_only=True) for member in members
        }
        interfaces_by_port_id = {}
        for interface_maps in interfaces_by_device.values():
            for port_id, interface in interface_maps["by_librenms_id"].items():
                interfaces_by_port_id.setdefault(port_id, []).append(interface)
        members_by_position = {member.vc_position: member for member in members}
        members_by_id = {member.pk: member for member in members}
        target_device_ids = {}
        for port in ports:
            port_id = normalize_librenms_port_id(port.get("port_id"))
            if port_id is None:
                continue
            target = (
                resolve_interface_row_device(
                    origin_device,
                    port,
                    interface_name_field,
                    interfaces_by_port_id=interfaces_by_port_id,
                    members_by_position=members_by_position,
                    members_by_id=members_by_id,
                )
                if origin_device.virtual_chassis_id
                else origin_device
            )
            target_device_ids[port_id] = target.pk
        target_device_ids[posted_port_id] = selected_device.pk
        interfaces = Interface.objects.filter(device_id__in=interfaces_by_device)
        view.enrich_interface_name_metadata(
            ports,
            interface_name_field,
            Interface,
            interfaces_by_device,
            target_device_ids,
            set(interfaces.restrict(request.user, "view").values_list("pk", flat=True)),
            set(interfaces.restrict(request.user, "change").values_list("pk", flat=True)),
            snapshot_complete=snapshot_complete,
        )


class SingleModuleVerifyView(
    LibreNMSPermissionMixin,
    NetBoxObjectPermissionMixin,
    LibreNMSAPIMixin,
    CacheMixin,
    View,
):
    """Verify module row data against cached LibreNMS inventory for a selected VC member."""

    # A fetch() caller reads the answer, so the middleware answers with a JSON error.
    answers_json = True

    # JSON endpoint that returns the rendered module row — only viewers of the
    # underlying Device should be able to surface its inventory data.
    required_object_permissions = {"POST": [("view", Device)]}

    def post(self, request):
        # Bind the request so require_object_permissions_json() (which reads self.request)
        # works even when post() is invoked directly rather than through dispatch(), as the
        # interface sibling already does.
        self.request = request

        data, err = parse_request_json(request)
        if err:
            return err
        # Gate BEFORE resolving the device: without this an unauthorized caller could probe
        # arbitrary device IDs (existence via 404) through this endpoint (mirrors
        # SingleInterfaceVerifyView).
        if error := self.require_object_permissions_json("POST"):
            return error
        parsed = self._parse_request(data)
        if isinstance(parsed, JsonResponse):
            return parsed
        selected_device_id, page_device_id, ent_physical_index, row_depth = parsed
        # Configured-string-key-or-fallback, mirroring SingleInterfaceVerifyView above: a
        # forged/non-string key must neither probe another namespace nor TypeError-500.
        server_key = self.resolve_requested_server_key(data)

        # Restrict the lookups to the caller's viewable devices: the gate above only checked the
        # model-level view_device perm, so a site-scoped grant would otherwise read another
        # device's cached verify payload by raw pk.
        page_device = self.restrict_object_or_404(Device, pk=page_device_id)
        selected_device = self.restrict_object_or_404(Device, pk=selected_device_id)
        if selected_device.pk != page_device.pk and (
            not page_device.virtual_chassis_id or selected_device.virtual_chassis_id != page_device.virtual_chassis_id
        ):
            return JsonResponse(
                {"status": "error", "message": "The selected device is not a member of this Virtual Chassis"},
                status=400,
            )

        module_table_view = DeviceModuleTableView()
        # Shallow-copy the request so the child view can mutate request.GET /
        # request.POST without affecting this request object.
        module_table_view.request = copy.copy(request)
        module_table_view.cache_only = True
        context = module_table_view.get_verify_context_data(
            module_table_view.request,
            page_device,
            selected_device,
            server_key=server_key,
        )
        if (rule_error := context.get("inventory_rule_error")) is not None:
            return JsonResponse({"status": "error", "message": rule_error.public_message}, status=409)
        # The snapshot exists, but the stack refuses it: the refusal is the answer, not a cache miss.
        if numbering_error := context.get("vc_numbering_error"):
            return JsonResponse({"status": "error", "message": numbering_error}, status=409)
        if context.get("table") is None:
            return JsonResponse({"status": "error", "message": "No cached inventory data"}, status=404)
        if context.get("inventory_index_ambiguous"):
            return JsonResponse({"status": "error", "message": GrantRefusal.AMBIGUOUS_INDEX.message}, status=409)
        return self._verified_row_response(data, context, page_device, selected_device, ent_physical_index, row_depth)

    @staticmethod
    def _parse_request(data):
        """Return ``(device id, page device id, index, depth)`` from the request body, or a 400 response."""
        # Coerced like the sibling verify views: a raw JSON value reaching the pk lookup turns a
        # bad request into a database error and a 500 where the siblings answer 400.
        selected_device_id = coerce_model_pk(data.get("device_id"))
        page_device_id = coerce_model_pk(data.get("page_device_id"))
        ent_physical_index = data.get("ent_physical_index")
        if selected_device_id is None:
            return JsonResponse({"status": "error", "message": "No device ID provided"}, status=400)
        if page_device_id is None:
            return JsonResponse({"status": "error", "message": "No page device ID provided"}, status=400)
        if ent_physical_index in (None, ""):
            return JsonResponse({"status": "error", "message": "No entPhysicalIndex provided"}, status=400)
        ent_physical_index = entity_index(ent_physical_index)
        if ent_physical_index is None:
            return JsonResponse({"status": "error", "message": "Invalid entPhysicalIndex"}, status=400)
        try:
            row_depth = int(data.get("depth", 0))
        except (TypeError, ValueError):
            row_depth = 0
        return selected_device_id, page_device_id, ent_physical_index, row_depth

    def _verified_row_response(self, data, context, page_device, selected_device, ent_physical_index, row_depth):
        """Return the pinned row with its grants when the verify grant holds and both renders show the row."""
        table = context["table"]
        try:
            grant = read_module_grant(
                data.get("verify_binding"),
                action=ACTION_VERIFY_MODULE,
                page_device_id=page_device.pk,
                server_key=context["server_key"],
            ).require(ent_index=ent_physical_index)
        except GrantRefused as exc:
            return JsonResponse({"status": "error", "message": exc.refusal.message}, status=409)
        # The pinned table reads the same snapshot and policy load that a page table would.
        if grant.inventory_digest != table.inventory_snapshot_digest:
            return JsonResponse({"status": "error", "message": GrantRefusal.SNAPSHOT.message}, status=409)
        if grant.policy_fingerprint != table.policy_fingerprint:
            return JsonResponse({"status": "error", "message": GrantRefusal.POLICY.message}, status=409)

        # A grant needs both renders: the signed page rows show the row, and the table pinned to the member shows it.
        page_rows = [index for (index,) in grant.rows]
        row = self._pinned_row(table.data, selected_device.pk, ent_physical_index, row_depth)
        if row is None or ent_physical_index not in page_rows:
            return JsonResponse(
                {"status": "error", "message": "This inventory row is not available for the selected member"},
                status=404,
            )
        row = {
            **row,
            "branch_rows": [entry for entry in row.get("branch_rows", []) if entry[0] in page_rows],
            "verify_rows": page_rows,
        }
        BaseModuleTableView._mark_install_branch_offers([row], table.data)
        if row.get("selectable") and table.selection_allowed:
            row["selection_grant"] = table.selection_override(row)
        formatted_row = table.format_module_data(row)
        return JsonResponse({"status": "success", "formatted_row": formatted_row})

    @staticmethod
    def _pinned_row(table_data, device_id, ent_physical_index, row_depth):
        """Return the pinned render's row of one index; the depth separates malformed duplicates."""
        candidates = [
            candidate
            for candidate in table_data
            if candidate.get("selected_device_id") == device_id
            and candidate.get("ent_physical_index") == ent_physical_index
        ]
        return next((c for c in candidates if c.get("depth", 0) == row_depth), None) or next(iter(candidates), None)


class SingleVlanGroupVerifyView(LibreNMSPermissionMixin, NetBoxObjectPermissionMixin, CacheMixin, View):
    """
    Verify VLAN assignments for an interface against a specific VLAN group.

    When user changes the VLAN group dropdown, this endpoint re-computes
    which VLANs are "missing" (don't exist in selected group) and returns
    updated HTML for the VLANs cell with correct colors.
    """

    # A fetch() caller reads the answer, so the middleware answers with a JSON error.
    answers_json = True

    # Read-only verify endpoint that surfaces a device's interface VLAN assignments —
    # require object-view permission on the underlying Device (mirrors the other verify views).
    required_object_permissions = {"POST": [("view", Device), ("view", VLANGroup), ("view", VLAN)]}

    def post(self, request):
        data, err = parse_request_json(request)
        if err:
            return err
        # Gate BEFORE resolving the device/VLAN group so an unauthorized caller can't probe
        # device IDs (existence via 404) through this endpoint.
        if error := self.require_object_permissions_json("POST"):
            return error
        device_id = data.get("device_id")
        interface_name = data.get("interface_name")
        vlan_group_id = data.get("vlan_group_id")
        vlan_type = data.get("vlan_type", "U")  # "U" or "T"
        vid_str = data.get("vid", "") or data.get("untagged_vlan", "")

        if not device_id:
            return JsonResponse({"status": "error", "message": "No device ID provided"}, status=400)
        if not vid_str:
            return JsonResponse({"status": "error", "message": "No VID provided"}, status=400)

        # Object-scope the lookup (see SingleInterfaceVerifyView): the gate only checked model-level
        # view_device, so an out-of-scope pk must 404 rather than expose the device.
        device = self.restrict_object_or_404(Device, pk=device_id)
        try:
            vid = int(vid_str)
        except (ValueError, TypeError):
            return JsonResponse({"status": "error", "message": "Invalid VID"}, status=400)

        selected_gid = coerce_model_pk(vlan_group_id)
        if vlan_group_id not in (None, "") and selected_gid is None:
            return JsonResponse({"status": "error", "message": "Invalid VLAN group ID"}, status=400)

        # The VLANs in the selected group, and the VLANs without a group that the device may use.
        visible_vlans = self.restricted_queryset(VLAN)
        groupless_vids = set(visible_vlans.filter(groupless_vlan_q([device])).values_list("vid", flat=True))
        if selected_gid:
            vlan_group = self.restrict_object_or_404(VLANGroup, pk=selected_gid)
            group_vids = set(visible_vlans.filter(group=vlan_group).values_list("vid", flat=True))
            available_vids = group_vids | groupless_vids
        else:
            available_vids = groupless_vids

        # Compute whether VID is missing from selected group
        is_missing = vid not in available_vids
        missing_vlans = [vid] if is_missing else []

        # Get NetBox interface for comparison
        netbox_interface = device.interfaces.filter(name=interface_name).first()
        exists_in_netbox = bool(netbox_interface)

        # Get NetBox VLAN assignments (VID + group for group-aware comparison)
        netbox_untagged_vid = None
        netbox_untagged_group_id = None
        netbox_tagged_vids = set()
        netbox_tagged_group_ids = {}
        if netbox_interface:
            if netbox_interface.untagged_vlan:
                netbox_untagged_vid = netbox_interface.untagged_vlan.vid
                netbox_untagged_group_id = netbox_interface.untagged_vlan.group_id
            for v in netbox_interface.tagged_vlans.all():
                netbox_tagged_vids.add(v.vid)
                netbox_tagged_group_ids[v.vid] = v.group_id

        # Determine group match: selected group vs NetBox VLAN's actual group
        # Determine CSS class based on actual VLAN type
        if vlan_type == "U":
            # Group matches only matters when VIDs match
            group_matches = (netbox_untagged_group_id == selected_gid) if netbox_untagged_vid == vid else True
            css_class = get_untagged_vlan_css_class(
                vid, netbox_untagged_vid, exists_in_netbox, missing_vlans, group_matches
            )
        else:
            netbox_gid = netbox_tagged_group_ids.get(vid)
            group_matches = (netbox_gid == selected_gid) if vid in netbox_tagged_vids else True
            css_class = get_tagged_vlan_css_class(
                vid, netbox_tagged_vids, exists_in_netbox, missing_vlans, group_matches
            )

        # Also render formatted HTML for backward compatibility
        formatted_vlans = self._render_vlans_cell(
            vid if vlan_type == "U" else None,
            [vid] if vlan_type == "T" else [],
            missing_vlans,
            exists_in_netbox,
            netbox_untagged_vid,
            netbox_tagged_vids,
        )

        return JsonResponse(
            {
                "status": "success",
                "formatted_vlans": formatted_vlans,
                "css_class": css_class,
                "is_missing": is_missing,
            }
        )

    def _render_vlans_cell(
        self, untagged, tagged, missing_vlans, exists_in_netbox, netbox_untagged_vid, netbox_tagged_vids
    ):
        """
        Render the VLANs cell HTML with correct color coding.

        Reuses the same color logic as LibreNMSInterfaceTable.render_vlans().

        Args:
            untagged (int | None): The untagged VLAN ID.
            tagged (list[int]): The tagged VLAN IDs.
            missing_vlans (list[int]): The VLAN IDs that do not exist in NetBox.
            exists_in_netbox (bool): Whether the interface exists in NetBox.
            netbox_untagged_vid (int | None): The interface's NetBox untagged VLAN ID.
            netbox_tagged_vids (set[int]): The interface's NetBox tagged VLAN IDs.

        Returns:
            str: The rendered VLAN cell HTML.

        """
        from django.utils.safestring import mark_safe

        parts = []

        if untagged:
            css = get_untagged_vlan_css_class(untagged, netbox_untagged_vid, exists_in_netbox, missing_vlans)
            warning = get_missing_vlan_warning(untagged, missing_vlans)
            parts.append(f'<span class="{css}">{untagged}(U){warning}</span>')

        for vid in sorted(tagged):
            css = get_tagged_vlan_css_class(vid, netbox_tagged_vids, exists_in_netbox, missing_vlans)
            warning = get_missing_vlan_warning(vid, missing_vlans)
            parts.append(f'<span class="{css}">{vid}(T){warning}</span>')

        if not parts:
            return "—"

        return mark_safe(", ".join(parts))


class VerifyVlanSyncGroupView(LibreNMSPermissionMixin, NetBoxObjectPermissionMixin, View):
    """
    Verify whether a VLAN (by VID) exists in a selected VLAN group.

    Called from the VLAN sync tab when the user changes the per-row
    VLAN group dropdown. Returns the correct CSS class so the JS can
    update row colors without a full page reload.
    """

    # A fetch() caller reads the answer, so the middleware answers with a JSON error.
    answers_json = True

    # Read-only verify endpoint that surfaces NetBox VLAN existence + names, so an unauthorized
    # caller can't enumerate VLANs/groups. The device selects the VLANs without a group.
    required_object_permissions = {"POST": [("view", Device), ("view", VLAN), ("view", VLANGroup)]}

    def post(self, request):
        data, err = parse_request_json(request)
        if err:
            return err
        # Gate BEFORE resolving the VLAN group / querying VLANs (mirrors the other verify views).
        if error := self.require_object_permissions_json("POST"):
            return error
        vlan_group_id = data.get("vlan_group_id")
        vid_str = data.get("vid", "")
        librenms_name = data.get("name", "")

        if vid_str is None or vid_str == "":
            return JsonResponse({"status": "error", "message": "No VID provided"}, status=400)

        vid = normalize_vlan_vid(vid_str)
        if vid is None:
            return JsonResponse({"status": "error", "message": "Invalid VID"}, status=400)

        selected_gid = coerce_model_pk(vlan_group_id)
        if vlan_group_id not in (None, "") and selected_gid is None:
            return JsonResponse({"status": "error", "message": "Invalid VLAN group ID"}, status=400)

        device_id = coerce_model_pk(data.get("device_id"))
        if device_id is None:
            return JsonResponse({"status": "error", "message": "No device ID provided"}, status=400)
        device = self.restrict_object_or_404(Device, pk=device_id)

        visible_vlans = self.restricted_queryset(VLAN)
        if selected_gid:
            vlan_group = self.restrict_object_or_404(VLANGroup, pk=selected_gid)
            netbox_vlan = visible_vlans.filter(vid=vid, group=vlan_group).first()
        else:
            netbox_vlan = preferred_groupless_vlans(visible_vlans.filter(groupless_vlan_q([device]), vid=vid)).first()

        exists_in_netbox = bool(netbox_vlan)
        name_matches = netbox_vlan.name == librenms_name if netbox_vlan else False
        css_class = get_vlan_sync_css_class(exists_in_netbox, name_matches)
        sync_actions = data.get("sync_actions", True)
        status_html = render_vlan_sync_action(
            vid,
            exists_in_netbox,
            name_matches,
            actions_enabled=sync_actions if isinstance(sync_actions, bool) else True,
        )

        return JsonResponse(
            {
                "status": "success",
                "exists_in_netbox": exists_in_netbox,
                "name_matches": name_matches,
                "css_class": css_class,
                "netbox_vlan_name": netbox_vlan.name if netbox_vlan else None,
                "status_html": status_html,
            }
        )


class SaveVlanGroupOverridesView(
    LibreNMSPermissionMixin, NetBoxObjectPermissionMixin, LibreNMSAPIMixin, CacheMixin, View
):
    """
    Persist user VLAN-group-override selections in cache.

    When the user edits VLAN group assignments in the modal and checks
    "Apply to all interfaces", the JS posts the {vid: group_id} map here
    so that subsequent table pages render with the same choices.
    The overrides are stored with the same remaining TTL as the ports
    cache so they expire together.
    """

    # A fetch() caller reads the answer, so the middleware answers with a JSON error.
    answers_json = True

    def post(self, request):
        # Require plugin write permission to persist VLAN group overrides
        if error := self.require_write_permission_json():
            return error

        data, err = parse_request_json(request)
        if err:
            return err
        device_id = data.get("device_id")
        vid_group_map = data.get("vid_group_map", {})

        if not device_id:
            return JsonResponse({"status": "error", "message": "No device ID provided"}, status=400)
        # Configured-string-key-or-fallback, mirroring the verify views: this WRITES the
        # overrides into a server-scoped cache namespace, so a forged/non-string key must
        # neither address an arbitrary namespace nor TypeError-500 the cf lookups below.
        server_key = self.resolve_requested_server_key(data)

        # Object-scope the lookup: require_write_permission_json above only checks plugin-wide write
        # access, so without this any plugin-writer could persist VLAN overrides for a device they
        # can't even view (out-of-scope pk). Restrict fail-closes it to a 404 like a nonexistent id.
        device = self.restrict_object_or_404(Device, pk=device_id)

        # Normalise to the VC sync device so cache keys match what the sync view stored
        sync_device = get_librenms_sync_device(device, server_key=server_key)
        if sync_device is None:
            sync_device = device

        # Use the remaining TTL of the ports cache so both expire together. .ttl() is a
        # django-redis extension; degrade to None on a backend without it (e.g. LocMemCache)
        # so a non-Redis deployment gets a graceful "refresh first" 400 instead of a 500.
        ports_ttl = cache_remaining_ttl(cache, self.get_cache_key(sync_device, "ports", server_key))
        if ports_ttl is None or ports_ttl <= 0:
            return JsonResponse(
                {"status": "error", "message": "No cached port data; refresh interfaces first"},
                status=400,
            )

        # Merge with any existing overrides (user may save multiple times)
        existing = cache.get(self.get_vlan_overrides_key(sync_device, server_key)) or {}
        existing.update(vid_group_map)

        cache.set(self.get_vlan_overrides_key(sync_device, server_key), existing, timeout=ports_ttl)

        return JsonResponse({"status": "success"})


class DeviceCableTableView(BaseCableTableView):
    """Cable synchronization view for Devices."""

    model = Device

    def get_table(self, data, obj):
        """Return the appropriate cable table, selecting VC variant if needed."""
        if hasattr(obj, "virtual_chassis") and obj.virtual_chassis:
            allowed_vc_member_ids = set(
                self._viewable_queryset(Device).filter(virtual_chassis=obj.virtual_chassis).values_list("pk", flat=True)
            )
            return VCCableTable(data, device=obj, allowed_vc_member_ids=allowed_vc_member_ids)
        return LibreNMSCableTable(data, device=obj)


class DeviceIPAddressTableView(BaseIPAddressTableView):
    """IP address synchronization view for Devices."""

    model = Device


class DeviceVLANTableView(BaseVLANTableView):
    """VLAN synchronization table view for Devices."""

    model = Device


class DeviceModuleTableView(BaseModuleTableView):
    """Module/inventory synchronization view for Devices."""

    model = Device

    def get_table(self, data, obj):
        """Return the module sync table."""
        from ..base.modules_view import (
            holds_permissions,
            install_permissions,
            mismatch_preview_permissions,
            module_serial_permissions,
            move_permissions,
        )
        from ..sync.modules import module_interface_type_preview_permissions, replace_permissions

        user = self.request.user
        has_write_permission = self.has_write_permission()

        def may(permissions):
            return has_write_permission and holds_permissions(user, permissions)

        server_key = getattr(self, "_active_server_key", None) or self.librenms_api.server_key
        table_class, member_kwargs = LibreNMSModuleTable, {}
        if hasattr(obj, "virtual_chassis") and obj.virtual_chassis:
            table_class = VCModuleTable
            member_kwargs["allowed_vc_member_ids"] = set(
                self.restricted_queryset(Device)
                .filter(virtual_chassis=obj.virtual_chassis)
                .values_list("pk", flat=True)
            )
        table = table_class(
            data,
            device=obj,
            **member_kwargs,
            server_key=server_key,
            has_write_permission=has_write_permission,
            can_install_module=may(install_permissions()),
            can_change_interface=has_write_permission and user.has_perm("dcim.change_interface"),
            can_review_interface_types=(
                has_write_permission
                and user.has_perm("dcim.change_interface")
                and all(
                    user.has_perm(get_permission_for_model(model, action))
                    for action, model in module_interface_type_preview_permissions()
                )
            ),
            can_open_comparison=may(mismatch_preview_permissions()),
            can_replace_module=may(replace_permissions()),
            can_move_module=may(move_permissions()),
            can_update_module_serial=may(module_serial_permissions()),
            can_add_module_bay_template=(has_write_permission and user.has_perm("dcim.add_modulebaytemplate")),
            can_add_module_type=(has_write_permission and user.has_perm("dcim.add_moduletype")),
            can_add_carrier_rule=(
                has_write_permission and user.has_perm("netbox_librenms_plugin.add_carrierautoinstallrule")
            ),
            can_add_module_bay_mapping=(
                has_write_permission and user.has_perm("netbox_librenms_plugin.add_modulebaymapping")
            ),
            can_map_existing_bay=(
                has_write_permission
                and user.has_perm("netbox_librenms_plugin.add_modulebaymapping")
                and user.has_perm("dcim.view_device")
                and user.has_perm("dcim.view_modulebay")
            ),
            can_add_module_type_mapping=(
                has_write_permission and user.has_perm("netbox_librenms_plugin.add_moduletypemapping")
            ),
            can_change_device_type=has_write_permission and user.has_perm("dcim.change_devicetype"),
            can_add_inventory_rule=(
                has_write_permission and user.has_perm("netbox_librenms_plugin.add_inventoryignorerule")
            ),
            can_change_inventory_rule=(
                has_write_permission and user.has_perm("netbox_librenms_plugin.change_inventoryignorerule")
            ),
        )
        table.htmx_url = f"{self.request.path}?tab=modules" + (f"&server_key={server_key}" if server_key else "")
        return table
