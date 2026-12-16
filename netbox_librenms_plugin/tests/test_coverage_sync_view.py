"""Integration coverage for the shared LibreNMS object sync page."""

import re
from copy import deepcopy

import pytest
from django.test import RequestFactory
from django.urls import reverse

from netbox_librenms_plugin.tests.conftest import (
    make_device,
    make_interface,
    make_ip,
    make_superuser,
    make_virtual_chassis_members,
    make_vm,
)
from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping, seed_stored_mapping
from netbox_librenms_plugin.tests.mock_librenms_server import librenms_mock_server


SERVER_KEY = "default"
SECONDARY_KEY = "secondary"


def _configure_servers(settings, server, *keys):
    plugin_config = deepcopy(settings.PLUGINS_CONFIG)
    plugin_config["netbox_librenms_plugin"]["servers"] = {
        key: {
            "display_name": f"{key.title()} sync server",
            "librenms_url": server.url,
            "api_token": f"{key}-token",
            "cache_timeout": 300,
            "verify_ssl": False,
        }
        for key in (keys or (SERVER_KEY, SECONDARY_KEY))
    }
    plugin_config["netbox_librenms_plugin"].pop("librenms_url", None)
    settings.PLUGINS_CONFIG = plugin_config


@pytest.fixture
def librenms_server(settings, monkeypatch):
    """Run a local HTTP server for real LibreNMS client requests."""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    with librenms_mock_server() as server:
        _configure_servers(settings, server)
        yield server


@pytest.fixture
def logged_in_client(client):
    client.force_login(make_superuser("sync-view-superuser"))
    return client


def _sync_url(obj):
    name = "vm_librenms_sync" if obj._meta.model_name == "virtualmachine" else "device_librenms_sync"
    return reverse(f"plugins:netbox_librenms_plugin:{name}", kwargs={"pk": obj.pk})


def _register_device(server, device_id, name, *, inventory=None, **overrides):
    payload = {
        "device_id": device_id,
        "hostname": name,
        "sysName": name,
        "hardware": "TestDT",
        "serial": "SYNC-SERIAL",
        "os": "linux",
        "ip": "198.18.50.1",
        "version": "1.0",
        "features": "-",
        "location": "TestSite",
    }
    payload.update(overrides)
    server.register(
        f"/api/v0/devices/{device_id}",
        {"status": "ok", "devices": [payload]},
    )
    inventory = inventory or []
    server.register(
        f"/api/v0/inventory/{device_id}/all",
        {"status": "ok", "inventory": inventory},
    )
    server.register(
        f"/api/v0/inventory/{device_id}",
        {"status": "ok", "inventory": inventory},
    )
    server.register(f"/api/v0/devices/{device_id}/ports", {"status": "ok", "ports": []})
    server.register(f"/api/v0/devices/{device_id}/links", {"status": "ok", "links": []})
    server.register(f"/api/v0/devices/{device_id}/ip", {"status": "ok", "addresses": []})
    server.register(f"/api/v0/devices/{device_id}/transceivers", {"status": "ok", "transceivers": []})
    return payload


def _device_view(server_key=SERVER_KEY):
    from netbox_librenms_plugin.librenms_api import LibreNMSAPI
    from netbox_librenms_plugin.views.object_sync.devices import DeviceLibreNMSSyncView

    view = DeviceLibreNMSSyncView()
    view._librenms_api = LibreNMSAPI(server_key)
    return view


