import logging

import netaddr

from dcim.models import Device, Interface, VirtualChassis
from django.contrib import messages
from django.core import signing
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views import View
from ipam.models import VRF, IPAddress
from virtualization.models import VirtualMachine, VMInterface

from netbox_librenms_plugin.constants import OOB_INVENTORY_SOURCE, is_supported_interface_name_field
from netbox_librenms_plugin.interface_rules import PortSyncBlocked, interface_rules_for_request
from netbox_librenms_plugin.interface_sync import resolve_or_create_interface_from_port
from netbox_librenms_plugin.ip_addressing import UNAVAILABLE_VRF_MESSAGE, parse_address_with_prefix
from netbox_librenms_plugin.ip_rules import ip_rules_for_request
from netbox_librenms_plugin.librenms_api import LibreNMSIDConflictError
from netbox_librenms_plugin.librenms_ids import normalize_librenms_port_id
from netbox_librenms_plugin.server_mappings import name_match_may_be_port, read_mapping
from netbox_librenms_plugin.sync_cache import (
    SyncTab,
    apply_request_cache_transition,
    render_sync_cache_miss,
    schedule_request_cache_mutation,
)
from netbox_librenms_plugin.sync_query import page_query_url
from netbox_librenms_plugin.transactions import classify_conflict, run_transaction, saved_in_scope, update_existing_row
from netbox_librenms_plugin.utils import (
    acquire_advisory_transaction_lock,
    build_migrated_context,
    index_ip_source_interfaces,
    index_ip_sync_rows,
    index_ip_port_records,
    ip_row_port_record,
    normalize_ip_sync_row_id,
    PortDisclosure,
    resolve_create_missing_interfaces,
    resolve_interface_row_device,
    resolve_ip_source_interface,
    resolve_set_primary_ip,
    same_host,
    syncable_interface_name,
    exception_text_for,
)
from netbox_librenms_plugin.views.base.ip_addresses_view import ip_assignment_ports, ip_interface_scope
from netbox_librenms_plugin.views.mixins import (
    CacheMixin,
    LibreNMSAPIMixin,
    LibreNMSPermissionMixin,
    NetBoxObjectPermissionMixin,
)

logger = logging.getLogger(__name__)

IP_CONFLICT_SIGNING_SALT = "netbox_librenms_plugin.ip_address_conflict"


def _ip_host_lock_identity(parsed, vrf) -> str:
    """Return the advisory-lock identity for one canonical host and VRF."""
    vrf_identity = vrf.pk if vrf is not None else 0
    return f"netbox-librenms-plugin:ip-host:{parsed.ip}:vrf:{vrf_identity}"


def _acquire_ip_host_lock(parsed, vrf) -> None:
    """Serialize writes for one canonical host and VRF."""
    acquire_advisory_transaction_lock(_ip_host_lock_identity(parsed, vrf))


def vrf_create_lock_identity(name):
    """Return the advisory lock identity that serializes creating a VRF with *name*."""
    return f"netbox-librenms-plugin:vrf-create:{name}"


class _PrimaryIPNotEligible(Exception):
    """NetBox would refuse the matched interface as the owner's primary IP interface."""


def _primary_ip_interface_is_eligible(owner, interface):
    """
    Return whether NetBox accepts an address on *interface* as the primary IP of *owner*.

    ``_build_interface_maps`` indexes ALL VC member interfaces, so *interface* can belong to a
    sibling member. NetBox's ``Device.clean()`` accepts a primary IP on any same-VC member's
    non-mgmt-only interface (``vc_interfaces(if_master=False)``), so only an interface outside the
    owner's VC, or a sibling's mgmt-only interface, is refused.
    """
    return not (
        isinstance(owner, Device)
        and isinstance(interface, Interface)
        and interface.device_id != owner.pk
        and not (
            owner.virtual_chassis_id is not None
            and interface.device is not None
            and interface.device.virtual_chassis_id == owner.virtual_chassis_id
            and not interface.mgmt_only
        )
    )


