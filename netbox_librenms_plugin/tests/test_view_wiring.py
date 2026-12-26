"""
Step 1 smoke tests — verify view class wiring (mixins, MRO, key attributes).

These tests never touch the database or network; they only inspect class
hierarchies and attribute presence.
"""

import json
import os
import re
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from netbox_librenms_plugin.tests.conftest import configured_server_key
from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping, stored_mapping_for_test
from netbox_librenms_plugin.tests.view_test_helpers import trusted_module_inventory_payload
from netbox_librenms_plugin.tests.view_test_helpers import move_offer_fields
from netbox_librenms_plugin.utils import netbox_relocates_module_subtree


class TestSlashlessRouteAliases:
    """Each slash-tolerant alias must carry its route's defaults, not only its callback."""

    def test_an_alias_keeps_the_routes_default_kwargs(self):
        """``kwargs`` is the third ``path()`` argument, so a positional slip drops ``model``."""
        from django.urls import resolve, reverse

        from netbox_librenms_plugin.models import InterfaceTypeMapping

        slashed_url = reverse("plugins:netbox_librenms_plugin:interfacetypemapping_changelog", kwargs={"pk": 1})
        expected = {"pk": 1, "model": InterfaceTypeMapping}

        assert resolve(slashed_url).kwargs == expected, "the canonical route lost its defaults"

        alias = resolve(slashed_url.rstrip("/"))

        assert alias.func == resolve(slashed_url).func
        assert alias.kwargs == expected


class TestLibreNMSAPIMixinWiring:
    """Views that need LibreNMSAPIMixin must have it in their MRO."""

    def _assert_has_api_mixin(self, view_class):
        from netbox_librenms_plugin.views.mixins import LibreNMSAPIMixin

        assert LibreNMSAPIMixin in view_class.__mro__, f"{view_class.__name__} is missing LibreNMSAPIMixin in its MRO"

    def test_sync_site_location_has_librenms_api_mixin(self):
        from netbox_librenms_plugin.views.sync.locations import SyncSiteLocationView

        self._assert_has_api_mixin(SyncSiteLocationView)

    def test_add_device_has_librenms_api_mixin(self):
        from netbox_librenms_plugin.views.sync.devices import AddDeviceToLibreNMSView

        self._assert_has_api_mixin(AddDeviceToLibreNMSView)

    def test_update_location_has_librenms_api_mixin(self):
        from netbox_librenms_plugin.views.sync.devices import UpdateDeviceLocationView

        self._assert_has_api_mixin(UpdateDeviceLocationView)

    def test_update_device_name_has_librenms_api_mixin(self):
        from netbox_librenms_plugin.views.sync.device_fields import UpdateDeviceNameView

        self._assert_has_api_mixin(UpdateDeviceNameView)

    def test_update_device_serial_has_librenms_api_mixin(self):
        from netbox_librenms_plugin.views.sync.device_fields import UpdateDeviceSerialView

        self._assert_has_api_mixin(UpdateDeviceSerialView)

    def test_update_device_type_has_librenms_api_mixin(self):
        from netbox_librenms_plugin.views.sync.device_fields import UpdateDeviceTypeView

        self._assert_has_api_mixin(UpdateDeviceTypeView)

    def test_update_device_platform_has_librenms_api_mixin(self):
        from netbox_librenms_plugin.views.sync.device_fields import UpdateDevicePlatformView

        self._assert_has_api_mixin(UpdateDevicePlatformView)

    def test_create_assign_platform_has_librenms_api_mixin(self):
        from netbox_librenms_plugin.views.sync.device_fields import CreateAndAssignPlatformView

        self._assert_has_api_mixin(CreateAndAssignPlatformView)

    def test_assign_vc_serial_has_librenms_api_mixin(self):
        from netbox_librenms_plugin.views.sync.device_fields import AssignVCSerialView

        self._assert_has_api_mixin(AssignVCSerialView)

    def test_convert_legacy_id_has_librenms_api_mixin(self):
        from netbox_librenms_plugin.views.sync.device_fields import ConvertLegacyLibreNMSIdView

        self._assert_has_api_mixin(ConvertLegacyLibreNMSIdView)


class TestTrailingSlashResilience:
    """
    Every route stays reachable when something in front of NetBox drops the trailing slash.

    NetBox runs with APPEND_SLASH, so a stripped slash is answered with a 301 back to the slashed
    form. A proxy that strips it again turns that into ERR_TOO_MANY_REDIRECTS, which an XHR shows
    as a control that does nothing at all.
    """

    def _concrete_routes(self, patterns):
        from django.urls import URLPattern
        from django.urls.resolvers import RoutePattern

        return {
            str(entry.pattern)
            for entry in patterns
            if isinstance(entry, URLPattern) and isinstance(entry.pattern, RoutePattern)
        }

    def test_every_page_route_is_served_without_its_trailing_slash(self):
        from netbox_librenms_plugin import urls as plugin_urls

        routes = self._concrete_routes(plugin_urls.urlpatterns)
        missing = sorted(route for route in routes if route.endswith("/") and route[:-1] not in routes)

        assert missing == []

    def test_the_posted_job_status_api_route_is_served_without_its_trailing_slash(self):
        """The import page posts here, and a redirected POST arrives without its body."""
        from netbox_librenms_plugin.api import urls as api_urls

        routes = self._concrete_routes(api_urls.urlpatterns)

        assert "jobs/<int:job_pk>/sync-status" in routes

    def test_the_canonical_reverse_keeps_the_trailing_slash(self):
        """The aliases must not become the form templates and tables render."""
        from django.urls import reverse

        url = reverse("plugins:netbox_librenms_plugin:module_mismatch_preview", kwargs={"pk": 7})

        assert url.endswith("/")

    def test_a_stripped_url_resolves_to_the_same_view(self):
        """The endpoint whose button died behind a slash-stripping proxy."""
        from django.urls import resolve

        from netbox_librenms_plugin.views.sync.modules import ModuleMismatchPreviewView

        match = resolve("/plugins/librenms_plugin/devices/7/module-mismatch-preview")

        assert match.func.view_class is ModuleMismatchPreviewView
        assert match.kwargs == {"pk": 7}

    @pytest.mark.django_db
    def test_a_stripped_url_is_answered_rather_than_redirected(self):
        """End to end through the real URL conf: the request is served, not bounced back."""
        from django.test import Client

        from netbox_librenms_plugin.tests.view_test_helpers import make_superuser

        client = Client()
        client.force_login(make_superuser())
        query = "module_id=1&ent_index=2&server_key=default&selected_device_id=7"

        response = client.get(f"/plugins/librenms_plugin/devices/7/module-mismatch-preview?{query}")

        # The fixture creates no Device(pk=7), so the view answers 404 from
        # restrict_object_or_404. Assert that exact code: "not 301" also accepts a 500.
        assert response.status_code == 404, response.status_code


class TestMappingBulkImportViewsAreRegistered:
    """
    Every mapping bulk-import view must be in NetBox's model-view registry.

    An explicit urls.py entry keeps the endpoint reachable, so a missing
    @register_model_view is invisible to a URL test: only the registry drives NetBox's
    model URL and UI integration. Ten of the eleven views carried the decorator and one
    did not, so assert the whole class rather than the one instance.
    """

    def test_every_bulk_import_view_is_registered(self):
        import inspect

        from netbox.registry import registry

        from netbox_librenms_plugin.views import mapping_views

        views = [
            (name, obj)
            for name, obj in inspect.getmembers(mapping_views, inspect.isclass)
            if name.endswith("BulkImportView") and obj.__module__ == mapping_views.__name__
        ]
        assert views, "no bulk-import views found — the discovery above stopped matching"

        registered = registry["views"]["netbox_librenms_plugin"]

        def registered_views(model):
            # Each entry is a list of {"name": ..., "view": ..., ...} records.
            return {entry["name"]: entry["view"] for entry in registered.get(model._meta.model_name, [])}

        wrong = [name for name, view in views if registered_views(view.queryset.model).get("bulk_import") is not view]
        assert not wrong, f"bulk-import views not registered as the model's bulk_import view: {wrong}"


class TestSourceMarkerConvention:
    """
    The row-source marker is written and compared through one constant, never a bare string.

    Every reader gates read-only OOB rows on this value, so a typo at one site silently turns a
    display-only row into an actionable one. constants.OOB_INVENTORY_SOURCE is the single spelling.
    """

    def _is_source_access(self, node):
        """Return whether *node* reads or writes the ``_source`` key of a row."""
        import ast

        if isinstance(node, ast.Call):
            func = node.func
            return (
                isinstance(func, ast.Attribute)
                and func.attr == "get"
                and bool(node.args)
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value == "_source"
            )
        return (
            isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and node.slice.value == "_source"
        )

    def _bare_marker_lines(self, tree):
        import ast

        hits = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Compare):
                # Either operand may hold the access: `row["_source"] == "serial"` and
                # `"serial" == row["_source"]` spell the marker inline just the same.
                operands = [node.left, *node.comparators]
                for first, second in zip(operands, operands[1:], strict=False):
                    if any(
                        self._is_source_access(access)
                        and isinstance(literal, ast.Constant)
                        and isinstance(literal.value, str)
                        for access, literal in ((first, second), (second, first))
                    ):
                        hits.append(node.lineno)
            elif isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
                if isinstance(node.value.value, str) and any(self._is_source_access(t) for t in node.targets):
                    hits.append(node.lineno)
            elif isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values, strict=True):
                    if (
                        isinstance(key, ast.Constant)
                        and key.value == "_source"
                        and isinstance(value, ast.Constant)
                        and isinstance(value.value, str)
                    ):
                        hits.append(value.lineno)
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                # get("_source", "main") and setdefault("_source", "main") write the marker too.
                if (
                    node.func.attr in ("get", "setdefault")
                    and len(node.args) == 2
                    and isinstance(node.args[0], ast.Constant)
                    and node.args[0].value == "_source"
                    and isinstance(node.args[1], ast.Constant)
                    and isinstance(node.args[1].value, str)
                ):
                    hits.append(node.lineno)
        return hits

    def test_the_scan_reads_both_sides_of_a_comparison(self):
        """A reversed comparison spells the marker just as inline as the usual order."""
        import ast

        usual = self._bare_marker_lines(ast.parse('if row["_source"] == "serial":\n    pass\n'))
        reversed_order = self._bare_marker_lines(ast.parse('if "serial" == row["_source"]:\n    pass\n'))
        via_get = self._bare_marker_lines(ast.parse('if "serial" == row.get("_source"):\n    pass\n'))

        assert usual == [1], usual
        assert reversed_order == [1], "a reversed comparison slipped past the scan"
        assert via_get == [1], "a reversed .get() comparison slipped past the scan"

    def test_the_scan_ignores_a_comparison_against_a_constant(self):
        """Comparing against the named constant is the point, so it must not be reported."""
        import ast

        assert self._bare_marker_lines(ast.parse('if row["_source"] == SERIAL_INVENTORY_SOURCE:\n    pass\n')) == []
        assert self._bare_marker_lines(ast.parse('if SERIAL_INVENTORY_SOURCE == row["_source"]:\n    pass\n')) == []

    def test_no_production_module_spells_the_source_marker_inline(self):
        import ast
        from pathlib import Path

        package = Path(__file__).resolve().parent.parent
        offenders = {}
        for source_file in sorted(package.rglob("*.py")):
            if "tests" in source_file.parts or "migrations" in source_file.parts:
                continue
            lines = self._bare_marker_lines(ast.parse(source_file.read_text(encoding="utf-8")))
            if lines:
                offenders[str(source_file.relative_to(package))] = lines

        assert offenders == {}, f"use constants.OOB_INVENTORY_SOURCE instead: {offenders}"


class TestCacheMixinWiring:
    """Views that cache LibreNMS data must have CacheMixin and expose get_cache_key."""

    def _assert_has_cache_mixin(self, view_class):
        from netbox_librenms_plugin.views.mixins import CacheMixin

        assert CacheMixin in view_class.__mro__, f"{view_class.__name__} is missing CacheMixin"
        assert hasattr(view_class, "get_cache_key"), f"{view_class.__name__} missing get_cache_key method"

    def test_sync_interfaces_has_cache_mixin(self):
        from netbox_librenms_plugin.views.sync.interfaces import SyncInterfacesView

        self._assert_has_cache_mixin(SyncInterfacesView)

    def test_sync_cables_has_cache_mixin(self):
        from netbox_librenms_plugin.views.sync.cables import SyncCablesView

        self._assert_has_cache_mixin(SyncCablesView)

    def test_sync_ip_addresses_has_cache_mixin(self):
        from netbox_librenms_plugin.views.sync.ip_addresses import SyncIPAddressesView

        self._assert_has_cache_mixin(SyncIPAddressesView)

    def test_sync_vlans_has_cache_mixin(self):
        from netbox_librenms_plugin.views.sync.vlans import SyncVLANsView

        self._assert_has_cache_mixin(SyncVLANsView)

    def test_delete_interfaces_has_cache_mixin(self):
        from netbox_librenms_plugin.views.sync.interfaces import DeleteNetBoxInterfacesView

        self._assert_has_cache_mixin(DeleteNetBoxInterfacesView)


class TestPermissionMixinWiring:
    """All action views must have LibreNMSPermissionMixin."""

    def _assert_has_permission_mixin(self, view_class):
        from netbox_librenms_plugin.views.mixins import LibreNMSPermissionMixin

        assert LibreNMSPermissionMixin in view_class.__mro__, (
            f"{view_class.__name__} is missing LibreNMSPermissionMixin"
        )

    def test_sync_interfaces_has_permission_mixin(self):
        from netbox_librenms_plugin.views.sync.interfaces import SyncInterfacesView

        self._assert_has_permission_mixin(SyncInterfacesView)

    def test_sync_cables_has_permission_mixin(self):
        from netbox_librenms_plugin.views.sync.cables import SyncCablesView

        self._assert_has_permission_mixin(SyncCablesView)

    def test_add_device_has_permission_mixin(self):
        from netbox_librenms_plugin.views.sync.devices import AddDeviceToLibreNMSView

        self._assert_has_permission_mixin(AddDeviceToLibreNMSView)


class TestGenericViewPermissionWiring:
    """Generic views must retain NetBox's queryset-restricting permission mixin."""

    def test_generic_views_use_netbox_object_permission_mixin(self):
        from django.contrib.auth.mixins import PermissionRequiredMixin
        from utilities.views import ObjectPermissionRequiredMixin

        from netbox_librenms_plugin.constants import PERM_CHANGE_PLUGIN, PERM_VIEW_PLUGIN
        from netbox_librenms_plugin.views.imports.list import LibreNMSImportView
        from netbox_librenms_plugin.views.mapping_views import (
            LocationMappingCreateView,
            LocationMappingListView,
        )
        from netbox_librenms_plugin.views.mixins import (
            LibreNMSGenericPermissionMixin,
            LibreNMSGenericWritePermissionMixin,
        )
        from netbox_librenms_plugin.views.status_check import DeviceStatusListView, VMStatusListView

        generic_views = (
            (LocationMappingListView, LibreNMSGenericPermissionMixin, (PERM_VIEW_PLUGIN,)),
            (
                LocationMappingCreateView,
                LibreNMSGenericWritePermissionMixin,
                (PERM_VIEW_PLUGIN, PERM_CHANGE_PLUGIN),
            ),
            (LibreNMSImportView, LibreNMSGenericPermissionMixin, (PERM_VIEW_PLUGIN,)),
            (DeviceStatusListView, LibreNMSGenericPermissionMixin, (PERM_VIEW_PLUGIN,)),
            (VMStatusListView, LibreNMSGenericPermissionMixin, (PERM_VIEW_PLUGIN,)),
        )

        for view_class, plugin_mixin, expected_perms in generic_views:
            assert view_class.has_permission is ObjectPermissionRequiredMixin.has_permission
            assert ObjectPermissionRequiredMixin in view_class.__mro__
            assert PermissionRequiredMixin not in view_class.__mro__
            assert plugin_mixin in view_class.__mro__, f"{view_class.__name__} is missing {plugin_mixin.__name__}"
            assert tuple(view_class.additional_permissions) == expected_perms


@pytest.mark.django_db
class TestStatusListsShowABusyClaimAsUnknown:
    """A row whose discovery meets another operation's claim is Unknown; the other rows keep their status."""

    @pytest.mark.parametrize("object_type", ["device", "vm"])
    def test_a_busy_row_is_unknown_with_one_warning(self, client, live_librenms, object_type):
        from django.urls import reverse

        from netbox_librenms_plugin.tests.claim_race_helpers import held_device_claim
        from netbox_librenms_plugin.tests.conftest import make_device, make_superuser, make_vm
        from netbox_librenms_plugin.tests.view_test_helpers import message_texts

        prefix = f"status-busy-{object_type}"
        make = make_device if object_type == "device" else make_vm
        busy, found, missing = (make(f"{prefix}-{suffix}.example.test") for suffix in ("busy", "found", "missing"))
        seed_mapping(found, "default", own=5302, save=False)
        found.save()
        live_librenms.server.register_device_row(busy.name, 5301)
        live_librenms.server.register(f"/api/v0/devices/{missing.name}", {"status": "error"}, status=404)
        client.force_login(make_superuser(f"{prefix}-user"))
        url_name = "device_status_list" if object_type == "device" else "vm_status_list"

        with held_device_claim("default", 5301):
            response = client.get(reverse(f"plugins:netbox_librenms_plugin:{url_name}"), {"q": prefix})

        statuses = {row.record.pk: row.record.librenms_status for row in response.context["table"].rows}
        assert response.status_code == 200
        assert statuses == {busy.pk: None, found.pk: True, missing.pk: False}
        assert message_texts(response.wsgi_request, level="warning") == [
            "Another operation is linking some of these objects. Refresh to see their status."
        ]
        busy.refresh_from_db()
        assert stored_mapping_for_test(busy) is None