@pytest.mark.django_db
class TestSyncPageRouting:
    def test_non_vc_device_uses_its_real_mapping_and_live_details(self, logged_in_client, librenms_server):
        device = make_device("sync-page-device", librenms_cf={SERVER_KEY: 6601})
        _register_device(
            librenms_server,
            6601,
            device.name,
            hardware=device.device_type.model,
            location=device.site.name,
            serial="PAGE-SERIAL",
        )

        response = logged_in_client.get(_sync_url(device))

        assert response.status_code == 200
        assert response.context["lookup_device_pk"] == device.pk
        assert response.context["librenms_device_id"] == 6601
        assert response.context["found_in_librenms"] is True
        assert response.context["librenms_device_serial"] == "PAGE-SERIAL"
        assert response.context["mismatched_device"] is False

    def test_requested_server_rebinds_header_tabs_and_refresh_links(self, logged_in_client, librenms_server):
        device = make_device(
            "sync-secondary-device",
            librenms_cf={SERVER_KEY: 6602, SECONDARY_KEY: 6603},
        )
        _register_device(librenms_server, 6603, device.name)

        response = logged_in_client.get(_sync_url(device), {"server_key": SECONDARY_KEY})

        assert response.status_code == 200
        assert response.context["server_key"] == SECONDARY_KEY
        assert response.context["librenms_server_info"]["server_key"] == SECONDARY_KEY
        assert response.context["librenms_device_id"] == 6603
        assert f"server_key={SECONDARY_KEY}" in response.content.decode()

    def test_stale_requested_server_renders_a_fail_closed_selection_shell(
        self,
        logged_in_client,
        librenms_server,
    ):
        _vc, members = make_virtual_chassis_members("sync-stale", count=2)
        viewed, mapped = members
        seed_mapping(mapped, SERVER_KEY, own=6604)

        response = logged_in_client.get(_sync_url(viewed), {"server_key": "retired"})

        assert response.status_code == 200
        assert response.context["server_selection_blocked"] is True
        assert response.context["server_key"] == "retired"
        assert response.context["lookup_device_pk"] == mapped.pk
        assert response.context["has_librenms_id"] is False
        assert [mapping.server_key for mapping in response.context["all_server_mappings"]] == [SERVER_KEY]

    def test_vc_member_without_mapping_delegates_to_the_linked_member(
        self,
        logged_in_client,
        librenms_server,
    ):
        _vc, members = make_virtual_chassis_members("sync-vc-delegate", count=2)
        linked, viewed = members
        seed_mapping(linked, SERVER_KEY, own=6605)
        _register_device(librenms_server, 6605, linked.name)

        response = logged_in_client.get(_sync_url(viewed))

        assert response.status_code == 200
        assert response.context["lookup_device_pk"] == linked.pk
        assert response.context["viewable_sync_device"] == linked
        assert response.context["sync_device_has_librenms_id"] is True

    @pytest.mark.parametrize(
        ("viewed_mapping", "delegation_shown"),
        [(None, True), (0, True), ({"_preferred_server": SERVER_KEY}, False), ({"retired": "abc"}, False)],
        ids=repr,
    )
    def test_the_delegation_notice_follows_the_viewed_members_own_mapping(
        self, logged_in_client, librenms_server, viewed_mapping, delegation_shown
    ):
        _vc, members = make_virtual_chassis_members(f"sync-vc-notice-{delegation_shown}", count=2)
        linked, viewed = members
        seed_mapping(linked, SERVER_KEY, own=6609)
        seed_stored_mapping(viewed, viewed_mapping, save=True)
        _register_device(librenms_server, 6609, linked.name)

        response = logged_in_client.get(_sync_url(viewed))

        assert response.status_code == 200
        assert response.context["viewable_sync_device"] == linked
        assert response.context["object_has_recorded_mapping"] is (not delegation_shown)
        notice = "LibreNMS sync for this virtual chassis is managed by"
        assert (notice in response.content.decode()) is delegation_shown

    def test_vc_member_with_own_mapping_remains_the_lookup_device(self, logged_in_client, librenms_server):
        _vc, members = make_virtual_chassis_members("sync-vc-own", count=2)
        viewed = members[1]
        seed_mapping(viewed, SERVER_KEY, own=6606)
        _register_device(librenms_server, 6606, viewed.name)

        response = logged_in_client.get(_sync_url(viewed))

        assert response.context["lookup_device_pk"] == viewed.pk
        assert response.context["librenms_device_id"] == 6606

    def test_vc_context_reports_the_linked_members_primary_ip(self, logged_in_client, librenms_server):
        _vc, members = make_virtual_chassis_members("sync-vc-ip", count=2)
        linked, viewed = members
        seed_mapping(linked, SERVER_KEY, own=6607, save=False)
        interface = make_interface(linked, "management")
        primary_ip = make_ip("198.18.50.7/32", assigned_object=interface)
        linked.primary_ip4 = primary_ip
        linked.save()
        _register_device(librenms_server, 6607, linked.name, ip="198.18.50.7")

        response = logged_in_client.get(_sync_url(viewed))

        assert response.context["is_vc_member"] is True
        assert response.context["sync_device_has_primary_ip"] is True

    def test_vm_page_uses_the_vm_mapping_and_vm_tabs(self, logged_in_client, librenms_server):
        vm = make_vm("sync-page-vm")
        seed_mapping(vm, SERVER_KEY, own=6608)
        _register_device(librenms_server, 6608, vm.name)

        response = logged_in_client.get(_sync_url(vm))

        assert response.status_code == 200
        assert response.context["object_model_name"] == "virtualmachine"
        assert response.context["lookup_device_model_name"] == "virtualmachine"
        assert response.context["librenms_device_id"] == 6608

    def test_all_applicable_tabs_and_active_tab_are_exposed(self, logged_in_client, librenms_server):
        device = make_device("sync-tab-device", librenms_cf={SERVER_KEY: 6609})
        _register_device(librenms_server, 6609, device.name)

        response = logged_in_client.get(_sync_url(device), {"tab": "cables"})

        assert response.context["active_sync_tab"] == "cables"
        assert response.context["interface_name_selector_visible"] is True
        assert {"interfaces", "cables", "ipaddresses", "vlans", "modules"}.issubset(response.context["sync_tab_urls"])
        assert response.context["module_sync"] is not None

    def test_invalid_tab_falls_back_to_interfaces(self, logged_in_client, librenms_server):
        device = make_device("sync-invalid-tab", librenms_cf={SERVER_KEY: 6610})
        _register_device(librenms_server, 6610, device.name)

        response = logged_in_client.get(_sync_url(device), {"tab": "not-a-tab"})

        assert response.context["active_sync_tab"] == "interfaces"

    def test_bare_integer_mapping_is_marked_as_legacy(self, logged_in_client, settings, librenms_server):
        _configure_servers(settings, librenms_server, SERVER_KEY)
        device = make_device("sync-legacy", serial="LEGACY-SERIAL", librenms_cf=6611)
        _register_device(librenms_server, 6611, device.name, serial=device.serial)

        response = logged_in_client.get(_sync_url(device))

        assert response.context["librenms_id_is_legacy"] is True
        assert response.context["librenms_id_serial_confirmed"] is True

    @pytest.mark.parametrize(("librenms_serial", "matches"), [("S/N ABC-SYNC", True), ("XYZ-SYNC", False)])
    def test_the_serial_row_keys_both_serials_with_the_serial_rules(
        self, logged_in_client, settings, librenms_server, librenms_serial, matches
    ):
        """A stored "ABC" matches LibreNMS "S/N ABC" under the seeded rule, and "XYZ" does not."""
        from netbox_librenms_plugin.models import NormalizationRule

        NormalizationRule.objects.get_or_create(
            scope="serial", match_pattern=r"^S/N\s+(.+)$", manufacturer=None, defaults={"replacement": r"\1"}
        )
        _configure_servers(settings, librenms_server, SERVER_KEY)
        device_id = 6612 if matches else 6613
        device = make_device(f"sync-keyed-serial-{device_id}", serial="ABC-SYNC", librenms_cf=device_id)
        _register_device(librenms_server, device_id, device.name, serial=librenms_serial)

        response = logged_in_client.get(_sync_url(device))

        assert response.context["serial_matches"] is matches
        assert response.context["librenms_id_serial_confirmed"] is matches
        sync_serial_url = reverse("plugins:netbox_librenms_plugin:update_device_serial", kwargs={"pk": device.pk})
        assert (sync_serial_url in response.content.decode()) == (not matches)

    def test_a_numeric_zero_serial_matches_a_stored_zero(self, logged_in_client, settings, librenms_server):
        _configure_servers(settings, librenms_server, SERVER_KEY)
        device = make_device("sync-zero-serial", serial="0", librenms_cf=6614)
        _register_device(librenms_server, 6614, device.name, serial=0)

        response = logged_in_client.get(_sync_url(device))

        assert response.context["serial_matches"] is True
        assert response.context["librenms_id_serial_confirmed"] is True

    def test_a_member_page_gates_the_legacy_id_on_the_mapping_owner_serial(
        self, logged_in_client, settings, librenms_server
    ):
        """The gate compares the owner's serial; the serial row compares the member's own serial."""
        _configure_servers(settings, librenms_server, SERVER_KEY)
        _vc, members = make_virtual_chassis_members("sync-vc-legacy-gate", count=2)
        owner, viewed = members
        owner.serial = "MASTER-GATE"
        owner.save()
        viewed.serial = "MEMBER-GATE"
        viewed.save()
        seed_stored_mapping(owner, 6615, save=True)
        _register_device(librenms_server, 6615, owner.name, serial="MASTER-GATE")

        response = logged_in_client.get(_sync_url(viewed))

        assert response.context["lookup_device_pk"] == owner.pk
        assert response.context["librenms_id_serial_confirmed"] is True
        assert response.context["serial_matches"] is False