class SyncIPAddressesView(LibreNMSPermissionMixin, NetBoxObjectPermissionMixin, LibreNMSAPIMixin, CacheMixin, View):
    """Synchronize IP addresses from LibreNMS cache into NetBox."""

    required_object_permissions = {
        "POST": [
            ("add", IPAddress),
            ("change", IPAddress),
        ],
    }

    @staticmethod
    def _create_missing_interfaces(request):
        """Return true when this request may materialize missing interfaces."""
        return resolve_create_missing_interfaces(request)

    def _required_permissions(self, object_type):
        """
        Return the POST permissions, narrowed to the owner model this request targets.

        The owner and target interfaces are resolved through restricted querysets, so their view
        permissions belong in the gate. They cannot be declared statically because one view serves
        both Devices and VirtualMachines.

        Args:
            object_type (str): ``"device"`` or ``"virtualmachine"`` from the URL.

        Returns:
            dict: The ``required_object_permissions`` mapping for this request.

        """
        if object_type == "device":
            owner_model = Device
            interface_model = Interface
        elif object_type == "virtualmachine":
            owner_model = VirtualMachine
            interface_model = VMInterface
        else:
            raise Http404("Invalid object type.")

        perms = [
            ("view", owner_model),
            ("view", interface_model),
            *type(self).required_object_permissions["POST"],
        ]
        if resolve_set_primary_ip(self.request):
            perms.append(("change", owner_model))
        if self._create_missing_interfaces(self.request):
            perms.extend((("add", interface_model), ("change", interface_model)))
        # A per-row VRF is resolved by client-supplied id through a restricted queryset. Only
        # demand its view permission when one is actually posted, so the common no-VRF sync
        # is not gated on a permission it never uses.
        if any(key.startswith("vrf_") and value for key, value in self.request.POST.items()):
            perms.append(("view", VRF))
        return {"POST": perms}

    def get_selected_ips(self, request):
        """Return unique selected canonical IP row identifiers from POST data."""
        sync_one = request.POST.get("sync_one")
        if sync_one:
            return [sync_one]
        return list(dict.fromkeys(value for value in request.POST.getlist("select") if value))

    def get_vrf_selection(self, request, ip_address):
        """Return the selected VRF, or None only when the row requests no VRF."""
        vrf_id = request.POST.get(f"vrf_{ip_address}")

        if not vrf_id:
            return None

        try:
            return self.restricted_queryset(VRF).get(pk=vrf_id)
        except (VRF.DoesNotExist, TypeError, ValueError):
            raise ValueError(UNAVAILABLE_VRF_MESSAGE) from None

    def get_cached_ip_snapshot(self, obj, *, require_create_metadata=False):
        """Return the cached LibreNMS IP snapshot when it satisfies the requested contract."""
        server_key = getattr(self, "_post_server_key", None) or self.librenms_api.server_key
        cached_data = cache.get(self.get_cache_key(obj, "ip_addresses", server_key))
        if not isinstance(cached_data, dict) or not isinstance(cached_data.get("ip_addresses"), list):
            return None
        if require_create_metadata and (
            not isinstance(cached_data.get("ports_by_id"), dict)
            or not is_supported_interface_name_field(cached_data.get("interface_name_field"))
        ):
            return None
        return cached_data

    @staticmethod
    def _owner_action(request):
        """Return the action the sync needs on the owner: ``change`` when it sets the Primary IP, else ``view``."""
        return "change" if resolve_set_primary_ip(request) else "view"

    def get_object(self, object_type, pk, action="view"):
        """Return the Device or VirtualMachine instance for the given type and pk (object-scoped)."""
        if object_type == "device":
            return self.restrict_object_or_404(Device, action, pk=pk)
        if object_type == "virtualmachine":
            return self.restrict_object_or_404(VirtualMachine, action, pk=pk)
        raise Http404("Invalid object type.")

    def get_ip_tab_url(self, obj):
        """Return the URL for the IP addresses sync tab, with the page query the request carries."""
        if isinstance(obj, Device):
            url_name = "plugins:netbox_librenms_plugin:device_librenms_sync"
        else:
            url_name = "plugins:netbox_librenms_plugin:vm_librenms_sync"
        # Resolve the server_key to scope the redirect back to a working tab. Prefer the
        # POST-resolved key; without it (the failed-rebind path, which redirects before
        # _post_server_key is assigned) read the librenms_api property, which reuses an already
        # bound client and otherwise builds the active/default one. Swallow a construction failure
        # (a misconfigured default) so we still redirect gracefully instead of raising. The
        # redirect must carry the resolved server_key (see test_unknown_server_key_errors_without_500).
        server_key = getattr(self, "_post_server_key", None)
        if not server_key:
            try:
                server_key = self.librenms_api.server_key
            except Exception:  # a redirect helper must degrade, never 500 (misconfigured default)
                server_key = None
        # The action URL carries the page query, so the tab comes back with every tab's filters and page.
        return page_query_url(
            self.request, reverse(url_name, args=[obj.pk]), {"tab": "ipaddresses", "server_key": server_key}
        )

    def redirect_to_ip_tab(self, request, obj):
        """Reload the full sync page for HTMX requests, or redirect a normal request."""
        url = self.get_ip_tab_url(obj)
        if request.htmx:
            return HttpResponse("", headers={"HX-Redirect": url})
        return redirect(url)

    def post(self, request, object_type, pk):  # noqa: C901
        """Sync selected IP addresses from LibreNMS into NetBox."""
        # Check both plugin write and NetBox object permissions (owner read included).
        self.required_object_permissions = self._required_permissions(object_type)
        if error := self.require_all_permissions("POST"):
            return error

        obj = self.get_object(object_type, pk, self._owner_action(request))

        # Rebind the cached API client to the POSTed server so live lookups (e.g. the
        # management-IP fetch for Set-Primary-IP) hit the same LibreNMS instance the cached
        # rows came from. The key comes from request POST, so a stale/tampered request could
        # carry an unknown key — surface a user-facing error instead of a 500. (Uses the
        # shared mixin helper, which also resolves/normalizes the key.)
        post_server_key = self.rebind_api_for_posted_server(request.POST)
        if post_server_key is None:
            messages.error(request, "Selected LibreNMS server is no longer configured.")
            return self.redirect_to_ip_tab(request, obj)
        self._post_server_key = post_server_key
        # Another object can claim the ID of the snapshot after the refresh.
        if (refusal := self.snapshot_subject_refusal(obj)) is not None:
            messages.error(request, refusal)
            return self.redirect_to_ip_tab(request, obj)

        cached_snapshot = self.get_cached_ip_snapshot(
            obj,
            require_create_metadata=self._create_missing_interfaces(request),
        )

        # A refresh that finds no IPs still writes a valid snapshot, so only a genuine miss (None)
        # is a cache miss. An empty list is a real result and goes through the selection path,
        # which reports that nothing was selected.
        if cached_snapshot is None:
            if response := render_sync_cache_miss(
                request,
                "IP Addresses",
                retarget="#ipaddress-sync-content",
            ):
                return response
            messages.error(request, "Cache has expired. Please refresh the IP data.")
            return self.redirect_to_ip_tab(request, obj)
        cached_ips = cached_snapshot["ip_addresses"]

        force_intents, intent_errors = self._load_force_intents(request, obj, object_type, post_server_key)
        if request.POST.get("force_all"):
            selected_ips = list(force_intents)
        elif request.POST.getlist("force_conflict"):
            # The checkbox and its signed intent post together, but an expired intent drops out of
            # force_intents while the checkbox value survives. The confirmation form carries no
            # vrf_<row_id> field, so such a row would be classified against the Global VRF instead
            # of the one the user confirmed. Keep only rows whose intent is still valid.
            confirmed = set()
            for value in request.POST.getlist("force_conflict"):
                try:
                    confirmed.add(normalize_ip_sync_row_id(value))
                except ValueError:
                    continue
            selected_ips = [row_id for row_id in force_intents if row_id in confirmed]
        else:
            selected_ips = self.get_selected_ips(request)

        if not selected_ips:
            if intent_errors:
                for error in dict.fromkeys(intent_errors.values()):
                    messages.error(request, error)
                return self.redirect_to_ip_tab(request, obj)
            messages.error(request, "No IP addresses selected for synchronization.")
            return self.redirect_to_ip_tab(request, obj)

        try:
            results = self.process_ip_sync(
                request,
                selected_ips,
                cached_ips,
                obj,
                object_type,
                force_intents=force_intents,
                cached_ports_by_id=cached_snapshot.get("ports_by_id") or {},
                bound_ports_by_id=cached_snapshot.get("bound_ports_by_id") or {},
                interface_name_field=cached_snapshot.get("interface_name_field"),
            )
        except LibreNMSIDConflictError as exc:
            messages.error(request, self.scoped_lookup_message(exc))
            return self.redirect_to_ip_tab(request, obj)
        self.display_sync_results(request, results)
        for error in dict.fromkeys(intent_errors.values()):
            messages.error(request, error)

        if results["mutated"]:
            schedule_request_cache_mutation(
                request,
                obj,
                SyncTab.IP_ADDRESSES,
                post_server_key,
                source_fragment_required=bool(results["conflicts"]),
            )

        if results["conflicts"]:
            conflict_context = {
                "conflicts": results["conflicts"],
                "has_forceable_conflicts": any(conflict["forceable"] for conflict in results["conflicts"]),
                "object_type": object_type,
                "object": obj,
                "server_key": post_server_key,
                "set_primary_ip": resolve_set_primary_ip(request),
                "create_missing_interfaces": resolve_create_missing_interfaces(request),
                "cancel_url": self.get_ip_tab_url(obj),
            }
            if not request.htmx:
                conflict_context["full_page"] = True
                response = render(
                    request,
                    "netbox_librenms_plugin/ip_address_conflicts_page.html",
                    conflict_context,
                )
            else:
                response = render(
                    request,
                    "netbox_librenms_plugin/htmx/ip_address_conflicts.html",
                    conflict_context,
                )
            return apply_request_cache_transition(request, response)

        return apply_request_cache_transition(request, self.redirect_to_ip_tab(request, obj))

    @staticmethod
    def _interface_identity(interface):
        """Return a signed-payload-safe interface identity."""
        return {"model": interface._meta.label_lower, "pk": str(interface.pk)}

    @staticmethod
    def _ip_state(ip_obj):
        """Return the mutable IP state protected by a conflict intent."""
        return {
            "address": str(ip_obj.address),
            "vrf_id": ip_obj.vrf_id,
            "assigned_object_type_id": ip_obj.assigned_object_type_id,
            "assigned_object_id": str(ip_obj.assigned_object_id) if ip_obj.assigned_object_id is not None else None,
        }

    def _load_force_intents(self, request, obj, object_type, server_key):
        """Validate submitted conflict intents and return them by canonical row id."""
        intents = {}
        errors = {}
        for token in request.POST.getlist("conflict_intent"):
            try:
                payload = signing.loads(token, salt=IP_CONFLICT_SIGNING_SALT, max_age=3600)
                row_id = normalize_ip_sync_row_id(payload["row_id"])
                if (
                    payload.get("object_type") != object_type
                    or str(payload.get("object_pk")) != str(obj.pk)
                    or payload.get("server_key") != server_key
                ):
                    raise signing.BadSignature("Conflict intent belongs to another sync context.")
                if row_id in intents:
                    raise signing.BadSignature("Duplicate conflict intent.")
                intents[row_id] = payload
            except (KeyError, TypeError, ValueError, signing.BadSignature, signing.SignatureExpired):
                errors["unknown"] = (
                    "IP address confirmation is invalid or has expired. Refresh the IP data and try again."
                )
        return intents, errors

    def get_management_ip(self, obj):
        """
        Return the LibreNMS management/polling IP for *obj*, or None.

        Used to decide which synced IP (if any) should become the object's
        Primary IP. Transport and response failures yield None. An assignment
        conflict stops the sync so the caller can report its conflicting owner.

        Args:
            obj (Device | VirtualMachine): The object whose management IP to read.

        Returns:
            str | None: The management/polling IP, or None if the lookup fails or has no result.

        Raises:
            LibreNMSIDConflictError: If discovery finds an ID owned by another object.
            TransactionConflict: If another operation holds the claim that discovery needs.

        """
        try:
            librenms_id, lookup_error = self.resolve_librenms_id(obj)
            if lookup_error is not None:
                # Carry the conflicting object across the re-raise, or the render site below can
                # no longer tell a permitted viewer which object holds the ID.
                raise LibreNMSIDConflictError(
                    lookup_error.message,
                    conflict=lookup_error.conflict,
                    named_message=lookup_error.named_message,
                )
            if not librenms_id:
                return None
            # get_live_device_info reads live (uncached): this feeds the Primary-IP write decision,
            # so it must read the current management IP, not a stale sync-tab snapshot.
            success, info = self.get_live_device_info(librenms_id)
            # get_device_info returns (True, ...) only after its own dict check, so a truthy
            # success already guarantees a dict payload here.
            if not success:
                return None
            ip = info.get("ip")
            # Guard the type explicitly (like _resolve_management_ip in ip_addresses_view) rather
            # than letting a non-string ip raise AttributeError into the broad except below: a
            # malformed non-string ip is "no management IP", not an unexpected failure to swallow.
            if not isinstance(ip, str):
                return None
            return ip.strip() or None
        except LibreNMSIDConflictError:
            raise
        except Exception as exc:
            if classify_conflict(exc):
                raise
            logger.warning("Management IP lookup failed for %s: %s", obj, exc, exc_info=True)
            return None

    @staticmethod
    def _same_host(a, b):
        """Report whether two address strings refer to the same host IP."""
        return same_host(a, b)

    def _build_interface_maps(self, obj, server_key):
        """
        Index the object's *current* interfaces by LibreNMS port id and by name.

        Used to re-resolve the target interface at sync time instead of trusting the cached
        ``interface_url`` (see ``_match_interface``).

        For a Device in a Virtual Chassis, authorized member interfaces are indexed (not just the
        viewed member's), matching the shared stable-ID interface resolver:
        LibreNMS treats a VC as one logical device, so a VC member IP can legitimately resolve to an
        interface on another member by stable port id. For the name fallback the viewed object's own
        interface wins. A name shared only by sibling members (none on the viewed object) stays
        ambiguous (None) so the address can't silently rebind to an arbitrary member; duplicate port
        ids are always ambiguous.

        Args:
            obj (Device | VirtualMachine): The synced object whose current interfaces to index.
            server_key (str): LibreNMS server key scoping the per-server librenms_id lookup.

        Returns:
            tuple[dict, dict, dict]: The (by_librenms_id, by_name, by_pk) maps; an ambiguous
                id/name key maps to None. ``by_pk`` keys the same interface set by string PK so a
                cached ``interface_url`` (which survives a rename) can still resolve the target.

        """
        _owners, interfaces = ip_interface_scope(self, obj)
        return index_ip_source_interfaces(interfaces, server_key, obj.pk if isinstance(obj, Device) else None)

    @staticmethod
    def _match_interface(ip_data, by_librenms_id, by_name, by_pk=None, *, server_key):
        """
        Resolve the NetBox interface for a cached IP row against current state.

        The cached ``interface_url`` is enrichment captured when the rows were fetched, so an
        interface synced *afterwards* is missed and the sync would wrongly report "no interface"
        until a manual cache refresh. The rendered table re-enriches on every load (so it already
        shows the link); matching here on the stable LibreNMS port id (preferred), then interface
        name, then the cached ``interface_url`` PK keeps the sync consistent with what the user
        sees. The PK fallback is what recovers a *renamed* interface that has no stored port id
        (e.g. the common VMInterface case): its name no longer matches the cached LibreNMS name,
        but the PK in ``interface_url`` survives the rename — without it the row is silently
        skipped (regression vs. the pre-refactor code that resolved purely by ``interface_url``).

        Args:
            ip_data (dict): The cached IP row (carries ``port_id``, ``interface_name`` and
                ``interface_url``).
            by_librenms_id (dict): Current interfaces keyed by LibreNMS port id (str).
            by_name (dict): Current interfaces keyed by name.
            by_pk (dict | None): Current interfaces keyed by string PK, scoped to the object's own
                (and VC members') interfaces; used for the rename-safe ``interface_url`` fallback.
            server_key (str): The server the maps were built for; a name or PK match bound to a
                different port on it is refused.

        Returns:
            Interface | VMInterface | None: The matched interface, or None if none resolves.

        """
        return resolve_ip_source_interface(ip_data, by_librenms_id, by_name, by_pk, server_key=server_key)

    def _lock_interface_owner_scope(self, obj):
        """Lock the current interface-owner scope in the shared chassis-first order."""
        if isinstance(obj, VirtualMachine):
            locked = self.restricted_queryset(VirtualMachine).select_for_update(of=("self",)).filter(pk=obj.pk).first()
            return locked, [locked] if locked is not None else []

        virtual_chassis_id = obj.virtual_chassis_id
        owner_ids = {obj.pk}
        if virtual_chassis_id is not None:
            locked_chassis = self.relock_scoped_row(VirtualChassis, pk=virtual_chassis_id)
            if locked_chassis is None:
                return None, []
            owner_ids.update(Device.objects.filter(virtual_chassis_id=virtual_chassis_id).values_list("pk", flat=True))
        locked_by_id = {
            device.pk: device
            for device in self.restricted_queryset(Device)
            .select_for_update(of=("self",))
            .filter(pk__in=owner_ids)
            .order_by("pk")
        }
        locked_obj = locked_by_id.get(obj.pk)
        if locked_obj is None or locked_obj.virtual_chassis_id != virtual_chassis_id:
            return None, []
        members = [device for device in locked_by_id.values() if device.virtual_chassis_id == virtual_chassis_id]
        return locked_obj, members

    def _build_interface_creation_state(self, obj, server_key):
        """Lock one interface-owner scope and materialize its current interface catalog."""
        locked_obj, locked_members = self._lock_interface_owner_scope(obj)
        if locked_obj is None:
            raise ValueError("The interface owner is no longer available in your view scope.")

        state = {
            "locked_obj": locked_obj,
            "locked_members": locked_members,
            "members_by_id": {member.pk: member for member in locked_members},
            "members_by_position": (
                {member.vc_position: member for member in locked_members if member.vc_position is not None}
                if isinstance(locked_obj, Device)
                else {}
            ),
            "interfaces_by_port_id": {},
        }
        if isinstance(locked_obj, Device):
            current_interfaces = list(
                Interface.objects.filter(device_id__in=state["members_by_id"]).select_related("device")
            )
            for interface in current_interfaces:
                bound_id = read_mapping(interface).own_id(server_key)
                if bound_id is not None:
                    state["interfaces_by_port_id"].setdefault(bound_id, []).append(interface)
        return state

    def _create_interface_for_ip(
        self,
        obj,
        ip_data,
        cached_ports_by_id,
        interface_name_field,
        server_key,
        interfaces_by_librenms_id,
        interface_creation_state=None,
    ):
        """Create one missing interface from the cached port that owns an IP row."""
        if not is_supported_interface_name_field(interface_name_field):
            raise ValueError("The cached interface naming field is missing or invalid. Refresh the IP data.")
        port = ip_row_port_record(cached_ports_by_id, ip_data.get("port_id"))
        if port is None or port.get("_source") == OOB_INVENTORY_SOURCE:
            raise ValueError("The cached LibreNMS port is missing or ambiguous. Refresh the IP data.")
        if normalize_librenms_port_id(port.get("port_id")) != normalize_librenms_port_id(ip_data.get("port_id")):
            raise ValueError("The cached LibreNMS port identity changed. Refresh the IP data.")
        interface_name = port.get(interface_name_field)
        same_name_port_ids = {
            normalize_librenms_port_id(candidate.get("port_id"))
            for candidate in cached_ports_by_id.values()
            if isinstance(candidate, dict) and candidate.get(interface_name_field) == interface_name
        }
        same_name_port_ids.discard(None)
        # The name rule lives in one helper, so this reader cannot drift from the writer that
        # created the row; ambiguity stays a separate concern. The limit is per writer model.
        name_model = Interface if isinstance(obj, Device) else VMInterface
        if syncable_interface_name(port, interface_name_field, name_model) is None or len(same_name_port_ids) != 1:
            raise ValueError("The cached LibreNMS interface name is missing or ambiguous. Refresh the IP data.")

        if interface_creation_state is None:
            interface_creation_state = self._build_interface_creation_state(obj, server_key)
        locked_obj = interface_creation_state["locked_obj"]
        if isinstance(locked_obj, Device):
            owner = resolve_interface_row_device(
                locked_obj,
                port,
                interface_name_field,
                interfaces_by_port_id=interface_creation_state["interfaces_by_port_id"],
                members_by_position=interface_creation_state["members_by_position"],
                members_by_id=interface_creation_state["members_by_id"],
                return_device_on_failure=False,
            )
            if owner is None or owner.pk not in interface_creation_state["members_by_id"]:
                raise ValueError("The LibreNMS port does not identify one viewable chassis member.")
            if read_mapping(locked_obj).migrated_to(server_key) or read_mapping(owner).migrated_to(server_key):
                raise ValueError("The interface owner is read-only because it was migrated.")
            interface_model = Interface
        else:
            owner = locked_obj
            interface_model = VMInterface

        # Raises PortSyncBlocked before any write when the rules refuse the port for this owner.
        interface = resolve_or_create_interface_from_port(
            owner,
            port,
            rules=interface_rules_for_request(self.request),
            server_key=server_key,
            interface_name_field=interface_name_field,
            addable_queryset=self.restricted_queryset(interface_model, "add"),
            changeable_queryset=self.restricted_queryset(interface_model, "change"),
            viewable_queryset=self.restricted_queryset(interface_model, "view"),
        )
        port_id_key = str(normalize_librenms_port_id(port.get("port_id")))
        interfaces_by_librenms_id[port_id_key] = interface
        interface_creation_state["interfaces_by_port_id"].setdefault(
            normalize_librenms_port_id(port.get("port_id")), []
        ).append(interface)
        return interface, interface_creation_state

    def _lock_target_interface(self, obj, interface, interface_creation_state=None):
        """
        Lock and recheck the current interface owner before an IP assignment.

        Returns:
            tuple: ``(locked_interface, locked_owner)``, or ``(None, None)`` when the interface
                left the owner scope.

        """
        if interface_creation_state is None:
            locked_obj, locked_owners = self._lock_interface_owner_scope(obj)
        else:
            locked_obj = interface_creation_state["locked_obj"]
            locked_owners = interface_creation_state["locked_members"]
        if locked_obj is None:
            return None, None
        if isinstance(locked_obj, Device):
            if not isinstance(interface, Interface):
                return None, None
            allowed_owner_ids = {owner.pk for owner in locked_owners}
            locked_interface = (
                self.restricted_queryset(Interface, "view")
                .select_for_update(of=("self",))
                .filter(pk=interface.pk)
                .first()
            )
            if locked_interface is None or locked_interface.device_id not in allowed_owner_ids:
                return None, None
            owner = {owner.pk: owner for owner in locked_owners}[locked_interface.device_id]
            server_key = getattr(self, "_post_server_key", None) or self.librenms_api.server_key
            if read_mapping(locked_obj).migrated_to(server_key) or read_mapping(owner).migrated_to(server_key):
                raise ValueError("The interface owner is read-only because it was migrated.")
            return locked_interface, owner
        if not isinstance(interface, VMInterface):
            return None, None
        locked_interface = (
            self.restricted_queryset(VMInterface, "view")
            .select_for_update(of=("self",))
            .filter(pk=interface.pk)
            .first()
        )
        if locked_interface is None or locked_interface.virtual_machine_id != locked_obj.pk:
            return None, None
        return locked_interface, locked_obj

    def _set_primary_ip(self, obj, ip_obj, interface):
        """
        Point ``obj.primary_ip4``/``primary_ip6`` (by family) at *ip_obj*, on *interface*.

        The owner row is read, checked and written under its lock, from the caller's change scope.
        NetBox validates the whole owner, so an owner that NetBox refuses fails the write.

        Args:
            obj (Device | VirtualMachine): The object whose primary IP to set.
            ip_obj (IPAddress): The address to set as primary, assigned to *interface*.
            interface (Interface | VMInterface): The interface that holds *ip_obj*.

        Returns:
            bool: True if the primary IP changed, False if it was already set.

        Raises:
            _PrimaryIPNotEligible: NetBox would refuse *interface* for the owner's primary IP.
            ValueError: NetBox refuses the owner; the text is safe for the user.

        """
        field = "primary_ip6" if ip_obj.family == 6 else "primary_ip4"
        changed = False

        def point_at_ip(owner):
            nonlocal changed
            if not _primary_ip_interface_is_eligible(owner, interface):
                raise _PrimaryIPNotEligible
            if getattr(owner, f"{field}_id") == ip_obj.pk:
                return False
            setattr(owner, field, ip_obj)
            changed = True

        try:
            update_existing_row(self.restricted_queryset(type(obj), "change").filter(pk=obj.pk), point_at_ip)
        except ValidationError as exc:
            raise ValueError(f"Primary IP not set: {exception_text_for(exc, type(obj), self.request.user)}") from None
        return changed

    @staticmethod
    def _cached_ip_index(cached_ips):
        """Index current source evidence through the table's shared identity rules."""
        return index_ip_sync_rows(cached_ips)

    def _prelock_ip_hosts(self, request, selected_ips, cached_index, duplicate_cached_rows, force_intents):
        """
        Acquire every valid batch host lock in one deterministic order.

        The transaction remains open across the batch. Acquire host advisory locks before the
        first Device, virtual-chassis, VM, or interface row lock so opposite row orders cannot
        hold one host lock while waiting for a shared owner scope.

        Args:
            request (HttpRequest): The request that contains the VRF selections.
            selected_ips (list[str]): The selected cached IP row identifiers.
            cached_index (dict[str, dict]): The cached rows indexed by canonical CIDR.
            duplicate_cached_rows (set[str]): The canonical row identifiers that occur more than once.
            force_intents (dict[str, dict]): The confirmed IP changes indexed by canonical row identifier.

        Returns:
            set[str]: The acquired advisory lock identities.

        """
        lock_entries = {}
        for selected_ip in selected_ips:
            try:
                row_id = normalize_ip_sync_row_id(selected_ip)
                if row_id in duplicate_cached_rows or row_id not in cached_index:
                    continue
                parsed = parse_address_with_prefix(cached_index[row_id]["ip_with_mask"])
                force_payload = force_intents.get(row_id)
                vrf = (
                    self._resolve_vrf_id(force_payload.get("target_vrf_id"))
                    if force_payload is not None
                    else self.get_vrf_selection(request, row_id)
                )
            except (TypeError, ValueError):
                # The row will report its existing per-row validation error in the main loop.
                continue
            lock_identity = _ip_host_lock_identity(parsed, vrf)
            lock_entries[lock_identity] = (parsed, vrf)

        for lock_identity in sorted(lock_entries):
            parsed, vrf = lock_entries[lock_identity]
            _acquire_ip_host_lock(parsed, vrf)
        return set(lock_entries)

    @staticmethod
    def _vrf_label(vrf):
        """Return a user-facing VRF label."""
        return vrf.name if vrf is not None else "Global"

    def _conflict_intent(self, *, row_id, obj, object_type, server_key, interface, vrf, ip_obj, kind):
        """Sign the complete state required to confirm one destructive IP change."""
        payload = {
            "row_id": row_id,
            "object_type": object_type,
            "object_pk": str(obj.pk),
            "server_key": server_key,
            "target_interface": self._interface_identity(interface),
            "target_vrf_id": vrf.pk if vrf is not None else None,
            "ip_pk": str(ip_obj.pk),
            "ip_state": self._ip_state(ip_obj),
            "kind": kind,
        }
        return signing.dumps(payload, salt=IP_CONFLICT_SIGNING_SALT, compress=True)

    def _resolve_vrf_id(self, vrf_id):
        """Resolve a signed or posted VRF id through the current view scope."""
        if vrf_id is None:
            return None
        try:
            return self.restricted_queryset(VRF).get(pk=vrf_id)
        except (VRF.DoesNotExist, TypeError, ValueError):
            raise ValueError(UNAVAILABLE_VRF_MESSAGE) from None

    @staticmethod
    def _host_rows(vrf, parsed):
        """Return current rows for one host inside one VRF."""
        return list(IPAddress.objects.filter(address__net_host=str(parsed.ip), vrf=vrf).order_by("pk"))

    def _build_conflict(
        self,
        *,
        row_id,
        obj,
        object_type,
        server_key,
        interface,
        vrf,
        reason,
        ip_obj=None,
        kind=None,
    ):
        """Return one user-facing conflict and its signed force intent when safe."""
        conflict = {
            "row_id": row_id,
            "address": row_id.partition("@")[0],
            "target_interface": str(interface),
            "target_vrf": self._vrf_label(vrf),
            "reason": reason,
            "forceable": ip_obj is not None and kind is not None,
            "intent": "",
        }
        if conflict["forceable"]:
            conflict["intent"] = self._conflict_intent(
                row_id=row_id,
                obj=obj,
                object_type=object_type,
                server_key=server_key,
                interface=interface,
                vrf=vrf,
                ip_obj=ip_obj,
                kind=kind,
            )
        return conflict

    def _classify_ip_change(self, *, row_id, parsed, ip_data, obj, object_type, server_key, interface, vrf):
        """Classify a current VRF-scoped IP state without mutating it."""
        target_rows = self._host_rows(vrf, parsed)
        exact_rows = [row for row in target_rows if parse_address_with_prefix(str(row.address)) == parsed]
        other_prefix_rows = [row for row in target_rows if parse_address_with_prefix(str(row.address)) != parsed]

        if other_prefix_rows:
            if len(other_prefix_rows) == 1 and not exact_rows:
                existing_ip = other_prefix_rows[0]
                if not self.restricted_queryset(IPAddress, "change").filter(pk=existing_ip.pk).exists():
                    return (
                        None,
                        None,
                        self._build_conflict(
                            row_id=row_id,
                            obj=obj,
                            object_type=object_type,
                            server_key=server_key,
                            interface=interface,
                            vrf=vrf,
                            reason="The existing IP address is outside your change scope.",
                        ),
                    )
                return (
                    None,
                    None,
                    self._build_conflict(
                        row_id=row_id,
                        obj=obj,
                        object_type=object_type,
                        server_key=server_key,
                        interface=interface,
                        vrf=vrf,
                        reason=(
                            f"Change the existing IP address from {existing_ip.address} to {parsed} "
                            "because it has a different prefix length, and assign it to the selected interface."
                        ),
                        ip_obj=existing_ip,
                        kind="change_prefix",
                    ),
                )
            return (
                None,
                None,
                self._build_conflict(
                    row_id=row_id,
                    obj=obj,
                    object_type=object_type,
                    server_key=server_key,
                    interface=interface,
                    vrf=vrf,
                    reason="The destination VRF already contains this host with a different prefix length.",
                ),
            )
        if len(exact_rows) > 1:
            return (
                None,
                None,
                self._build_conflict(
                    row_id=row_id,
                    obj=obj,
                    object_type=object_type,
                    server_key=server_key,
                    interface=interface,
                    vrf=vrf,
                    reason="The destination VRF contains duplicate matching IP addresses.",
                ),
            )
        if exact_rows:
            existing_ip = exact_rows[0]
            if existing_ip.assigned_object == interface:
                return existing_ip, "unchanged", None
            if not self.restricted_queryset(IPAddress, "change").filter(pk=existing_ip.pk).exists():
                return (
                    None,
                    None,
                    self._build_conflict(
                        row_id=row_id,
                        obj=obj,
                        object_type=object_type,
                        server_key=server_key,
                        interface=interface,
                        vrf=vrf,
                        reason="The existing IP address is outside your change scope.",
                    ),
                )
            return (
                None,
                None,
                self._build_conflict(
                    row_id=row_id,
                    obj=obj,
                    object_type=object_type,
                    server_key=server_key,
                    interface=interface,
                    vrf=vrf,
                    reason="Reassign the existing IP address to the selected interface.",
                    ip_obj=existing_ip,
                    kind="reassign",
                ),
            )

        source_pk = ip_data.get("netbox_ip_id")
        if source_pk is not None:
            exact_rows_across_vrfs = list(IPAddress.objects.filter(address=str(parsed)).order_by("pk"))
            source_ip = next((row for row in exact_rows_across_vrfs if str(row.pk) == str(source_pk)), None)
            if source_ip is None:
                return (
                    None,
                    None,
                    self._build_conflict(
                        row_id=row_id,
                        obj=obj,
                        object_type=object_type,
                        server_key=server_key,
                        interface=interface,
                        vrf=vrf,
                        reason="The previously matched IP address changed. Refresh the IP data.",
                    ),
                )
            if not self.restricted_queryset(IPAddress, "change").filter(pk=source_ip.pk).exists():
                return (
                    None,
                    None,
                    self._build_conflict(
                        row_id=row_id,
                        obj=obj,
                        object_type=object_type,
                        server_key=server_key,
                        interface=interface,
                        vrf=vrf,
                        reason="The existing IP address is outside your change scope.",
                    ),
                )
            return (
                None,
                None,
                self._build_conflict(
                    row_id=row_id,
                    obj=obj,
                    object_type=object_type,
                    server_key=server_key,
                    interface=interface,
                    vrf=vrf,
                    reason=f"Move the existing IP address to {self._vrf_label(vrf)} and assign it to the selected interface.",
                    ip_obj=source_ip,
                    kind="move_vrf",
                ),
            )

        ip_obj = IPAddress.objects.create(
            # netaddr, as NetBox loads it: post_save receivers and NetBox 4.4's Device.clean() read this value.
            address=netaddr.IPNetwork(str(parsed)),
            assigned_object=interface,
            status="active",
            vrf=vrf,
        )
        return ip_obj, "created", None

    def _apply_confirmed_ip_change(self, *, row_id, parsed, payload, interface, vrf):
        """Recheck and apply one signed IP change while the target row is locked."""
        if payload.get("target_interface") != self._interface_identity(interface):
            raise ValueError("The target interface changed. Refresh the IP data and try again.")
        if payload.get("target_vrf_id") != (vrf.pk if vrf is not None else None):
            raise ValueError("The target VRF changed. Refresh the IP data and try again.")

        kind = payload.get("kind")
        target_vrf_id = vrf.pk if vrf is not None else None

        def apply(ip_obj):
            if payload.get("ip_state") != self._ip_state(ip_obj):
                raise ValueError(
                    "The existing IP address changed after confirmation. Refresh the IP data and try again."
                )
            if kind != "change_prefix" and parse_address_with_prefix(str(ip_obj.address)) != parsed:
                raise ValueError(
                    "The existing IP address changed after confirmation. Refresh the IP data and try again."
                )

            target_rows = self._host_rows(vrf, parsed)
            exact_rows = [row for row in target_rows if parse_address_with_prefix(str(row.address)) == parsed]
            other_prefix_rows = [row for row in target_rows if parse_address_with_prefix(str(row.address)) != parsed]
            if other_prefix_rows and kind != "change_prefix":
                raise ValueError("The destination VRF now contains this host with a different prefix length.")

            if kind == "reassign":
                if len(exact_rows) != 1 or exact_rows[0].pk != ip_obj.pk or ip_obj.vrf_id != target_vrf_id:
                    raise ValueError(
                        "The destination VRF changed after confirmation. Refresh the IP data and try again."
                    )
            elif kind == "move_vrf":
                if exact_rows or ip_obj.vrf_id == target_vrf_id:
                    raise ValueError(
                        "The destination VRF changed after confirmation. Refresh the IP data and try again."
                    )
                ip_obj.vrf = vrf
            elif kind == "change_prefix":
                if (
                    exact_rows
                    or len(other_prefix_rows) != 1
                    or other_prefix_rows[0].pk != ip_obj.pk
                    or ip_obj.vrf_id != target_vrf_id
                ):
                    raise ValueError(
                        "The destination VRF changed after confirmation. Refresh the IP data and try again."
                    )
                ip_obj.address = netaddr.IPNetwork(str(parsed))
            else:
                raise ValueError("IP address confirmation is invalid. Refresh the IP data and try again.")
            ip_obj.assigned_object = interface

        try:
            return update_existing_row(
                self.restricted_queryset(IPAddress, "change").filter(pk=payload.get("ip_pk")), apply
            )
        except IPAddress.DoesNotExist:
            raise ValueError("The existing IP address is no longer available in your change scope.") from None

    def process_ip_sync(
        self,
        request,
        selected_ips,
        cached_ips,
        obj,
        object_type,
        force_intents=None,
        cached_ports_by_id=None,
        interface_name_field=None,
        bound_ports_by_id=None,
    ):
        """Sync selected IP rows in one transaction with per-row savepoints; a lock conflict retries the batch once."""
        return run_transaction(
            lambda: self._process_ip_sync(
                request,
                selected_ips,
                cached_ips,
                # Each attempt reads the owner again: a rolled-back attempt leaves its writes on the instance.
                self.get_object(object_type, obj.pk, self._owner_action(request)),
                object_type,
                force_intents=force_intents,
                cached_ports_by_id=cached_ports_by_id,
                interface_name_field=interface_name_field,
                bound_ports_by_id=bound_ports_by_id,
            )
        )

    def _process_ip_sync(  # noqa: C901
        self,
        request,
        selected_ips,
        cached_ips,
        obj,
        object_type,
        force_intents=None,
        cached_ports_by_id=None,
        interface_name_field=None,
        bound_ports_by_id=None,
    ):
        """
        Create or update IP addresses in NetBox from cached LibreNMS data.

        When the "set Primary IP" toggle is on, the synced IP that matches the LibreNMS management
        IP and ends up assigned to one of the object's interfaces is also set as the object's
        ``primary_ip4``/``primary_ip6``.

        Args:
            request (HttpRequest): The current HTTP request.
            selected_ips (list[str]): The selected cached IP row identifiers.
            cached_ips (list[dict]): The cached LibreNMS IP rows.
            obj (Device | VirtualMachine): The object that owns the target interfaces.
            object_type (str): The synced object type.
            force_intents (dict[str, dict] | None): Confirmed IP changes indexed by canonical row identifier.
            cached_ports_by_id (dict[str, dict] | None): Cached LibreNMS ports indexed by stable port ID.
            interface_name_field (str | None): The configured LibreNMS interface name field.
            bound_ports_by_id (dict[str, dict] | None): Cached records of the ports bound to
                interfaces in scope; evidence for the interface rules only.

        Returns:
            dict: The per-outcome row lists, errors, conflicts, warnings, and batch mutation state.

        """
        results = {
            "warnings": [],
            "created": [],
            "updated": [],
            "unchanged": [],
            "failed": [],
            "primary_set": [],
            "primary_no_interface": [],
            "primary_interface_not_eligible": [],
            "skipped_no_interface": [],
            "skipped_by_rule": [],
            "skipped_by_ip_rule": [],
            "errors": {},
            "conflicts": [],
            "mutated": False,
        }
        mutated_rows = set()

        set_primary = resolve_set_primary_ip(request)
        mgmt_ip = self.get_management_ip(obj) if set_primary else None
        if mgmt_ip and sum(self._same_host(str(row_id).partition("@")[0], mgmt_ip) for row_id in selected_ips) > 1:
            results["warnings"].append(
                "Primary IP not set: multiple selected source rows match the management IP. Select one row to set it."
            )
            mgmt_ip = None

        # Re-resolve interfaces from current NetBox state (not the cached
        # interface_url) so an interface synced after these rows were cached is
        # picked up without a manual cache refresh.
        server_key = getattr(self, "_post_server_key", None) or self.librenms_api.server_key
        interfaces_by_librenms_id, interfaces_by_name, interfaces_by_pk = self._build_interface_maps(obj, server_key)
        cached_index, duplicate_cached_rows = self._cached_ip_index(cached_ips)
        force_intents = force_intents or {}
        create_missing_interfaces = self._create_missing_interfaces(request)
        cached_ports_by_id = index_ip_port_records(cached_ports_by_id)
        bound_ports_by_id = index_ip_port_records(bound_ports_by_id)
        interface_creation_state = None
        prelocked_host_locks = self._prelock_ip_hosts(
            request,
            selected_ips,
            cached_index,
            duplicate_cached_rows,
            force_intents,
        )

        for selected_ip in selected_ips:
            row_id = str(selected_ip)
            display_address = row_id.partition("@")[0]
            # Collect this row's mutations separately: two raw selections can canonicalize to the
            # same row_id, so a failing row must not discard a committed row's key.
            row_mutations = set()
            # The row outcomes publish only when the savepoint commits.
            row_results = []
            interface_creation_state_before_row = interface_creation_state
            interface_maps_before_row = (
                (
                    dict(interfaces_by_librenms_id),
                    dict(interfaces_by_name),
                    dict(interfaces_by_pk),
                    (
                        {key: list(value) for key, value in interface_creation_state["interfaces_by_port_id"].items()}
                        if interface_creation_state is not None
                        else None
                    ),
                )
                if create_missing_interfaces
                else None
            )
            try:
                # Per-IP savepoint so one bad address rolls back only itself and
                # surfaces a real error, instead of poisoning the whole batch.
                with transaction.atomic():
                    row_id = normalize_ip_sync_row_id(selected_ip)
                    if row_id in duplicate_cached_rows:
                        raise ValueError("The cached snapshot contains duplicate rows for this IP address.")
                    ip_data = cached_index.get(row_id)
                    if ip_data is None:
                        raise ValueError("The selected IP address is no longer present in the cached snapshot.")
                    parsed = parse_address_with_prefix(cached_index[row_id]["ip_with_mask"])
                    display_address = str(parsed)

                    force_payload = force_intents.get(row_id)
                    if force_payload is not None:
                        vrf = self._resolve_vrf_id(force_payload.get("target_vrf_id"))
                    else:
                        vrf = self.get_vrf_selection(request, row_id)
                    # Decided in the VRF this request writes to, before any write; the table pill is a preview.
                    ip_rule = ip_rules_for_request(request).decide(parsed.ip, vrf.pk if vrf is not None else None)
                    if ip_rule is not None:
                        row_results.append(("skipped_by_ip_rule", f"{display_address} ({ip_rule.reason})"))
                        continue
                    if _ip_host_lock_identity(parsed, vrf) not in prelocked_host_locks:
                        _acquire_ip_host_lock(parsed, vrf)

                    interface = self._match_interface(
                        ip_data, interfaces_by_librenms_id, interfaces_by_name, interfaces_by_pk, server_key=server_key
                    )

                    if interface is None and create_missing_interfaces:
                        interface, interface_creation_state = self._create_interface_for_ip(
                            obj,
                            ip_data,
                            cached_ports_by_id,
                            interface_name_field,
                            server_key,
                            interfaces_by_librenms_id,
                            interface_creation_state=interface_creation_state,
                        )
                        interfaces_by_name[interface.name] = interface
                        interfaces_by_pk[str(interface.pk)] = interface
                        row_mutations.add(row_id)

                    if interface is not None:
                        locked_interface, owner = self._lock_target_interface(obj, interface, interface_creation_state)
                        if locked_interface is None:
                            raise ValueError(
                                "The matched NetBox interface is no longer available in your view scope. "
                                "Refresh the IP data and try again."
                            )
                        interface = locked_interface
                        # The binding and the owner's platform are read under the lock.
                        if not name_match_may_be_port(
                            locked_interface, server=server_key, port_id=ip_data.get("port_id")
                        ):
                            raise ValueError(
                                "The matched NetBox interface is now bound to a different LibreNMS port. "
                                "Refresh the IP data and try again."
                            )
                        blocked = interface_rules_for_request(request).first_blocked_port(
                            ip_assignment_ports(
                                cached_ports_by_id,
                                bound_ports_by_id or {},
                                ip_data.get("port_id"),
                                locked_interface,
                                server_key,
                                owner,
                            ),
                            PortDisclosure(request.user, server_key),
                        )
                        if blocked is not None:
                            raise PortSyncBlocked(*blocked)

                    # This row ends in obj.save() (primary_ip) when it matches the management
                    # address, so it takes BOTH an ipam_ipaddress and a dcim_device row lock.
                    is_primary_candidate = bool(mgmt_ip) and self._same_host(str(parsed), mgmt_ip)

                    if interface is None:
                        # No matching NetBox interface — the row is stale, the interface isn't
                        # synced yet, or _match_interface refused an ambiguous port_id. Writing
                        # here would either drop an existing IP's binding (assigned_object=None)
                        # or create an unassigned/global address, both of which violate the
                        # interface-assigned model. Skip the row instead of corrupting state.
                        if is_primary_candidate:
                            row_results.append(("primary_no_interface", display_address))
                        else:
                            row_results.append(("skipped_no_interface", display_address))
                        continue

                    if is_primary_candidate:
                        # Lock obj's row BEFORE the address write, so this path takes the same
                        # Device -> IPAddress lock order as the migrate move views. The reverse
                        # order closes a deadlock cycle with a concurrent donor move.
                        if self.relock_scoped_row(type(obj), pk=obj.pk) is None:
                            raise type(obj).DoesNotExist(f"{type(obj).__name__} {obj.pk} no longer exists")

                    if force_payload is not None:
                        ip_obj = self._apply_confirmed_ip_change(
                            row_id=row_id,
                            parsed=parsed,
                            payload=force_payload,
                            interface=interface,
                            vrf=vrf,
                        )
                        row_results.append(("updated", display_address))
                        row_mutations.add(row_id)
                    else:
                        ip_obj, outcome, conflict = self._classify_ip_change(
                            row_id=row_id,
                            parsed=parsed,
                            ip_data=ip_data,
                            obj=obj,
                            object_type=object_type,
                            server_key=server_key,
                            interface=interface,
                            vrf=vrf,
                        )
                        if conflict is not None:
                            logger.info(
                                "IP sync skipped %s in VRF %s pending confirmation: %s",
                                row_id,
                                conflict["target_vrf"],
                                conflict["reason"],
                            )
                            row_results.append(("conflicts", conflict))
                            continue
                        row_results.append((outcome, display_address))
                        if outcome in {"created", "updated"}:
                            row_mutations.add(row_id)

                    # Primary-IP auto-match for the management IP. The no-interface case is
                    # handled above (the row was skipped before any write), so here the IP is
                    # guaranteed interface-assigned and can satisfy NetBox's primary constraint.
                    if is_primary_candidate:
                        try:
                            if self._set_primary_ip(obj, ip_obj, interface):
                                row_results.append(("primary_set", display_address))
                                row_mutations.add(row_id)
                        except _PrimaryIPNotEligible:
                            row_results.append(("primary_interface_not_eligible", display_address))

            except Exception as exc:
                if classify_conflict(exc):
                    raise
                if interface_maps_before_row is not None:
                    (
                        interfaces_by_librenms_id_before,
                        interfaces_by_name_before,
                        interfaces_by_pk_before,
                        interfaces_by_port_id_before,
                    ) = interface_maps_before_row
                    interfaces_by_librenms_id.clear()
                    interfaces_by_librenms_id.update(interfaces_by_librenms_id_before)
                    interfaces_by_name.clear()
                    interfaces_by_name.update(interfaces_by_name_before)
                    interfaces_by_pk.clear()
                    interfaces_by_pk.update(interfaces_by_pk_before)
                    interface_creation_state = interface_creation_state_before_row
                    if interface_creation_state is not None:
                        interface_creation_state["interfaces_by_port_id"].clear()
                        interface_creation_state["interfaces_by_port_id"].update(
                            {key: list(value) for key, value in interfaces_by_port_id_before.items()}
                        )
                # The row's savepoint rolled back, so drop only this row's keys.
                row_mutations.clear()
                row_results.clear()
                detail = exception_text_for(exc, IPAddress, request.user)
                if isinstance(exc, PortSyncBlocked):
                    # The interface rules refused the create: an expected outcome, not an error.
                    logger.info("IP sync skipped %s: %s", row_id, exc)
                    results["skipped_by_rule"].append(f"{display_address} ({detail})")
                else:
                    logger.warning("IP sync failed for %s: %s", row_id, exc, exc_info=True)
                    results["failed"].append(display_address)
                    results["errors"][display_address] = detail or type(exc).__name__
            finally:
                # `finally`, not `else`: the conflict and no-interface paths leave the row with
                # `continue`, which skips an `else` clause but keeps their committed writes.
                mutated_rows.update(row_mutations)
                for key, value in row_results:
                    results[key].append(value)

        results["mutated"] = bool(mutated_rows)
        return results

    def display_sync_results(self, request, results):
        """Display flash messages summarizing the IP sync results."""
        for warning in results["warnings"]:
            messages.warning(request, warning)
        if results["created"]:
            messages.success(request, f"Created IP addresses: {', '.join(results['created'])}")
        if results["updated"]:
            messages.success(request, f"Updated IP addresses: {', '.join(results['updated'])}")
        if results.get("primary_set"):
            messages.success(request, f"Set as Primary IP: {', '.join(results['primary_set'])}")
        if results.get("primary_no_interface"):
            messages.warning(
                request,
                "Primary IP not set for "
                f"{', '.join(results['primary_no_interface'])} — no NetBox interface for this IP. "
                "Sync interfaces first, then re-run.",
            )
        if results.get("primary_interface_not_eligible"):
            messages.warning(
                request,
                "Primary IP not set for "
                f"{', '.join(results['primary_interface_not_eligible'])} — the matched interface is not eligible "
                "(it is outside this virtual chassis or is a management-only interface).",
            )
        if results.get("skipped_by_rule"):
            messages.warning(
                request,
                f"Skipped (the interface rules refuse the interface): {', '.join(results['skipped_by_rule'])}.",
            )
        if results.get("skipped_by_ip_rule"):
            messages.warning(
                request,
                f"Skipped: {', '.join(results['skipped_by_ip_rule'])}.",
            )
        if results.get("skipped_no_interface"):
            messages.warning(
                request,
                "Skipped (no matching NetBox interface): "
                f"{', '.join(results['skipped_no_interface'])}. Sync interfaces first, then re-run.",
            )
        if results["unchanged"]:
            messages.warning(
                request,
                f"IP addresses already exist: {', '.join(results['unchanged'])}",
            )
        if results["failed"]:
            errors = results.get("errors", {})
            detail = ", ".join(f"{ip} ({errors[ip]})" if errors.get(ip) else ip for ip in results["failed"])
            messages.error(request, f"Failed to sync IP addresses: {detail}")