class TestRequiredObjectPermissionsWiring:
    """POST-only sync views declare required object permissions and include both permission mixins."""

    def _assert_has_mixins(self, view_class):
        """The view MRO includes both permission mixins so it cannot skip class-level permission enforcement."""
        from netbox_librenms_plugin.views.mixins import LibreNMSPermissionMixin, NetBoxObjectPermissionMixin

        assert NetBoxObjectPermissionMixin in view_class.__mro__, (
            f"{view_class.__name__} is missing NetBoxObjectPermissionMixin"
        )
        assert LibreNMSPermissionMixin in view_class.__mro__, (
            f"{view_class.__name__} is missing LibreNMSPermissionMixin"
        )

    def test_sync_interfaces_has_required_object_permissions(self):
        from dcim.models import Interface
        from virtualization.models import VMInterface

        from netbox_librenms_plugin.views.sync.interfaces import SyncInterfacesView

        self._assert_has_mixins(SyncInterfacesView)
        view = object.__new__(SyncInterfacesView)
        # Dynamic views compute permissions per-request; verify the resolver works
        perms_device = view.get_required_permissions_for_object_type("device")
        perms_vm = view.get_required_permissions_for_object_type("virtualmachine")

        assert ("add", Interface) in perms_device
        assert ("change", Interface) in perms_device
        assert ("add", VMInterface) in perms_vm
        assert ("change", VMInterface) in perms_vm

    def test_sync_cables_has_required_object_permissions(self):
        from netbox_librenms_plugin.views.sync.cables import SyncCablesView

        self._assert_has_mixins(SyncCablesView)
        assert "POST" in SyncCablesView.required_object_permissions

    def test_sync_vlans_has_required_object_permissions(self):
        from netbox_librenms_plugin.views.sync.vlans import SyncVLANsView

        self._assert_has_mixins(SyncVLANsView)
        assert "POST" in SyncVLANsView.required_object_permissions

    def test_sync_ip_addresses_has_required_object_permissions(self):
        from netbox_librenms_plugin.views.sync.ip_addresses import SyncIPAddressesView

        self._assert_has_mixins(SyncIPAddressesView)
        assert "POST" in SyncIPAddressesView.required_object_permissions

    def test_update_device_name_has_required_object_permissions(self):
        from netbox_librenms_plugin.views.sync.device_fields import UpdateDeviceNameView

        self._assert_has_mixins(UpdateDeviceNameView)
        assert "POST" in UpdateDeviceNameView.required_object_permissions

    def test_update_device_serial_has_required_object_permissions(self):
        from netbox_librenms_plugin.views.sync.device_fields import UpdateDeviceSerialView

        self._assert_has_mixins(UpdateDeviceSerialView)
        assert "POST" in UpdateDeviceSerialView.required_object_permissions

    def test_remove_server_mapping_has_required_object_permissions(self):
        from netbox_librenms_plugin.views.sync.device_fields import RemoveServerMappingView

        self._assert_has_mixins(RemoveServerMappingView)
        assert "POST" in RemoveServerMappingView.required_object_permissions

    def test_single_cable_verify_has_object_permission_gate(self):
        """The read-only verify-cable endpoint exposes device cable/topology rows, so it must gate on dcim.view_device like the interface/module verify views (object-permission mixin in MRO + declared perms)."""
        from dcim.models import Device

        from netbox_librenms_plugin.views.base.cables_view import SingleCableVerifyView
        from netbox_librenms_plugin.views.mixins import NetBoxObjectPermissionMixin

        assert NetBoxObjectPermissionMixin in SingleCableVerifyView.__mro__
        assert ("view", Device) in SingleCableVerifyView.required_object_permissions.get("POST", [])

    def test_convert_legacy_id_has_required_object_permissions(self):
        from netbox_librenms_plugin.views.sync.device_fields import ConvertLegacyLibreNMSIdView

        self._assert_has_mixins(ConvertLegacyLibreNMSIdView)
        assert "POST" in ConvertLegacyLibreNMSIdView.required_object_permissions

    def test_delete_interfaces_has_required_object_permissions(self):
        from dcim.models import Interface
        from virtualization.models import VMInterface

        from netbox_librenms_plugin.views.sync.interfaces import DeleteNetBoxInterfacesView

        self._assert_has_mixins(DeleteNetBoxInterfacesView)
        view = object.__new__(DeleteNetBoxInterfacesView)
        # Dynamic views compute permissions per-request; verify the resolver works
        perms_device = view.get_required_permissions_for_object_type("device")
        perms_vm = view.get_required_permissions_for_object_type("virtualmachine")

        assert ("delete", Interface) in perms_device
        assert ("delete", VMInterface) in perms_vm

    def test_verify_views_have_object_permission_mixin_and_perms(self):
        """Read-only verify endpoints must wire NetBoxObjectPermissionMixin so their declared gate enforces instead of raising AttributeError (a missing mixin 500s; mock-based perm tests mask it)."""
        from netbox_librenms_plugin.views.base.ip_addresses_view import SingleIPAddressVerifyView
        from netbox_librenms_plugin.views.object_sync.devices import (
            SingleInterfaceVerifyView,
            SingleModuleVerifyView,
            SingleVlanGroupVerifyView,
            VerifyVlanSyncGroupView,
        )

        for view_class in (
            SingleInterfaceVerifyView,
            SingleModuleVerifyView,
            SingleVlanGroupVerifyView,
            VerifyVlanSyncGroupView,
            SingleIPAddressVerifyView,
        ):
            self._assert_has_mixins(view_class)
            assert "POST" in view_class.required_object_permissions, (
                f"{view_class.__name__} must declare a POST object-permission requirement"
            )

    def test_single_ipaddress_verify_has_object_permission_gate(self):
        """The read-only verify-ipaddress endpoint resolves an arbitrary device_id and returns its data, so it must gate on dcim.view_device like the other verify views."""
        from dcim.models import Device

        from netbox_librenms_plugin.views.base.ip_addresses_view import SingleIPAddressVerifyView
        from netbox_librenms_plugin.views.mixins import NetBoxObjectPermissionMixin

        assert NetBoxObjectPermissionMixin in SingleIPAddressVerifyView.__mro__
        assert ("view", Device) in SingleIPAddressVerifyView.required_object_permissions.get("POST", [])

    def test_capture_data_shape_has_required_object_permissions(self):
        # GET-gated (not POST): the capture view reads a device's LibreNMS data, so it must carry
        # the permission mixins and require view-Device. A dropped mixin would 500 or silently
        # stop enforcing the gate — TestCaptureDataShapePermissionGate verifies the live has_perm.
        from dcim.models import Device

        from netbox_librenms_plugin.views.data_shapes import CaptureDataShapeView

        self._assert_has_mixins(CaptureDataShapeView)
        assert CaptureDataShapeView.required_object_permissions.get("GET") == [("view", Device)]


class TestViewPropertyLazyInit:
    """The LibreNMS API starts as None, and its property descriptor exists on the class."""

    def test_librenms_api_mixin_property_is_defined_on_class(self):
        from netbox_librenms_plugin.views.mixins import LibreNMSAPIMixin

        assert isinstance(LibreNMSAPIMixin.__dict__.get("librenms_api"), property), (
            "librenms_api must be a property descriptor on LibreNMSAPIMixin"
        )

    def test_librenms_api_starts_as_none_after_mixin_init(self):
        from netbox_librenms_plugin.views.mixins import LibreNMSAPIMixin

        class DummyView(LibreNMSAPIMixin):
            pass

        dummy = DummyView()
        # After init, the backing attribute must be None (lazy, not eager)
        assert dummy._librenms_api is None

    def test_sync_interfaces_has_librenms_api_property_via_class(self):
        """BaseLibreNMSSyncView exposes librenms_api through its MRO on the current upstream baseline."""
        from netbox_librenms_plugin.views.base.librenms_sync_view import BaseLibreNMSSyncView

        assert any("librenms_api" in vars(cls) for cls in BaseLibreNMSSyncView.__mro__)


# ── Template syntax smoke tests ──────────────────────────────────────────────

_TEMPLATE_DIR = Path(__file__).resolve().parent.parent / "templates" / "netbox_librenms_plugin"
_TEMPLATE_FILES = sorted(_TEMPLATE_DIR.rglob("*.html"))


class TestTemplateSyntax:
    """Compile every plugin template to catch syntax errors early."""

    @pytest.fixture(autouse=True, scope="class")
    def _django_engine(self):
        """Ensure Django is set up once and expose the template engine."""
        os.environ.setdefault("DJANGO_SETTINGS_MODULE", "netbox.settings")
        import django

        django.setup()
        from django.template import engines

        self.__class__._engine = engines["django"]

    @pytest.mark.parametrize(
        "template_path",
        _TEMPLATE_FILES,
        ids=[str(p.relative_to(_TEMPLATE_DIR)) for p in _TEMPLATE_FILES],
    )
    def test_template_compiles(self, template_path):
        """Each template must parse without TemplateSyntaxError."""
        source = template_path.read_text(encoding="utf-8")
        # Compile the template — raises TemplateSyntaxError on bad tags
        self._engine.from_string(source)


class TestHtmxSwapConvention:
    """The frontend guideline allows one outerHTML swap, so the templates must match it."""

    EXCEPTION = _TEMPLATE_DIR / "inc" / "_sync_tab_link.html"

    def test_only_the_recorded_exception_swaps_outerhtml(self):
        """A second outerHTML swap has to be argued in the guideline, not added quietly."""
        swapping = [path for path in _TEMPLATE_FILES if 'hx-swap="outerHTML"' in path.read_text(encoding="utf-8")]

        assert swapping == [self.EXCEPTION], (
            "frontend.instructions.md records one outerHTML swap; update it before adding another"
        )

    def test_out_of_band_swaps_preserve_their_target_elements(self):
        """Out-of-band updates must keep stable targets for later refreshes."""
        swapping = [path for path in _TEMPLATE_FILES if 'hx-swap-oob="outerHTML"' in path.read_text(encoding="utf-8")]

        assert swapping == []


@pytest.mark.django_db
class TestSyncCablesServerKey:
    """Cable sync must reject invalid server keys before reading cached links."""

    @pytest.mark.parametrize(
        "server_key",
        [
            # Both name no configured server. rebind_api_for_server() strips first, so " primary "
            # is rejected for being unknown after the strip, NOT for its padding: see
            # test_a_padded_configured_key_still_resolves below for the padding contract.
            pytest.param(" primary ", id="unknown-after-strip"),
            pytest.param("bad__key", id="dunder"),
        ],
    )
    def test_invalid_server_key_redirects_without_the_key(self, client, settings, server_key):
        """An invalid posted key returns to the cable tab with an error."""
        from django.contrib.messages import get_messages
        from django.urls import reverse

        from netbox_librenms_plugin.tests.conftest import (
            configure_default_librenms_server,
            make_device,
            make_superuser,
        )

        configure_default_librenms_server(settings)
        device = make_device(f"cable-invalid-server-{server_key.strip().replace('_', '-')}")
        client.force_login(make_superuser("cable-invalid-server-su"))

        response = client.post(
            reverse("plugins:netbox_librenms_plugin:sync_device_cables", args=[device.pk]),
            {"server_key": server_key},
        )

        sync_url = reverse("plugins:netbox_librenms_plugin:device_librenms_sync", args=[device.pk])
        assert response.status_code == 302
        assert response.url == f"{sync_url}?tab=cables"
        assert [str(message) for message in get_messages(response.wsgi_request)] == [
            "Selected LibreNMS server is no longer configured."
        ]

    def test_a_padded_configured_key_still_resolves(self, client, settings):
        """rebind_api_for_server() strips the posted key, so padding alone is not a rejection."""
        from django.contrib.messages import get_messages
        from django.urls import reverse

        from netbox_librenms_plugin.tests.conftest import (
            configure_librenms_servers,
            make_device,
            make_superuser,
        )

        configure_librenms_servers(
            settings,
            {
                key: {"librenms_url": f"https://{key}.example.com", "api_token": "test-token"}
                for key in ("default", "primary")
            },
        )
        device = make_device("cable-padded-server-key")
        client.force_login(make_superuser("cable-padded-server-su"))

        response = client.post(
            reverse("plugins:netbox_librenms_plugin:sync_device_cables", args=[device.pk]),
            {"server_key": " primary "},
        )

        # The padded key names a CONFIGURED server, so it must not take the unusable-server path.
        assert "Selected LibreNMS server is no longer configured." not in [
            str(message) for message in get_messages(response.wsgi_request)
        ]
        # The stripped key must also reach the redirect, not merely avoid the error path.
        sync_url = reverse("plugins:netbox_librenms_plugin:device_librenms_sync", args=[device.pk])
        assert response.status_code == 302
        assert response.url == f"{sync_url}?tab=cables&server_key=primary"

    def test_repeated_server_keys_fail_closed(self, client, settings):
        """Two different configured keys in one POST are ambiguous, so no server may be chosen."""
        from django.contrib.messages import get_messages
        from django.urls import reverse

        from netbox_librenms_plugin.tests.conftest import (
            configure_librenms_servers,
            make_device,
            make_superuser,
        )

        configure_librenms_servers(
            settings,
            {
                "primary": {"librenms_url": "https://primary.example.com", "api_token": "token-a"},
                "secondary": {"librenms_url": "https://secondary.example.com", "api_token": "token-b"},
            },
        )
        device = make_device("cable-repeated-server")
        client.force_login(make_superuser("cable-repeated-server-su"))

        response = client.post(
            reverse("plugins:netbox_librenms_plugin:sync_device_cables", args=[device.pk]),
            {"server_key": ["primary", "secondary"]},
        )

        sync_url = reverse("plugins:netbox_librenms_plugin:device_librenms_sync", args=[device.pk])
        assert response.status_code == 302
        assert response.url == f"{sync_url}?tab=cables"
        assert [str(message) for message in get_messages(response.wsgi_request)] == [
            "Selected LibreNMS server is no longer configured."
        ]

    def test_valid_server_key_is_preserved_in_redirect(self, client, settings):
        """A valid posted key remains on the cable-tab redirect."""
        from django.urls import reverse

        from netbox_librenms_plugin.tests.conftest import (
            configure_default_librenms_server,
            make_device,
            make_superuser,
        )

        server_key = configure_default_librenms_server(settings)
        device = make_device("cable-valid-server")
        client.force_login(make_superuser("cable-valid-server-su"))

        response = client.post(
            reverse("plugins:netbox_librenms_plugin:sync_device_cables", args=[device.pk]),
            {"server_key": server_key},
        )

        sync_url = reverse("plugins:netbox_librenms_plugin:device_librenms_sync", args=[device.pk])
        assert response.status_code == 302
        assert response.url == f"{sync_url}?tab=cables&server_key={server_key}"


class TestSingleCableVerifyServerKey:
    """SingleCableVerifyView.post() must thread server_key from the POST body into VC resolution + cache key."""

    @staticmethod
    def _vc_device(tag):
        """A real Device that belongs to a VirtualChassis (so post() takes the VC sync-resolution branch)."""
        from dcim.models import Device, DeviceRole, DeviceType, Manufacturer, Site, VirtualChassis

        mfr, _ = Manufacturer.objects.get_or_create(name=f"SkMfr-{tag}", slug=f"skmfr-{tag}")
        dt, _ = DeviceType.objects.get_or_create(manufacturer=mfr, model=f"SkDT-{tag}", slug=f"skdt-{tag}")
        role, _ = DeviceRole.objects.get_or_create(name="SkRole", slug="skrole")
        site, _ = Site.objects.get_or_create(name="SkSite", slug="sksite")
        vc = VirtualChassis.objects.create(name=f"SkVC-{tag}")
        return Device.objects.create(
            name=f"sk-{tag}", device_type=dt, role=role, site=site, status="active", virtual_chassis=vc, vc_position=1
        )

    @staticmethod
    def _view_and_request(device, body, *, api_server_key):
        """Real view, configured API client, and superuser request."""
        import json

        from django.contrib.auth import get_user_model
        from django.test import RequestFactory

        from netbox_librenms_plugin.librenms_api import LibreNMSAPI
        from netbox_librenms_plugin.views.base.cables_view import SingleCableVerifyView

        view = SingleCableVerifyView()
        view._librenms_api = LibreNMSAPI(server_key=api_server_key)
        request = RequestFactory().post("/verify-cable/", data=json.dumps(body), content_type="application/json")
        request.user = get_user_model().objects.create_superuser(username=f"sk-{device.pk}", email="", password="x")
        view.request = request
        view.kwargs = {}
        view.args = ()
        return view, request

    @pytest.mark.django_db
    def test_server_key_used_for_cache_lookup(self, configure_librenms):
        """The POSTed server key selects the real VC member cache entry for that server."""
        from dcim.models import Interface
        from django.core.cache import cache

        configure_librenms(
            {"production": {"librenms_url": "https://production.example.com", "api_token": "test-token"}}
        )
        device = self._vc_device("used")
        Interface.objects.create(device=device, name="eth0", type="1000base-t")
        view, request = self._view_and_request(
            device,
            {"device_id": device.pk, "row_id": "42", "server_key": "production"},
            api_server_key="production",
        )
        key = view.get_cache_key(device, "links", "production")
        cache.set(key, {"links": [{"local_port": "eth0", "local_port_id": 42, "remote_device": ""}]})
        try:
            row = json.loads(view.post(request).content)["formatted_row"]
        finally:
            cache.delete(key)

        assert "eth0" in row["local_port"]

    @pytest.mark.django_db
    def test_fallback_to_api_server_key(self, configure_librenms):
        """With no posted server key, the active server's real VC cache entry is selected."""
        from dcim.models import Interface
        from django.core.cache import cache

        configure_librenms(
            {"fallback-server": {"librenms_url": "https://fallback.example.com", "api_token": "test-token"}}
        )
        device = self._vc_device("fallback")
        Interface.objects.create(device=device, name="eth0", type="1000base-t")
        view, request = self._view_and_request(
            device, {"device_id": device.pk, "row_id": "42"}, api_server_key="fallback-server"
        )
        key = view.get_cache_key(device, "links", "fallback-server")
        cache.set(key, {"links": [{"local_port": "eth0", "local_port_id": 42, "remote_device": ""}]})
        try:
            row = json.loads(view.post(request).content)["formatted_row"]
        finally:
            cache.delete(key)

        assert "eth0" in row["local_port"]


@pytest.mark.django_db
class TestCaptureDataShapePermissionGate:
    """The capture view's object-permission gate is enforced via the live user.has_perm, not just wiring."""

    def _view_for_user(self, user):
        from django.test import RequestFactory

        from netbox_librenms_plugin.views.data_shapes import CaptureDataShapeView

        view = CaptureDataShapeView()
        request = RequestFactory().get("/")
        request.user = user
        view.request = request
        return view

    def test_user_without_view_device_is_denied(self):
        """A user lacking dcim.view_device fails the GET gate (real has_perm, not a mock)."""
        from django.contrib.auth import get_user_model

        user = get_user_model().objects.create(username="cap-noperm", is_active=True)
        has_all, missing = self._view_for_user(user).check_object_permissions("GET")
        assert has_all is False
        assert "dcim.view_device" in missing

    def test_user_with_view_device_is_permitted(self):
        """A superuser (has dcim.view_device) passes the GET gate."""
        from django.contrib.auth import get_user_model

        user = get_user_model().objects.create(username="cap-super", is_active=True, is_superuser=True)
        has_all, missing = self._view_for_user(user).check_object_permissions("GET")
        assert has_all is True
        assert missing == []