@pytest.mark.django_db
class TestServerMappingContext:
    def _mappings(self, obj, active=SERVER_KEY):
        from netbox_librenms_plugin.views.base.librenms_sync_view import BaseLibreNMSSyncView

        return BaseLibreNMSSyncView._build_all_server_mappings(obj, active)

    @pytest.mark.parametrize("value", [None, 42, "42", [], True, {}])
    def test_non_scoped_or_empty_values_have_no_mapping_list(self, librenms_server, value):
        device = make_device(f"mapping-none-{type(value).__name__}")
        seed_stored_mapping(device, value, save=True)

        assert self._mappings(device) is None

    def test_scoped_entries_include_urls_display_names_and_active_state(self, librenms_server):
        device = make_device(
            "mapping-context",
            librenms_cf={SERVER_KEY: "6621", SECONDARY_KEY: {"id": 6622}},
        )

        mappings = self._mappings(device, SECONDARY_KEY)

        assert [mapping["server_key"] for mapping in mappings] == [SECONDARY_KEY, SERVER_KEY]
        assert [mapping["device_id"] for mapping in mappings] == [6622, 6621]
        assert mappings[0]["display_name"] == "Secondary sync server"
        assert mappings[0]["device_url"].endswith("/device/device=6622/")
        assert mappings[0]["is_active"] is True
        assert mappings[1]["is_active"] is False
        assert all(mapping["is_configured"] for mapping in mappings)

    def test_oob_only_mapping_is_surfaced_without_a_host_id(self, librenms_server):
        device = make_device(
            "mapping-oob-only",
            librenms_cf={SERVER_KEY: {"id": "invalid", "oob": {"id": "6623", "type": "idrac"}}},
        )

        mappings = self._mappings(device)

        assert mappings[0]["device_id"] == 6623
        assert mappings[0]["is_oob_only"] is True

    def test_invalid_mapping_entries_are_omitted(self, librenms_server):
        device = make_device(
            "mapping-invalid-entries",
            librenms_cf={SERVER_KEY: True, SECONDARY_KEY: "not-an-id", "retired": None},
        )

        assert self._mappings(device) is None

    def test_unconfigured_mapping_remains_visible_but_not_selectable(self, librenms_server):
        device = make_device("mapping-retired", librenms_cf={"retired": 6624})

        mappings = self._mappings(device, "retired")

        assert mappings[0]["server_key"] == "retired"
        assert mappings[0]["is_configured"] is False
        assert mappings[0]["is_selectable"] is False
        assert mappings[0]["device_url"] is None