class _VRFCreateRefusedError(Exception):
    """A Create VRF precondition failed; the message is safe to show the caller."""


def _vrf_collision_refusal(user, name, rd, *, collided=False):
    """
    Return the refusal for a VRF that holds *name* or *rd*, or ``None`` when none does.

    Only a user who may view every colliding VRF is told about it. *collided* means NetBox's
    unique check reported a collision, so a VRF that is gone again by the re-read still refuses.
    """
    clash = VRF.objects.filter(Q(name=name) | Q(rd=rd)) if rd is not None else VRF.objects.filter(name=name)
    clash_pks = set(clash.values_list("pk", flat=True))
    if not clash_pks and not collided:
        return None
    visible_pks = set(VRF.objects.restrict(user, "view").filter(pk__in=clash_pks).values_list("pk", flat=True))
    if not clash_pks or visible_pks != clash_pks:
        return _VRFCreateRefusedError("NetBox cannot create this VRF. Refresh the IP data and try again.")
    return _VRFCreateRefusedError(
        f"NetBox already has a VRF named '{name}' or with that route distinguisher. Refresh the IP data and try again."
    )


class CreateVRFFromIPRowView(SyncIPAddressesView):
    """
    Create the NetBox VRF that one IP row's LibreNMS VRF names, when NetBox has none.

    Only the row ID comes from the POST. The row and its LibreNMS VRF identity are re-derived from
    the cached snapshot through the same enrichment the table renders, and a row that does not
    carry ``vrf_create_url`` is refused, so the button and this endpoint cannot disagree. The
    action creates the VRF only: the row's normal suggestion then preselects it for the IP sync.
    """

    def _required_permissions(self, object_type):
        """Return the POST permissions for the owner model this request targets."""
        if object_type == "device":
            owner_model = Device
        elif object_type == "virtualmachine":
            owner_model = VirtualMachine
        else:
            raise Http404("Invalid object type.")
        return {"POST": [("view", owner_model), ("add", VRF)]}

    def post(self, request, object_type, pk):
        """Create one missing NetBox VRF from a cached IP row's LibreNMS VRF identity."""
        self.required_object_permissions = self._required_permissions(object_type)
        if error := self.require_all_permissions("POST"):
            return error
        obj = self.get_object(object_type, pk)
        server_key = self.rebind_api_for_posted_server(request.POST)
        if server_key is None:
            messages.error(request, "Selected LibreNMS server is no longer configured.")
            return self.redirect_to_ip_tab(request, obj)
        self._post_server_key = server_key
        if isinstance(obj, Device) and build_migrated_context(obj, server_key).get("migrated_to_marker"):
            messages.error(request, "This LibreNMS source has been migrated and is read-only.")
            return self.redirect_to_ip_tab(request, obj)
        # Another object can claim the ID of the snapshot after the refresh.
        if (refusal := self.snapshot_subject_refusal(obj)) is not None:
            messages.error(request, refusal)
            return self.redirect_to_ip_tab(request, obj)
        snapshot = self.get_cached_ip_snapshot(obj)
        if snapshot is None:
            messages.error(request, "Cache has expired. Please refresh the IP data.")
            return self.redirect_to_ip_tab(request, obj)
        try:
            identity = self._creatable_vrf_identity(obj, snapshot, request.POST.get("create_vrf"), server_key)
            with transaction.atomic():
                vrf = self._create_vrf(request, identity)
        except _VRFCreateRefusedError as refusal:
            messages.error(request, str(refusal))
            return self.redirect_to_ip_tab(request, obj)
        rd_text = f"route distinguisher {vrf.rd}" if vrf.rd else "no route distinguisher"
        messages.success(
            request,
            f"Created NetBox VRF '{vrf.name}' with {rd_text}. The IP rows on this VRF now select it; "
            "sync them to assign the addresses.",
        )
        return self.redirect_to_ip_tab(request, obj)

    def _creatable_vrf_identity(self, obj, snapshot, raw_row_id, server_key):
        """
        Re-derive the posted row from the cached snapshot and return its LibreNMS VRF identity.

        Args:
            obj (Device | VirtualMachine): The page object.
            snapshot (dict): The cached IP snapshot.
            raw_row_id (str | None): The posted row ID.
            server_key (str): The active LibreNMS server key.

        Returns:
            dict: The row's ``{"name", "rd"}`` LibreNMS VRF identity.

        Raises:
            _VRFCreateRefusedError: When the row does not carry the Create VRF action, or an IP mapping
                ignores its address.

        """
        from netbox_librenms_plugin.views.base.ip_addresses_view import BaseIPAddressTableView

        try:
            row_id = normalize_ip_sync_row_id(raw_row_id)
        except ValueError:
            raise _VRFCreateRefusedError("The Create VRF request names no valid IP row.") from None
        # The table's own enrichment, against current NetBox state; the cached pipeline never reads LibreNMS.
        table_view = BaseIPAddressTableView()
        table_view.setup(self.request)
        rows = table_view.enrich_ip_data(
            snapshot["ip_addresses"],
            obj,
            snapshot.get("interface_name_field"),
            server_key=server_key,
            port_data_cache=dict(snapshot.get("ports_by_id") or {}),
            fetch_vrf_identities=False,
        )
        index, duplicates = index_ip_sync_rows(rows)
        row = index.get(row_id) if row_id not in duplicates else None
        if row is not None and row.get("vrf_create_url"):
            # As in the IP sync: the VRF does not exist yet, so only a mapping without a VRF can match.
            ip_rule = ip_rules_for_request(self.request).decide(parse_address_with_prefix(row["ip_with_mask"]).ip, None)
            if ip_rule is not None:
                raise _VRFCreateRefusedError(
                    f"IP row {row_id} is not synced, so the NetBox VRF is not created: {ip_rule.reason}."
                )
        if row is None or not row.get("vrf_create_url"):
            raise _VRFCreateRefusedError(
                f"IP row {row_id} has no LibreNMS VRF that NetBox lacks. Refresh the IP data and try again."
            )
        return row["librenms_vrf"]

    @staticmethod
    def _create_vrf(request, identity):
        """
        Create the VRF, refusing a name or route distinguisher that NetBox now holds.

        Args:
            request (HttpRequest): The current request (for the acting user).
            identity (dict): The LibreNMS VRF ``{"name", "rd"}`` identity.

        Returns:
            VRF: The created VRF.

        Raises:
            _VRFCreateRefusedError: When the VRF exists now, is invalid, or is outside the add grant.

        """
        name = identity["name"]
        rd = identity["rd"] or None
        # Serializes two creates of one name; NetBox's unique RD constraint settles the RD race.
        acquire_advisory_transaction_lock(vrf_create_lock_identity(name))
        if (refusal := _vrf_collision_refusal(request.user, name, rd)) is not None:
            raise refusal
        vrf = VRF(name=name, rd=rd)
        try:
            with transaction.atomic():
                vrf.full_clean()
                vrf.save()
        except (ValidationError, IntegrityError) as exc:
            # A VRF with this RD can commit after the check. Only an IntegrityError that a VRF explains is refused.
            # Only the error code is read, never its text.
            # nosemgrep: caught-error-text  # noqa: ERA001
            collided = any(error.code == "unique" for error in getattr(exc, "error_dict", {}).get("rd", []))
            if (refusal := _vrf_collision_refusal(request.user, name, rd, collided=collided)) is not None:
                raise refusal from exc
            if isinstance(exc, IntegrityError):
                raise
            detail = exception_text_for(exc, VRF, request.user)
            raise _VRFCreateRefusedError(f"NetBox does not accept the LibreNMS VRF '{name}': {detail}") from exc
        # The model-level grant says nothing about WHICH VRFs the user may add; a constrained grant rolls back.
        if not saved_in_scope(vrf, request.user, "add"):
            raise _VRFCreateRefusedError(f"You may not add the NetBox VRF '{name}'.")
        return vrf