class TestGatedViewsResolveThroughRestrictedQuerysets:
    """Gated views use restricted querysets because a constrained grant does not grant access to every object."""

    GATE_CALLS = frozenset(
        {
            "require_write_permission",
            "require_write_permission_json",
            "require_object_permissions",
            "require_object_permissions_json",
            "require_all_permissions",
            "require_all_permissions_json",
        }
    )
    PK_LOOKUP_KEYS = frozenset({"pk", "id"})
    RAW_TERMINALS = frozenset({"get", "filter", "get_or_create"})

    @classmethod
    def _scan_tree(cls, tree, label):  # noqa: C901
        """Return {(label, class, line)} for gated classes in *tree* that resolve by raw pk."""
        import ast

        def _call_chain(node):
            """Yield calls in a queryset receiver chain, excluding arguments and filters."""
            cur = node
            while True:
                if isinstance(cur, ast.Call):
                    yield cur
                    if not isinstance(cur.func, ast.Attribute):
                        return
                    cur = cur.func.value
                elif isinstance(cur, ast.Attribute):
                    cur = cur.value
                else:
                    return

        def _is_scoped(node):
            """Whether the queryset came from restricted_queryset(...) / .restrict(...)."""
            # Accepts the chained form too: self.restricted_queryset(Module).select_related(...).
            return any(
                getattr(call.func, "attr", "") in ("restricted_queryset", "restrict") for call in _call_chain(node)
            )

        def _has_scoped_relationship_filter(call):
            """Whether a positive lookup constrains ``__in`` to a restricted queryset."""
            return any(
                kw.arg and kw.arg.endswith("__in") and _is_scoped(kw.value)
                for chain_call in _call_chain(call)
                if getattr(chain_call.func, "attr", "") in cls.RAW_TERMINALS
                for kw in chain_call.keywords
            )

        def _through_manager(node):
            """Whether *node* is an unscoped ``<Model>.objects`` chain."""
            saw_objects = False
            cur = node
            while True:
                if isinstance(cur, ast.Call):
                    if getattr(cur.func, "attr", "") in ("restricted_queryset", "restrict"):
                        return False
                    cur = cur.func
                elif isinstance(cur, ast.Attribute):
                    saw_objects = saw_objects or cur.attr == "objects"
                    cur = cur.value
                else:
                    return saw_objects

        def _declares_gate(class_node):
            for sub in ast.walk(class_node):
                if isinstance(sub, ast.Assign):
                    for target in sub.targets:
                        if getattr(target, "id", getattr(target, "attr", "")) == "required_object_permissions":
                            return True
                elif isinstance(sub, ast.AnnAssign):
                    target = sub.target
                    if getattr(target, "id", getattr(target, "attr", "")) == "required_object_permissions":
                        return True
                elif isinstance(sub, ast.Call) and getattr(sub.func, "attr", "") in cls.GATE_CALLS:
                    return True
            return False

        offenders = set()
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef) or not _declares_gate(node):
                continue
            # The mixin that DEFINES restrict_object_or_404 is where the raw call belongs.
            if any(isinstance(sub, ast.FunctionDef) and sub.name == "restrict_object_or_404" for sub in node.body):
                continue
            # `<qs>.exists()` reads no object data — see the class docstring.
            exempt = {
                sub.func.value
                for sub in ast.walk(node)
                if isinstance(sub, ast.Call)
                and isinstance(sub.func, ast.Attribute)
                and sub.func.attr == "exists"
                and isinstance(sub.func.value, ast.Call)
            }
            for sub in ast.walk(node):
                if not isinstance(sub, ast.Call):
                    continue
                if getattr(sub.func, "id", None) == "get_object_or_404":
                    if not (sub.args and (_is_scoped(sub.args[0]) or _has_scoped_relationship_filter(sub.args[0]))):
                        offenders.add((label, node.name, sub.lineno))
                    continue
                if not isinstance(sub.func, ast.Attribute) or sub.func.attr not in cls.RAW_TERMINALS:
                    continue
                if sub in exempt:
                    continue
                pk_kwargs = [kw for kw in sub.keywords if kw.arg in cls.PK_LOOKUP_KEYS]
                # A deliberate re-lock declares itself by calling relock_scoped_row, which is not a
                # `<Model>.objects` chain and so never reaches here. The old exemption instead
                # accepted any `pk=<expr>.<name>_id`, which a request-derived attribute satisfied
                # by accident (`pk=payload.device_id`) — see test_the_scan_flags_a_tainted_attribute.
                if not pk_kwargs:
                    continue
                # A scoped queryset can also arrive as an ARGUMENT rather than the receiver:
                # `Port.objects.filter(pk=..., device__in=self.restricted_queryset(Device))`
                # constrains by owner visibility, which is a deliberate and sufficient scoping.
                if (
                    _through_manager(sub.func.value)
                    and not _is_scoped(sub.func.value)
                    and not _has_scoped_relationship_filter(sub)
                ):
                    offenders.add((label, node.name, sub.lineno))
        return offenders

    @classmethod
    def _scan(cls):
        """Run :meth:`_scan_tree` over every view module."""
        import ast
        import pathlib

        import netbox_librenms_plugin

        views_root = pathlib.Path(netbox_librenms_plugin.__file__).parent / "views"
        offenders = set()
        for path in sorted(views_root.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
            offenders |= cls._scan_tree(tree, str(path.relative_to(views_root)))
        return offenders

    def test_no_lexically_gated_view_resolves_an_object_by_raw_pk(self):
        """The lexical scan flags raw primary-key lookups in directly gated classes but does not cover inherited gates."""
        offenders = sorted(self._scan())
        assert not offenders, (
            "view(s) resolving an object by raw pk — a constrained grant clears the gate and then "
            "reaches objects outside it; use restrict_object_or_404, or relock_scoped_row when the "
            f"id came from an already-resolved object: {offenders}"
        )

    def test_the_scan_flags_a_raw_lookup(self):
        """Guard the guard: the REAL scan must still flag the pattern it exists to catch."""
        import ast

        source = (
            "class V:\n"
            "    required_object_permissions = {'POST': []}\n"
            "    def post(self, request, pk):\n"
            "        return get_object_or_404(Device, pk=pk)\n"
        )
        assert self._scan_tree(ast.parse(source), "<fixture>"), "the scan no longer flags a raw pk lookup"

    def test_the_scan_flags_a_tainted_attribute(self):
        """The scan treats request-derived `*_id` attributes as tainted unless relock_scoped_row marks a re-lock."""
        import ast

        source = (
            "class V:\n"
            "    required_object_permissions = {'POST': []}\n"
            "    def post(self, request):\n"
            "        payload = json.loads(request.body)\n"
            "        return Device.objects.get(pk=payload.device_id)\n"
        )
        assert self._scan_tree(ast.parse(source), "<fixture>"), (
            "the scan exempts a client-derived `*_id` attribute again — provenance must come from "
            "relock_scoped_row, not from how the expression is spelled"
        )

    def test_the_scan_flags_a_view_gated_only_by_the_write_permission(self):
        """A view gated by require_write_permission alone reaches objects by raw pk just as easily."""
        import ast

        source = (
            "class V:\n"
            "    def post(self, request, pk):\n"
            "        if error := self.require_write_permission():\n"
            "            return error\n"
            "        return get_object_or_404(Device, pk=pk)\n"
        )
        assert self._scan_tree(ast.parse(source), "<fixture>"), "a write-gated raw lookup must be flagged"

    def test_the_scan_accepts_a_scoped_lookup(self):
        """The positive control: a lookup already routed through restricted_queryset is not flagged."""
        import ast

        source = (
            "class V:\n"
            "    required_object_permissions = {'POST': []}\n"
            "    def post(self, request, pk):\n"
            "        return get_object_or_404(self.restricted_queryset(Device), pk=pk)\n"
        )
        assert not self._scan_tree(ast.parse(source), "<fixture>")

    def test_the_scan_rejects_an_unrelated_scope_in_a_primary_queryset(self):
        """A nested scope call must not bless get_object_or_404's unscoped queryset."""
        import ast

        source = (
            "class V:\n"
            "    required_object_permissions = {'POST': []}\n"
            "    def post(self, request, pk):\n"
            "        return get_object_or_404(\n"
            "            Interface.objects.filter(audit=self.restricted_queryset(Device).count()), pk=remote_pk\n"
            "        )\n"
        )
        assert self._scan_tree(ast.parse(source), "<fixture>"), "an unrelated scope call must not hide a raw lookup"

    def test_the_scan_accepts_a_primary_relationship_scope(self):
        """An owner ``__in`` filter from a restricted queryset scopes the primary lookup."""
        import ast

        source = (
            "class V:\n"
            "    required_object_permissions = {'POST': []}\n"
            "    def post(self, request, pk):\n"
            "        return get_object_or_404(\n"
            "            Interface.objects.filter(device__in=self.restricted_queryset(Device)), pk=remote_pk\n"
            "        )\n"
        )
        assert not self._scan_tree(ast.parse(source), "<fixture>")

    def test_the_scan_rejects_a_negated_relationship_scope(self):
        """An exclusion of permitted owners selects precisely the objects outside the grant."""
        import ast

        source = (
            "class V:\n"
            "    required_object_permissions = {'POST': []}\n"
            "    def post(self, request, pk):\n"
            "        return get_object_or_404(\n"
            "            Interface.objects.exclude(device__in=self.restricted_queryset(Device)), pk=remote_pk\n"
            "        )\n"
        )
        assert self._scan_tree(ast.parse(source), "<fixture>"), "a negated permission scope must be flagged"

    @pytest.mark.parametrize(
        "lookup",
        [
            "Module.objects.get(pk=module_id)",
            "Module.objects.filter(pk=module_id, device=d).first()",
            "Module.objects.select_for_update().filter(pk=module_id).first()",
            "Interface.objects.get(id=iface_id)",
        ],
    )
    def test_the_scan_flags_a_secondary_raw_lookup(self, lookup):
        """The secondary form is the one that kept slipping through — every shape of it must be flagged."""
        import ast

        source = (
            "class V:\n"
            "    required_object_permissions = {'POST': []}\n"
            "    def post(self, request, pk):\n"
            f"        return {lookup}\n"
        )
        assert self._scan_tree(ast.parse(source), "<fixture>"), f"not flagged: {lookup}"

    def test_the_scan_accepts_a_scoped_secondary_lookup(self):
        """Both scoping spellings clear it: the mixin helper and the bare manager restrict()."""
        import ast

        source = (
            "class V:\n"
            "    required_object_permissions = {'POST': []}\n"
            "    def post(self, request, pk):\n"
            "        a = self.restricted_queryset(Module, 'change').select_for_update().filter(pk=module_id)\n"
            "        return Interface.objects.restrict(request.user, 'view').get(pk=iface_id)\n"
        )
        assert not self._scan_tree(ast.parse(source), "<fixture>")

    def test_the_scan_accepts_scoping_passed_as_an_argument(self):
        """Constraining by owner visibility scopes the row just as well as scoping its own manager."""
        import ast

        source = (
            "class V:\n"
            "    required_object_permissions = {'POST': []}\n"
            "    def post(self, request, pk):\n"
            "        return Interface.objects.filter(\n"
            "            pk=remote_pk, device__in=self.restricted_queryset(Device)\n"
            "        ).first()\n"
        )
        assert not self._scan_tree(ast.parse(source), "<fixture>")

    def test_the_scan_rejects_an_unrelated_nested_scope_call(self):
        """A scope call in an unrelated filter value must not bless a raw primary-key lookup."""
        import ast

        source = (
            "class V:\n"
            "    required_object_permissions = {'POST': []}\n"
            "    def post(self, request, pk):\n"
            "        return Interface.objects.filter(\n"
            "            pk=remote_pk, audit=self.restricted_queryset(Device).count()\n"
            "        ).first()\n"
        )
        assert self._scan_tree(ast.parse(source), "<fixture>"), "an unrelated scope call must not hide a raw lookup"

    def test_the_scan_exempts_a_relock_that_declares_itself(self):
        """A re-lock routed through relock_scoped_row must not demand a new permission."""
        import ast

        source = (
            "class V:\n"
            "    required_object_permissions = {'POST': []}\n"
            "    def post(self, request, pk):\n"
            "        a = self.relock_scoped_row(Device, pk=existing_device.pk)\n"
            "        return relock_scoped_row(IPAddress, pk=donor.oob_ip_id)\n"
        )
        assert not self._scan_tree(ast.parse(source), "<fixture>")

    def test_the_scan_still_flags_a_relock_that_does_not(self):
        """The same re-lock spelled as a raw manager chain is reported: provenance must be declared."""
        import ast

        source = (
            "class V:\n"
            "    required_object_permissions = {'POST': []}\n"
            "    def post(self, request, pk):\n"
            "        return IPAddress.objects.select_for_update().filter(pk=donor.oob_ip_id).first()\n"
        )
        assert self._scan_tree(ast.parse(source), "<fixture>"), "use relock_scoped_row to declare a re-lock"

    def test_the_scan_exempts_an_exists_probe(self):
        """A .exists() probe reads no object data and picks WHICH permission to demand."""
        import ast

        source = (
            "class V:\n"
            "    required_object_permissions = {'POST': []}\n"
            "    def post(self, request, pk):\n"
            "        return Device.objects.filter(pk=object_id).exists()\n"
        )
        assert not self._scan_tree(ast.parse(source), "<fixture>")


class TestPostedSelectionsFailClosed:
    """Explicit selections fail closed for request.POST.get assignments and local attribute helper calls."""

    LOOKUP_ERRORS = frozenset({"DoesNotExist", "ObjectDoesNotExist", "TypeError", "ValueError"})

    @staticmethod
    def _exception_names(node):
        """Return the exception names handled by an except clause."""
        import ast

        if isinstance(node, ast.Tuple):
            return {name for element in node.elts for name in TestPostedSelectionsFailClosed._exception_names(element)}
        if isinstance(node, ast.Name):
            return {node.id}
        if isinstance(node, ast.Attribute):
            return {node.attr}
        return set()

    @staticmethod
    def _is_post_get(node):
        """Whether *node* reads a value from request.POST."""
        import ast

        return (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "get"
            and isinstance(node.func.value, ast.Attribute)
            and node.func.value.attr == "POST"
        )

    @staticmethod
    def _is_restricted_get(node):
        """Whether *node* gets one object from a permission-restricted queryset."""
        import ast

        return (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "get"
            and any(
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and call.func.attr == "restricted_queryset"
                for call in ast.walk(node.func.value)
            )
        )

    @staticmethod
    def _returns_none(statement):
        """Whether *statement* is ``return None``."""
        import ast

        return isinstance(statement, ast.Return) and (
            statement.value is None or isinstance(statement.value, ast.Constant) and statement.value.value is None
        )

    @staticmethod
    def _reports_rejected_selection(statements):
        """Whether the handler records the invalid selection before it returns."""
        import ast

        return any(
            isinstance(call, ast.Call)
            and isinstance(call.func, ast.Attribute)
            and call.func.attr == "_record_skipped_conflict"
            for statement in statements
            for call in ast.walk(statement)
        )

    @staticmethod
    def _is_none_guard(node, name):
        """Whether *node* checks that *name* is None."""
        import ast

        return (
            isinstance(node, ast.Compare)
            and isinstance(node.left, ast.Name)
            and node.left.id == name
            and len(node.ops) == 1
            and isinstance(node.ops[0], ast.Is)
            and len(node.comparators) == 1
            and isinstance(node.comparators[0], ast.Constant)
            and node.comparators[0].value is None
        )

    @staticmethod
    def _stops_current_path(statements):
        """Whether *statements* stop the current path before the selected object can be used."""
        import ast

        return bool(statements) and isinstance(statements[-1], (ast.Break, ast.Continue, ast.Raise, ast.Return))

    @classmethod
    def _statement_lists(cls, node):
        """Yield each ordered statement list nested below *node*."""
        import ast

        for _field, value in ast.iter_fields(node):
            if isinstance(value, list) and value and all(isinstance(item, ast.stmt) for item in value):
                yield value
                for statement in value:
                    yield from cls._statement_lists(statement)
            elif isinstance(value, list):
                for item in value:
                    if isinstance(item, ast.AST):
                        yield from cls._statement_lists(item)
            elif isinstance(value, ast.AST):
                yield from cls._statement_lists(value)

    @classmethod
    def _calls_reject_none(cls, tree, helper_name):
        """Whether every local call to *helper_name* stops when its result is None."""
        import ast

        found_call = False
        for statements in cls._statement_lists(tree):
            for index, statement in enumerate(statements):
                if not isinstance(statement, ast.Assign) or not isinstance(statement.value, ast.Call):
                    continue
                function = statement.value.func
                if not isinstance(function, ast.Attribute) or function.attr != helper_name:
                    continue
                found_call = True
                if len(statement.targets) != 1 or not isinstance(statement.targets[0], ast.Name):
                    return False
                if index + 1 >= len(statements):
                    return False
                guard = statements[index + 1]
                if not isinstance(guard, ast.If) or not cls._is_none_guard(guard.test, statement.targets[0].id):
                    return False
                if not cls._stops_current_path(guard.body):
                    return False
        return found_call

    @classmethod
    def _scan_tree(cls, tree, label):
        """Return posted restricted lookups whose failure becomes no selection."""
        import ast

        offenders = set()
        for function in (node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))):
            posted_names = {
                target.id
                for assignment in ast.walk(function)
                if isinstance(assignment, ast.Assign) and cls._is_post_get(assignment.value)
                for target in assignment.targets
                if isinstance(target, ast.Name)
            }
            if not posted_names:
                continue

            terminal_none = bool(function.body and cls._returns_none(function.body[-1]))
            for try_node in (node for node in ast.walk(function) if isinstance(node, ast.Try)):
                restricted_gets = [
                    call
                    for statement in try_node.body
                    for call in ast.walk(statement)
                    if cls._is_restricted_get(call)
                    and any(isinstance(node, ast.Name) and node.id in posted_names for node in ast.walk(call))
                ]
                if not restricted_gets:
                    continue

                for handler in try_node.handlers:
                    handled = cls._exception_names(handler.type)
                    catches_lookup_error = (
                        handler.type is None
                        or bool(handled & cls.LOOKUP_ERRORS)
                        or bool(handled & {"Exception", "BaseException"})
                    )
                    last_statement = handler.body[-1] if handler.body else None
                    passes_to_terminal_none = terminal_none and isinstance(last_statement, ast.Pass)
                    returns_none = cls._returns_none(last_statement)
                    rejects_selection = passes_to_terminal_none or returns_none
                    reports_rejection = cls._reports_rejected_selection(handler.body[:-1])
                    if catches_lookup_error and rejects_selection and not reports_rejection:
                        if not cls._calls_reject_none(tree, function.name):
                            offenders.add((label, function.name, restricted_gets[0].lineno))

        return offenders

    @classmethod
    def _scan(cls):
        """Run the fail-open selection scan over every view module."""
        import ast
        import pathlib

        import netbox_librenms_plugin

        views_root = pathlib.Path(netbox_librenms_plugin.__file__).parent / "views"
        offenders = set()
        for path in sorted(views_root.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
            offenders |= cls._scan_tree(tree, str(path.relative_to(views_root)))
        return offenders

    def test_no_posted_restricted_selection_fails_open(self):
        offenders = sorted(self._scan())
        assert not offenders, (
            "posted object selection(s) degrade to no selection after a restricted lookup fails; "
            f"raise or report the invalid selection instead: {offenders}"
        )

    def test_the_scan_flags_the_old_vrf_pattern(self):
        """Guard the guard with the fail-open structure that caused the VRF defect."""
        import ast

        source = (
            "class V:\n"
            "    def get_selection(self, request):\n"
            "        selected_id = request.POST.get('selection')\n"
            "        if selected_id:\n"
            "            try:\n"
            "                return self.restricted_queryset(VRF).get(pk=selected_id)\n"
            "            except (VRF.DoesNotExist, TypeError, ValueError):\n"
            "                pass\n"
            "        return None\n"
        )
        assert self._scan_tree(ast.parse(source), "<fixture>")

    @pytest.mark.parametrize("handler", ["except:", "except Exception:", "except BaseException:"])
    def test_the_scan_flags_broad_exception_handlers(self, handler):
        """Broad handlers must not hide a restricted lookup that fails open."""
        import ast

        source = (
            "class V:\n"
            "    def get_selection(self, request):\n"
            "        selected_id = request.POST.get('selection')\n"
            "        try:\n"
            "            return self.restricted_queryset(Device).get(pk=selected_id)\n"
            f"        {handler}\n"
            "            return None\n"
        )
        assert self._scan_tree(ast.parse(source), "<fixture>")

    def test_the_scan_checks_async_view_helpers(self):
        """An async helper must not escape the posted-selection scan."""
        import ast

        source = (
            "class V:\n"
            "    async def get_selection(self, request):\n"
            "        selected_id = request.POST.get('selection')\n"
            "        try:\n"
            "            return self.restricted_queryset(Device).get(pk=selected_id)\n"
            "        except Device.DoesNotExist:\n"
            "            return None\n"
        )
        assert self._scan_tree(ast.parse(source), "<fixture>")

    def test_the_scan_flags_a_logging_handler_that_falls_through(self):
        """Logging before ``pass`` must not hide a lookup that still degrades to None."""
        import ast

        source = (
            "class V:\n"
            "    def get_selection(self, request):\n"
            "        selected_id = request.POST.get('selection')\n"
            "        try:\n"
            "            return self.restricted_queryset(Device).get(pk=selected_id)\n"
            "        except Device.DoesNotExist:\n"
            "            logger.debug('missing')\n"
            "            pass\n"
            "        return None\n"
        )
        assert self._scan_tree(ast.parse(source), "<fixture>")

    def test_the_scan_finds_a_guarded_helper_call_inside_an_except_block(self):
        """A helper call inside an except handler must count when its None result stops the path."""
        import ast

        source = (
            "class V:\n"
            "    def get_selection(self, request):\n"
            "        selected_id = request.POST.get('selection')\n"
            "        try:\n"
            "            return self.restricted_queryset(Device).get(pk=selected_id)\n"
            "        except Device.DoesNotExist:\n"
            "            return None\n"
            "    def post(self, request):\n"
            "        try:\n"
            "            work()\n"
            "        except ValueError:\n"
            "            selected = self.get_selection(request)\n"
            "            if selected is None:\n"
            "                return None\n"
            "        return selected\n"
        )
        assert not self._scan_tree(ast.parse(source), "<fixture>")

    def test_the_scan_accepts_an_explicit_invalid_selection_sentinel(self):
        """A None sentinel is safe when every caller stops before it can reach a write."""
        import ast

        source = (
            "class V:\n"
            "    def get_selection(self, request):\n"
            "        selected_id = request.POST.get('selection')\n"
            "        try:\n"
            "            return self.restricted_queryset(Device).get(pk=selected_id)\n"
            "        except Device.DoesNotExist:\n"
            "            return None\n"
            "    def sync(self, request):\n"
            "        selected = self.get_selection(request)\n"
            "        if selected is None:\n"
            "            self.record_invalid_selection()\n"
            "            return\n"
            "        self.write(selected)\n"
        )
        assert not self._scan_tree(ast.parse(source), "<fixture>")


class TestViewTestHelpers:
    def test_bind_and_call_populates_view_kwargs(self):
        """The direct-call helper must bind URL kwargs exactly as Django dispatch does."""
        from django.http import HttpResponse
        from django.test import RequestFactory
        from django.views import View

        from netbox_librenms_plugin.tests.view_test_helpers import bind_and_call

        class KwargView(View):
            def post(self, request, **kwargs):
                assert self.kwargs == kwargs
                return HttpResponse()

        response = bind_and_call(KwargView(), RequestFactory().post("/"), "post", pk=17)

        assert isinstance(response, HttpResponse)

    def test_message_level_rejects_non_level_message_attributes(self):
        from netbox_librenms_plugin.tests.view_test_helpers import _message_level

        with pytest.raises(ValueError, match="unknown message level"):
            _message_level("add_message")


@pytest.mark.django_db
class TestModuleWriteViewPermissionDeclarations:
    @pytest.mark.parametrize(
        ("view_name", "expected"),
        [
            ("InstallModuleView", ("view", "Device")),
            ("InstallModuleView", ("view", "ModuleBay")),
            ("InstallModuleView", ("view", "ModuleType")),
            ("InstallBranchView", ("view", "Device")),
            ("InstallSelectedView", ("view", "Device")),
            ("UpdateModuleSerialView", ("view", "Device")),
            ("UpdateModuleInterfaceView", ("view", "Device")),
            ("UpdateModuleInterfaceView", ("view", "Module")),
            ("ReplaceModuleView", ("view", "Device")),
            ("MoveModuleView", ("view", "Device")),
            ("MoveModuleView", ("view", "ModuleBay")),
        ],
    )
    def test_write_gate_declares_each_restricted_read(self, view_name, expected):
        """Each dynamic gate must declare every model read before the first lookup."""
        from django.contrib.auth import get_user_model

        from netbox_librenms_plugin.tests.view_test_helpers import bind_and_call, make_request
        from netbox_librenms_plugin.views.sync import modules

        view = getattr(modules, view_name)()
        user = get_user_model().objects.create_user(username=f"denied-{view_name}-{expected[1]}")
        request = make_request("post", user=user)

        response = bind_and_call(view, request, "post", pk=1)
        assert response.status_code in {302, 403}
        assert any(
            action == expected[0] and model.__name__ == expected[1]
            for action, model in view.required_object_permissions["POST"]
        )

    @pytest.mark.parametrize(
        ("method", "target_kind", "target_model"),
        [("get", "device_type", "DeviceType"), ("post", "module_type", "ModuleType")],
    )
    def test_add_bay_template_gate_declares_device_and_dynamic_target_reads(self, method, target_kind, target_model):
        from django.contrib.auth import get_user_model

        from netbox_librenms_plugin.tests.view_test_helpers import bind_and_call, make_request
        from netbox_librenms_plugin.views.sync.modules import AddBayTemplateView

        view = AddBayTemplateView()
        user = get_user_model().objects.create_user(username=f"denied-bay-{method}-{target_kind}")
        request = make_request(method, {"target_kind": target_kind}, user=user)

        response = bind_and_call(view, request, method, pk=1)
        assert response.status_code in {302, 403}
        declared = {(action, model.__name__) for action, model in view.required_object_permissions[method.upper()]}
        assert ("view", "Device") in declared
        assert ("view", target_model) in declared


class TestImportMappingPermissionOrder:
    @pytest.mark.parametrize(
        ("view_name", "target_model"),
        [("AddDeviceTypeMappingView", "DeviceType"), ("AddPlatformMappingView", "Platform")],
    )
    def test_target_read_is_declared_and_gated_before_restricted_lookup(self, view_name, target_model):
        """Posted mapping targets must not be resolved before their view-permission gate."""
        import ast
        import inspect
        import textwrap

        from netbox_librenms_plugin.views.imports import actions

        tree = ast.parse(textwrap.dedent(inspect.getsource(getattr(actions, view_name).post)))
        calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
        gate_line = min(node.lineno for node in calls if getattr(node.func, "attr", "") == "require_object_permissions")
        target_lookup_line = min(
            node.lineno
            for node in calls
            if getattr(node.func, "attr", "") == "get"
            and isinstance(node.func.value, ast.Call)
            and getattr(node.func.value.func, "attr", "") == "restricted_queryset"
            and node.func.value.args
            and getattr(node.func.value.args[0], "id", "") == target_model
        )
        declaration_line = min(
            assignment.lineno
            for assignment in ast.walk(tree)
            if isinstance(assignment, ast.Assign)
            and any(
                getattr(target, "id", getattr(target, "attr", "")) == "required_object_permissions"
                for target in assignment.targets
            )
            and any(
                isinstance(node, ast.Tuple)
                and len(node.elts) == 2
                and isinstance(node.elts[0], ast.Constant)
                and node.elts[0].value == "view"
                and getattr(node.elts[1], "id", "") == target_model
                for node in ast.walk(assignment.value)
            )
        )

        assert declaration_line < gate_line < target_lookup_line


@pytest.mark.django_db
class TestModuleMoveRequiresNetBoxRelocation:
    """
    NetBox relocates a module's whole subtree only from 4.7.

    Measured on 4.4.0 and 4.6.10: the same assignment is accepted with no error, the module row
    moves, and its interfaces, its nested module bay and the child module installed in that bay
    all stay on the source device. 4.7 moves the entire subtree. The plugin therefore offers the
    move only where NetBox can carry it out.
    """

    @staticmethod
    def _fixture(prefix):
        """A module on one device, and an empty bay of the same name on another."""
        from dcim.models import Module

        from netbox_librenms_plugin.tests.conftest import make_device, make_module_bay, make_module_type

        source = make_device(f"{prefix}-src")
        target = make_device(f"{prefix}-dst")
        module_type = make_module_type(f"MT-{prefix}")
        module = Module.objects.create(
            device=source,
            module_bay=make_module_bay(source, "Slot 1"),
            module_type=module_type,
            serial=f"{prefix}-SN",
        )
        return source, target, module, make_module_bay(target, "Slot 1")

    @staticmethod
    def _post_move(module, target_bay, target_device, version):
        """Drive a real MoveModuleView POST with the running NetBox version pinned."""
        from netbox_librenms_plugin.tests.view_test_helpers import make_request, make_superuser
        from netbox_librenms_plugin.views.sync.modules import MoveModuleView

        view = MoveModuleView()
        view._librenms_api = MagicMock(server_key="default")
        request = make_request(
            "post",
            {
                "server_key": "default",
                "conflict_module_id": str(module.pk),
                "target_bay_id": str(target_bay.pk),
                **move_offer_fields(None, module, target_bay.pk),
            },
            user=make_superuser(f"move-gate-{module.pk}"),
            path="/x/",
        )
        view.setup(request)
        with patch("netbox_librenms_plugin.utils._get_netbox_version_tuple", return_value=version):
            view.post(request, pk=target_device.pk)

    def test_move_is_refused_below_netbox_4_7(self):
        """Below 4.7 the move would strand the module's components and nested modules."""
        source, target, module, target_bay = self._fixture("movegate-old")

        self._post_move(module, target_bay, target, (4, 6, 10))

        module.refresh_from_db()
        assert module.device_id == source.pk, "the module moved on a NetBox that cannot relocate its subtree"
        assert module.module_bay_id != target_bay.pk

    def test_move_is_performed_on_netbox_4_7(self):
        """Positive control: the same POST must still work where NetBox supports relocation."""
        source, target, module, target_bay = self._fixture("movegate-new")

        self._post_move(module, target_bay, target, (4, 7, 0))

        module.refresh_from_db()
        assert module.device_id == target.pk
        assert module.module_bay_id == target_bay.pk

    @staticmethod
    def _render_move_actions(device, conflict_module, version):
        """Render the Modules tab of *device* for a row whose serial *conflict_module* holds on another device."""
        from django.core.cache import cache

        from netbox_librenms_plugin.tests.view_test_helpers import render_module_tab, trusted_module_inventory_payload
        from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

        row = {
            "entPhysicalIndex": 100,
            "entPhysicalClass": "module",
            "entPhysicalName": "Slot 1",
            "entPhysicalModelName": conflict_module.module_type.model,
            "entPhysicalSerialNum": conflict_module.serial,
        }
        key = DeviceModuleTableView().get_cache_key(device, "inventory", server_key="default")
        cache.set(key, trusted_module_inventory_payload(device, [row]), 300)
        try:
            with patch("netbox_librenms_plugin.utils._get_netbox_version_tuple", return_value=version):
                return render_module_tab(device)
        finally:
            cache.delete(key)

    def test_move_control_is_hidden_below_netbox_4_7(self):
        """A control the POST refuses must not be offered."""
        _source, target, module, _bay = self._fixture("movegate-render-old")

        assert "/move-module/" not in self._render_move_actions(target, module, (4, 6, 10))

    def test_move_control_is_offered_on_netbox_4_7(self):
        """Positive control: the hidden-below-4.7 assertion must not pass vacuously."""
        _source, target, module, _bay = self._fixture("movegate-render-new")

        assert "/move-module/" in self._render_move_actions(target, module, (4, 7, 0))


@pytest.mark.django_db
class TestInstallRefusesADuplicateSerial:
    """
    A serial already installed on the target device must not be installed a second time.

    The refusal must remain on the write path after the posted action is matched to its cached row.
    """

    @staticmethod
    def _device_with_installed_serial(prefix, serial):
        """A device holding `serial` in one bay, plus a second empty bay and the matching type."""
        from dcim.models import Module

        from netbox_librenms_plugin.tests.conftest import make_device, make_module_bay, make_module_type

        device = make_device(prefix)
        module_type = make_module_type(f"MT-{prefix}")
        installed = Module.objects.create(
            device=device,
            module_bay=make_module_bay(device, "Slot 1"),
            module_type=module_type,
            serial=serial,
        )
        return device, module_type, installed, make_module_bay(device, "Slot 2")

    @staticmethod
    def _post_install(device, module_type, installed, empty_bay, serial, user=None):
        """Post the rendered Install form of a cached row carrying `serial`; the installed serial lands after the render."""
        from dcim.models import Module
        from django.core.cache import cache

        from netbox_librenms_plugin.tests.view_test_helpers import (
            make_request,
            make_superuser,
            message_texts,
            render_module_tab,
            rendered_module_form,
        )
        from netbox_librenms_plugin.views.sync.modules import InstallModuleView

        user = user or make_superuser(f"dupserial-{empty_bay.pk}")
        view = InstallModuleView()
        view._librenms_api = MagicMock(server_key="default")
        inventory_item = {
            "entPhysicalIndex": 100,
            "entPhysicalClass": "module",
            "entPhysicalName": empty_bay.name,
            "entPhysicalModelName": module_type.model,
            "entPhysicalSerialNum": serial,
        }
        cache_key = view.get_cache_key(device, "inventory", server_key="default")
        cache.set(cache_key, trusted_module_inventory_payload(device, [inventory_item]))
        # The table offers no install for a serial the device holds, so the serial lands after the render.
        Module.objects.filter(pk=installed.pk).update(serial="")
        _action, fields = rendered_module_form(render_module_tab(device, user=user), "install-module", 100)
        Module.objects.filter(pk=installed.pk).update(serial=installed.serial)
        request = make_request("post", fields, user=user, path="/x/")
        view.setup(request)
        try:
            view.post(request, pk=device.pk)
        finally:
            cache.delete(cache_key)
        return message_texts(request)

    def test_install_is_refused_when_the_serial_is_already_on_the_device(self):
        """Installing a part NetBox already holds would create a second record of one object."""
        from dcim.models import Module

        device, module_type, installed, empty_bay = self._device_with_installed_serial("dupserial", "DUP-SN")

        texts = self._post_install(device, module_type, installed, empty_bay, "DUP-SN")

        assert texts == ["Serial 'DUP-SN' is already installed on this device. Nothing was installed."]
        assert Module.objects.filter(device=device).count() == 1, "a second Module was created for one serial"
        assert not Module.objects.filter(module_bay=empty_bay).exists()
        installed.refresh_from_db()
        assert installed.serial == "DUP-SN"

    def test_install_still_works_for_a_serial_not_yet_on_the_device(self):
        """Positive control: the guard must not block an ordinary first install."""
        from dcim.models import Module

        device, module_type, installed, empty_bay = self._device_with_installed_serial("dupserial-ok", "FIRST-SN")

        self._post_install(device, module_type, installed, empty_bay, "SECOND-SN")

        assert Module.objects.filter(module_bay=empty_bay).exists(), "an unrelated serial was refused"
        assert Module.objects.filter(device=device).count() == 2

    def test_an_add_only_operator_is_refused_too(self):
        """
        Installing needs add_module, not change_module, so existence must be read unrestricted.

        A guard that searched only modules this operator may CHANGE would come back empty here and
        let the duplicate through.
        """
        from dcim.models import Device, Interface, Module, ModuleBay, ModuleType

        from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms

        device, module_type, installed, empty_bay = self._device_with_installed_serial("dupserial-addonly", "ADD-SN")

        user = make_user_with_perms("dupserial-addonly-user", [])
        for i, (model, action) in enumerate(
            [
                (Device, "view"),
                (ModuleBay, "view"),
                (ModuleType, "view"),
                (Module, "add"),
                (Interface, "add"),
                (Interface, "change"),
                (Interface, "delete"),
            ]
        ):
            user = grant(user, action, model, constraints=None, name=f"addonly-{i}")
        assert not user.has_perm("dcim.change_module"), "precondition: this operator cannot change modules"

        texts = self._post_install(device, module_type, installed, empty_bay, "ADD-SN", user=user)

        assert texts == ["Serial 'ADD-SN' is already installed on this device. Nothing was installed."]
        assert Module.objects.filter(device=device).count() == 1, "an add-only operator created a duplicate"

    def test_bulk_install_is_refused_when_the_serial_is_already_on_the_device(self):
        """InstallSelectedView builds its work list from the cache, so the row's flags cannot guard it."""
        from types import SimpleNamespace

        from dcim.models import Module
        from django.core.cache import cache

        from netbox_librenms_plugin.tests.cache_test_helpers import seed_inventory
        from netbox_librenms_plugin.tests.conftest import make_device, make_module_bay, make_module_type
        from netbox_librenms_plugin.tests.view_test_helpers import (
            make_request,
            make_superuser,
            make_view,
            message_texts,
            render_module_tab,
            rendered_module_form,
        )
        from netbox_librenms_plugin.views.base.modules_view import INSTALL_HELD
        from netbox_librenms_plugin.views.sync.modules import InstallSelectedView

        device = make_device("bulkdup", librenms_cf={"default": 77})
        module_type = make_module_type("MT-bulkdup")
        installed = Module.objects.create(
            device=device,
            module_bay=make_module_bay(device, "Slot 1"),
            module_type=module_type,
        )
        make_module_bay(device, "Slot 2")

        inventory = [
            {
                "entPhysicalIndex": 200,
                "entPhysicalClass": "module",
                "entPhysicalName": "Slot 2",
                "entPhysicalModelName": module_type.model,
                "entPhysicalSerialNum": "BULK-DUP",
            }
        ]
        user = make_superuser("bulkdup-user")
        key = seed_inventory(InstallSelectedView(), device, inventory, librenms_id=77)
        _action, fields = rendered_module_form(render_module_tab(device, user=user), "install-selected")
        # The table offers no install for a serial the device holds, so the serial lands after the render.
        Module.objects.filter(pk=installed.pk).update(serial="BULK-DUP")
        request = make_request("post", {**fields, "select": ["200"]}, user=user, path="/x/")
        view = make_view(InstallSelectedView, request, librenms_api=SimpleNamespace(server_key="default"))
        try:
            view.post(request, pk=device.pk)
        finally:
            cache.delete(key)

        assert Module.objects.filter(device=device).count() == 1, "the bulk path created a duplicate serial"
        assert any(INSTALL_HELD.format(serial="BULK-DUP") in text for text in message_texts(request))

    def test_a_blank_inventory_serial_still_installs(self):
        """Blank and placeholder serials carry no identity, so they must not collide with each other."""
        from dcim.models import Module

        device, module_type, installed, empty_bay = self._device_with_installed_serial("dupserial-blank", "")

        self._post_install(device, module_type, installed, empty_bay, "")

        assert Module.objects.filter(module_bay=empty_bay).exists(), "a blank serial was treated as identity"

    @pytest.mark.parametrize(("stored", "refused"), [("S/N LEGACY-SN1", True), ("OTHER-SN1", False)])
    def test_a_legacy_row_that_stores_the_rule_output_refuses_the_install(self, stored, refused):
        """An earlier release stored "S/N S/N LEGACY-SN1" as its rule output "S/N LEGACY-SN1", which keys again."""
        from dcim.models import Module

        from netbox_librenms_plugin.models import NormalizationRule

        NormalizationRule.objects.get_or_create(
            scope="serial", match_pattern=r"^S/N\s+(.+)$", manufacturer=None, defaults={"replacement": r"\1"}
        )
        device, module_type, installed, empty_bay = self._device_with_installed_serial(
            f"dupserial-legacy-{refused}", stored
        )

        texts = self._post_install(device, module_type, installed, empty_bay, "S/N S/N LEGACY-SN1")

        if refused:
            assert texts == ["Serial 'S/N S/N LEGACY-SN1' is already installed on this device. Nothing was installed."]
            assert Module.objects.filter(device=device).count() == 1, "a second Module was created for one serial"
        else:
            assert Module.objects.get(module_bay=empty_bay).serial == "S/N S/N LEGACY-SN1"
        installed.refresh_from_db()
        assert installed.serial == stored


@pytest.mark.django_db
class TestIdentityIsNotGatedOnBayMapping:
    """
    A module already installed must be reported even when bay matching fails.

    Bay matching runs on operator-configured name mappings and is expected to be wrong sometimes.
    Serial is evidence about the hardware. Deriving "is this already in NetBox" from the mapping
    means one mapping mistake hides real NetBox state.
    """

    @staticmethod
    def _rows_for(prefix, inventory, extra_bay=None):
        """Build real table rows for `inventory` against a device holding one installed module."""
        from types import SimpleNamespace

        from dcim.models import Module

        from netbox_librenms_plugin.tests.conftest import make_device, make_module_bay, make_module_type
        from netbox_librenms_plugin.inventory_policy import load_inventory_policy
        from netbox_librenms_plugin.module_grants import module_inventory_snapshot_digest, read_module_grant
        from netbox_librenms_plugin.tests.view_test_helpers import make_request, make_superuser, make_view
        from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

        device = make_device(prefix, librenms_cf={"default": 91})
        module_type = make_module_type(f"MT-{prefix}")
        installed = Module.objects.create(
            device=device,
            module_bay=make_module_bay(device, "Slot 1"),
            module_type=module_type,
            serial=f"{prefix}-SN",
        )
        if extra_bay:
            make_module_bay(device, extra_bay)

        request = make_request("get", {}, user=make_superuser(f"{prefix}-user"), path="/x/")
        view = make_view(DeviceModuleTableView, request, librenms_api=SimpleNamespace(server_key="session-default"))
        context = view._build_context(request, device, inventory, server_key="default")
        assert context["table"].server_key == "default"
        digest = module_inventory_snapshot_digest(inventory)
        fingerprint = load_inventory_policy(device.pk).fingerprint
        assert context["table"].attrs["data-selection-snapshot"] == f"{digest}:{fingerprint}"
        manifest = read_module_grant(
            context["install_selected_inventory_binding"],
            action="install_selected",
            page_device_id=device.pk,
            server_key="default",
        )
        assert (manifest.device_id, manifest.inventory_digest, manifest.policy_fingerprint) == (
            device.pk,
            digest,
            fingerprint,
        )
        return device, module_type, installed, list(context["table"].data)

    def test_a_row_with_no_matching_bay_still_reports_the_installed_module(self):
        """The reported symptom: a PSU installed in NetBox renders as if it were absent."""
        prefix = "identity-nobay"
        inventory = [
            {
                "entPhysicalIndex": 300,
                "entPhysicalName": "No Such Bay",
                "entPhysicalClass": "powerSupply",
                "entPhysicalModelName": f"MT-{prefix}",
                "entPhysicalSerialNum": f"{prefix}-SN",
            }
        ]
        _device, _module_type, installed, rows = self._rows_for(prefix, inventory)

        row = next(r for r in rows if r.get("ent_physical_index") == 300)
        assert row["status"] == "No Bay"  # precondition: bay matching really did fail
        assert row.get("serial_conflict_module") is not None, "an installed module was not reported"
        assert row["serial_conflict_module"].pk == installed.pk

    @staticmethod
    def _render_bay_cell(device, record):
        """Render the Module Bay cell for one row through the real table."""
        from netbox_librenms_plugin.tables.modules import LibreNMSModuleTable

        table = LibreNMSModuleTable([], device=device, server_key="default", has_write_permission=True)
        return str(table.render_module_bay(record.get("module_bay", "-"), record))

    def test_an_unmatched_bay_reports_where_the_module_actually_is(self):
        """Report where NetBox holds a part when no bay matches."""
        prefix = "identity-render"
        inventory = [
            {
                "entPhysicalIndex": 500,
                "entPhysicalName": "No Such Bay",
                "entPhysicalClass": "powerSupply",
                "entPhysicalModelName": f"MT-{prefix}",
                "entPhysicalSerialNum": f"{prefix}-SN",
            }
        ]
        device, _mt, installed, rows = self._rows_for(prefix, inventory)
        row = next(r for r in rows if r.get("ent_physical_index") == 500)
        assert row["status"] == "No Bay"  # precondition

        html = self._render_bay_cell(device, row)

        assert installed.module_bay.name in html, "the actual bay is not named"
        assert installed.get_absolute_url() in html, "the installed module is not linked"

    def test_an_ambiguous_serial_says_so_rather_than_naming_one_module(self):
        """Two modules share the serial, so the row must not imply a single location."""
        from dcim.models import Module

        from netbox_librenms_plugin.tests.conftest import make_device, make_module_bay, make_module_type

        device = make_device("identity-ambig")
        module_type = make_module_type("MT-identity-ambig")
        for bay in ("Slot 1", "Slot 2"):
            Module.objects.create(
                device=device,
                module_bay=make_module_bay(device, bay),
                module_type=module_type,
                serial="AMBIG-SN",
            )

        row = {"status": "No Bay", "module_bay": "-", "serial_conflict_ambiguous": True}
        html = self._render_bay_cell(device, row)

        assert "more than one" in html.lower()

    def test_a_row_sharing_its_parents_serial_is_not_a_conflict(self):
        """A fan tray and its fans repeat one serial; each child must not conflict with its parent."""
        prefix = "identity-ancestor"
        inventory = [
            {
                "entPhysicalIndex": 400,
                "entPhysicalName": "Fan Tray",
                "entPhysicalClass": "fan",
                "entPhysicalModelName": f"MT-{prefix}",
                "entPhysicalSerialNum": f"{prefix}-SN",
            },
            {
                "entPhysicalIndex": 401,
                "entPhysicalName": "Fan 0",
                "entPhysicalClass": "fan",
                "entPhysicalContainedIn": 400,
                "entPhysicalModelName": f"MT-{prefix}",
                "entPhysicalSerialNum": f"{prefix}-SN",
            },
        ]
        _device, _mt, _installed, rows = self._rows_for(prefix, inventory)

        child = next(r for r in rows if r.get("ent_physical_index") == 401)
        assert child.get("serial_conflict_module") is None, "a child was flagged against its own parent's serial"
        assert not child.get("can_move_from")


class TestModuleCreationIsGuarded:
    """
    Only guarded code may construct a Module in the module-sync views.

    The device-scoped duplicate check is easy to forget when a fourth creation path is added, and
    the failure is silent: a second NetBox record for one physical part. This asserts where the
    authority to create a Module lives. It is a structural check, so it is paired with the
    end-to-end refusals in TestInstallRefusesADuplicateSerial rather than standing alone.

    It cannot see Module.objects.create(), bulk_create(), an aliased import, or a creation moved
    outside views/sync/. Those would need their own rule.
    """

    GUARD = "_module_already_on_device"

    # qualified function -> why it may create a Module without the device-scoped guard
    EXEMPT = {
        "ReplaceModuleView.post": (
            "runs its own global serial-conflict resolution inside the complete Device scope, including "
            "the permission-masked count refusal; deliberately not narrowed to the device"
        ),
    }

    @classmethod
    def _definitions(cls, tree):
        """Yield (qualified_name, node) for module-level functions and methods."""
        import ast

        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                yield node.name, node
            elif isinstance(node, ast.ClassDef):
                for child in node.body:
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        yield f"{node.name}.{child.name}", child

    @classmethod
    def _scan_tree(cls, tree, label):
        """Return ["<label>:<line> <qualified name>"] for unguarded Module constructions."""
        import ast

        def calls(node, name):
            return any(isinstance(n, ast.Call) and getattr(n.func, "id", "") == name for n in ast.walk(node))

        offenders = []
        for qualified, node in cls._definitions(tree):
            if not calls(node, "Module"):
                continue
            if calls(node, cls.GUARD) or qualified in cls.EXEMPT:
                continue
            offenders.append(f"{label}:{node.lineno} {qualified}")
        return offenders

    def test_every_module_creation_is_guarded(self):
        """A creation path that forgets the guard writes a duplicate record for one physical part."""
        import ast
        import pathlib

        import netbox_librenms_plugin

        sync_views = pathlib.Path(netbox_librenms_plugin.__file__).parent / "views" / "sync"
        offenders = []
        for path in sorted(sync_views.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
            offenders.extend(self._scan_tree(tree, path.name))

        assert not offenders, (
            f"Module(...) built without calling {self.GUARD}() in the same function. Either call the "
            f"guard, or add the function to EXEMPT with the reason it is safe: {offenders}"
        )

    def test_the_scan_reports_an_unguarded_creation(self):
        """Positive control: without this the assertion above passes even if the scan sees nothing."""
        import ast

        source = (
            "class NewInstallView:\n"
            "    def post(self, request):\n"
            "        module = Module(device=d, module_bay=b)\n"
            "        module.save()\n"
        )
        offenders = self._scan_tree(ast.parse(source), "synthetic.py")

        assert offenders == ["synthetic.py:2 NewInstallView.post"]

    def test_the_scan_accepts_a_guarded_creation(self):
        """A guarded path must not be reported, or the rule would be unusable."""
        import ast

        source = (
            "class NewInstallView:\n"
            "    def post(self, request):\n"
            "        if _module_already_on_device(d, s, qs):\n"
            "            return None\n"
            "        module = Module(device=d, module_bay=b)\n"
        )

        assert self._scan_tree(ast.parse(source), "synthetic.py") == []


class TestScopedRowLocks:
    def test_restricted_queryset_locks_only_the_target_table(self):
        """Permission joins must not become PostgreSQL row-lock targets."""
        import ast
        import pathlib

        import netbox_librenms_plugin

        views_root = pathlib.Path(netbox_librenms_plugin.__file__).parent / "views"
        offenders = []
        for path in sorted(views_root.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call) or getattr(node.func, "attr", "") != "select_for_update":
                    continue
                receiver = node.func.value
                is_restricted = any(
                    isinstance(inner, ast.Call)
                    and getattr(inner.func, "attr", "") in {"restricted_queryset", "restrict"}
                    for inner in ast.walk(receiver)
                )
                if not is_restricted:
                    continue
                of_keyword = next((kw for kw in node.keywords if kw.arg == "of"), None)
                if not (
                    of_keyword
                    and isinstance(of_keyword.value, (ast.Tuple, ast.List))
                    and [getattr(item, "value", None) for item in of_keyword.value.elts] == ["self"]
                ):
                    offenders.append((str(path.relative_to(views_root)), node.lineno))

        assert not offenders, f"restricted row locks must use select_for_update(of=('self',)): {offenders}"


@pytest.mark.django_db
class TestGatedViewsRefuseOutOfScopeObjects:
    """Real gates and restricted querysets keep representative view families within constrained grants."""

    @staticmethod
    def _user(username, model_grants):
        """A real non-superuser with plugin write plus ``model_grants`` = [(model, action, constraints)]."""
        from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms

        user = make_user_with_perms(username, [])
        for i, (model, action, constraints) in enumerate(model_grants):
            user = grant(
                user,
                action,
                model,
                constraints=constraints,
                name=f"{username}-{action}-{i}",
            )
        return user

    @staticmethod
    def _request(user, data, method="post"):
        from netbox_librenms_plugin.tests.view_test_helpers import make_request

        return make_request(method, data, user=user, path="/x/")

    def test_device_field_write_404s_a_device_outside_the_grant(self):
        """UpdateDeviceNameView writes the device itself, so a pk-constrained change_device must not reach another one."""
        from dcim.models import Device
        from django.http import Http404

        from netbox_librenms_plugin.tests.conftest import make_device
        from netbox_librenms_plugin.views.sync.device_fields import UpdateDeviceNameView

        in_scope = make_device("scope-devfield-in")
        out_of_scope = make_device("scope-devfield-out")
        original_name = out_of_scope.name
        user = self._user("scope-devfield", [(Device, "change", {"pk": in_scope.pk})])

        view = UpdateDeviceNameView()
        request = self._request(user, {"server_key": "default"})
        view.setup(request)
        with pytest.raises(Http404):
            view.post(request, pk=out_of_scope.pk)

        out_of_scope.refresh_from_db()
        assert out_of_scope.name == original_name  # untouched

    def test_ip_sync_404s_an_owner_outside_the_grant(self):
        """SyncIPAddressesView resolves the owner device by URL pk; a scoped view_device must not reach another."""
        from dcim.models import Device, Interface
        from django.http import Http404
        from ipam.models import IPAddress

        from netbox_librenms_plugin.tests.conftest import make_device
        from netbox_librenms_plugin.views.sync.ip_addresses import SyncIPAddressesView

        in_scope = make_device("scope-ipsync-in")
        out_of_scope = make_device("scope-ipsync-out")
        user = self._user(
            "scope-ipsync",
            [
                (Device, "view", {"pk": in_scope.pk}),
                (Interface, "view", None),
                (IPAddress, "add", None),
                (IPAddress, "change", None),
            ],
        )

        view = SyncIPAddressesView()
        request = self._request(user, {"server_key": "default", "select": ["10.0.0.1"]})
        view.setup(request)
        with pytest.raises(Http404):
            view.post(request, object_type="device", pk=out_of_scope.pk)

    def test_module_install_404s_a_page_device_outside_the_grant(self):
        """InstallModuleView resolves the page device by URL pk before touching modules."""
        from dcim.models import Device, Interface, Module, ModuleBay, ModuleType
        from django.http import Http404

        from netbox_librenms_plugin.tests.conftest import make_device
        from netbox_librenms_plugin.views.sync.modules import InstallModuleView

        in_scope = make_device("scope-modinstall-in")
        out_of_scope = make_device("scope-modinstall-out")
        user = self._user(
            "scope-modinstall",
            [
                (Device, "view", {"pk": in_scope.pk}),
                (ModuleBay, "view", None),
                (ModuleType, "view", None),
                (Module, "add", None),
                (Interface, "add", None),
                (Interface, "change", None),
                (Interface, "delete", None),
            ],
        )

        view = InstallModuleView()
        request = self._request(user, {"server_key": "default"})
        view.setup(request)
        with pytest.raises(Http404):
            view.post(request, pk=out_of_scope.pk)

    def test_location_push_404s_a_device_outside_the_grant(self):
        """UpdateDeviceLocationView is gated by the plugin write permission and reads the device by URL pk, so it must scope that read too."""
        from dcim.models import Device
        from django.http import Http404

        from netbox_librenms_plugin.tests.conftest import make_device
        from netbox_librenms_plugin.views.sync.devices import UpdateDeviceLocationView

        in_scope = make_device("scope-loc-in")
        out_of_scope = make_device("scope-loc-out")
        user = self._user("scope-loc", [(Device, "view", {"pk": in_scope.pk})])

        view = UpdateDeviceLocationView()
        request = self._request(user, {"server_key": "default"})
        view.setup(request)
        with pytest.raises(Http404):
            view.post(request, pk=out_of_scope.pk)

    def test_module_move_refuses_a_conflict_module_outside_the_grant(self):
        """MoveModuleView reassigns the conflict module's bay/device, and its pk comes from the POST — a secondary lookup the primary scoping does not cover."""
        from dcim.models import Device, Manufacturer, Module, ModuleBay, ModuleType

        from netbox_librenms_plugin.tests.conftest import make_device
        from netbox_librenms_plugin.views.sync.modules import MoveModuleView

        page_device = make_device("scope-move-page")
        other_device = make_device("scope-move-other")
        mfr, _ = Manufacturer.objects.get_or_create(name="Mfr-scope-move", slug="mfr-scope-move")
        mtype = ModuleType.objects.create(manufacturer=mfr, model="MT-scope-move")
        target_bay = ModuleBay.objects.create(device=page_device, name="Slot 1")
        foreign_bay = ModuleBay.objects.create(device=other_device, name="Slot 9")
        # The module the caller names lives on a device the grant does NOT cover.
        foreign_module = Module.objects.create(device=other_device, module_bay=foreign_bay, module_type=mtype)

        user = self._user(
            "scope-move",
            [
                (Device, "view", {"pk": page_device.pk}),
                (ModuleBay, "view", None),  # so the run reaches the conflict-module lookup under test
                (Module, "change", {"device__name": "scope-move-page"}),
                (Module, "delete", {"device__name": "scope-move-page"}),
            ],
        )
        view = MoveModuleView()
        request = self._request(
            user,
            {
                "server_key": "default",
                "conflict_module_id": str(foreign_module.pk),
                "target_bay_id": str(target_bay.pk),
                **move_offer_fields(None, foreign_module, target_bay.pk),
            },
        )
        view.setup(request)
        view.post(request, pk=page_device.pk)

        foreign_module.refresh_from_db()
        assert foreign_module.device_id == other_device.pk  # not moved
        assert foreign_module.module_bay_id == foreign_bay.pk

    def test_module_serial_update_refuses_a_module_outside_the_grant(self):
        """UpdateModuleSerialView writes the serial of a module whose pk comes from the POST, filtered only by device."""
        from dcim.models import Device, Module, ModuleBay
        from django.contrib.auth import get_user_model
        from django.core.cache import cache
        from users.models import ObjectPermission

        from netbox_librenms_plugin.tests.conftest import make_device, make_module_bay, make_module_type
        from netbox_librenms_plugin.tests.view_test_helpers import (
            message_texts,
            render_module_tab,
            rendered_module_form,
            trusted_module_inventory_payload,
        )
        from netbox_librenms_plugin.views.sync.modules import MODULE_GONE, UpdateModuleSerialView

        page_device = make_device("scope-modserial-page")
        mtype = make_module_type("MT-scope-modserial")
        bay = make_module_bay(page_device, "Slot 1")
        # On the page device, so the view's device filter passes; only the grant excludes it.
        module = Module.objects.create(device=page_device, module_bay=bay, module_type=mtype, serial="ORIGINAL")
        decoy = Module.objects.create(
            device=page_device, module_bay=make_module_bay(page_device, "Slot 2"), module_type=mtype
        )

        user = self._user(
            "scope-modserial",
            [
                (Device, "view", {"pk": page_device.pk}),
                (Module, "view", None),
                (Module, "change", {"pk__in": [decoy.pk, module.pk]}),
                (ModuleBay, "view", {"pk": bay.pk}),
            ],
        )
        view = UpdateModuleSerialView()
        request = self._request(
            user,
            {"server_key": "default", "module_id": str(module.pk), "ent_index": "4001"},
        )
        view.setup(request)
        # The serial now comes from the cached row, so the snapshot has to carry it for the grant
        # filter to be the only thing that stops the write. Derive the namespace the view resolves
        # rather than naming a server: the configured set differs between environments.
        server_key = view.resolve_posted_server_key_or_none(request.POST)
        assert server_key is not None, "this test needs a resolvable server namespace"
        inventory_item = {
            "entPhysicalIndex": 4001,
            "entPhysicalClass": "module",
            "entPhysicalName": bay.name,
            "entPhysicalModelName": mtype.model,
            "entPhysicalSerialNum": "HIJACKED",
        }
        cache_key = view.get_cache_key(page_device, "inventory", server_key=server_key)
        cache.set(
            cache_key,
            trusted_module_inventory_payload(
                page_device,
                [inventory_item],
                server_key=server_key,
                librenms_id=901,
            ),
            timeout=300,
        )
        # The table offers the update in the change scope; the scope then loses the module before the POST.
        _action, fields = rendered_module_form(
            render_module_tab(page_device, user=user, server_key=server_key), "update-module-serial", 4001
        )
        assert fields["module_id"] == str(module.pk)
        ObjectPermission.objects.filter(name="scope-modserial-change-2").update(constraints={"pk": decoy.pk})
        user = get_user_model().objects.get(pk=user.pk)
        request = self._request(user, fields)
        view.setup(request)
        try:
            view.post(request, pk=page_device.pk)
        finally:
            cache.delete(cache_key)

        module.refresh_from_db()
        assert module.serial == "ORIGINAL"
        # Names the reason, so a row the view never resolved cannot pass this test.
        assert MODULE_GONE in message_texts(request, "error")

    @staticmethod
    def _locks_device(queries, pk):
        """Return whether a captured statement locks the Device row *pk*, by equality or ``IN``, at any strength."""
        from dcim.models import Device

        from netbox_librenms_plugin.tests.lock_conflict_helpers import locks_row

        return any(locks_row(query["sql"], Device, pk) for query in queries)

    @pytest.mark.parametrize("single", [True, False])
    def test_the_device_lock_check_sees_a_single_and_a_batch_device_lock(self, single):
        """Positive control: the check finds the Device lock that the writers take, for one row and for a batch."""
        from dcim.models import Device
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from netbox_librenms_plugin.tests.conftest import make_device

        locked = make_device("scope-lock-control-locked")
        other = make_device("scope-lock-control-other")
        rows = Device.objects.select_for_update(no_key=True)
        with CaptureQueriesContext(connection) as queries:
            if single:
                rows.get(pk=locked.pk)
            else:
                list(rows.filter(pk__in=[locked.pk, other.pk]))
        assert len(queries) == 1
        assert self._locks_device(queries, locked.pk)

    @pytest.mark.parametrize("named", ["hidden", "missing"])
    def test_module_move_answers_a_hidden_module_as_a_missing_one(self, named):
        """A module outside the change grant gets the answer of a missing pk, before its device is locked."""
        from dcim.models import Device, Manufacturer, Module, ModuleBay, ModuleType
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from netbox_librenms_plugin.tests.conftest import make_device
        from netbox_librenms_plugin.tests.view_test_helpers import message_texts
        from netbox_librenms_plugin.utils import netbox_relocates_module_subtree
        from netbox_librenms_plugin.views.sync.modules import MoveModuleView

        if not netbox_relocates_module_subtree():
            pytest.skip("NetBox moves a module from 4.7.")
        page_device = make_device("scope-move-hidden-page")
        other_device = make_device("scope-move-hidden-other")
        mfr, _ = Manufacturer.objects.get_or_create(name="Mfr-scope-move-hidden", slug="mfr-scope-move-hidden")
        mtype = ModuleType.objects.create(manufacturer=mfr, model="MT-scope-move-hidden")
        target_bay = ModuleBay.objects.create(device=page_device, name="Slot 1")
        foreign_bay = ModuleBay.objects.create(device=other_device, name="Slot 9")
        hidden = Module.objects.create(device=other_device, module_bay=foreign_bay, module_type=mtype)
        module_id = hidden.pk if named == "hidden" else hidden.pk + 1000
        user = self._user(
            f"scope-move-{named}",
            [
                (Device, "view", None),
                (ModuleBay, "view", None),
                (Module, "change", {"device__name": "scope-move-hidden-page"}),
                (Module, "delete", {"device__name": "scope-move-hidden-page"}),
            ],
        )
        view = MoveModuleView()
        request = self._request(user, {"conflict_module_id": str(module_id), "target_bay_id": str(target_bay.pk)})
        view.setup(request)

        with CaptureQueriesContext(connection) as queries:
            view.post(request, pk=page_device.pk)

        assert message_texts(request, "error") == ["Module no longer exists."]
        assert self._locks_device(queries, other_device.pk) is False
        # The serials of the posted module and its subtree are read only after the grant admits it.
        posted_pk = re.compile(rf"\b{module_id}\b")
        serial_reads = [
            query["sql"]
            for query in queries.captured_queries
            if '"dcim_module"."serial"' in query["sql"] and posted_pk.search(query["sql"])
        ]
        assert serial_reads == []
        hidden.refresh_from_db()
        assert (hidden.device_id, hidden.module_bay_id) == (other_device.pk, foreign_bay.pk)

    @pytest.mark.parametrize("named", ["hidden", "missing"])
    def test_module_serial_update_answers_a_hidden_module_as_a_missing_one(self, named):
        """A module outside the change grant gets the answer of a missing pk, before its device is locked."""
        from dcim.models import Device, Module, ModuleBay
        from django.core.cache import cache
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from netbox_librenms_plugin.tests.conftest import make_device, make_module_bay, make_module_type
        from netbox_librenms_plugin.tests.view_test_helpers import (
            message_texts,
            render_module_tab,
            rendered_module_form,
            trusted_module_inventory_payload,
        )
        from netbox_librenms_plugin.views.sync.modules import UpdateModuleSerialView

        page_device = make_device(f"scope-modserial-{named}-page")
        other_device = make_device(f"scope-modserial-{named}-other")
        mtype = make_module_type(f"MT-scope-modserial-{named}")
        bay = make_module_bay(page_device, "Slot 1")
        Module.objects.create(device=page_device, module_bay=bay, module_type=mtype, serial="ORIGINAL")
        hidden = Module.objects.create(
            device=other_device, module_bay=make_module_bay(other_device, "Slot 9"), module_type=mtype, serial="KEEP"
        )
        user = self._user(
            f"scope-modserial-{named}",
            [
                (Device, "view", {"pk": page_device.pk}),
                (ModuleBay, "view", {"pk": bay.pk}),
                (Module, "change", {"device_id": page_device.pk}),
            ],
        )
        view = UpdateModuleSerialView()
        request = self._request(user, {"server_key": "default"})
        view.setup(request)
        server_key = view.resolve_posted_server_key_or_none(request.POST)
        assert server_key is not None, "this test needs a resolvable server namespace"
        inventory_item = {
            "entPhysicalIndex": 4002,
            "entPhysicalClass": "module",
            "entPhysicalName": bay.name,
            "entPhysicalModelName": mtype.model,
            "entPhysicalSerialNum": "REPORTED123",
        }
        cache_key = view.get_cache_key(page_device, "inventory", server_key=server_key)
        cache.set(
            cache_key,
            trusted_module_inventory_payload(page_device, [inventory_item], server_key=server_key, librenms_id=902),
            timeout=300,
        )
        _action, fields = rendered_module_form(
            render_module_tab(page_device, user=user, server_key=server_key), "update-module-serial", 4002
        )
        fields["module_id"] = str(hidden.pk if named == "hidden" else hidden.pk + 1000)
        request = self._request(user, fields)
        view.setup(request)
        try:
            with CaptureQueriesContext(connection) as queries:
                view.post(request, pk=page_device.pk)
        finally:
            cache.delete(cache_key)

        assert message_texts(request, "error") == ["Module no longer exists."]
        assert self._locks_device(queries, other_device.pk) is False
        hidden.refresh_from_db()
        assert hidden.serial == "KEEP"

    def test_module_replace_refuses_to_delete_the_target_outside_the_delete_grant(self):
        """Replace deletes its target, so change access alone must not authorize the operation."""
        from dcim.models import Device, Interface, Module, ModuleType
        from django.core.cache import cache
        from django.http import Http404

        from netbox_librenms_plugin.tests.conftest import make_device, make_module_bay, make_module_type
        from netbox_librenms_plugin.views.sync.modules import ReplaceModuleView

        device = make_device("scope-replace-target")
        module_type = make_module_type("MT-scope-replace-target")
        target = Module.objects.create(
            device=device,
            module_bay=make_module_bay(device, "Slot 1"),
            module_type=module_type,
            serial="OLD-TARGET",
        )
        decoy = Module.objects.create(
            device=device,
            module_bay=make_module_bay(device, "Slot 2"),
            module_type=module_type,
        )
        user = self._user(
            "scope-replace-target",
            [
                (Device, "view", {"pk": device.pk}),
                (ModuleType, "view", {"pk": module_type.pk}),
                (Module, "add", None),
                (Module, "change", {"pk": target.pk}),
                (Module, "delete", {"pk": decoy.pk}),
                (Interface, "add", None),
                (Interface, "change", None),
                (Interface, "delete", None),
            ],
        )
        view = ReplaceModuleView()
        from netbox_librenms_plugin.librenms_api import LibreNMSAPI

        server_key = configured_server_key()
        view._librenms_api = LibreNMSAPI(server_key=server_key)
        request = self._request(
            user,
            {"server_key": server_key, "module_id": str(target.pk), "ent_index": "100"},
        )
        view.setup(request)
        cache_key = view.get_cache_key(device, "inventory", server_key=server_key)
        cache.set(
            cache_key,
            trusted_module_inventory_payload(
                device,
                [
                    {
                        "entPhysicalIndex": 100,
                        "entPhysicalModelName": module_type.model,
                        "entPhysicalSerialNum": "NEW-TARGET",
                    }
                ],
                server_key=server_key,
            ),
        )
        try:
            with pytest.raises(Http404):
                view.post(request, pk=device.pk)
        finally:
            cache.delete(cache_key)

        target.refresh_from_db()
        assert target.serial == "OLD-TARGET"
        assert Module.objects.filter(module_bay=target.module_bay).count() == 1

    def test_module_replace_fails_closed_on_a_hidden_serial_conflict(self):
        """An existing serial outside delete scope must block replacement, not become a duplicate."""
        from dcim.models import Device, Interface, Module, ModuleBay, ModuleType
        from django.core.cache import cache

        from netbox_librenms_plugin.tests.conftest import make_device, make_module_bay, make_module_type
        from netbox_librenms_plugin.module_grants import GrantRefusal
        from netbox_librenms_plugin.tests.view_test_helpers import message_texts, rendered_modal_form
        from netbox_librenms_plugin.views.sync.modules import ReplaceModuleView

        device = make_device("scope-replace-conflict")
        other_device = make_device("scope-replace-hidden")
        module_type = make_module_type("MT-scope-replace-conflict")
        target = Module.objects.create(
            device=device,
            module_bay=make_module_bay(device, "Slot 1"),
            module_type=module_type,
            serial="OLD-CONFLICT",
        )
        # The modal offers no Replace over a hidden conflict, so the conflicting serial lands after the render.
        hidden = Module.objects.create(
            device=other_device,
            module_bay=make_module_bay(other_device, "Secret Slot"),
            module_type=module_type,
        )
        user = self._user(
            "scope-replace-conflict",
            [
                (Device, "view", {"pk": device.pk}),
                (ModuleBay, "view", {"pk": target.module_bay_id}),
                (ModuleType, "view", {"pk": module_type.pk}),
                (Module, "view", {"pk": target.pk}),
                (Module, "add", None),
                (Module, "change", {"pk": target.pk}),
                (Module, "delete", {"pk": target.pk}),
                (Interface, "add", None),
                (Interface, "change", None),
                (Interface, "delete", None),
            ],
        )
        view = ReplaceModuleView()
        from netbox_librenms_plugin.librenms_api import LibreNMSAPI

        server_key = configured_server_key()
        view._librenms_api = LibreNMSAPI(server_key=server_key)
        inventory_item = {
            "entPhysicalIndex": 100,
            "entPhysicalClass": "module",
            "entPhysicalName": target.module_bay.name,
            "entPhysicalModelName": module_type.model,
            "entPhysicalSerialNum": "INCOMING-CONFLICT",
        }
        cache_key = view.get_cache_key(device, "inventory", server_key=server_key)
        cache.set(
            cache_key,
            trusted_module_inventory_payload(
                device,
                [inventory_item],
                server_key=server_key,
            ),
        )
        _action, fields = rendered_modal_form(device, 100, "replace-module", user=user, server_key=server_key)
        Module.objects.filter(pk=hidden.pk).update(serial="INCOMING-CONFLICT")
        request = self._request(user, fields)
        view.setup(request)
        try:
            view.post(request, pk=device.pk)
        finally:
            cache.delete(cache_key)

        target.refresh_from_db()
        hidden.refresh_from_db()
        assert target.serial == "OLD-CONFLICT"
        assert hidden.serial == "INCOMING-CONFLICT"
        assert Module.objects.filter(serial="INCOMING-CONFLICT").count() == 1
        # The preview showed no holder of the serial, so the grant refuses the holder that appeared since.
        assert message_texts(request, "error") == [GrantRefusal.STALE.message]

    def test_module_replace_keeps_a_previewed_serial_holder_outside_delete_scope(self):
        """A preview inside the delete scope signs the Replace; once the scope misses the holder, the POST refuses."""
        from types import SimpleNamespace

        from dcim.models import Device, Interface, Module, ModuleBay, ModuleType
        from django.contrib.auth import get_user_model
        from django.core.cache import cache
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from users.models import ObjectPermission

        from netbox_librenms_plugin.librenms_api import LibreNMSAPI
        from netbox_librenms_plugin.serial_identity import module_subtrees
        from netbox_librenms_plugin.tests.conftest import make_device, make_module_bay, make_module_type
        from netbox_librenms_plugin.tests.view_test_helpers import (
            get,
            make_request,
            make_view,
            message_texts,
            module_tab_forms,
            rendered_modal_form,
            rendered_preview_query,
        )
        from netbox_librenms_plugin.views.sync.modules import (
            ModuleMismatchPreviewView,
            ReplaceModuleView,
            REPLACE_HOLDER_UNAVAILABLE,
        )

        device = make_device("scope-replace-kept")
        other_device = make_device("scope-replace-kept-holder")
        module_type = make_module_type("MT-scope-replace-kept")
        target = Module.objects.create(
            device=device,
            module_bay=make_module_bay(device, "Slot 1"),
            module_type=module_type,
            serial="OLD-KEPT",
        )
        holder = Module.objects.create(
            device=other_device,
            module_bay=make_module_bay(other_device, "Holder Slot"),
            module_type=module_type,
            serial="INCOMING-KEPT",
        )
        # The viewer sees the holder, its Device and its bay, so the preview signs the Replace with the holder.
        user = self._user(
            "scope-replace-kept",
            [
                (Device, "view", {"pk__in": [device.pk, other_device.pk]}),
                (ModuleBay, "view", {"pk__in": [target.module_bay_id, holder.module_bay_id]}),
                (ModuleType, "view", {"pk": module_type.pk}),
                (Module, "view", {"pk__in": [target.pk, holder.pk]}),
                (Module, "add", None),
                (Module, "change", {"pk": target.pk}),
                (Module, "delete", {"pk__in": [target.pk, holder.pk]}),
                (Interface, "add", None),
                (Interface, "change", None),
                (Interface, "delete", None),
            ],
        )
        view = ReplaceModuleView()
        server_key = configured_server_key()
        view._librenms_api = LibreNMSAPI(server_key=server_key)
        inventory_item = {
            "entPhysicalIndex": 100,
            "entPhysicalClass": "module",
            "entPhysicalName": target.module_bay.name,
            "entPhysicalModelName": module_type.model,
            "entPhysicalSerialNum": "INCOMING-KEPT",
        }
        cache_key = view.get_cache_key(device, "inventory", server_key=server_key)
        cache.set(cache_key, trusted_module_inventory_payload(device, [inventory_item], server_key=server_key))
        _action, fields = rendered_modal_form(device, 100, "replace-module", user=user, server_key=server_key)
        assert fields["conflict_module_id"] == str(holder.pk)
        # The delete scope now covers only the target, so a new preview offers no Replace.
        assert (
            ObjectPermission.objects.filter(name="scope-replace-kept-delete-6").update(constraints={"pk": target.pk})
            == 1
        )
        user = get_user_model().objects.get(pk=user.pk)
        query = rendered_preview_query(device, 100, user=user, server_key=server_key)
        preview_request = make_request("get", query, user=user)
        preview_view = make_view(
            ModuleMismatchPreviewView, preview_request, librenms_api=SimpleNamespace(server_key=server_key)
        )
        preview = get(preview_view, preview_request, pk=device.pk)
        assert preview.status_code == 200, preview.content
        assert [
            form for form in module_tab_forms(preview.content.decode()).forms if "replace-module" in form["action"]
        ] == []
        request = self._request(user, fields)
        view.setup(request)
        try:
            with CaptureQueriesContext(connection) as queries:
                view.post(request, pk=device.pk)
        finally:
            cache.delete(cache_key)

        target.refresh_from_db()
        holder.refresh_from_db()
        assert (target.serial, holder.serial) == ("OLD-KEPT", "INCOMING-KEPT")
        # The refusal of the holder's delete scope, not an earlier refusal of the preview.
        assert message_texts(request, "error") == [REPLACE_HOLDER_UNAVAILABLE.format(serial="INCOMING-KEPT")]
        assert other_device.name not in " ".join(message_texts(request, "error"))
        # The delete scope refuses before the write locks the holder's Device or walks the holder's subtree.
        assert self._locks_device(queries, other_device.pk) is False
        holder_subtree = re.compile(
            rf'"dcim_module"\."id" (?:= {holder.pk}\b|IN \([^)]*\b{holder.pk}\b)|"module_id" IN \([^)]*\b{holder.pk}\b'
        )

        def subtree_reads(captured):
            return [
                query["sql"]
                for query in captured.captured_queries
                if '"dcim_module"."serial"' in query["sql"] and holder_subtree.search(query["sql"])
            ]

        assert subtree_reads(queries) == []
        # Positive control: the pattern matches the real root read of the subtree walk.
        with CaptureQueriesContext(connection) as walk:
            module_subtrees([holder.pk])
        assert subtree_reads(walk), walk.captured_queries

    def test_module_preview_does_not_expose_a_hidden_serial_conflict(self):
        """The preview must not render the location or id of a conflict outside view scope."""
        from dcim.models import Device, Interface, Module, ModuleBay, ModuleType
        from django.core.cache import cache

        from netbox_librenms_plugin.tests.conftest import make_device, make_module_bay, make_module_type
        from netbox_librenms_plugin.views.sync.modules import ModuleMismatchPreviewView

        device = make_device("scope-preview-target")
        hidden_device = make_device("scope-preview-hidden")
        module_type = make_module_type("MT-scope-preview")
        target = Module.objects.create(
            device=device,
            module_bay=make_module_bay(device, "Visible Slot"),
            module_type=module_type,
            serial="OLD-PREVIEW",
        )
        hidden = Module.objects.create(
            device=hidden_device,
            module_bay=make_module_bay(hidden_device, "Hidden Slot"),
            module_type=module_type,
            serial="INCOMING-PREVIEW",
        )
        # The module grants reach the target only, so the conflict on the hidden device stays out of view.
        user = self._user(
            "scope-preview-conflict",
            [
                (Device, "view", {"pk": device.pk}),
                (ModuleBay, "view", {"pk": target.module_bay_id}),
                (Module, "view", {"pk": target.pk}),
                (Module, "add", None),
                (Module, "change", {"pk": target.pk}),
                (Module, "delete", {"pk": target.pk}),
                # The rest of the Replace grants, so the table offers the dialog.
                (ModuleType, "view", None),
                (Interface, "add", None),
                (Interface, "change", None),
                (Interface, "delete", None),
            ],
        )
        view = ModuleMismatchPreviewView()
        from netbox_librenms_plugin.librenms_api import LibreNMSAPI

        server_key = configured_server_key()
        view._librenms_api = LibreNMSAPI(server_key=server_key)
        request = self._request(
            user,
            {"server_key": server_key, "module_id": str(target.pk), "ent_index": "100"},
            method="get",
        )
        view.setup(request)
        cache_key = view.get_cache_key(device, "inventory", server_key=server_key)
        cache.set(
            cache_key,
            trusted_module_inventory_payload(
                device,
                [
                    {
                        "entPhysicalIndex": 100,
                        "entPhysicalClass": "module",
                        "entPhysicalName": target.module_bay.name,
                        "entPhysicalModelName": module_type.model,
                        "entPhysicalSerialNum": hidden.serial,
                    }
                ],
                server_key=server_key,
            ),
        )
        from netbox_librenms_plugin.tests.view_test_helpers import rendered_preview_query

        request.GET = request.GET.copy()
        request.GET["inventory_binding"] = rendered_preview_query(device, 100, user=user, server_key=server_key)[
            "inventory_binding"
        ]
        try:
            response = view.get(request, pk=device.pk)
        finally:
            cache.delete(cache_key)

        html = response.content.decode()
        assert hidden_device.name not in html
        assert hidden.module_bay.name not in html
        assert f'name="conflict_module_id" value="{hidden.pk}"' not in html
        assert "cannot view" in html
        # Serial identity is device-scoped, so a holder on another device leaves the serial update offered.
        assert "update-module-serial" in html

    def test_module_preview_does_not_name_a_conflict_bay_outside_view_scope(self):
        """The viewer sees the conflicting Module and its Device but not its bay, so the preview must not name the bay."""
        from dcim.models import Device, Module, ModuleBay
        from django.core.cache import cache

        from netbox_librenms_plugin.librenms_api import LibreNMSAPI
        from netbox_librenms_plugin.tests.conftest import make_device, make_module_bay, make_module_type
        from netbox_librenms_plugin.tests.view_test_helpers import rendered_preview_query
        from netbox_librenms_plugin.views.sync.modules import ModuleMismatchPreviewView

        device = make_device("scope-preview-bay-target")
        holder_device = make_device("scope-preview-bay-holder")
        module_type = make_module_type("MT-scope-preview-bay")
        target = Module.objects.create(
            device=device,
            module_bay=make_module_bay(device, "Visible Slot"),
            module_type=module_type,
            serial="OLD-PREVIEW-BAY",
        )
        holder = Module.objects.create(
            device=holder_device,
            module_bay=make_module_bay(holder_device, "Unlisted Bay"),
            module_type=module_type,
            serial="INCOMING-PREVIEW-BAY",
        )
        user = self._user(
            "scope-preview-bay",
            [
                (Device, "view", {"pk__in": [device.pk, holder_device.pk]}),
                (ModuleBay, "view", {"pk": target.module_bay_id}),
                (Module, "view", {"pk__in": [target.pk, holder.pk]}),
                (Module, "add", None),
                (Module, "change", {"pk": target.pk}),
                (Module, "delete", {"pk": target.pk}),
            ],
        )
        view = ModuleMismatchPreviewView()
        server_key = configured_server_key()
        view._librenms_api = LibreNMSAPI(server_key=server_key)
        item = {
            "entPhysicalIndex": 100,
            "entPhysicalClass": "module",
            "entPhysicalName": target.module_bay.name,
            "entPhysicalModelName": module_type.model,
            "entPhysicalSerialNum": holder.serial,
        }
        cache_key = view.get_cache_key(device, "inventory", server_key=server_key)
        cache.set(cache_key, trusted_module_inventory_payload(device, [item], server_key=server_key))
        query = rendered_preview_query(device, 100, user=user, server_key=server_key)
        request = self._request(user, query, method="get")
        view.setup(request)
        try:
            response = view.get(request, pk=device.pk)
        finally:
            cache.delete(cache_key)

        html = response.content.decode()
        assert response.status_code == 200
        assert holder.module_bay.name not in html
        assert f'name="conflict_module_id" value="{holder.pk}"' not in html

    def test_module_preview_does_not_name_an_installed_bay_outside_view_scope(self):
        """The viewer loses the target bay after the table rendered, so the preview must not name that bay."""
        from dcim.models import Device, Module, ModuleBay
        from django.contrib.auth import get_user_model
        from django.core.cache import cache
        from django.http import Http404
        from users.models import ObjectPermission

        from netbox_librenms_plugin.librenms_api import LibreNMSAPI
        from netbox_librenms_plugin.tests.conftest import make_device, make_module_bay, make_module_type
        from netbox_librenms_plugin.tests.view_test_helpers import rendered_preview_query
        from netbox_librenms_plugin.views.sync.modules import ModuleMismatchPreviewView

        device = make_device("scope-preview-installed-bay")
        module_type = make_module_type("MT-scope-preview-installed-bay")
        target = Module.objects.create(
            device=device,
            module_bay=make_module_bay(device, "Unlisted Installed Bay"),
            module_type=module_type,
            serial="OLD-INSTALLED-BAY",
        )
        user = self._user(
            "scope-preview-installed-bay",
            [
                (Device, "view", {"pk": device.pk}),
                (ModuleBay, "view", {"pk": target.module_bay_id}),
                (Module, "view", {"pk": target.pk}),
                (Module, "add", None),
                (Module, "change", {"pk": target.pk}),
                (Module, "delete", {"pk": target.pk}),
            ],
        )
        view = ModuleMismatchPreviewView()
        server_key = configured_server_key()
        view._librenms_api = LibreNMSAPI(server_key=server_key)
        item = {
            "entPhysicalIndex": 100,
            "entPhysicalClass": "module",
            "entPhysicalName": target.module_bay.name,
            "entPhysicalModelName": module_type.model,
            "entPhysicalSerialNum": "NEW-INSTALLED-BAY",
        }
        cache_key = view.get_cache_key(device, "inventory", server_key=server_key)
        cache.set(cache_key, trusted_module_inventory_payload(device, [item], server_key=server_key))
        query = rendered_preview_query(device, 100, user=user, server_key=server_key)
        # The ModuleBay grant loses the target bay after the table rendered.
        ObjectPermission.objects.filter(name="scope-preview-installed-bay-view-1").update(constraints={"pk": 0})
        user = get_user_model().objects.get(pk=user.pk)
        request = self._request(user, query, method="get")
        view.setup(request)
        try:
            html = view.get(request, pk=device.pk).content.decode()
        except Http404:
            html = ""
        finally:
            cache.delete(cache_key)

        assert target.module_bay.name not in html

    def test_module_table_does_not_name_a_conflict_bay_outside_view_scope(self):
        """The table names the holder of a serial, and its bay only when the viewer may see the bay."""
        from dcim.models import Device, Module, ModuleBay
        from django.core.cache import cache

        from netbox_librenms_plugin.tests.conftest import make_device, make_module_bay, make_module_type
        from netbox_librenms_plugin.tests.view_test_helpers import render_module_tab
        from netbox_librenms_plugin.views.base.modules_view import RESTRICTED_BAY_LABEL
        from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

        device = make_device("scope-table-bay-target")
        holder_device = make_device("scope-table-bay-holder")
        module_type = make_module_type("MT-scope-table-bay")
        holder = Module.objects.create(
            device=holder_device,
            module_bay=make_module_bay(holder_device, "Unlisted Bay"),
            module_type=module_type,
            serial="INCOMING-TABLE-BAY",
        )
        user = self._user(
            "scope-table-bay",
            [
                (Device, "view", {"pk__in": [device.pk, holder_device.pk]}),
                (ModuleBay, "view", {"device_id": device.pk}),
                (Module, "view", None),
            ],
        )
        server_key = configured_server_key()
        item = {
            "entPhysicalIndex": 100,
            "entPhysicalClass": "module",
            "entPhysicalName": "Slot 9",
            "entPhysicalModelName": module_type.model,
            "entPhysicalSerialNum": holder.serial,
        }
        cache_key = DeviceModuleTableView().get_cache_key(device, "inventory", server_key=server_key)
        cache.set(cache_key, trusted_module_inventory_payload(device, [item], server_key=server_key))
        try:
            html = render_module_tab(device, user=user, server_key=server_key)
        finally:
            cache.delete(cache_key)

        assert holder.module_bay.name not in html
        assert RESTRICTED_BAY_LABEL in html

    def test_module_replace_refuses_a_bay_outside_view_scope(self):
        """The viewer loses the target bay after the preview; Replace writes nothing and names no bay."""
        from dcim.models import Device, Interface, Module, ModuleBay, ModuleType
        from django.contrib.auth import get_user_model
        from django.core.cache import cache
        from django.http import Http404
        from users.models import ObjectPermission

        from netbox_librenms_plugin.librenms_api import LibreNMSAPI
        from netbox_librenms_plugin.tests.conftest import make_device, make_module_bay, make_module_type
        from netbox_librenms_plugin.tests.view_test_helpers import message_texts, rendered_modal_form
        from netbox_librenms_plugin.views.sync.modules import ReplaceModuleView

        device = make_device("scope-replace-target-bay")
        module_type = make_module_type("MT-scope-replace-target-bay")
        target = Module.objects.create(
            device=device,
            module_bay=make_module_bay(device, "Unlisted Target Bay"),
            module_type=module_type,
            serial="OLD-TARGET-BAY",
        )
        user = self._user(
            "scope-replace-target-bay",
            [
                (Device, "view", {"pk": device.pk}),
                (ModuleBay, "view", {"pk": target.module_bay_id}),
                (ModuleType, "view", None),
                (Module, "view", None),
                (Module, "add", None),
                (Module, "change", None),
                (Module, "delete", None),
                (Interface, "add", None),
                (Interface, "change", None),
                (Interface, "delete", None),
            ],
        )
        view = ReplaceModuleView()
        server_key = configured_server_key()
        view._librenms_api = LibreNMSAPI(server_key=server_key)
        inventory_item = {
            "entPhysicalIndex": 100,
            "entPhysicalClass": "module",
            "entPhysicalName": target.module_bay.name,
            "entPhysicalModelName": module_type.model,
            "entPhysicalSerialNum": "NEW-TARGET-BAY",
        }
        cache_key = view.get_cache_key(device, "inventory", server_key=server_key)
        cache.set(cache_key, trusted_module_inventory_payload(device, [inventory_item], server_key=server_key))
        _action, fields = rendered_modal_form(device, 100, "replace-module", user=user, server_key=server_key)
        # The ModuleBay grant loses the target bay after the preview.
        ObjectPermission.objects.filter(name="scope-replace-target-bay-view-1").update(constraints={"pk": 0})
        user = get_user_model().objects.get(pk=user.pk)
        request = self._request(user, fields)
        view.setup(request)
        try:
            with pytest.raises(Http404):
                view.post(request, pk=device.pk)
        finally:
            cache.delete(cache_key)

        assert Module.objects.get(pk=target.pk).serial == "OLD-TARGET-BAY"
        assert all(target.module_bay.name not in text for text in message_texts(request))

    def test_module_replace_does_not_name_a_removed_holder_bay_outside_view_scope(self):
        """The delete scope removes the holder; the message names its place only when the viewer may see the bay."""
        from dcim.models import Device, Interface, Module, ModuleBay, ModuleType
        from django.contrib.auth import get_user_model
        from django.core.cache import cache
        from users.models import ObjectPermission

        from netbox_librenms_plugin.librenms_api import LibreNMSAPI
        from netbox_librenms_plugin.tests.conftest import make_device, make_module_bay, make_module_type
        from netbox_librenms_plugin.tests.view_test_helpers import message_texts, rendered_modal_form
        from netbox_librenms_plugin.views.sync.modules import ReplaceModuleView

        device = make_device("scope-replace-named")
        other_device = make_device("scope-replace-named-holder")
        module_type = make_module_type("MT-scope-replace-named")
        target = Module.objects.create(
            device=device, module_bay=make_module_bay(device, "Slot 1"), module_type=module_type, serial="OLD-NAMED"
        )
        holder = Module.objects.create(
            device=other_device,
            module_bay=make_module_bay(other_device, "Unlisted Holder Bay"),
            module_type=module_type,
            serial="INCOMING-NAMED",
        )
        user = self._user(
            "scope-replace-named",
            [
                (Device, "view", {"pk__in": [device.pk, other_device.pk]}),
                (ModuleBay, "view", {"pk__in": [target.module_bay_id, holder.module_bay_id]}),
                (ModuleType, "view", None),
                (Module, "view", None),
                (Module, "add", None),
                (Module, "change", None),
                (Module, "delete", None),
                (Interface, "add", None),
                (Interface, "change", None),
                (Interface, "delete", None),
            ],
        )
        view = ReplaceModuleView()
        server_key = configured_server_key()
        view._librenms_api = LibreNMSAPI(server_key=server_key)
        inventory_item = {
            "entPhysicalIndex": 100,
            "entPhysicalClass": "module",
            "entPhysicalName": target.module_bay.name,
            "entPhysicalModelName": module_type.model,
            "entPhysicalSerialNum": holder.serial,
        }
        cache_key = view.get_cache_key(device, "inventory", server_key=server_key)
        cache.set(cache_key, trusted_module_inventory_payload(device, [inventory_item], server_key=server_key))
        _action, fields = rendered_modal_form(device, 100, "replace-module", user=user, server_key=server_key)
        assert fields["conflict_module_id"] == str(holder.pk)
        # The ModuleBay grant loses the holder's bay after the preview.
        ObjectPermission.objects.filter(name="scope-replace-named-view-1").update(
            constraints={"pk": target.module_bay_id}
        )
        user = get_user_model().objects.get(pk=user.pk)
        request = self._request(user, fields)
        view.setup(request)
        try:
            view.post(request, pk=device.pk)
        finally:
            cache.delete(cache_key)

        assert not Module.objects.filter(pk=holder.pk).exists()
        assert message_texts(request, "success")
        assert all(holder.module_bay.name not in text for text in message_texts(request))

    @pytest.mark.skipif(not netbox_relocates_module_subtree(), reason="NetBox moves a module from 4.7.")
    def test_module_move_does_not_name_a_source_bay_outside_view_scope(self):
        """The change scope moves the module; the message names its source bay only when the viewer may see it."""
        from types import SimpleNamespace

        from dcim.models import Device, Module, ModuleBay

        from netbox_librenms_plugin.tests.conftest import make_device, make_module_bay, make_module_type
        from netbox_librenms_plugin.tests.view_test_helpers import make_view, message_texts, post
        from netbox_librenms_plugin.views.sync.modules import MoveModuleView

        source_device = make_device("scope-move-named-source")
        target_device = make_device("scope-move-named-target")
        source_bay = make_module_bay(source_device, "Unlisted Source Bay")
        target_bay = make_module_bay(target_device, "Target Bay")
        moving = Module.objects.create(
            device=source_device,
            module_bay=source_bay,
            module_type=make_module_type("MT-scope-move-named"),
            serial="SCOPE-MOVE-NAMED",
        )
        user = self._user(
            "scope-move-named",
            [
                (Device, "view", {"pk__in": [source_device.pk, target_device.pk]}),
                (ModuleBay, "view", {"pk": target_bay.pk}),
                (Module, "view", None),
                (Module, "change", None),
                (Module, "delete", None),
            ],
        )
        server_key = configured_server_key()
        request = self._request(
            user,
            {
                "conflict_module_id": str(moving.pk),
                "target_bay_id": str(target_bay.pk),
                "selected_device_id": str(target_device.pk),
                "server_key": server_key,
                **move_offer_fields(None, moving, target_bay.pk),
            },
        )

        post(
            make_view(MoveModuleView, request, librenms_api=SimpleNamespace(server_key=server_key)),
            request,
            pk=target_device.pk,
        )

        moving.refresh_from_db()
        assert moving.module_bay_id == target_bay.pk
        assert message_texts(request, "success")
        assert all(source_bay.name not in text for text in message_texts(request))

    def test_site_location_push_refuses_a_site_outside_the_grant(self):
        """SyncSiteLocationView is gated by the plugin write permission alone and takes the site pk from the POST body."""
        from dcim.models import Site

        from netbox_librenms_plugin.views.sync.locations import SyncSiteLocationView

        in_scope = Site.objects.create(name="scope-site-in", slug="scope-site-in")
        out_of_scope = Site.objects.create(name="scope-site-out", slug="scope-site-out")
        user = self._user("scope-site", [(Site, "view", {"pk": in_scope.pk})])

        view = SyncSiteLocationView()
        request = self._request(user, {"action": "update", "pk": str(out_of_scope.pk)})
        view.setup(request)

        # Bounces on "Site not found" before any LibreNMS call, so no API stub is needed.
        assert view.get_site_by_pk(out_of_scope.pk) is None
        assert view.get_site_by_pk(in_scope.pk) == in_scope  # the grant DOES still resolve

    def test_serial_cable_sync_refuses_console_ports_outside_the_grant(self):
        """SyncCablesView cables the console ports named by the cached link row, so those reads are scoped too."""
        from dcim.models import Cable, ConsolePort, ConsoleServerPort, Device

        from netbox_librenms_plugin.tests.conftest import make_serial_device
        from netbox_librenms_plugin.views.sync.cables import SyncCablesView

        acs, csps, _ = make_serial_device("scope-serialcable-acs", csp_names=["ttyS1"])
        router, _, cps = make_serial_device("scope-serialcable-r", cp_names=["console-A"])
        csp, cp = csps[0], cps[0]

        # The grant covers the devices but NOT the console ports the row names.
        user = self._user(
            "scope-serialcable",
            [
                (Device, "view", None),
                (ConsoleServerPort, "change", {"name": "no-such-port"}),
                (ConsolePort, "change", {"name": "no-such-port"}),
                (Cable, "add", None),
                (Cable, "change", None),
            ],
        )
        view = SyncCablesView()
        view.setup(self._request(user, {"server_key": "default"}))

        link_data = {
            "_source": "serial",
            "local_port": "ttyS1",
            "netbox_local_interface_id": csp.pk,
            "netbox_remote_interface_id": cp.pk,
        }
        result = view.handle_cable_creation(link_data, {"local_port_id": "ttyS1"})

        assert result["status"] == "invalid"
        assert not Cable.objects.filter(terminations__termination_id=csp.pk).exists()

    def test_serial_cable_sync_requires_remote_change_permission(self):
        """A view-only remote console port is reported as missing remote data."""
        from dcim.models import Cable, ConsolePort, ConsoleServerPort, Device

        from netbox_librenms_plugin.tests.conftest import make_serial_device
        from netbox_librenms_plugin.views.sync.cables import SyncCablesView

        _acs, csps, _ = make_serial_device("scope-serial-view-acs", csp_names=["ttyS1"])
        _router, _, cps = make_serial_device("scope-serial-view-router", cp_names=["console-A"])
        csp, cp = csps[0], cps[0]
        user = self._user(
            "scope-serial-view",
            [
                (Device, "view", None),
                (ConsoleServerPort, "change", None),
                (ConsolePort, "view", None),
                (Cable, "add", None),
                (Cable, "change", None),
            ],
        )
        view = SyncCablesView()
        view.setup(self._request(user, {"server_key": "default"}))

        result = view.handle_cable_creation(
            {
                "_source": "serial",
                "local_port": "ttyS1",
                "netbox_local_interface_id": csp.pk,
                "netbox_remote_interface_id": cp.pk,
            },
            {"local_port_id": "ttyS1"},
        )

        assert result["status"] == "missing_remote"
        assert not Cable.objects.filter(terminations__termination_id=csp.pk).exists()

    def test_oob_interface_reuse_refuses_an_interface_outside_the_grant(self):
        """AddAsOOBView reuses an interface whose pk comes from the OOB form, filtered only by device."""
        from dcim.models import Device, Interface
        from django.db import transaction

        from netbox_librenms_plugin.tests.conftest import make_device, make_interface
        from netbox_librenms_plugin.views.imports.actions import AddAsOOBView

        device = make_device("scope-oobiface")
        granted = make_interface(device, "eth0")
        # Same device, so the view's device filter passes; only the grant excludes it.
        outside = make_interface(device, "idrac0")

        user = self._user(
            "scope-oobiface",
            [
                (Device, "view", {"pk": device.pk}),
                (Interface, "view", {"pk": granted.pk}),
            ],
        )
        request = self._request(user, {"oob_interface_id": str(outside.pk)})

        with transaction.atomic():
            resolved, _reason = AddAsOOBView._resolve_oob_interface(request, device)
        assert resolved is None  # outside the grant, so it is not handed back for the OOB attach

    @pytest.mark.parametrize("outside", ["occupant", "occupant-child", "occupant-root"])
    def test_module_move_refuses_to_delete_a_bay_occupant_outside_the_grant(self, outside):
        """MoveModuleView deletes whatever occupies the target bay; the bay filter proves where that row sits, not that the delete grant covers it."""
        from dcim.models import Device, Module, ModuleBay

        from netbox_librenms_plugin.tests.conftest import make_device, make_module_bay, make_module_type
        from netbox_librenms_plugin.tests.view_test_helpers import message_texts
        from netbox_librenms_plugin.utils import netbox_relocates_module_subtree
        from netbox_librenms_plugin.views.base.modules_view import MOVE_REMOVAL_OUTSIDE_DELETE_SCOPE
        from netbox_librenms_plugin.views.sync.modules import MOVE_STALE, MoveModuleView

        if not netbox_relocates_module_subtree():
            pytest.skip("NetBox moves a module from 4.7.")
        page_device = make_device(f"scope-moveocc-page-{outside}")
        mtype = make_module_type("MT-scope-moveocc")
        source_bay = make_module_bay(page_device, "Slot 1")
        target_bay = make_module_bay(page_device, "Slot 2")
        conflict_module = Module.objects.create(
            device=page_device, module_bay=source_bay, module_type=mtype, serial="SCOPE-MOVEOCC-1"
        )
        # The bay's current occupant sits on the page device, so only the delete grant excludes it.
        occupant = Module.objects.create(device=page_device, module_bay=target_bay, module_type=mtype)
        child_bay = ModuleBay.objects.create(device=page_device, module=occupant, name="Sub 1")
        child = Module.objects.create(device=page_device, module_bay=child_bay, module_type=mtype)
        # "occupant-root": the grant covers the child below the occupant, but not the occupant itself.
        deletable = {"occupant": [conflict_module.pk], "occupant-child": [occupant.pk], "occupant-root": [child.pk]}

        user = self._user(
            f"scope-moveocc-{outside}",
            [
                (Device, "view", {"pk": page_device.pk}),
                (ModuleBay, "view", None),
                (Module, "change", None),  # the module being moved IS covered
                (Module, "delete", {"pk__in": deletable[outside]}),
            ],
        )
        view = MoveModuleView()
        request = self._request(
            user,
            {
                "server_key": "default",
                "conflict_module_id": str(conflict_module.pk),
                "target_bay_id": str(target_bay.pk),
                "module_id": str(occupant.pk),
                **move_offer_fields(occupant, conflict_module),
            },
        )
        view.setup(request)
        view.post(request, pk=page_device.pk)

        assert Module.objects.filter(pk__in=[occupant.pk, child.pk]).count() == 2  # outside the delete grant, so kept
        if outside == "occupant-child":
            # The occupant is visible to the delete grant, so the token matches and the tree scope decides.
            assert message_texts(request, "error") == [MOVE_REMOVAL_OUTSIDE_DELETE_SCOPE]
        if outside == "occupant-root":
            # The delete grant hides the occupant, so the scoped lookup finds no occupant that the offer signed.
            assert message_texts(request, "error") == [MOVE_STALE]

    def test_interface_delete_refuses_an_interface_outside_the_grant(self):
        """DeleteNetBoxInterfacesView deletes ids straight from the POST; the device check proves ownership, not the grant."""
        from dcim.models import Device, Interface

        from netbox_librenms_plugin.tests.conftest import make_device, make_interface
        from netbox_librenms_plugin.views.sync.interfaces import DeleteNetBoxInterfacesView

        device = make_device("scope-ifdel")
        granted = make_interface(device, "eth0")
        # Same device, so every ownership check the view makes passes; only the grant excludes it.
        outside = make_interface(device, "eth1")

        user = self._user(
            "scope-ifdel",
            [
                (Device, "view", {"pk": device.pk}),
                (Interface, "delete", {"pk": granted.pk}),
            ],
        )
        view = DeleteNetBoxInterfacesView()
        request = self._request(user, {"server_key": "default", "interface_ids": [str(outside.pk)]})
        view.setup(request)
        response = view.post(request, object_type="device", object_id=device.pk)

        assert Interface.objects.filter(pk=outside.pk).exists()
        assert json.loads(response.content)["deleted_count"] == 0

    def test_vm_interface_delete_refuses_an_interface_outside_the_grant(self):
        """The virtual-machine branch of the same view resolves VMInterface ids from the POST too."""
        from virtualization.models import VirtualMachine, VMInterface

        from netbox_librenms_plugin.tests.conftest import make_vm
        from netbox_librenms_plugin.views.sync.interfaces import DeleteNetBoxInterfacesView

        vm = make_vm("scope-vmifdel")
        granted = VMInterface.objects.create(virtual_machine=vm, name="eth0")
        outside = VMInterface.objects.create(virtual_machine=vm, name="eth1")

        user = self._user(
            "scope-vmifdel",
            [
                (VirtualMachine, "view", {"pk": vm.pk}),
                (VMInterface, "delete", {"pk": granted.pk}),
            ],
        )
        view = DeleteNetBoxInterfacesView()
        request = self._request(user, {"server_key": "default", "interface_ids": [str(outside.pk)]})
        view.setup(request)
        response = view.post(request, object_type="virtualmachine", object_id=vm.pk)

        assert VMInterface.objects.filter(pk=outside.pk).exists()
        assert json.loads(response.content)["deleted_count"] == 0

    def test_vc_serial_assign_refuses_a_member_outside_the_grant(self):
        """AssignVCSerialView overwrites the member's serial and takes its pk from the POST, guarded only by same-VC membership."""
        from dcim.models import Device, VirtualChassis

        from netbox_librenms_plugin.tests.conftest import make_device
        from netbox_librenms_plugin.views.sync.device_fields import AssignVCSerialView

        vc = VirtualChassis.objects.create(name="VC-scope-vcser")
        page_member = make_device("scope-vcser-1")
        sibling = make_device("scope-vcser-2")
        for position, member in ((1, page_member), (2, sibling)):
            member.virtual_chassis = vc
            member.vc_position = position
            member.save()
        vc.master = page_member
        vc.save()
        sibling.serial = "ORIGINAL"
        sibling.save()

        user = self._user("scope-vcser", [(Device, "change", {"pk": page_member.pk})])
        view = AssignVCSerialView()
        request = self._request(
            user,
            {"server_key": "default", "member_id_1": str(sibling.pk), "librenms_serial_1": "HIJACKED"},
        )
        view.setup(request)
        view.post(request, pk=page_member.pk)

        sibling.refresh_from_db()
        assert sibling.serial == "ORIGINAL"  # a sibling outside the grant keeps its serial

    def test_in_scope_object_still_resolves(self):
        """The device the grant DOES cover passes the lookup — the scoping must not over-block."""
        from dcim.models import Device

        from netbox_librenms_plugin.tests.conftest import make_device
        from netbox_librenms_plugin.views.sync.device_fields import UpdateDeviceNameView

        device = make_device("scope-devfield-ok")
        user = self._user("scope-devfield-ok", [(Device, "change", {"pk": device.pk})])

        view = UpdateDeviceNameView()
        request = self._request(user, {"server_key": "default"})
        view.setup(request)
        # No LibreNMS mapping on this device, so the view refuses on its MERITS (a flash message +
        # redirect), not with a 404 at the lookup — proof the restricted queryset resolved it.
        response = view.post(request, pk=device.pk)
        assert response.status_code in (200, 302)


class TestCacheKeysAreServerScoped:
    """Production cache-key calls include server_key so every LibreNMS server uses its own namespace."""

    # helper name -> number of positional args needed to reach server_key
    HELPERS = {"get_cache_key": 3, "get_last_fetched_key": 3, "get_vlan_overrides_key": 2}

    @classmethod
    def _scan(cls):
        """Return ["<file>:<line> <helper>"] for production cache-key calls with no server_key."""
        import ast
        import pathlib

        import netbox_librenms_plugin

        package_root = pathlib.Path(netbox_librenms_plugin.__file__).parent
        unscoped = []
        for path in sorted(package_root.rglob("*.py")):
            if "tests" in path.parts:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                helper = getattr(node.func, "attr", "")
                if helper not in cls.HELPERS:
                    continue
                # kw.arg is None for **kwargs forwarding, which may carry server_key: not a miss.
                keyed = (
                    any(kw.arg in ("server_key", None) for kw in node.keywords) or len(node.args) >= cls.HELPERS[helper]
                )
                if not keyed:
                    unscoped.append(f"{path.relative_to(package_root)}:{node.lineno} {helper}")
        return unscoped

    def test_every_cache_key_call_passes_a_server_key(self):
        """A cache key built without server_key addresses the default server's namespace."""
        unscoped = self._scan()
        assert not unscoped, (
            "cache key(s) built without a server_key — they address the default server's namespace, "
            f"so another server's readers never see the entry: {unscoped}"
        )

    def test_the_helpers_still_take_server_key_last(self):
        """Guard the guard: the positional-arity assumption above must match the real signatures."""
        import inspect

        from netbox_librenms_plugin.views.mixins import CacheMixin

        for helper, position in self.HELPERS.items():
            params = list(inspect.signature(getattr(CacheMixin, helper)).parameters)
            assert params[-1] == "server_key", f"{helper} no longer takes server_key last: {params}"
            # params includes self, so the positional count to reach server_key is len(params) - 1.
            assert len(params) - 1 == position, f"{helper} arity changed — update HELPERS: {params}"


class TestRoutedSyncPagesScopeTheirObject:
    """Routed sync pages restrict URL lookups because plugin permissions do not enforce object constraints."""

    ROUTED_DEVICE_PAGES = (
        ("object_sync.devices", "DeviceInterfaceTableView"),
        ("object_sync.devices", "DeviceCableTableView"),
        ("object_sync.devices", "DeviceIPAddressTableView"),
        ("object_sync.devices", "DeviceVLANTableView"),
        ("object_sync.devices", "DeviceModuleTableView"),
    )

    # The VM pages inherit the same base table views, so they inherit the scoped get_object and
    # regress the same way. They resolve a VirtualMachine, so they need their own grant.
    ROUTED_VM_PAGES = (
        ("object_sync.vms", "VMInterfaceTableView"),
        ("object_sync.vms", "VMIPAddressTableView"),
    )

    @pytest.mark.django_db
    @pytest.mark.parametrize("module_path,class_name", ROUTED_DEVICE_PAGES)
    def test_a_constrained_grant_cannot_reach_a_hidden_device(self, module_path, class_name):
        """A user granted view_device only for device A must not resolve device B."""
        import importlib

        from dcim.models import Device
        from django.http import Http404

        from netbox_librenms_plugin.tests.conftest import make_device
        from netbox_librenms_plugin.tests.view_test_helpers import (
            make_request,
            make_user_with_perms,
            make_view,
        )

        allowed = make_device(f"scoped-allowed-{class_name.lower()}")
        hidden = make_device(f"scoped-hidden-{class_name.lower()}")
        user = make_user_with_perms(
            f"scoped-viewer-{class_name.lower()}",
            [("view", Device)],
            constraints={"name": allowed.name},
        )
        request = make_request("get", user=user, path=f"/plugins/librenms/devices/{hidden.pk}/sync/")
        view_class = getattr(importlib.import_module(f"netbox_librenms_plugin.views.{module_path}"), class_name)
        view = make_view(view_class, request)

        # Sanity: the grant really is constrained — the allowed device stays reachable.
        assert view.get_object(allowed.pk).pk == allowed.pk

        with pytest.raises(Http404):
            view.get_object(hidden.pk)

    @pytest.mark.django_db
    @pytest.mark.parametrize("module_path,class_name", ROUTED_VM_PAGES)
    def test_a_constrained_grant_cannot_reach_a_hidden_vm(self, module_path, class_name):
        """A user granted view_virtualmachine only for VM A must not resolve VM B."""
        import importlib

        from django.http import Http404
        from virtualization.models import VirtualMachine

        from netbox_librenms_plugin.tests.conftest import make_vm
        from netbox_librenms_plugin.tests.view_test_helpers import (
            make_request,
            make_user_with_perms,
            make_view,
        )

        allowed = make_vm(f"scoped-allowed-{class_name.lower()}")
        hidden = make_vm(f"scoped-hidden-{class_name.lower()}")
        user = make_user_with_perms(
            f"scoped-viewer-{class_name.lower()}",
            [("view", VirtualMachine)],
            constraints={"name": allowed.name},
        )
        request = make_request("get", user=user, path=f"/plugins/librenms/vms/{hidden.pk}/sync/")
        view_class = getattr(importlib.import_module(f"netbox_librenms_plugin.views.{module_path}"), class_name)
        view = make_view(view_class, request)

        assert view.get_object(allowed.pk).pk == allowed.pk

        with pytest.raises(Http404):
            view.get_object(hidden.pk)


def test_import_reexports_document_the_active_lint_policy():
    """The package documents the lint configuration that keeps its public imports."""
    import tomllib

    from netbox_librenms_plugin import import_utils

    config = tomllib.loads((Path(__file__).parents[2] / "pyproject.toml").read_text())
    assert "F401" in config["tool"]["ruff"]["lint"]["per-file-ignores"]["__init__.py"]
    assert "per-file ignore" in import_utils.__doc__
    assert callable(import_utils.bulk_import_devices)


class TestModuleWriterOwnership:
    """A narrow participation check for the nine known writer groups.

    This does not prove runtime scope completeness. It does not follow aliases,
    raw SQL, dynamic dispatch, external writers or arbitrary delegated functions.
    Real owner and concurrency tests establish the runtime contract.
    """

    WRITERS = {
        "InstallModuleView.post",
        "InstallBranchView._install_branch",
        "InstallSelectedView.post",
        "UpdateModuleSerialView.post",
        "UpdateModuleInterfaceView.post",
        "ApplyModuleInterfaceTypesView.post",
        "ReplaceModuleView.post",
        "MoveModuleView.post",
        "AddBayTemplateView.post",
    }
    TYPE_GUARDS = {
        "InstallModuleView.post": "lock_module_types",
        "InstallBranchView._install_branch": "lock_module_types",
        "InstallSelectedView.post": "lock_module_types",
        "ReplaceModuleView.post": "lock_module_types",
        "AddBayTemplateView.post": "lock_template_type",
    }
    DOWNSTREAM = {
        "select_for_update",
        "save",
        "delete",
        "bulk_create",
        "bulk_update",
        "queryset.update",
        "update_existing_row",
        "_install_single",
        "_save_module_with_scoped_component_adoption",
        "_save_module_with_expected_component_adoption",
        "_instantiate_template_on_existing",
        "_bind_and_adopt",
        "_locked_module",
    }

    @staticmethod
    def _call_name(node):
        """Return the called name; an ``update()`` on a queryset or a manager is ``queryset.update``."""
        import ast

        name = getattr(node.func, "id", getattr(node.func, "attr", ""))
        receiver = getattr(node.func, "value", None)
        if name == "update" and (isinstance(receiver, ast.Call) or getattr(receiver, "attr", None) == "objects"):
            return "queryset.update"
        return name

    @staticmethod
    def _evaluation_order(node):
        """Return the child nodes of *node* in the order that Python evaluates them."""
        import ast

        # Python evaluates an assignment value before its targets; an AugAssign evaluates its target first.
        if isinstance(node, ast.Assign):
            return [node.value, *node.targets]
        if isinstance(node, ast.AnnAssign) and node.value is not None:
            return [node.value, node.target, node.annotation]
        return ast.iter_child_nodes(node)

    @classmethod
    def _owner_lock_order(cls, lock, parents, calls, order):
        """Return the failures of the downstream calls that can run before the owner lock or after it failed."""
        failures = []
        if any(call in cls.DOWNSTREAM and order[id(node)] < order[id(lock)] for call, node, _parents in calls):
            failures.append("downstream lock or write precedes owner lock")
        if cls._write_after_failed_lock(lock, parents, calls, order):
            failures.append("a write can run after a failed owner lock")
        return failures

    @classmethod
    def _write_after_failed_lock(cls, lock, parents, calls, order):
        """Return whether a write runs in a handler or ``finally`` of a failed owner lock, or after a fall-through handler."""
        import ast

        for depth, parent in enumerate(parents):
            if not isinstance(parent, (ast.Try, ast.TryStar)):
                continue
            child = parents[depth + 1] if depth + 1 < len(parents) else lock
            if not any(statement is child for statement in parent.body):
                continue
            falls_through = any(not isinstance(h.body[-1], (ast.Return, ast.Raise)) for h in parent.handlers)
            for call, node, call_parents in calls:
                if call not in cls.DOWNSTREAM or order[id(node)] < order[id(lock)]:
                    continue
                in_handler = any(any(p is h for h in [*parent.handlers, *parent.finalbody]) for p in call_parents)
                after = not any(p is parent for p in call_parents)
                if in_handler or (after and falls_through):
                    return True
        return False

    @classmethod
    def _violations(cls, tree, writers):
        import ast

        failures = []
        definitions = dict(TestModuleCreationIsGuarded._definitions(tree))
        for name in sorted(writers):
            method = definitions.get(name)
            if method is None:
                failures.append(f"{name}: missing writer")
                continue
            calls = []

            def walk(node, parents=(), method=method, calls=calls):
                # A move's mutation callback executes through update_existing_row.
                if node is not method and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                    return
                for child in cls._evaluation_order(node):
                    walk(child, (*parents, node))
                # After its receiver and arguments, so the list is in call order.
                if isinstance(node, ast.Call):
                    calls.append((cls._call_name(node), node, parents))

            walk(method)
            # A conditional expression arm, a short-circuited operand or a match case can skip a lock, as an if can.
            # A comprehension over an empty iterable skips its element, as a loop does. A handler runs only on an error.
            conditional = (
                *(ast.For, ast.AsyncFor, ast.While, ast.If, ast.IfExp, ast.BoolOp, ast.match_case, ast.ExceptHandler),
                *(ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp),
            )
            order = {id(node): position for position, (_call, node, _parents) in enumerate(calls)}
            scopes = [(node, parents) for call, node, parents in calls if call == "lock_module_write"]
            if len(scopes) != 1:
                failures.append(f"{name}: expected one complete owner lock")
                continue
            lock, parents = scopes[0]
            if any(isinstance(parent, conditional) for parent in parents):
                failures.append(f"{name}: owner lock is conditional or incremental")
            if not any(call == "observe_module_write" for call, _node, _parents in calls):
                failures.append(f"{name}: missing observation")
            failures += [f"{name}: {failure}" for failure in cls._owner_lock_order(lock, parents, calls, order)]
            if type_guard := cls.TYPE_GUARDS.get(name):
                claims = [(node, parents) for call, node, parents in calls if call == type_guard]
                if len(claims) != 1:
                    failures.append(f"{name}: expected one complete type lock")
                    continue
                claim, parents = claims[0]
                if order[id(claim)] < order[id(lock)] or any(isinstance(parent, conditional) for parent in parents):
                    failures.append(f"{name}: type lock precedes Devices or is conditional or incremental")
                if any(call in cls.DOWNSTREAM and order[id(node)] < order[id(claim)] for call, node, _parents in calls):
                    failures.append(f"{name}: downstream lock or write precedes type lock")
                if cls._write_after_failed_lock(claim, parents, calls, order):
                    failures.append(f"{name}: a write can run after a failed type lock")
        return failures

    def test_known_writers_take_one_complete_scope_before_downstream_locks(self):
        import ast

        from netbox_librenms_plugin.views.sync import modules

        tree = ast.parse(Path(modules.__file__).read_text())
        assert not self._violations(tree, self.WRITERS)

    @pytest.mark.parametrize(
        "body",
        [
            "observe_module_write(device_ids=targets)\nModule().save()",
            "if indexed:\n    lock_module_write(observe_module_write(device_ids=targets))\nModule().save()",
            "for target in targets:\n    lock_module_write(observe_module_write(device_ids=[target]))\n    Module().save()",
            "Module.objects.select_for_update()\nlock_module_write(observe_module_write(device_ids=targets))",
            "lock_module_write(observe_module_write(device_ids=targets), incoming=[Module.objects.select_for_update()])",
            "lock_module_write(observe_module_write(device_ids=targets)) if indexed else None\nModule().save()",
            "indexed and lock_module_write(observe_module_write(device_ids=targets))\nModule().save()",
            "Module.objects.filter(pk=pk).update(serial=value)\nlock_module_write(observe_module_write(device_ids=targets))",
            "Module.objects.update(serial=value)\nlock_module_write(observe_module_write(device_ids=targets))",
            'match action:\n    case "install":\n        lock_module_write(observe_module_write(device_ids=targets))\n'
            "Module().save()",
            "target[lock_module_write(observe_module_write(device_ids=targets))] = Module().save()",
            "target[lock_module_write(observe_module_write(device_ids=targets))]: object = Module().save()",
            "try:\n    lock_module_write(observe_module_write(device_ids=targets))\nexcept ValidationError:\n"
            "    log()\nModule().save()",
            "try:\n    lock_module_write(observe_module_write(device_ids=targets))\nexcept ValidationError:\n"
            "    Module().save()",
            "try:\n    lock_module_write(observe_module_write(device_ids=targets))\nfinally:\n    Module().save()",
            "try:\n    lock_module_write(observe_module_write(device_ids=targets))\nexcept ValidationError:\n"
            "    return refusal\nfinally:\n    if dirty:\n        Module().save()",
            "[lock_module_write(observe_module_write(device_ids=[target])) for target in targets]\nModule().save()",
            "try:\n    prepare()\nexcept ValidationError:\n"
            "    lock_module_write(observe_module_write(device_ids=targets))\nModule().save()",
        ],
        ids=[
            "missing",
            "carrier-unguarded",
            "incremental-bulk",
            "late-owner",
            "write-in-owner-argument",
            "owner-in-conditional-expression",
            "owner-in-short-circuit",
            "queryset-update-before-owner",
            "manager-update-before-owner",
            "owner-in-match-case",
            "write-in-assignment-value",
            "write-in-annotated-assignment-value",
            "write-after-a-handler-that-falls-through",
            "write-in-the-handler-of-a-failed-lock",
            "write-in-the-finally-of-a-failed-lock",
            "nested-write-in-the-finally-of-a-failed-lock",
            "owner-in-comprehension",
            "owner-only-in-an-exception-handler",
        ],
    )
    def test_guard_rejects_known_omissions(self, body):
        import ast
        import textwrap

        tree = ast.parse("def writer():\n" + textwrap.indent(body, "    "))
        assert self._violations(tree, {"writer"})

    @pytest.mark.parametrize("leave", ["return refusal", "raise"])
    def test_guard_accepts_a_handler_that_leaves_before_the_write(self, leave):
        import ast

        tree = ast.parse(
            "def writer():\n"
            "    try:\n"
            "        lock_module_write(observe_module_write(device_ids=targets))\n"
            "    except ValidationError:\n"
            f"        {leave}\n"
            "    Module().save()\n"
        )
        assert not self._violations(tree, {"writer"})

    @pytest.mark.parametrize(
        "tail",
        ["finally:\n    log()\nModule().save()", "except ValidationError:\n    raise\nelse:\n    Module().save()"],
        ids=["write-after-a-finally-without-write", "write-in-the-else-of-the-lock"],
    )
    def test_guard_accepts_a_write_that_runs_only_after_the_lock(self, tail):
        import ast
        import textwrap

        body = "try:\n    lock_module_write(observe_module_write(device_ids=targets))\n" + tail
        tree = ast.parse("def writer():\n" + textwrap.indent(body, "    "))
        assert not self._violations(tree, {"writer"})

    def test_guard_accepts_complete_scope_outside_the_install_loop(self):
        import ast

        tree = ast.parse(
            "def writer():\n"
            "    lock_module_write(observe_module_write(device_ids=targets))\n"
            "    for target in targets:\n"
            "        Module().save()\n"
        )
        assert not self._violations(tree, {"writer"})

    @pytest.mark.parametrize(
        "body",
        [
            "lock_module_write(observe_module_write(device_ids=targets))\nModule().save()",
            "lock_module_write(observe_module_write(device_ids=targets))\nfor target in targets:\n    scope.lock_module_types([target])\n    Module().save()",
            "scope.lock_module_types(types)\nlock_module_write(observe_module_write(device_ids=targets))",
            "lock_module_write(observe_module_write(device_ids=targets)).lock_module_types([Module().save()])",
            "lock_module_write(observe_module_write(device_ids=targets))\nscope.lock_module_types(types) if types else None\nModule().save()",
            "lock_module_write(observe_module_write(device_ids=targets))\ntypes or scope.lock_module_types(types)\nModule().save()",
            "lock_module_write(observe_module_write(device_ids=targets))\n"
            'match action:\n    case "install":\n        scope.lock_module_types(types)\nModule().save()',
            "lock_module_write(observe_module_write(device_ids=targets))\n"
            "try:\n    scope.lock_module_types(types)\nexcept ValidationError:\n    log()\nModule().save()",
            "lock_module_write(observe_module_write(device_ids=targets))\n"
            "try:\n    scope.lock_module_types(types)\nexcept ValidationError:\n    Module().save()",
            "lock_module_write(observe_module_write(device_ids=targets))\n"
            "{scope.lock_module_types([kind]) for kind in types}\nModule().save()",
            "lock_module_write(observe_module_write(device_ids=targets))\n"
            "try:\n    prepare()\nexcept ValidationError:\n    scope.lock_module_types(types)\nModule().save()",
        ],
        ids=[
            "missing-type",
            "incremental-types",
            "types-before-devices",
            "write-in-type-argument",
            "types-in-conditional-expression",
            "types-in-short-circuit",
            "types-in-match-case",
            "write-after-a-type-handler-that-falls-through",
            "write-in-the-handler-of-a-failed-type-lock",
            "types-in-comprehension",
            "types-only-in-an-exception-handler",
        ],
    )
    def test_guard_rejects_known_type_claim_omissions(self, body):
        import ast
        import textwrap

        tree = ast.parse("class InstallSelectedView:\n    def post(self):\n" + textwrap.indent(body, "        "))
        assert self._violations(tree, {"InstallSelectedView.post"})

    def test_guard_accepts_complete_types_before_the_install_loop(self):
        import ast

        tree = ast.parse(
            "class InstallSelectedView:\n"
            "    def post(self):\n"
            "        lock_module_write(observe_module_write(device_ids=targets))\n"
            "        scope.lock_module_types(types)\n"
            "        for target in targets:\n"
            "            Module().save()\n"
        )
        assert not self._violations(tree, {"InstallSelectedView.post"})

    @pytest.mark.parametrize("leave", ["return refusal", "raise"])
    def test_guard_accepts_a_type_handler_that_leaves_before_the_write(self, leave):
        import ast

        tree = ast.parse(
            "class InstallSelectedView:\n"
            "    def post(self):\n"
            "        lock_module_write(observe_module_write(device_ids=targets))\n"
            "        try:\n"
            "            scope.lock_module_types(types)\n"
            "        except ValidationError:\n"
            f"            {leave}\n"
            "        Module().save()\n"
        )
        assert not self._violations(tree, {"InstallSelectedView.post"})

    def test_guard_accepts_a_type_lock_on_the_owner_lock_result(self):
        """The receiver takes the owner lock before the type lock runs."""
        import ast

        tree = ast.parse(
            "class InstallSelectedView:\n"
            "    def post(self):\n"
            "        lock_module_write(observe_module_write(device_ids=targets)).lock_module_types(types)\n"
            "        Module().save()\n"
        )
        assert not self._violations(tree, {"InstallSelectedView.post"})


class TestWritersDoNotReadTheDisplayRule:
    """A writer authorizes with its own scopes; the view-or-change display rule decides only what a page shows."""

    DISPLAY_RULE = {"displayable", "displayable_modules"}
    # A ``post`` method, and the writer that InstallBranchView.post delegates to.
    WRITER_METHODS = {"post", "_install_branch"}

    def _calls(self, tree):
        """Return the line of each direct display-rule call in a writer method, and the count of writer methods."""
        import ast

        posts = [
            node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name in self.WRITER_METHODS
        ]
        lines = [
            call.lineno
            for post in posts
            for call in ast.walk(post)
            if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id in self.DISPLAY_RULE
        ]
        return lines, len(posts)

    def test_the_guard_finds_a_display_rule_call_in_a_writer(self):
        import ast

        tree = ast.parse("class W:\n    def post(self):\n        displayable_modules(self).filter(pk=1).delete()\n")
        assert self._calls(tree) == ([3], 1)

    def test_the_guard_finds_a_display_rule_call_in_the_delegated_branch_writer(self):
        import ast

        tree = ast.parse(
            "class InstallBranchView:\n"
            "    def post(self):\n"
            "        return self._install_branch()\n"
            "    def _install_branch(self):\n"
            "        return displayable(self, ModuleType).filter(pk=1)\n"
        )
        assert self._calls(tree) == ([5], 2)

    def test_no_writer_reads_the_display_rule(self):
        import ast

        views = Path(__file__).resolve().parent.parent / "views"
        offenders, posts = {}, 0
        for source_file in sorted(views.rglob("*.py")):
            lines, count = self._calls(ast.parse(source_file.read_text(encoding="utf-8")))
            posts += count
            if lines:
                offenders[str(source_file.relative_to(views))] = lines

        assert posts > 10
        assert offenders == {}, f"use authorized_modules or the writer's restricted_queryset: {offenders}"