@pytest.mark.django_db
class TestLibreNMSDeviceInfo:
    def test_absent_id_returns_the_default_not_found_contract(self, librenms_server):
        device = make_device("info-without-id")
        view = _device_view()
        view.librenms_id = None

        result = view.get_librenms_device_info(device)

        assert result["found_in_librenms"] is False
        assert result["device_info_unavailable"] is False
        assert result["mismatched_device"] is False
        assert result["librenms_device_details"]["librenms_device_hardware"] == "-"

    def test_real_live_info_populates_details_and_matches_short_hostname(self, librenms_server):
        device = make_device("info-matched")
        _register_device(
            librenms_server,
            6631,
            "info-matched.example.test",
            hardware=device.device_type.model,
            serial="INFO-SERIAL",
            os="info-os",
            version="2.0",
            location=device.site.name,
        )
        view = _device_view()
        view.librenms_id = 6631

        result = view.get_librenms_device_info(device, RequestFactory().get("/"))

        assert result["found_in_librenms"] is True
        assert result["mismatched_device"] is False
        details = result["librenms_device_details"]
        assert details["librenms_device_hardware"] == device.device_type.model
        assert details["librenms_device_serial"] == "INFO-SERIAL"
        assert details["librenms_device_os"] == "info-os"
        assert details["librenms_device_version"] == "2.0"

    def test_unrelated_names_and_addresses_are_mismatched(self, librenms_server):
        device = make_device("netbox-unrelated-name")
        _register_device(
            librenms_server,
            6632,
            "librenms-unrelated-name",
            ip="198.18.50.32",
        )
        view = _device_view()
        view.librenms_id = 6632

        result = view.get_librenms_device_info(device)

        assert result["found_in_librenms"] is True
        assert result["mismatched_device"] is True

    def test_primary_ip_dns_name_can_establish_identity(self, librenms_server):
        device = make_device("different-netbox-name")
        interface = make_interface(device, "management")
        primary_ip = make_ip("198.18.50.33/32", assigned_object=interface)
        primary_ip.dns_name = "dns-identity.example.test"
        primary_ip.save()
        device.primary_ip4 = primary_ip
        device.save()
        device.refresh_from_db()
        _register_device(librenms_server, 6633, "dns-identity.example.test", ip="198.18.50.99")
        view = _device_view()
        view.librenms_id = 6633

        result = view.get_librenms_device_info(device)

        assert result["mismatched_device"] is False
        assert result["librenms_device_details"]["netbox_dns_name"] == "dns-identity.example.test"


def _stack_inventory(*members, extra=()):
    """Return a stack root, its chassis members and *extra* rows as one inventory."""
    root = {"entPhysicalIndex": 1, "entPhysicalClass": "stack", "entPhysicalContainedIn": 0}
    rows = [
        {"entPhysicalIndex": 100 + offset, "entPhysicalClass": "chassis", "entPhysicalContainedIn": 1, **member}
        for offset, member in enumerate(members)
    ]
    return [root, *rows, *extra]


# The reporter's EX4400 VC rows that the serials modal reads (serials masked by the reporter).
_JUNOS_VC_INVENTORY = [
    {
        "entPhysicalIndex": 1,
        "entPhysicalClass": "chassis",
        "entPhysicalDescr": "Juniper Virtual Chassis Switch",
        "entPhysicalSerialNum": "12345",
        "entPhysicalContainedIn": 0,
    },
    {
        "entPhysicalIndex": 4,
        "entPhysicalClass": "powerSupply",
        "entPhysicalDescr": "FPC 1 Power Supply 0",
        "entPhysicalSerialNum": "12348",
        "entPhysicalContainedIn": 1,
    },
    *(
        {
            "entPhysicalIndex": 120 + member,
            "entPhysicalClass": "container",
            "entPhysicalDescr": f"FPC: EX4400-24X @ {member}/*/*",
            "entPhysicalName": "EX4400-24X-S",
            "entPhysicalModelName": "650-151094",
            "entPhysicalSerialNum": serial,
            "entPhysicalContainedIn": 1,
            "entPhysicalParentRelPos": member,
        }
        for member, serial in ((0, "12345"), (1, "12350"))
    ),
    {
        "entPhysicalIndex": 271,
        "entPhysicalClass": "other",
        "entPhysicalDescr": "Routing Engine 1",
        "entPhysicalName": "EX4400-24X-S",
        "entPhysicalModelName": "BUILTIN",
        "entPhysicalSerialNum": "12351",
        "entPhysicalContainedIn": 1,
        "entPhysicalParentRelPos": 1,
    },
]


@pytest.mark.django_db
class TestVirtualChassisInventory:
    def test_junos_fpc_members_are_both_offered_in_the_serials_modal(self, logged_in_client, librenms_server):
        """A Junos VC lists every FPC member serial, not only the root chassis serial."""
        _vc, members = make_virtual_chassis_members("inventory-junos", count=2)
        members[0].serial = "12345"
        members[0].save()
        seed_mapping(members[0], SERVER_KEY, own=6647)
        _register_device(librenms_server, 6647, members[0].name, inventory=_JUNOS_VC_INVENTORY)

        response = logged_in_client.get(_sync_url(members[0]))

        html = response.content.decode()
        start = html.index('id="vc-serials-form"')
        form = html[start : html.index("</form>", start)]
        assert "VC Serials (2)" in html
        assert "12345" in form
        assert "12350" in form
        assert "EX4400-24X-S" in form
        assert "12348" not in form
        assert "12351" not in form

    @pytest.mark.parametrize("stored", [("VC-DUP", "S/N VC-DUP"), ("S/N VC-DUP", "VC-DUP")])
    def test_a_serial_that_two_members_share_assigns_neither(self, librenms_server, stored):
        """Two members normalize to one serial key, so the modal names no assigned member."""
        from netbox_librenms_plugin.models import NormalizationRule

        NormalizationRule.objects.get_or_create(
            scope="serial", match_pattern=r"^S/N\s+(.+)$", manufacturer=None, defaults={"replacement": r"\1"}
        )
        _vc, members = make_virtual_chassis_members("inventory-dup-key", count=2)
        for member, serial in zip(members, stored, strict=True):
            member.serial = serial
            member.save()
        inventory = _stack_inventory({"entPhysicalSerialNum": "VC-DUP"}, {"entPhysicalSerialNum": "VC-OTHER"})
        _register_device(librenms_server, 6648, members[0].name, inventory=inventory)
        view = _device_view()
        view.librenms_id = 6648

        result = view._get_vc_inventory_serials(members[0])

        assert [(item["serial"], item["assigned_member"]) for item in result] == [("VC-DUP", None), ("VC-OTHER", None)]

    def test_real_inventory_links_chassis_serials_to_members(self, librenms_server):
        _vc, members = make_virtual_chassis_members("inventory-members", count=2)
        members[0].serial = "VC-SERIAL-A"
        members[0].save()
        inventory = _stack_inventory(
            {
                "entPhysicalDescr": "First member",
                "entPhysicalSerialNum": " VC-SERIAL-A ",
                "entPhysicalModelName": "Member model A",
            },
            {
                "entPhysicalDescr": "Unassigned member",
                "entPhysicalSerialNum": "VC-SERIAL-B",
                "entPhysicalModelName": "Member model B",
            },
            {"entPhysicalSerialNum": "-"},
            extra=[{"entPhysicalIndex": 200, "entPhysicalClass": "module", "entPhysicalSerialNum": "IGNORED-MODULE"}],
        )
        _register_device(librenms_server, 6641, members[0].name, inventory=inventory)
        view = _device_view()
        view.librenms_id = 6641

        result = view._get_vc_inventory_serials(members[0])

        assert len(result) == 2
        assert result[0]["assigned_member"] == members[0]
        assert result[0]["model"] == "Member model A"
        assert result[1]["assigned_member"] is None

    def test_a_vendor_marker_does_not_hide_the_assigned_member(self, librenms_server):
        """
        Juniper reports the chassis serial as "S/N BCFB9793"; NetBox stores it without.

        Compared raw the two never match, so an already-assigned member is offered for
        assignment again and the modal shows the decorated serial.
        """
        _vc, members = make_virtual_chassis_members("inventory-marker", count=1)
        members[0].serial = "BCFB9793"
        members[0].save()
        inventory = _stack_inventory(
            {"entPhysicalDescr": "Member 1", "entPhysicalSerialNum": "S/N BCFB9793", "entPhysicalModelName": "EX4300"},
            {"entPhysicalDescr": "Member 2", "entPhysicalSerialNum": "S/N BCFB9794", "entPhysicalModelName": "EX4300"},
        )
        _register_device(librenms_server, 6644, members[0].name, inventory=inventory)
        view = _device_view()
        view.librenms_id = 6644

        result = view._get_vc_inventory_serials(members[0])

        assert len(result) == 2
        assert result[0]["serial"] == "BCFB9793"
        assert result[0]["assigned_member"] == members[0]

    @pytest.mark.parametrize("has_master", [True, False])
    def test_member_inventory_uses_the_master_serial_rules(self, librenms_server, has_master):
        from dcim.models import DeviceType, Manufacturer

        from netbox_librenms_plugin.models import NormalizationRule

        vc, members = make_virtual_chassis_members("inventory-vendor", count=2)
        master, member = members
        other = Manufacturer.objects.create(name="Other inventory vendor", slug="other-inventory-vendor")
        member.device_type = DeviceType.objects.create(manufacturer=other, model="Other member", slug="other-member")
        member.serial = "MEMBER-SERIAL"
        member.save()
        if has_master:
            vc.master = master
            vc.save()
        NormalizationRule.objects.create(
            scope="serial",
            manufacturer=master.device_type.manufacturer if has_master else other,
            match_pattern=r"^VENDOR:(.+)$",
            replacement=r"\1",
        )
        _register_device(
            librenms_server,
            6646,
            master.name,
            inventory=_stack_inventory(
                {"entPhysicalSerialNum": "VENDOR:MEMBER-SERIAL"}, {"entPhysicalSerialNum": "VENDOR:OTHER-SERIAL"}
            ),
        )
        view = _device_view()
        view.librenms_id = 6646

        result = view._get_vc_inventory_serials(member)

        assert result[0]["serial"] == member.serial
        assert result[0]["assigned_member"] == member

    def test_the_serial_rules_load_once_for_the_whole_chassis_loop(self, librenms_server):
        """normalize_inventory_serial re-queries NormalizationRule per call unless rules are preloaded.

        create_virtual_chassis_with_members() already preloads once before its own member loop;
        this loop must not pay a query per chassis component.
        """
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        _vc, members = make_virtual_chassis_members("inventory-preload", count=1)
        inventory = _stack_inventory(
            *(
                {
                    "entPhysicalDescr": f"Member {index}",
                    "entPhysicalSerialNum": f"VC-PRELOAD-{index}",
                    "entPhysicalModelName": "Member model",
                }
                for index in range(5)
            )
        )
        _register_device(librenms_server, 6645, members[0].name, inventory=inventory)
        view = _device_view()
        view.librenms_id = 6645

        with CaptureQueriesContext(connection) as captured:
            result = view._get_vc_inventory_serials(members[0])

        assert len(result) == 5
        rule_queries = [q for q in captured.captured_queries if "normalizationrule" in q["sql"].lower()]
        # One preload reads the scoped and unscoped rows; per-call lookups would scale with the
        # five components instead.
        assert 0 < len(rule_queries) <= 2, f"expected one preload for the loop, saw {len(rule_queries)} queries"

    def test_failed_inventory_lookup_returns_an_empty_list(self, librenms_server):
        _vc, members = make_virtual_chassis_members("inventory-failure", count=1)
        librenms_server.register("/api/v0/inventory/6642/all", {"status": "error"}, status=404)
        view = _device_view()
        view.librenms_id = 6642

        assert view._get_vc_inventory_serials(members[0]) == []

    def test_the_dialog_stores_the_raw_serial_and_shows_the_member_as_assigned(self, logged_in_client, librenms_server):
        """The dialog posts the LibreNMS serial, shows its serial key, and finds the member on the next render."""
        from netbox_librenms_plugin.models import NormalizationRule

        NormalizationRule.objects.get_or_create(
            scope="serial", match_pattern=r"^S/N\s+(.+)$", manufacturer=None, defaults={"replacement": r"\1"}
        )
        _vc, members = make_virtual_chassis_members("inventory-raw-dialog", count=2)
        owner, member = members
        owner.serial = "OWNER-RAW"
        owner.save()
        seed_mapping(owner, SERVER_KEY, own=6649)
        inventory = _stack_inventory(
            {"entPhysicalSerialNum": "S/N OWNER-RAW"}, {"entPhysicalSerialNum": "S/N MEMBER-RAW"}
        )
        _register_device(librenms_server, 6649, owner.name, inventory=inventory)

        html = logged_in_client.get(_sync_url(owner)).content.decode()
        start = html.index('id="vc-serials-form"')
        form = html[start : html.index("</form>", start)]
        fields = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', form))
        rows = {name.rsplit("_", 1)[1]: value for name, value in fields.items() if name.startswith("librenms_serial_")}
        (row,) = (index for index, value in rows.items() if value == "S/N MEMBER-RAW")
        logged_in_client.post(
            reverse("plugins:netbox_librenms_plugin:assign_vc_serial", kwargs={"pk": owner.pk}),
            {**fields, **{f"member_id_{index}": "" for index in rows}, f"member_id_{row}": str(member.pk)},
        )

        member.refresh_from_db()
        assert member.serial == "S/N MEMBER-RAW"
        response = logged_in_client.get(_sync_url(owner))
        shown = {item["serial"]: item["assigned_member"] for item in response.context["vc_inventory_serials"]}
        assert shown == {"OWNER-RAW": owner, "MEMBER-RAW": member}

    def test_the_serials_form_submits_the_active_server_and_tab(self, logged_in_client, librenms_server):
        """AssignVCSerialView can only preserve the context the rendered form posts."""
        _vc, members = make_virtual_chassis_members("inventory-form-context", count=2)
        seed_mapping(members[0], SERVER_KEY, own=6643)
        _register_device(
            librenms_server,
            6643,
            members[0].name,
            inventory=_stack_inventory(
                {"entPhysicalDescr": "Unassigned member", "entPhysicalSerialNum": "VC-FORM-SERIAL"},
                {"entPhysicalDescr": "Second member", "entPhysicalSerialNum": "VC-FORM-SERIAL-2"},
            ),
        )

        response = logged_in_client.get(_sync_url(members[0]), {"tab": "cables"})

        html = response.content.decode()
        form = html[html.index('id="vc-serials-form"') : html.index("</form>", html.index('id="vc-serials-form"'))]
        assert f'name="server_key" value="{SERVER_KEY}"' in form
        assert 'name="tab" value="cables"' in form


@pytest.mark.django_db
class TestPlatformAndPatternHelpers:
    def test_platform_info_uses_an_exact_real_platform(self, librenms_server):
        from dcim.models import Platform

        device = make_device("platform-info")
        platform = Platform.objects.create(name="SyncOS", slug="syncos")
        details = {
            "librenms_device_details": {
                "librenms_device_os": "SyncOS",
                "librenms_device_version": "9.1",
            }
        }

        result = _device_view()._get_platform_info(details, device, None)

        assert result["assessment"].target == platform
        assert result["assessment"].operation == "assign"
        assert result["librenms_os"] == "SyncOS"
        assert result["librenms_version"] == "9.1"

    def test_missing_platform_name_has_no_match(self, librenms_server):
        device = make_device("platform-info-missing")
        details = {
            "librenms_device_details": {
                "librenms_device_os": "-",
                "librenms_device_version": "-",
            }
        }

        result = _device_view()._get_platform_info(details, device, None)

        assert result["assessment"].reason == "no_os"
        assert result["assessment"].operation is None

    def test_vc_pattern_strips_configured_suffixes(self, librenms_server):
        from netbox_librenms_plugin.models import LibreNMSSettings
        from netbox_librenms_plugin.views.base.librenms_sync_view import BaseLibreNMSSyncView

        settings_row = LibreNMSSettings.objects.order_by("pk").first() or LibreNMSSettings()
        settings_row.vc_member_name_pattern = "-STACK{position}"
        settings_row.save()
        assert BaseLibreNMSSyncView._strip_vc_pattern("switch01-stack2") == "switch01"

        settings_row.vc_member_name_pattern = "-{serial}"
        settings_row.save()
        assert BaseLibreNMSSyncView._strip_vc_pattern("switch-SERIAL-12") == "switch"
        assert BaseLibreNMSSyncView._strip_vc_pattern("switch") is None

    def test_base_context_hooks_are_explicitly_empty(self):
        from netbox_librenms_plugin.views.base.librenms_sync_view import BaseLibreNMSSyncView

        view = BaseLibreNMSSyncView()
        request = RequestFactory().get("/")
        device = object()

        assert view.get_interface_context(request, device) is None
        assert view.get_cable_context(request, device) is None
        assert view.get_ip_context(request, device) is None
        assert view.get_vlan_context(request, device) is None
        assert view.get_module_context(request, device) is None


@pytest.mark.django_db
@pytest.mark.parametrize("sync_member_state", ["mapped", "primary_ip", "bare"])
@pytest.mark.parametrize("grant_on_sync_member", ["view", "change", None], ids=["view", "change", "hidden"])
def test_the_chassis_banner_names_the_sync_member_only_to_its_viewer(
    client, librenms_server, sync_member_state, grant_on_sync_member
):
    """The banner of a member names and links the sync member only for a viewer with a view or change grant on it."""
    from dcim.models import Device

    from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms

    tag = f"banner-scope-{sync_member_state}-{grant_on_sync_member}"
    _chassis, (sync_member, member) = make_virtual_chassis_members(tag)
    if sync_member_state == "mapped":
        seed_mapping(sync_member, SERVER_KEY, own=6696)
        # A mapping for a server that is gone renders its row with the mapping owner hint.
        seed_mapping(sync_member, "retired-server", own=6697)
        _register_device(librenms_server, 6696, "banner-scope-librenms")
    elif sync_member_state == "primary_ip":
        sync_member.primary_ip4 = make_ip("198.18.50.9/32", assigned_object=make_interface(sync_member, "mgmt"))
        sync_member.save()
    user = make_user_with_perms(tag, [("view", Device)], constraints={"pk": member.pk})
    if grant_on_sync_member:
        user = grant(user, grant_on_sync_member, Device, constraints={"pk": sync_member.pk})
    client.force_login(user)

    page = client.get(_sync_url(member))

    content = page.content.decode()
    shown = grant_on_sync_member is not None
    assert page.context["is_vc_member"] is True
    assert (sync_member.name in content) is shown
    assert (sync_member.get_absolute_url() in content) is shown
    assert _sync_url(sync_member) not in content
    (banner,) = re.findall(r"<div [^>]*data-vc-sync-banner>(.*?)</div>\s*</div>", content, flags=re.S)
    assert (sync_member.get_absolute_url() in banner) is shown
    assert (sync_member.name in banner) is shown
    if sync_member_state == "mapped":
        # The table owner can differ from the sync member of the active server, so the hint names no device.
        (hint,) = re.findall(r'<span [^>]*data-mapping-owner-hint title="([^"]*)"', content)
        assert sync_member.name not in hint


@pytest.mark.django_db
@pytest.mark.parametrize("grant_on_owner", ["view", "change", None], ids=["view", "change", "hidden"])
def test_the_recovery_link_names_the_mapping_owner_only_to_its_viewer(client, librenms_server, grant_on_owner):
    """With no usable mapping, a member page links the sync page of the mapping owner only for a viewer of the owner."""
    from dcim.models import Device

    from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms

    tag = f"recovery-scope-{grant_on_owner}"
    _chassis, (owner, member) = make_virtual_chassis_members(tag)
    seed_mapping(owner, "retired-server", own=6698)
    user = make_user_with_perms(tag, [("view", Device)], constraints={"pk": member.pk})
    if grant_on_owner:
        user = grant(user, grant_on_owner, Device, constraints={"pk": owner.pk})
    client.force_login(user)

    page = client.get(_sync_url(member))

    content = page.content.decode()
    shown = grant_on_owner is not None
    assert page.context["server_selection_blocked"] is True
    assert 'id="librenms-server-selection-recovery"' in content
    assert (_sync_url(owner) in content) is shown
    assert (owner.name in content) is False


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("page_is_sync_member", "grant_on_sync_member", "cards_shown"),
    [(True, None, True), (False, "view", False), (False, None, False)],
    ids=["sync-member-page", "member-page-visible-sync-member", "member-page-hidden-sync-member"],
)
def test_the_device_cards_show_only_on_the_page_of_the_sync_member(
    client, librenms_server, page_is_sync_member, grant_on_sync_member, cards_shown
):
    """The device cards follow the sync member, whether or not the viewer of a member page may see it."""
    from dcim.models import Device

    from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms

    tag = f"cards-scope-{page_is_sync_member}-{grant_on_sync_member}"
    _chassis, (sync_member, member) = make_virtual_chassis_members(tag)
    page_device = sync_member if page_is_sync_member else member
    user = make_user_with_perms(tag, [("view", Device)], constraints={"pk": page_device.pk})
    if grant_on_sync_member:
        user = grant(user, grant_on_sync_member, Device, constraints={"pk": sync_member.pk})
    client.force_login(user)

    page = client.get(_sync_url(page_device))

    assert page.context["is_vc_member"] is True
    # With no LibreNMS mapping, the status card offers the add dialog.
    assert ('data-bs-target="#add-device-modal"' in page.content.decode()) is cards_shown


@pytest.mark.django_db
def test_the_preference_form_posts_to_the_mapping_owner_not_a_hidden_lookup_member(client, librenms_server):
    """The preference form of a member posts to the table owner, not to a sync member that the viewer may not see."""
    from dcim.models import Device

    from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms

    _chassis, (owner, hidden_member) = make_virtual_chassis_members("preference-owner")
    # The owner holds the table: an OOB link on the preferred server and a host on the other server.
    seed_mapping(owner, SERVER_KEY, oob=6694, preferred=True)
    seed_mapping(owner, SECONDARY_KEY, own=6695)
    # The host of the preferred server is on another member, so that member is the lookup device.
    seed_mapping(hidden_member, SERVER_KEY, own=6693)
    _register_device(librenms_server, 6693, "preference-owner-librenms")
    user = make_user_with_perms("preference-owner", [("view", Device)], constraints={"pk": owner.pk})
    user = grant(user, "change", Device, constraints={"pk": owner.pk})
    client.force_login(user)

    page = client.get(_sync_url(owner))

    content = page.content.decode()
    preference_url = "plugins:netbox_librenms_plugin:set_preferred_server"
    assert page.context["lookup_device_pk"] == hidden_member.pk
    assert page.context["can_manage_server_preference"] is True
    assert f'action="{reverse(preference_url, args=[owner.pk])}"' in content
    assert reverse(preference_url, args=[hidden_member.pk]) not in content


@pytest.mark.django_db
def test_the_remove_form_posts_only_to_the_owner_of_the_mapping_table(logged_in_client, librenms_server):
    """A member page offers Remove of a stale mapping only when the page object holds the table, and posts to it."""
    _chassis, (owner, lookup_member) = make_virtual_chassis_members("remove-owner")
    seed_mapping(owner, SERVER_KEY, oob=6690, preferred=True)
    seed_mapping(owner, SECONDARY_KEY, own=6691)
    seed_mapping(owner, "retired-server", own=6692)
    # The host of the preferred server is on the other member, which also holds a stale mapping of its own.
    seed_mapping(lookup_member, SERVER_KEY, own=6689)
    seed_mapping(lookup_member, "retired-server", own=6688)
    _register_device(librenms_server, 6689, "remove-owner-librenms")
    remove_url = "plugins:netbox_librenms_plugin:remove_server_mapping"

    lookup_page = logged_in_client.get(_sync_url(lookup_member)).content.decode()
    owner_page = logged_in_client.get(_sync_url(owner)).content.decode()

    # The table of each page shows the mappings of the owner, so Remove must not post to the other member.
    assert reverse(remove_url, args=[lookup_member.pk]) not in lookup_page
    assert f'action="{reverse(remove_url, args=[owner.pk])}"' in owner_page
    # Only the page of the owner offers Remove; the lookup page shows the owner hint instead.
    assert reverse(remove_url, args=[owner.pk]) not in lookup_page
    assert "data-mapping-owner-hint" in lookup_page
    assert "data-mapping-owner-hint" not in owner_page
