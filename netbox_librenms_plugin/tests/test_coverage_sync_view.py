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
from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping, seed_stored_mapping, stored_mapping_for_test
from netbox_librenms_plugin.tests.mock_librenms_server import librenms_mock_server
from netbox_librenms_plugin.tests.view_test_helpers import message_texts, with_shown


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
    # The VC Serials dialog preselects only members in the change scope of the request user.
    view.request = RequestFactory().get("/")
    view.request.user = make_superuser("sync-view-superuser")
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
        assert response.context["mapping_owner_pk"] == device.pk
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
        assert response.context["mapping_owner_pk"] == mapped.pk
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
        assert response.context["mapping_owner_pk"] == linked.pk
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

        assert response.context["mapping_owner_pk"] == viewed.pk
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
        assert response.context["mapping_owner_pk"] == vm.pk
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

    @pytest.mark.parametrize("malformed", [True, False], ids=["malformed", "text-control"])
    @pytest.mark.parametrize(
        "librenms_serial", [["LEGACY-SERIAL"], {"serial": "LEGACY-SERIAL"}, True], ids=["list", "object", "bool"]
    )
    def test_a_malformed_librenms_serial_offers_no_legacy_conversion(
        self, logged_in_client, settings, librenms_server, librenms_serial, malformed
    ):
        """A list, an object or a bool is no serial; the same text as a JSON string is one, and confirms the device."""
        _configure_servers(settings, librenms_server, SERVER_KEY)
        # The device stores the text of the value, so a coercion of the value matches it.
        device = make_device("sync-legacy-malformed", serial=str(librenms_serial), librenms_cf=6616)
        _register_device(
            librenms_server, 6616, device.name, serial=librenms_serial if malformed else str(librenms_serial)
        )

        response = logged_in_client.get(_sync_url(device))

        assert response.status_code == 200
        assert response.context["librenms_id_is_legacy"] is True
        assert response.context["librenms_id_serial_confirmed"] is (not malformed)
        assert response.context["serial_admitted"] is (not malformed)
        # The rendered form offers its submit only for the text control.
        html = response.content.decode()
        convert_url = reverse("plugins:netbox_librenms_plugin:convert_legacy_librenms_id", kwargs={"pk": device.pk})
        start = html.index(f'action="{convert_url}"')
        assert html[start : html.index("</form>", start)].count('type="submit"') == (0 if malformed else 1)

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
        # A match keeps the legacy stored form "ABC-SYNC", so the page offers to store the LibreNMS text.
        assert response.context["serial_stored_form_differs"] is matches
        sync_serial_url = reverse("plugins:netbox_librenms_plugin:update_device_serial", kwargs={"pk": device.pk})
        assert sync_serial_url in response.content.decode()
        badge = re.search(rb'<span class="text-info ms-1" title="NetBox stores ', response.content)
        assert (badge is not None) is matches

    @pytest.mark.parametrize(("librenms_serial", "matches"), [("S/N VM-SYNC", True), ("XYZ-VM-SYNC", False)])
    def test_a_vm_serial_row_shows_the_match_or_the_mismatch(
        self, logged_in_client, librenms_server, librenms_serial, matches
    ):
        """A VM has no type, so the page keys both serials with the global rules and shows the result."""
        from netbox_librenms_plugin.models import NormalizationRule

        NormalizationRule.objects.get_or_create(
            scope="serial", match_pattern=r"^S/N\s+(.+)$", manufacturer=None, defaults={"replacement": r"\1"}
        )
        vm = make_vm(f"sync-vm-serial-{matches}")
        vm.serial = "VM-SYNC"
        vm.save()
        vm_id = 6618 if matches else 6619
        seed_mapping(vm, SERVER_KEY, own=vm_id)
        _register_device(librenms_server, vm_id, vm.name, serial=librenms_serial)

        response = logged_in_client.get(_sync_url(vm))

        html = response.content.decode()
        row = html[html.index("<!-- Serial Row -->") : html.index("</tr>", html.index("<!-- Serial Row -->"))]
        assert response.context["serial_matches"] is matches
        assert ('title="Serial matches NetBox"' in row) is matches
        assert ("data-serial-mismatch" in row) is (not matches)

    @pytest.mark.parametrize(("stored", "fits"), [("L" * 46, True), ("L" * 47, False)])
    def test_the_stored_form_sync_is_offered_only_for_a_serial_that_fits(
        self, logged_in_client, settings, librenms_server, stored, fits
    ):
        """The rule matches "S/N " and the stored serial, but the field holds 50 characters, so 51 cannot be stored."""
        from django.utils.html import escape

        from netbox_librenms_plugin.models import NormalizationRule

        NormalizationRule.objects.get_or_create(
            scope="serial", match_pattern=r"^S/N\s+(.+)$", manufacturer=None, defaults={"replacement": r"\1"}
        )
        _configure_servers(settings, librenms_server, SERVER_KEY)
        device_id = 6661 if fits else 6662
        device = make_device(f"sync-stored-form-fit-{device_id}", serial=stored, librenms_cf=device_id)
        _register_device(librenms_server, device_id, device.name, serial=f"S/N {stored}")

        response = logged_in_client.get(_sync_url(device))

        assert response.context["serial_matches"] is True
        assert response.context["serial_stored_form_differs"] is True
        content = response.content.decode()
        sync_serial_url = reverse("plugins:netbox_librenms_plugin:update_device_serial", kwargs={"pk": device.pk})
        assert (sync_serial_url in content) is fits
        # The stored-form badge tells the operator to sync only when the sync is offered.
        assert ("data-stored-form-sync" in content) is fits
        assert f"S/N {stored}" in content
        reason = "The LibreNMS serial has 51 characters; the field holds at most 50."
        assert (escape(reason) in content) is (not fits)

    def test_a_serial_with_an_unpaired_surrogate_renders(self, logged_in_client, settings, librenms_server):
        """UTF-8 cannot encode an unpaired surrogate from a JSON escape, so the page shows a replacement character."""
        _configure_servers(settings, librenms_server, SERVER_KEY)
        device = make_device("sync-surrogate-serial", serial="KEPT-SERIAL", librenms_cf=6663)
        _register_device(librenms_server, 6663, device.name, serial="ABC\ud800DEF")

        response = logged_in_client.get(_sync_url(device))

        assert response.status_code == 200
        assert response.content.decode().count("ABC\ufffdDEF") >= 2

    @pytest.mark.parametrize(("stored", "reported", "matches"), [("100200", 100200, True), ("0", 0, False)])
    def test_a_numeric_serial_matches_its_stored_text_when_it_has_an_identity(
        self, logged_in_client, settings, librenms_server, stored, reported, matches
    ):
        """A key needs three letters or digits in a row, so a one-digit serial confirms nothing."""
        _configure_servers(settings, librenms_server, SERVER_KEY)
        device = make_device(f"sync-numeric-serial-{stored}", serial=stored, librenms_cf=6614)
        _register_device(librenms_server, 6614, device.name, serial=reported)

        response = logged_in_client.get(_sync_url(device))

        assert response.context["serial_matches"] is matches
        assert response.context["librenms_id_serial_confirmed"] is matches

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

        assert response.context["librenms_device_id"] == 6615
        assert response.context["librenms_id_serial_confirmed"] is True
        assert response.context["serial_matches"] is False

    def test_a_serial_that_cannot_be_compared_shows_the_reason_and_no_sync(
        self, logged_in_client, settings, librenms_server
    ):
        from html import unescape

        from dcim.models import Device, VirtualChassis
        from django.utils.html import escape

        from netbox_librenms_plugin.serial_identity import UNAVAILABLE_MASTER_LINK

        _configure_servers(settings, librenms_server, SERVER_KEY)
        chassis, (viewed,) = make_virtual_chassis_members("sync-stray-master", count=1)
        viewed.serial = "STRAY-NETBOX"
        viewed.save()
        seed_stored_mapping(viewed, 6616, save=True)
        master = make_device("sync-stray-master-elsewhere")
        other = VirtualChassis.objects.create(name="sync-stray-other")
        # The master link names a device of another chassis, so no member serial can be compared.
        Device.objects.filter(pk=master.pk).update(virtual_chassis=other, vc_position=1)
        VirtualChassis.objects.filter(pk=chassis.pk).update(master=master)
        _register_device(librenms_server, 6616, viewed.name, serial="STRAY-LIBRENMS")

        response = logged_in_client.get(_sync_url(viewed))

        content = response.content.decode()
        assert "does not match NetBox serial" not in content
        sync_serial_url = reverse("plugins:netbox_librenms_plugin:update_device_serial", kwargs={"pk": viewed.pk})
        assert sync_serial_url not in content
        assert escape(UNAVAILABLE_MASTER_LINK) in content
        # The reason is page text, not only a tooltip: a keyboard user cannot hover the icon.
        assert UNAVAILABLE_MASTER_LINK in unescape(re.sub(r"<[^>]*>", " ", content))

    @pytest.mark.parametrize("shared", [True, False])
    def test_a_device_that_shares_the_legacy_id_serial_gets_no_convert_offer(
        self, logged_in_client, settings, librenms_server, shared
    ):
        """The conversion needs the sole holder of the serial; the badge still compares the pair."""
        from django.utils.html import escape

        from netbox_librenms_plugin.views.base.librenms_sync_view import LEGACY_ID_SERIAL_SHARED

        _configure_servers(settings, librenms_server, SERVER_KEY)
        device = make_device(f"sync-legacy-shared-{shared}", serial="SHARED-LEGACY", librenms_cf=6617)
        if shared:
            make_device("sync-legacy-shared-peer", serial="SHARED-LEGACY")
        _register_device(librenms_server, 6617, device.name, serial="SHARED-LEGACY")

        response = logged_in_client.get(_sync_url(device))

        assert response.context["serial_matches"] is True
        assert response.context["librenms_id_is_legacy"] is True
        assert response.context["librenms_id_serial_confirmed"] is (not shared)
        # The serials match, so the disabled conversion says that another device holds the serial too.
        reason = LEGACY_ID_SERIAL_SHARED if shared else ""
        assert response.context["librenms_id_convert_refusal"] == reason
        assert (
            f"data-legacy-id-refusal>{escape(LEGACY_ID_SERIAL_SHARED)}</span>" in response.content.decode()
        ) is shared
        action = reverse("plugins:netbox_librenms_plugin:convert_legacy_librenms_id", kwargs={"pk": device.pk})
        (form,) = re.findall(
            rf'<form[^>]*action="{re.escape(action)}"[^>]*>(.*?)</form>', response.content.decode(), re.S
        )
        buttons = [dict(re.findall(r'([\w-]+)(?:="([^"]*)")?', tag)) for tag in re.findall(r"<button\b([^>]*)>", form)]
        enabled_submits = [b for b in buttons if b.get("type", "submit") == "submit" and "disabled" not in b]
        # Only the sole holder gets an enabled Convert ID button.
        assert len(enabled_submits) == (0 if shared else 1)

    @pytest.mark.parametrize("may_view_rule", [True, False], ids=["rule-viewer", "other-rule-viewer"])
    def test_a_broken_rule_of_another_manufacturer_gives_the_legacy_id_check_its_reason(
        self, client, settings, librenms_server, may_view_rule
    ):
        """The sole-holder lookup reads every maker's rules; the disabled conversion names the rule to its viewer."""
        from dcim.models import Device, DeviceType, Manufacturer
        from django.utils.html import escape

        from netbox_librenms_plugin.models import HIDDEN_RULE_ERROR_MESSAGE, NormalizationRule
        from netbox_librenms_plugin.tests.test_coverage_device_operations import _broken_serial_rule
        from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms

        _configure_servers(settings, librenms_server, SERVER_KEY)
        device = make_device(f"sync-legacy-broken-{may_view_rule}", serial="LEGACY-BROKEN-SN", librenms_cf=6742)
        _register_device(librenms_server, 6742, device.name, serial="LEGACY-BROKEN-SN")
        rule = _broken_serial_rule(f"legacy-{may_view_rule}")
        other_maker = Manufacturer.objects.create(
            name=f"Legacy other {may_view_rule}", slug=f"legacy-o-{may_view_rule}"
        )
        other_rule = NormalizationRule.objects.create(
            scope="serial", manufacturer=other_maker, match_pattern=r"^(.+)-OTHER$", replacement=r"\1"
        )
        user = make_user_with_perms(
            f"sync-legacy-{'rule' if may_view_rule else 'other-rule'}-viewer",
            [("view", Device), ("change", Device), ("view", DeviceType)],
        )
        client.force_login(
            grant(user, "view", NormalizationRule, constraints={"pk": (rule if may_view_rule else other_rule).pk})
        )

        response = client.get(_sync_url(device))

        assert response.context["serial_matches"] is True
        assert response.context["librenms_id_is_legacy"] is True
        assert response.context["librenms_id_serial_confirmed"] is False
        reason = response.context["librenms_id_convert_refusal"]
        content = response.content.decode()
        if may_view_rule:
            assert f"(ID {rule.pk})" in reason
        else:
            assert reason == HIDDEN_RULE_ERROR_MESSAGE
            assert f"(ID {rule.pk})" not in content
        assert f"data-legacy-id-refusal>{escape(reason)}</span>" in content

    def test_an_unavailable_candidate_gives_the_legacy_id_check_its_reason(
        self, logged_in_client, settings, librenms_server
    ):
        """Another holder of the serial sits in a chassis whose master link names another chassis."""
        from dcim.models import Device, VirtualChassis
        from django.utils.html import escape

        from netbox_librenms_plugin.serial_identity import UNAVAILABLE_MASTER_LINK

        _configure_servers(settings, librenms_server, SERVER_KEY)
        device = make_device("sync-legacy-unavailable", serial="LEGACY-UNAV-SN", librenms_cf=6743)
        _register_device(librenms_server, 6743, device.name, serial="LEGACY-UNAV-SN")
        chassis, (candidate,) = make_virtual_chassis_members("sync-legacy-unav-chassis", count=1)
        Device.objects.filter(pk=candidate.pk).update(serial="LEGACY-UNAV-SN")
        master = make_device("sync-legacy-unav-master")
        other = VirtualChassis.objects.create(name="sync-legacy-unav-other")
        Device.objects.filter(pk=master.pk).update(virtual_chassis=other, vc_position=1)
        VirtualChassis.objects.filter(pk=chassis.pk).update(master=master)

        response = logged_in_client.get(_sync_url(device))

        assert response.context["serial_matches"] is True
        assert response.context["librenms_id_serial_confirmed"] is False
        assert response.context["librenms_id_convert_refusal"] == UNAVAILABLE_MASTER_LINK
        content = response.content.decode()
        assert f"data-legacy-id-refusal>{escape(UNAVAILABLE_MASTER_LINK)}</span>" in content

    @pytest.mark.parametrize(("reported", "offered"), [("12", False), ("NEW-SERIAL-12", True)])
    def test_a_librenms_serial_without_an_identity_offers_no_serial_sync(
        self, logged_in_client, settings, librenms_server, reported, offered
    ):
        """The writer refuses a serial without an identity, so the page shows the text and offers no sync."""
        _configure_servers(settings, librenms_server, SERVER_KEY)
        device = make_device(f"sync-no-identity-{offered}", serial="STORED-SERIAL", librenms_cf={SERVER_KEY: 6618})
        _register_device(librenms_server, 6618, device.name, serial=reported)

        response = logged_in_client.get(_sync_url(device))

        content = response.content.decode()
        assert response.context["librenms_device_serial"] == reported
        sync_serial_url = reverse("plugins:netbox_librenms_plugin:update_device_serial", kwargs={"pk": device.pk})
        assert (sync_serial_url in content) is offered

    @pytest.mark.parametrize(
        ("stored", "reported", "mismatch"), [("STORED-12", "12", False), ("STORED-12", "OTHER-12", True)]
    )
    def test_only_an_admitted_librenms_serial_is_marked_as_a_mismatch(
        self, logged_in_client, settings, librenms_server, stored, reported, mismatch
    ):
        """A serial without an identity matches nothing, so the page must not mark a different text as a mismatch."""
        _configure_servers(settings, librenms_server, SERVER_KEY)
        device = make_device(f"sync-mismatch-{mismatch}", serial=stored, librenms_cf={SERVER_KEY: 6620})
        _register_device(librenms_server, 6620, device.name, serial=reported)

        response = logged_in_client.get(_sync_url(device))

        assert response.context["serial_matches"] is False
        assert ("data-serial-mismatch" in response.content.decode()) is mismatch

    def test_a_broken_serial_rule_of_the_device_keeps_the_sync_page(self, logged_in_client, settings, librenms_server):
        """The serial decisions are unavailable and name the rule; the other tabs still render."""
        from html import unescape

        from netbox_librenms_plugin.models import NormalizationRule, RuleConfigurationError

        _configure_servers(settings, librenms_server, SERVER_KEY)
        device = make_device("sync-broken-serial-rule", serial="BROKEN-RULE", librenms_cf={SERVER_KEY: 6619})
        rule = NormalizationRule.objects.create(
            scope="serial",
            match_pattern=r"^S/N\s+(.+)$",
            replacement=r"\1",
            manufacturer=device.device_type.manufacturer,
        )
        # A stored legacy rule that no longer meets the extraction format.
        NormalizationRule.objects.filter(pk=rule.pk).update(replacement=r"invalid-\1")
        rule.refresh_from_db()
        _register_device(librenms_server, 6619, device.name, serial="BROKEN-RULE-LIBRENMS")

        response = logged_in_client.get(_sync_url(device))

        assert response.status_code == 200
        assert response.context["interface_sync"] is not None
        assert response.context["serial_matches"] is False
        reason = RuleConfigurationError(rule, "replacement").public_message
        assert response.context["serial_unavailable"] == reason
        assert reason in unescape(re.sub(r"<[^>]*>", " ", response.content.decode()))
        sync_serial_url = reverse("plugins:netbox_librenms_plugin:update_device_serial", kwargs={"pk": device.pk})
        assert sync_serial_url not in response.content.decode()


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


def _split_owner_chassis(tag, *, member_mapping=None):
    """
    Return ``(owner, member)`` of a chassis whose mapping owner is not the sync member of the secondary server.

    The owner holds a host ID on the default server, only an OOB ID on the secondary server, and a
    mapping on the unconfigured ``retired`` server. The member holds the secondary host ID and its
    own ``retired`` mapping, or *member_mapping* as stored.
    """
    _chassis, (owner, member) = make_virtual_chassis_members(tag, count=2)
    seed_mapping(owner, SERVER_KEY, own=6801, save=False)
    seed_mapping(owner, SECONDARY_KEY, oob=6802, save=False)
    seed_mapping(owner, "retired", own=6803)
    if member_mapping is None:
        seed_mapping(member, SECONDARY_KEY, own=6804, save=False)
        seed_mapping(member, "retired", own=6805)
    else:
        seed_stored_mapping(member, member_mapping, save=True)
    return owner, member


def _mapping_forms(html, path_part, server_key=None):
    """Return ``(action, fields)`` of each rendered form whose action holds *path_part*, for *server_key* if given."""
    from netbox_librenms_plugin.tests.view_test_helpers import module_tab_forms

    return [
        (form["action"], form["fields"])
        for form in module_tab_forms(html).forms
        if path_part in form["action"] and (server_key is None or form["fields"].get("server_key") == server_key)
    ]


_MAPPING_FORM_URLS = ("remove_server_mapping", "set_preferred_server", "convert_legacy_librenms_id")


@pytest.mark.django_db
class TestServerMappingForms:
    """The forms of the server mapping table change the owner that the table shows, from every member page."""

    def test_remove_deletes_only_the_mapping_of_the_owner_that_the_table_shows(self, logged_in_client, librenms_server):
        owner, member = _split_owner_chassis("table-remove")
        _register_device(librenms_server, 6804, member.name)
        owner_mapping, member_mapping = stored_mapping_for_test(owner), stored_mapping_for_test(member)

        page = logged_in_client.get(_sync_url(member), {"server_key": SECONDARY_KEY})
        (action, fields), *others = _mapping_forms(page.content.decode(), "/remove-server-mapping/", "retired")
        response = logged_in_client.post(action, fields)

        # The table shows the owner's mappings, and the secondary server reads the member.
        shown = {mapping.server_key: mapping.device_id for mapping in page.context["all_server_mappings"]}
        assert shown == {SERVER_KEY: 6801, SECONDARY_KEY: 6802, "retired": 6803}
        assert page.context["librenms_device_id"] == 6804
        assert others == []
        assert response.status_code == 302
        owner.refresh_from_db()
        member.refresh_from_db()
        owner_mapping.pop("retired")
        assert stored_mapping_for_test(owner) == owner_mapping
        assert stored_mapping_for_test(member) == member_mapping

    def test_the_preferred_server_is_stored_on_the_owner_that_the_table_shows(self, logged_in_client, librenms_server):
        from netbox_librenms_plugin.server_mappings import PREFERRED_SERVER_FIELD

        owner, member = _split_owner_chassis("table-preference")
        _register_device(librenms_server, 6804, member.name)

        page = logged_in_client.get(_sync_url(member), {"server_key": SECONDARY_KEY})
        (action, fields), *others = _mapping_forms(page.content.decode(), "/preferred-server/", SERVER_KEY)
        response = logged_in_client.post(action, fields)

        assert others == []
        assert response.status_code == 302
        owner.refresh_from_db()
        member.refresh_from_db()
        assert stored_mapping_for_test(owner)[PREFERRED_SERVER_FIELD] == SERVER_KEY
        assert PREFERRED_SERVER_FIELD not in stored_mapping_for_test(member)

    def test_convert_id_changes_no_member_of_a_chassis_with_split_links(self, logged_in_client, librenms_server):
        """The form posts the member with the legacy ID; the owner holds another link of the server, so it is refused."""
        from netbox_librenms_plugin.identity_rule import REFUSALS, Reason

        owner, member = _split_owner_chassis("table-convert", member_mapping=6806)
        member.serial = "SPLIT-OWNER-LEGACY"
        member.save()
        _register_device(librenms_server, 6806, member.name, serial="SPLIT-OWNER-LEGACY")
        owner_mapping = stored_mapping_for_test(owner)

        page = logged_in_client.get(_sync_url(member), {"server_key": SECONDARY_KEY})
        (action, fields), *others = _mapping_forms(page.content.decode(), "/convert-legacy-id/")
        response = logged_in_client.post(action, fields)

        assert page.context["librenms_device_id"] == 6806
        assert others == []
        assert response.status_code == 302
        owner.refresh_from_db()
        member.refresh_from_db()
        assert stored_mapping_for_test(member) == 6806
        assert stored_mapping_for_test(owner) == owner_mapping
        assert REFUSALS[Reason.CHASSIS_SPLIT] in " ".join(message_texts(response.wsgi_request))

    def test_the_forms_carry_no_pk_of_a_member_that_the_viewer_may_not_see(self, client, librenms_server):
        """The viewer may change the owner only, and the sync member of the secondary server is another member."""
        from dcim.models import Device

        from netbox_librenms_plugin.tests.view_test_helpers import make_user_with_perms

        owner, member = _split_owner_chassis("table-hidden-member")
        _register_device(librenms_server, 6804, member.name)
        client.force_login(
            make_user_with_perms(
                "table-hidden-member-viewer", [("view", Device), ("change", Device)], constraints={"pk": owner.pk}
            )
        )

        page = client.get(_sync_url(owner), {"server_key": SECONDARY_KEY})

        html = page.content.decode()
        assert page.status_code == 200
        actions = {action for action, _fields in _mapping_forms(html, "/devices/")}
        for name in _MAPPING_FORM_URLS:
            assert reverse(f"plugins:netbox_librenms_plugin:{name}", args=[member.pk]) not in actions
        assert _mapping_forms(html, "/remove-server-mapping/", "retired")
        assert _mapping_forms(html, "/preferred-server/", SERVER_KEY)
        card = html[
            html.index('id="librenms-connections"') : html.index("</table>", html.index('id="librenms-connections"'))
        ]
        assert member.name not in card

    @pytest.mark.parametrize("may_view_owner", [True, False], ids=["viewable-owner", "hidden-owner"])
    def test_a_blocked_member_page_links_the_owner_only_to_its_viewer(self, client, librenms_server, may_view_owner):
        from dcim.models import Device

        from netbox_librenms_plugin.tests.view_test_helpers import make_user_with_perms

        _chassis, (owner, member) = make_virtual_chassis_members(f"table-blocked-{may_view_owner}", count=2)
        seed_mapping(owner, "retired", own=6811)
        viewable = [owner.pk, member.pk] if may_view_owner else [member.pk]
        client.force_login(
            make_user_with_perms(
                f"table-blocked-{may_view_owner}", [("view", Device)], constraints={"pk__in": viewable}
            )
        )

        page = client.get(_sync_url(member))

        html = page.content.decode()
        assert page.context["server_selection_blocked"] is True
        assert (_sync_url(owner) in html) is may_view_owner
        assert page.context["mapping_owner_pk"] == (owner.pk if may_view_owner else None)
        for name in _MAPPING_FORM_URLS:
            assert reverse(f"plugins:netbox_librenms_plugin:{name}", args=[owner.pk]) not in html

    @pytest.mark.parametrize("may_change", [True, False], ids=["changer", "viewer"])
    def test_the_recovery_alert_points_at_a_remove_button_only_when_the_page_shows_one(
        self, client, librenms_server, may_change
    ):
        from dcim.models import Device

        from netbox_librenms_plugin.tests.view_test_helpers import make_user_with_perms

        device = make_device(f"recovery-remove-{may_change}", librenms_cf={"retired": 6812 + may_change})
        grants = [("view", Device), ("change", Device)] if may_change else [("view", Device)]
        client.force_login(make_user_with_perms(f"recovery-remove-{may_change}", grants))

        page = client.get(_sync_url(device))

        html = page.content.decode()
        alert = html[html.index('id="librenms-server-selection-recovery"') :]
        alert = alert[: alert.index("</div>\n</div>")]
        assert page.context["server_selection_blocked"] is True
        assert (reverse("plugins:netbox_librenms_plugin:remove_server_mapping", args=[device.pk]) in html) is may_change
        assert ("data-recovery-remove-button" in alert) is may_change
        assert ("data-recovery-ask-for-removal" in alert) is (not may_change)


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

    def test_an_answer_for_another_device_id_is_unavailable_not_absent(self, librenms_server):
        """LibreNMS answers the request for 6633 with device 6634, so 6633's existence is unknown: no Add Device."""
        device = make_device("info-other-device-id")
        librenms_server.register(
            "/api/v0/devices/6633", {"status": "ok", "devices": [{"device_id": 6634, "hostname": device.name}]}
        )
        view = _device_view()
        view.librenms_id = 6633

        result = view.get_librenms_device_info(device)

        assert result["found_in_librenms"] is False
        assert result["device_info_unavailable"] is True

    def test_a_cached_row_for_another_device_id_is_read_again(self, librenms_server):
        """An older worker cached device 6636 under 6635; the client reads 6635 again instead of serving it."""
        from django.core.cache import cache

        _register_device(librenms_server, 6635, "info-cached-other-id")
        view = _device_view()
        cache.set(f"librenms_device_info_{SERVER_KEY}_6635", (True, {"device_id": 6636, "hostname": "other"}), 60)

        found, row = view.librenms_api.get_device_info(6635)

        assert (found, row["device_id"]) == (True, 6635)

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

        result = view.get_librenms_device_info(device)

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
    @pytest.mark.parametrize("action", ["display", "write"])
    def test_incomplete_junos_inventory_blocks_direct_serial_sync(self, logged_in_client, librenms_server, action):
        from netbox_librenms_plugin.tests.view_test_helpers import message_texts

        _vc, (first, second) = make_virtual_chassis_members("inventory-junos-incomplete", count=2)
        first.serial = "12"
        first.save()
        device_id = 6654
        seed_mapping(first, SERVER_KEY, own=device_id)
        serials = {1: "ABC123", 120: "12", 121: "ABC123"}
        inventory = [
            {**entry, "entPhysicalSerialNum": serials[entry["entPhysicalIndex"]]}
            for entry in _JUNOS_VC_INVENTORY
            if entry["entPhysicalIndex"] in serials
        ]
        _register_device(librenms_server, device_id, first.name, serial="ABC123", inventory=inventory)
        direct_url = reverse("plugins:netbox_librenms_plugin:update_device_serial", kwargs={"pk": first.pk})

        if action == "display":
            response = logged_in_client.get(_sync_url(first))
            assert response.status_code == 200
            assert response.context["vc_inventory_serials"] == []
            assert direct_url not in response.content.decode()
            assert b"data-vc-serial-unavailable" in response.content
            assert b"data-vc-inventory-error" not in response.content
        else:
            response = logged_in_client.post(direct_url, {"server_key": SERVER_KEY})
            first.refresh_from_db()
            second.refresh_from_db()
            assert (first.serial, second.serial) == ("12", "")
            assert response.status_code == 302
            assert message_texts(response.wsgi_request, "error")

    def test_a_chassis_serial_badge_has_no_direct_sync_tooltip(self, logged_in_client, librenms_server):
        from netbox_librenms_plugin.models import NormalizationRule

        NormalizationRule.objects.get_or_create(
            scope="serial", match_pattern=r"^S/N\s+(.+)$", manufacturer=None, defaults={"replacement": r"\1"}
        )
        _vc, (member,) = make_virtual_chassis_members("inventory-serial-badge", count=1)
        member.serial = "ABC123"
        member.save()
        seed_mapping(member, SERVER_KEY, own=6655)
        _register_device(librenms_server, 6655, member.name, serial="S/N ABC123")

        response = logged_in_client.get(_sync_url(member))

        assert response.status_code == 200
        assert response.context["serial_stored_form_differs"] is True
        assert response.context["vc_inventory_serials"] == []
        badge = re.search(rb'<span class="text-info ms-1" title="NetBox stores [^>]*>', response.content)
        assert badge is not None
        # The VC Serials dialog assigns a member serial, so the badge offers no direct sync.
        assert b"Sync to store" not in badge.group()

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

    def test_a_master_outside_its_chassis_reports_unavailable_serial_context(self, logged_in_client, librenms_server):
        from dcim.models import VirtualChassis

        from netbox_librenms_plugin.serial_identity import UNAVAILABLE_MASTER_LINK

        chassis, (first, _second) = make_virtual_chassis_members("inventory-broken-master")
        outside_master = make_device("inventory-outside-master")
        VirtualChassis.objects.filter(pk=chassis.pk).update(master=outside_master)
        seed_mapping(first, SERVER_KEY, own=6656)
        inventory = _stack_inventory(
            {"entPhysicalSerialNum": "VC-FIRST-SERIAL"}, {"entPhysicalSerialNum": "VC-SECOND-SERIAL"}
        )
        _register_device(librenms_server, 6656, first.name, serial="", inventory=inventory)

        response = logged_in_client.get(_sync_url(first))

        assert response.status_code == 200
        assert response.context["found_in_librenms"] is True
        assert response.context["serial_unavailable"] == UNAVAILABLE_MASTER_LINK
        assert response.context["vc_inventory_serials"] == []
        assert response.context["vc_inventory_unavailable"] is False
        assert b"data-vc-serial-unavailable" not in response.content
        assert b"data-vc-serial-context-unavailable" in response.content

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

    @pytest.mark.parametrize("vc_serials", [True, False], ids=["vc-serials", "no-vc-serials"])
    def test_the_stored_form_badge_offers_a_sync_only_with_the_direct_button(
        self, logged_in_client, librenms_server, vc_serials
    ):
        """With VC Serials the row offers no Sync to NetBox, so the stored-form badge offers no sync either."""
        from netbox_librenms_plugin.models import NormalizationRule

        NormalizationRule.objects.get_or_create(
            scope="serial", match_pattern=r"^S/N\s+(.+)$", manufacturer=None, defaults={"replacement": r"\1"}
        )
        # Only the VC Serials dialog assigns a chassis member serial, so the direct button needs a standalone device.
        if vc_serials:
            _vc, (owner, _member) = make_virtual_chassis_members(f"badge-vc-{vc_serials}", count=2)
        else:
            owner = make_device(f"badge-vc-{vc_serials}")
        owner.serial = "BADGE-OWNER"
        owner.save()
        seed_mapping(owner, SERVER_KEY, own=6751)
        inventory = (
            _stack_inventory({"entPhysicalSerialNum": "S/N BADGE-OWNER"}, {"entPhysicalSerialNum": "BADGE-OTHER"})
            if vc_serials
            else []
        )
        _register_device(librenms_server, 6751, owner.name, serial="S/N BADGE-OWNER", inventory=inventory)

        response = logged_in_client.get(_sync_url(owner), {"server_key": SERVER_KEY})

        content = response.content.decode()
        assert response.context["serial_stored_form_differs"] is True
        assert bool(response.context["vc_inventory_serials"]) is vc_serials
        sync_serial_url = reverse("plugins:netbox_librenms_plugin:update_device_serial", kwargs={"pk": owner.pk})
        assert (sync_serial_url in content) is (not vc_serials)
        assert ("data-stored-form-sync" in content) is (not vc_serials)

    def test_a_masterless_dialog_offers_only_the_members_whose_rules_admit_the_serial(self, librenms_server):
        """The page maker strips "TAG-" to a short value, so only the member that keeps "TAG-AB" is offered for it."""
        from dcim.models import DeviceType, Manufacturer

        from netbox_librenms_plugin.models import NormalizationRule

        vc, (page, member) = make_virtual_chassis_members("inventory-offers", count=2)
        # A masterless chassis: each member reads its own rules.
        vc.master = None
        vc.save()
        NormalizationRule.objects.create(
            scope="serial", manufacturer=page.device_type.manufacturer, match_pattern=r"^TAG-(.+)$", replacement=r"\1"
        )
        other = Manufacturer.objects.create(name="Offered member vendor", slug="offered-member-vendor")
        member.device_type = DeviceType.objects.create(
            manufacturer=other, model="Offered member", slug="offered-member"
        )
        member.save()
        _register_device(
            librenms_server,
            6752,
            page.name,
            inventory=_stack_inventory({"entPhysicalSerialNum": "TAG-AB"}, {"entPhysicalSerialNum": "VC-OFFER-4"}),
        )
        view = _device_view()
        view.librenms_id = 6752

        result = view._get_vc_inventory_serials(page)

        offered = {item["serial"]: [option.pk for option in item["member_options"]] for item in result}
        assert offered == {"TAG-AB": [member.pk], "VC-OFFER-4": [page.pk, member.pk]}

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
        assignment again. The modal shows the LibreNMS text.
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
        assert result[0]["serial"] == "S/N BCFB9793"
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
        vc.master = master if has_master else None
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

        assert result[0]["serial"] == "VENDOR:MEMBER-SERIAL"
        assert result[0]["assigned_member"] == member

    def test_a_masterless_member_serial_is_compared_under_its_own_rules(self, librenms_server):
        """Only the page maker strips "TAG ", so "TAG ABC" assigns no member of another maker that stores "ABC"."""
        from dcim.models import DeviceType, Manufacturer

        from netbox_librenms_plugin.models import NormalizationRule

        chassis, (page, member) = make_virtual_chassis_members("inventory-masterless", count=2)
        chassis.master = None
        chassis.save()
        NormalizationRule.objects.create(
            scope="serial", manufacturer=page.device_type.manufacturer, match_pattern=r"^TAG (.+)$", replacement=r"\1"
        )
        other = Manufacturer.objects.create(name="Masterless dialog vendor", slug="masterless-dialog-vendor")
        member.device_type = DeviceType.objects.create(
            manufacturer=other, model="Masterless dialog", slug="masterless-dialog"
        )
        member.serial = "ABC-DIALOG"
        member.save()
        _register_device(
            librenms_server,
            6650,
            page.name,
            inventory=_stack_inventory(
                {"entPhysicalSerialNum": "TAG ABC-DIALOG"}, {"entPhysicalSerialNum": "VC-OTHER-2"}
            ),
        )
        view = _device_view()
        view.librenms_id = 6650

        result = view._get_vc_inventory_serials(page)

        assert result[0]["serial"] == "TAG ABC-DIALOG"
        assert result[0]["assigned_member"] is None

    def test_a_masterless_dialog_keeps_a_row_that_only_a_member_rule_admits(self, librenms_server):
        """The page maker strips "TAG-" to a short value, but the member that stores "TAG-AB" keeps it whole."""
        from dcim.models import DeviceType, Manufacturer

        from netbox_librenms_plugin.models import NormalizationRule

        chassis, (page, member) = make_virtual_chassis_members("inventory-admits", count=2)
        chassis.master = None
        chassis.save()
        NormalizationRule.objects.create(
            scope="serial", manufacturer=page.device_type.manufacturer, match_pattern=r"^TAG-(.+)$", replacement=r"\1"
        )
        other = Manufacturer.objects.create(name="Admitting member vendor", slug="admitting-member-vendor")
        member.device_type = DeviceType.objects.create(
            manufacturer=other, model="Admitting member", slug="admitting-member"
        )
        member.serial = "TAG-AB"
        member.save()
        _register_device(
            librenms_server,
            6651,
            page.name,
            inventory=_stack_inventory({"entPhysicalSerialNum": "TAG-AB"}, {"entPhysicalSerialNum": "VC-OTHER-3"}),
        )
        view = _device_view()
        view.librenms_id = 6651

        result = view._get_vc_inventory_serials(page)

        assert [(item["serial"], item["assigned_member"]) for item in result][0] == ("TAG-AB", member)

    def test_a_masterless_junos_stack_keeps_an_fpc_that_only_a_member_rule_admits(self, librenms_server):
        """The page maker strips "TAG-" to a short value, so only the member's rules give the second FPC a serial."""
        from dcim.models import DeviceType, Manufacturer

        from netbox_librenms_plugin.models import NormalizationRule

        chassis, (page, member) = make_virtual_chassis_members("inventory-junos-admits", count=2)
        chassis.master = None
        chassis.save()
        NormalizationRule.objects.create(
            scope="serial", manufacturer=page.device_type.manufacturer, match_pattern=r"^TAG-(.+)$", replacement=r"\1"
        )
        other = Manufacturer.objects.create(name="Junos admitting vendor", slug="junos-admitting-vendor")
        member.device_type = DeviceType.objects.create(
            manufacturer=other, model="Junos admitting member", slug="junos-admitting-member"
        )
        member.serial = "TAG-AB"
        member.save()
        inventory = [
            {**row, "entPhysicalSerialNum": {"12345": "ROOT123", "12350": "TAG-AB"}[row["entPhysicalSerialNum"]]}
            for row in _JUNOS_VC_INVENTORY
            if row["entPhysicalSerialNum"] in ("12345", "12350")
        ]
        _register_device(librenms_server, 6652, page.name, inventory=inventory)
        view = _device_view()
        view.librenms_id = 6652

        result = view._get_vc_inventory_serials(page)

        assert [(item["serial"], item["assigned_member"]) for item in result] == [("ROOT123", None), ("TAG-AB", member)]

    def test_the_serial_rules_load_once_for_the_whole_chassis_loop(self, librenms_server):
        """The view reads its serial rules once, so the chassis loop pays no query per chassis component."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        # Two members of a masterless chassis: each member reads the context of its own type.
        chassis, members = make_virtual_chassis_members("inventory-preload", count=2)
        chassis.master = None
        chassis.save()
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
        # One read of the serial rules; per-call lookups would scale with the five components instead.
        assert len(rule_queries) == 1, f"expected one rule read for the loop, saw {len(rule_queries)} queries"
        # The members come with their types and chassis, so no member reads its own row of either table.
        per_member = [
            q["sql"]
            for q in captured.captured_queries
            if re.search(r'FROM "dcim_(devicetype|virtualchassis)"', q["sql"])
        ]
        assert per_member == []

    @pytest.mark.parametrize(("status", "read_error"), [(404, False), (503, True)])
    def test_inventory_lookup_distinguishes_empty_from_failed(
        self, logged_in_client, librenms_server, status, read_error
    ):
        _vc, (member,) = make_virtual_chassis_members("inventory-failure", count=1)
        seed_mapping(member, SERVER_KEY, own=6642)
        _register_device(librenms_server, 6642, member.name)
        librenms_server.register("/api/v0/inventory/6642/all", {"status": "error"}, status=status)

        response = logged_in_client.get(_sync_url(member))

        assert response.status_code == 200
        assert response.context["found_in_librenms"] is True
        assert response.context["vc_inventory_unavailable"] is read_error
        assert (b"data-vc-inventory-error" in response.content) is read_error
        assert (b"data-vc-serial-unavailable" in response.content) is (not read_error)

    def test_the_dialog_refuses_a_stack_whose_member_rows_repeat_an_index(self, logged_in_client, librenms_server):
        """Import refuses two chassis rows at one ENTITY index, so the page offers no member and no row to post."""
        from netbox_librenms_plugin.import_utils.virtual_chassis import VC_NUMBERING_UNRECOGNIZED
        from netbox_librenms_plugin.tests.view_test_helpers import module_tab_forms

        _vc, (page, _member) = make_virtual_chassis_members("inventory-repeated-index", count=2)
        seed_mapping(page, SERVER_KEY, own=6671)
        inventory = _stack_inventory({"entPhysicalSerialNum": "REPEAT-A"}, {"entPhysicalSerialNum": "REPEAT-B"})
        inventory[2]["entPhysicalIndex"] = inventory[1]["entPhysicalIndex"]
        _register_device(librenms_server, 6671, page.name, inventory=inventory)

        response = logged_in_client.get(_sync_url(page))

        html = response.content.decode()
        assert response.context["vc_inventory_serials"] == []
        assert response.context["vc_inventory_refusal"] == VC_NUMBERING_UNRECOGNIZED
        assert "data-vc-inventory-refusal" in html
        assert [form for form in module_tab_forms(html).forms if "assign-vc-serial" in form["action"]] == []
        assert "librenms_serial_" not in html and "member_id_" not in html

    def test_the_dialog_offers_no_row_for_a_serial_that_is_not_text_or_a_number(self, librenms_server):
        """The dialog posts text, so a JSON `true` would reach Sync All as the serial "True"."""
        _vc, members = make_virtual_chassis_members("inventory-boolean", count=2)
        inventory = _stack_inventory({"entPhysicalSerialNum": True}, {"entPhysicalSerialNum": "VC-REAL-SERIAL"})
        _register_device(librenms_server, 6649, members[0].name, inventory=inventory)
        view = _device_view()
        view.librenms_id = 6649

        result = view._get_vc_inventory_serials(members[0])

        assert [item["librenms_serial"] for item in result] == ["VC-REAL-SERIAL"]

    def test_the_dialog_stores_the_raw_serial_and_shows_the_member_as_assigned(self, logged_in_client, librenms_server):
        """The dialog posts and shows the LibreNMS serial, and finds the member on the next render."""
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
        self._post_vc_serial_form(logged_in_client, html, owner, "S/N MEMBER-RAW", member)

        member.refresh_from_db()
        assert member.serial == "S/N MEMBER-RAW"
        response = logged_in_client.get(_sync_url(owner))
        shown = {item["serial"]: item["assigned_member"] for item in response.context["vc_inventory_serials"]}
        assert shown == {"S/N OWNER-RAW": owner, "S/N MEMBER-RAW": member}
        # The row shows the LibreNMS text and links the member that holds it.
        html = response.content.decode()
        start = html.index("<code>S/N MEMBER-RAW</code>", html.index('id="vc-serials-form"'))
        held_row = html[start : html.index("</tr>", start)]
        assert f'href="{member.get_absolute_url()}"' in held_row
        assert member.name in held_row

    @staticmethod
    def _post_vc_serial_form(client, html, page, serial, member):
        """Post the rendered VC Serials form as a browser does, with *member* selected on the row of *serial*."""
        from netbox_librenms_plugin.tests.view_test_helpers import module_tab_forms

        parsed = module_tab_forms(html)
        (form,) = [form for form in parsed.forms if "assign-vc-serial" in form["action"]]
        # A user submits the form only through an enabled Sync All button.
        assert {"form": form["id"], "enabled": True} in parsed.submit_buttons
        # A browser does not submit a disabled select.
        selects = form["selects"]
        fields = {name: value for name, value in form["fields"].items() if selects.get(name, {}).get("enabled", True)}
        (row,) = (
            name.rsplit("_", 1)[1]
            for name, value in fields.items()
            if name.startswith("librenms_serial_") and value == serial
        )
        # A user can select only an enabled option of an enabled selector.
        assert form["selects"][f"member_id_{row}"]["enabled"] is True
        assert form["selects"][f"member_id_{row}"]["options"].get(str(member.pk)) is True
        fields[f"member_id_{row}"] = str(member.pk)
        assert form["action"] == reverse("plugins:netbox_librenms_plugin:assign_vc_serial", kwargs={"pk": page.pk})
        client.post(form["action"], fields)
        return form["fields"]

    def test_the_dialog_preselects_only_a_member_that_the_user_may_change(self, client, librenms_server):
        """The user may view both members but change only B, so the row of A shows A and selects nobody."""
        from dcim.models import Device

        from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms

        _vc, (holder, page) = make_virtual_chassis_members("inventory-change-scope", count=2)
        holder.serial = "SCOPE-A"
        holder.save()
        seed_mapping(page, SERVER_KEY, own=6653)
        inventory = _stack_inventory({"entPhysicalSerialNum": "SCOPE-A"}, {"entPhysicalSerialNum": "SCOPE-B"})
        _register_device(librenms_server, 6653, page.name, inventory=inventory)
        user = make_user_with_perms("vc-serial-change-b", [("view", Device)])
        client.force_login(grant(user, "change", Device, constraints={"pk": page.pk}))

        response = client.get(_sync_url(page))

        shown = [(item["serial"], item["assigned_member"]) for item in response.context["vc_inventory_serials"]]
        assert shown == [("SCOPE-A", holder), ("SCOPE-B", None)]
        rendered = self._post_vc_serial_form(client, response.content.decode(), page, "SCOPE-B", page)
        page.refresh_from_db()
        holder.refresh_from_db()
        assert (holder.serial, page.serial) == ("SCOPE-A", "SCOPE-B")
        assert rendered["member_id_1"] == ""

    def test_the_dialog_offers_only_the_members_that_the_user_may_change(self, client, librenms_server):
        """The user may change A and only view B, so no row offers B, and the row that B holds still names B."""
        from dcim.models import Device

        from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms, module_tab_forms

        _vc, (page, holder) = make_virtual_chassis_members("inventory-offer-scope", count=2)
        holder.serial = "OFFER-B"
        holder.save()
        seed_mapping(page, SERVER_KEY, own=6665)
        inventory = _stack_inventory({"entPhysicalSerialNum": "OFFER-A"}, {"entPhysicalSerialNum": "OFFER-B"})
        _register_device(librenms_server, 6665, page.name, inventory=inventory)
        user = make_user_with_perms("vc-serial-offer-a", [("view", Device)])
        client.force_login(grant(user, "change", Device, constraints={"pk": page.pk}))

        response = client.get(_sync_url(page))

        html = response.content.decode()
        (form,) = [form for form in module_tab_forms(html).forms if "assign-vc-serial" in form["action"]]
        for row in ("member_id_1", "member_id_2"):
            assert set(form["selects"][row]["options"]) == {"", str(page.pk)}, form["selects"][row]
        start = html.index("<code>OFFER-B</code>", html.index('id="vc-serials-form"'))
        held_row = html[start : html.index("</tr>", start)]
        assert f'href="{holder.get_absolute_url()}"' in held_row
        assert holder.name in held_row

    @pytest.mark.parametrize("may_change_holder", [True, False], ids=["change-only", "neither"])
    def test_the_dialog_names_a_holder_only_when_the_user_may_view_or_change_it(
        self, client, librenms_server, may_change_holder
    ):
        """The user may view only A; a change grant on B lets the dialog name and offer B, without it B stays hidden."""
        from dcim.models import Device

        from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms, module_tab_forms

        _vc, (page, holder) = make_virtual_chassis_members(f"inventory-hidden-holder-{may_change_holder}", count=2)
        holder.serial = "HIDDEN-B"
        holder.save()
        seed_mapping(page, SERVER_KEY, own=6666)
        inventory = _stack_inventory({"entPhysicalSerialNum": "HIDDEN-A"}, {"entPhysicalSerialNum": "HIDDEN-B"})
        _register_device(librenms_server, 6666, page.name, inventory=inventory)
        user = make_user_with_perms("vc-serial-hidden-b", [("view", Device)], constraints={"pk": page.pk})
        change_scope = None if may_change_holder else {"pk": page.pk}
        client.force_login(grant(user, "change", Device, constraints=change_scope))

        response = client.get(_sync_url(page))

        shown = [(item["serial"], item["assigned_member"]) for item in response.context["vc_inventory_serials"]]
        assert shown == [("HIDDEN-A", None), ("HIDDEN-B", holder)]
        html = response.content.decode()
        (form,) = [form for form in module_tab_forms(html).forms if "assign-vc-serial" in form["action"]]
        offered = {"", str(page.pk), str(holder.pk)} if may_change_holder else {"", str(page.pk)}
        for row in ("member_id_1", "member_id_2"):
            assert set(form["selects"][row]["options"]) == offered, form["selects"][row]
        start = html.index("<code>HIDDEN-B</code>", html.index('id="vc-serials-form"'))
        held_row = html[start : html.index("</tr>", start)]
        assert (holder.name in held_row) is may_change_holder
        assert (f'href="{holder.get_absolute_url()}"' in held_row) is may_change_holder
        assert ("Another member" in held_row) is (not may_change_holder)
        # No other row or option of the dialog names a hidden member.
        form_start = html.index('id="vc-serials-form"')
        assert (holder.name in html[form_start : html.index("</form>", form_start)]) is may_change_holder

    def test_a_page_device_outside_the_change_scope_offers_no_assignment(self, client, librenms_server):
        """The writer changes the page device A first, so a user who may change only B gets no selector and no submit."""
        from dcim.models import Device
        from django.utils.html import escape

        from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms, module_tab_forms
        from netbox_librenms_plugin.views.sync.device_fields import VC_SERIALS_PAGE_REFUSAL

        _vc, (page, other) = make_virtual_chassis_members("inventory-page-scope", count=2)
        seed_mapping(page, SERVER_KEY, own=6667)
        inventory = _stack_inventory({"entPhysicalSerialNum": "PAGE-A"}, {"entPhysicalSerialNum": "PAGE-B"})
        _register_device(librenms_server, 6667, page.name, inventory=inventory)
        user = make_user_with_perms("vc-serial-page-a", [("view", Device)])
        client.force_login(grant(user, "change", Device, constraints={"pk": other.pk}))

        response = client.get(_sync_url(page))

        html = response.content.decode()
        (form,) = [form for form in module_tab_forms(html).forms if "assign-vc-serial" in form["action"]]
        assert form["selects"] == {}
        assert (form["fields"]["member_id_1"], form["fields"]["member_id_2"]) == ("", "")
        assert html.count(escape(VC_SERIALS_PAGE_REFUSAL)) == 1
        assert 'type="submit" form="vc-serials-form"' not in html
        # The submit would reach a writer that refuses the page device.
        posted = client.post(form["action"], form["fields"])
        assert posted.status_code == 404

    def test_a_user_without_plugin_write_permission_gets_no_assignment(self, client, librenms_server):
        """The writer checks the plugin write permission first, so a user who may change both members gets no submit."""
        from dcim.models import Device
        from django.utils.html import escape

        from netbox_librenms_plugin.models import LibreNMSSettings
        from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms, module_tab_forms
        from netbox_librenms_plugin.views.sync.device_fields import VC_SERIALS_PAGE_REFUSAL, VC_SERIALS_WRITE_REFUSAL

        _vc, (page, other) = make_virtual_chassis_members("inventory-plugin-write", count=2)
        seed_mapping(page, SERVER_KEY, own=6668)
        inventory = _stack_inventory({"entPhysicalSerialNum": "WRITE-A"}, {"entPhysicalSerialNum": "WRITE-B"})
        _register_device(librenms_server, 6668, page.name, inventory=inventory)
        user = make_user_with_perms("vc-serial-no-write", [("view", Device), ("change", Device)], plugin_write=False)
        client.force_login(grant(user, "view", LibreNMSSettings))

        response = client.get(_sync_url(page))

        html = response.content.decode()
        (form,) = [form for form in module_tab_forms(html).forms if "assign-vc-serial" in form["action"]]
        assert form["selects"] == {}
        assert html.count(escape(VC_SERIALS_WRITE_REFUSAL)) == 1
        assert escape(VC_SERIALS_PAGE_REFUSAL) not in html
        assert 'type="submit" form="vc-serials-form"' not in html
        # The writer refuses the submit that a selector would make.
        posted = client.post(form["action"], {**form["fields"], "member_id_2": str(other.pk)})
        assert posted.status_code == 302
        other.refresh_from_db()
        assert other.serial != "WRITE-B"

    @pytest.mark.parametrize(
        ("reported", "shown"),
        [("C9300\ud800-48P", "C9300\ufffd-48P"), ("Builtin", "Builtin")],
        ids=["unpaired-surrogate", "serial-placeholder-text"],
    )
    def test_the_dialog_renders_the_chassis_model_text(self, logged_in_client, librenms_server, reported, shown):
        """UTF-8 cannot encode an unpaired surrogate, and a model is no serial, so a serial placeholder text stays."""
        _vc, (page, _other) = make_virtual_chassis_members("inventory-model-text", count=2)
        seed_mapping(page, SERVER_KEY, own=6690)
        inventory = _stack_inventory(
            {"entPhysicalModelName": reported, "entPhysicalSerialNum": "SURROGATE-A"},
            {"entPhysicalModelName": "C9300-48P", "entPhysicalSerialNum": "SURROGATE-B"},
        )
        _register_device(librenms_server, 6690, page.name, inventory=inventory)

        response = logged_in_client.get(_sync_url(page))

        assert response.status_code == 200
        html = response.content.decode()
        start = html.index('id="vc-serials-form"')
        form = html[start : html.index("</form>", start)]
        assert f'<td class="text-break">{shown}</td>' in form
        assert "SURROGATE-A" in form

    def test_two_rows_that_match_one_holder_select_no_member(self, logged_in_client, librenms_server):
        """Two rows report the serial of A, so neither row selects A and the post of a third row succeeds."""
        _vc, (holder, other) = make_virtual_chassis_members("inventory-shared-holder", count=2)
        holder.serial = "SHARED-A"
        holder.save()
        seed_mapping(holder, SERVER_KEY, own=6654)
        inventory = _stack_inventory(
            {"entPhysicalSerialNum": "SHARED-A"},
            {"entPhysicalSerialNum": "SHARED-A"},
            {"entPhysicalSerialNum": "SHARED-B"},
        )
        _register_device(librenms_server, 6654, holder.name, inventory=inventory)

        response = logged_in_client.get(_sync_url(holder))

        items = response.context["vc_inventory_serials"]
        assert [(item["serial"], item["assigned_member"]) for item in items] == [
            ("SHARED-A", holder),
            ("SHARED-A", holder),
            ("SHARED-B", None),
        ]
        rendered = self._post_vc_serial_form(logged_in_client, response.content.decode(), holder, "SHARED-B", other)
        other.refresh_from_db()
        assert other.serial == "SHARED-B"
        assert (rendered["member_id_1"], rendered["member_id_2"]) == ("", "")
        assert [bool(item.get("shared_holder")) for item in items] == [True, True, False]

    def test_a_holder_row_with_an_overlength_librenms_serial_selects_no_member(self, logged_in_client, librenms_server):
        """The rules match the 52-character text to the stored serial of A, but the field holds 50 characters."""
        from netbox_librenms_plugin.models import NormalizationRule

        NormalizationRule.objects.get_or_create(
            scope="serial", match_pattern=r"^S/N\s+(.+)$", manufacturer=None, defaults={"replacement": r"\1"}
        )
        _vc, (holder, other) = make_virtual_chassis_members("inventory-overlength-holder", count=2)
        holder.serial = "L" * 48
        holder.save()
        seed_mapping(holder, SERVER_KEY, own=6656)
        inventory = _stack_inventory({"entPhysicalSerialNum": f"S/N {'L' * 48}"}, {"entPhysicalSerialNum": "LONG-B"})
        _register_device(librenms_server, 6656, holder.name, inventory=inventory)

        response = logged_in_client.get(_sync_url(holder))

        items = response.context["vc_inventory_serials"]
        assert [(item["serial"], item["assigned_member"]) for item in items] == [
            (f"S/N {'L' * 48}", holder),
            ("LONG-B", None),
        ]
        rendered = self._post_vc_serial_form(logged_in_client, response.content.decode(), holder, "LONG-B", other)
        other.refresh_from_db()
        holder.refresh_from_db()
        assert (holder.serial, other.serial) == ("L" * 48, "LONG-B")
        assert rendered["member_id_1"] == ""

    @pytest.mark.parametrize(("serial", "fits"), [("N" * 50, True), ("N" * 51, False)])
    def test_a_row_whose_serial_does_not_fit_shows_the_refusal_and_no_member_selector(
        self, logged_in_client, librenms_server, serial, fits
    ):
        """The field holds 50 characters; a selected member for a longer serial rolls back the other rows."""
        from django.utils.html import escape

        from netbox_librenms_plugin.tests.view_test_helpers import module_tab_forms

        _vc, (page, other) = make_virtual_chassis_members(f"inventory-fit-{fits}", count=2)
        device_id = 6663 if fits else 6664
        seed_mapping(page, SERVER_KEY, own=device_id)
        inventory = _stack_inventory({"entPhysicalSerialNum": serial}, {"entPhysicalSerialNum": "FIT-B"})
        _register_device(librenms_server, device_id, page.name, inventory=inventory)

        response = logged_in_client.get(_sync_url(page))

        html = response.content.decode()
        assert f"<code>{serial}</code>" in html
        (form,) = [form for form in module_tab_forms(html).forms if "assign-vc-serial" in form["action"]]
        if fits:
            assert form["selects"]["member_id_1"]["enabled"] is True
            assert form["selects"]["member_id_1"]["options"][str(page.pk)] is True
        else:
            assert "member_id_1" not in form["selects"]
        reason = "The LibreNMS serial has 51 characters; the field holds at most 50."
        assert (escape(reason) in html) is (not fits)
        rendered = self._post_vc_serial_form(logged_in_client, html, page, "FIT-B", other)
        other.refresh_from_db()
        assert (rendered["member_id_1"], other.serial) == ("", "FIT-B")

    def test_a_holder_row_whose_post_rewrites_the_stored_text_selects_no_member(
        self, logged_in_client, librenms_server
    ):
        """The rules match "S/N KEEP-A" to the stored "KEEP-A", so a preselected row would rewrite the serial of A."""
        from netbox_librenms_plugin.models import NormalizationRule

        NormalizationRule.objects.get_or_create(
            scope="serial", match_pattern=r"^S/N\s+(.+)$", manufacturer=None, defaults={"replacement": r"\1"}
        )
        _vc, (holder, other) = make_virtual_chassis_members("inventory-rewrite-holder", count=2)
        holder.serial = "KEEP-A"
        holder.save()
        seed_mapping(holder, SERVER_KEY, own=6657)
        inventory = _stack_inventory({"entPhysicalSerialNum": "S/N KEEP-A"}, {"entPhysicalSerialNum": "KEEP-B"})
        _register_device(librenms_server, 6657, holder.name, inventory=inventory)

        response = logged_in_client.get(_sync_url(holder))

        items = response.context["vc_inventory_serials"]
        assert [(item["serial"], item["assigned_member"]) for item in items] == [
            ("S/N KEEP-A", holder),
            ("KEEP-B", None),
        ]
        rendered = self._post_vc_serial_form(logged_in_client, response.content.decode(), holder, "KEEP-B", other)
        other.refresh_from_db()
        holder.refresh_from_db()
        assert (holder.serial, other.serial) == ("KEEP-A", "KEEP-B")
        assert rendered["member_id_1"] == ""

    def test_a_holder_row_that_posts_no_change_selects_the_holder(self, logged_in_client, librenms_server):
        """A holder that stores the LibreNMS text already is preselected, and posting the form keeps it."""
        from netbox_librenms_plugin.tests.view_test_helpers import module_tab_forms

        _vc, (holder, other) = make_virtual_chassis_members("inventory-noop-holder", count=2)
        holder.serial = "NOOP-A"
        holder.save()
        seed_mapping(holder, SERVER_KEY, own=6658)
        inventory = _stack_inventory({"entPhysicalSerialNum": "NOOP-A"}, {"entPhysicalSerialNum": "NOOP-B"})
        _register_device(librenms_server, 6658, holder.name, inventory=inventory)

        response = logged_in_client.get(_sync_url(holder))

        html = response.content.decode()
        # A browser submits the holder only from an enabled option.
        (form,) = [form for form in module_tab_forms(html).forms if "assign-vc-serial" in form["action"]]
        assert form["selects"]["member_id_1"]["options"][str(holder.pk)] is True
        rendered = self._post_vc_serial_form(logged_in_client, html, holder, "NOOP-B", other)
        other.refresh_from_db()
        holder.refresh_from_db()
        assert (holder.serial, other.serial) == ("NOOP-A", "NOOP-B")
        assert rendered["member_id_1"] == str(holder.pk)

    @pytest.mark.parametrize(
        ("options", "submitted"),
        [
            ('<option value="a" selected disabled>A</option><option value="b">B</option>', None),
            ('<option value="a" disabled>A</option><option value="b">B</option>', "b"),
            ('<option value="a" selected>A</option><option value="b" selected>B</option>', "b"),
            ('<option value="a" disabled>A</option>', None),
            ('<optgroup label="G" disabled><option value="a">A</option></optgroup><option value="b">B</option>', "b"),
            ('<optgroup label="G" disabled><option value="a" selected>A</option></optgroup>', None),
            ('<optgroup label="G"><option value="a">A</option></optgroup><option value="b">B</option>', "a"),
        ],
        ids=[
            "selected-disabled",
            "first-enabled",
            "last-selected",
            "all-disabled",
            "disabled-group",
            "selected-in-disabled-group",
            "enabled-group",
        ],
    )
    def test_the_form_parser_submits_a_select_the_way_a_browser_does(self, options, submitted):
        """A browser never submits a disabled option; without a selected option it takes the first enabled one."""
        from netbox_librenms_plugin.tests.view_test_helpers import module_tab_forms

        (form,) = module_tab_forms(f'<form action="/x/"><select name="member">{options}</select></form>').forms

        assert form["fields"].get("member") == submitted

    def test_the_form_parser_submits_no_field_of_a_disabled_select(self):
        """A browser omits a disabled select, also when it holds an enabled, selected option."""
        from netbox_librenms_plugin.tests.view_test_helpers import module_tab_forms

        options = '<option value="42" selected>A</option><option value="43">B</option>'
        (form,) = module_tab_forms(f'<form action="/x/"><select name="member" disabled>{options}</select></form>').forms

        assert form["fields"] == {}

    def test_the_dialog_names_and_offers_only_the_members_the_viewer_may_view(self, client, librenms_server):
        """A hidden member holds a reported serial: the dialog shows the row, but no name, link or choice of it."""
        from dcim.models import Device

        from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms

        _vc, (page, visible, hidden) = make_virtual_chassis_members("inventory-scope", count=3)
        hidden.serial = "VC-HIDDEN-SERIAL"
        hidden.save()
        seed_mapping(page, SERVER_KEY, own=6653)
        inventory = _stack_inventory(
            {"entPhysicalSerialNum": "VC-PAGE-SERIAL"}, {"entPhysicalSerialNum": "VC-HIDDEN-SERIAL"}
        )
        _register_device(librenms_server, 6653, page.name, inventory=inventory)
        user = make_user_with_perms("inventory-scope-viewer", [])
        user = grant(user, "view", Device, constraints={"pk__in": [page.pk, visible.pk]})
        # The dialog offers a member only to a user who may change the page device; a change grant also shows a member.
        client.force_login(grant(user, "change", Device, constraints={"pk__in": [page.pk, visible.pk]}))

        response = client.get(_sync_url(page))

        html = response.content.decode()
        start = html.index('id="vc-serials-form"')
        form = html[start : html.index("</form>", start)]
        assert "VC-HIDDEN-SERIAL" in form
        assert hidden.name not in form
        assert hidden.get_absolute_url() not in form
        assert f'value="{hidden.pk}"' not in form
        assert f'value="{visible.pk}"' in form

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
@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        ("-{serial}", None),
        ("-M{position}-{serial[0]}", None),
        ("-M{position}-{position:{serial[0]}>3}", None),
        ("-M{position}", "stack-M2"),
        ("-M{position}-{{serial}}", "stack-M2-{serial}"),
    ],
)
def test_vc_name_sync_uses_the_serial_rule_only_for_serial_suffixes(
    logged_in_client, librenms_server, pattern, expected
):
    from netbox_librenms_plugin.models import LibreNMSSettings, NormalizationRule, RuleConfigurationError

    chassis, (master, member) = make_virtual_chassis_members("rename-rule")
    chassis.master = master
    chassis.save(update_fields=["master"])
    member.name = "stack-ABC123"
    member.serial = "ABC123"
    member.save(update_fields=["name", "serial"])
    seed_mapping(member, SERVER_KEY, own=6650)
    settings_row = LibreNMSSettings.objects.first() or LibreNMSSettings()
    settings_row.vc_member_name_pattern = pattern
    settings_row.save()
    rule = NormalizationRule.objects.create(
        scope="serial", match_pattern=r"^TAG (.+)$", replacement=r"\1", manufacturer=master.device_type.manufacturer
    )
    NormalizationRule.objects.filter(pk=rule.pk).update(match_pattern="(")
    _register_device(librenms_server, 6650, "stack")
    action_url = reverse("plugins:netbox_librenms_plugin:update_device_name", args=[member.pk])

    response = logged_in_client.get(_sync_url(member), {"server_key": SERVER_KEY})
    assert response.status_code == 200
    assert (f'action="{action_url}"' in response.content.decode()) is (expected is not None)
    assert response.context["resolved_name"] == expected
    # A serial suffix reads the broken rule, so the name row names it to a viewer of the rule.
    rule_error = RuleConfigurationError(NormalizationRule.objects.get(pk=rule.pk), "match_pattern").public_message
    assert response.context["name_refusal"] == ("" if expected else rule_error)

    response = logged_in_client.post(action_url, {"server_key": SERVER_KEY})
    assert response.status_code == 302
    member.refresh_from_db()
    assert member.name == (expected or "stack-ABC123")


@pytest.mark.django_db
@pytest.mark.parametrize(("serial", "expected"), [("12", None), ("ABC123", "stack-ABC123")], ids=["short", "identity"])
def test_import_details_show_why_a_linked_member_gets_no_name(logged_in_client, librenms_server, serial, expected):
    """The import details of a linked member with serial 12 show the refusal that the Sync page shows."""
    from netbox_librenms_plugin.models import LibreNMSSettings

    chassis, (master, member) = make_virtual_chassis_members(f"import-no-token-{serial}")
    chassis.master = master
    chassis.save(update_fields=["master"])
    member.name = "member-<old>-name"
    member.serial = serial
    member.save(update_fields=["name", "serial"])
    seed_mapping(member, SERVER_KEY, own=6653)
    settings_row = LibreNMSSettings.objects.first() or LibreNMSSettings()
    settings_row.vc_member_name_pattern = "-{serial}"
    settings_row.save()
    _register_device(librenms_server, 6653, "stack")
    librenms_server.register("/api/v0/resources/locations", {"status": "ok", "locations": []})

    response = logged_in_client.get(
        reverse("plugins:netbox_librenms_plugin:device_validation_details", kwargs={"device_id": 6653}),
        {"server_key": SERVER_KEY},
    )

    assert response.status_code == 200
    content = response.content.decode()
    refusals = re.findall(r"<span[^>]*data-member-name-refusal[^>]*>(.*?)</span>", content, flags=re.S)
    assert len(refusals) == int(expected is None)
    assert ('value="sync_name"' in content) is (expected is not None)
    for refusal in refusals:
        assert f"&#x27;{serial}&#x27;" in refusal


@pytest.mark.django_db
@pytest.mark.parametrize(("serial", "expected"), [("12", None), ("ABC123", "stack-ABC123")], ids=["short", "identity"])
def test_vc_name_sync_offers_no_name_for_a_member_serial_without_an_identity(
    logged_in_client, librenms_server, serial, expected
):
    """A ``{serial}`` pattern gives a member with serial 12 no name, so the page shows why and the POST renames nothing."""
    from django.contrib.messages import get_messages

    from netbox_librenms_plugin.models import LibreNMSSettings
    from netbox_librenms_plugin.import_utils.virtual_chassis import MEMBER_NAME_RULES_UNAVAILABLE

    chassis, (master, member) = make_virtual_chassis_members(f"rename-no-token-{serial}")
    chassis.master = master
    chassis.save(update_fields=["master"])
    member.name = "member-old-name"
    member.serial = serial
    member.save(update_fields=["name", "serial"])
    seed_mapping(member, SERVER_KEY, own=6652)
    settings_row = LibreNMSSettings.objects.first() or LibreNMSSettings()
    settings_row.vc_member_name_pattern = "-{serial}"
    settings_row.save()
    _register_device(librenms_server, 6652, "stack")
    action_url = reverse("plugins:netbox_librenms_plugin:update_device_name", args=[member.pk])

    response = logged_in_client.get(_sync_url(member), {"server_key": SERVER_KEY})
    assert response.status_code == 200
    content = response.content.decode()
    assert (f'action="{action_url}"' in content) is (expected is not None)
    assert ("data-name-refusal" in content) is (expected is None)
    assert response.context["resolved_name"] == expected

    response = logged_in_client.post(action_url, {"server_key": SERVER_KEY})
    assert response.status_code == 302
    member.refresh_from_db()
    assert member.name == (expected or "member-old-name")
    warnings = [str(message) for message in get_messages(response.wsgi_request) if message.level_tag == "warning"]
    assert bool(warnings) is (expected is None)
    assert MEMBER_NAME_RULES_UNAVAILABLE not in warnings


@pytest.mark.django_db
def test_vc_name_sync_reads_the_member_name_pattern_once(logged_in_client, librenms_server, monkeypatch):
    """A second read of the pattern that falls back to the position pattern must not turn a refusal into a write."""
    from netbox_librenms_plugin.import_utils import virtual_chassis as vc_module
    from netbox_librenms_plugin.models import LibreNMSSettings

    chassis, (master, member) = make_virtual_chassis_members("rename-pattern-once")
    chassis.master = master
    chassis.save(update_fields=["master"])
    member.name = "member-old-name"
    member.serial = "12"
    member.save(update_fields=["name", "serial"])
    seed_mapping(member, SERVER_KEY, own=6658)
    LibreNMSSettings.objects.update_or_create(pk=1, defaults={"vc_member_name_pattern": "-{serial}"})
    _register_device(librenms_server, 6658, "stack")
    read_pattern = vc_module._load_vc_member_name_pattern
    reads = []

    def first_read_then_fallback():
        # The settings read fails after the first time, and the loader falls back to its position pattern.
        reads.append(1)
        return read_pattern() if len(reads) == 1 else "-M{position}"

    monkeypatch.setattr(vc_module, "_load_vc_member_name_pattern", first_read_then_fallback)

    response = logged_in_client.post(
        reverse("plugins:netbox_librenms_plugin:update_device_name", args=[member.pk]), {"server_key": SERVER_KEY}
    )

    assert response.status_code == 302
    member.refresh_from_db()
    assert member.name == "member-old-name"


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("pattern", "member_name", "expected"),
    [("-{serial}", "stack-ABC123", None), ("-{serial}", None, None), ("-M{position}", "stack-ABC123", "stack-M2")],
)
def test_import_name_sync_uses_the_same_vc_name_as_the_dialog(
    logged_in_client, librenms_server, pattern, member_name, expected
):
    from dcim.models import VirtualChassis

    from netbox_librenms_plugin.models import LibreNMSSettings

    chassis, (_first, member) = make_virtual_chassis_members("import-rename-rule")
    outside_master = make_device("import-rename-outside-master")
    VirtualChassis.objects.filter(pk=chassis.pk).update(master=outside_master)
    member.name = member_name
    member.serial = "ABC123"
    member.save(update_fields=["name", "serial"])
    seed_mapping(member, SERVER_KEY, own=6651)
    settings_row = LibreNMSSettings.objects.first() or LibreNMSSettings()
    settings_row.vc_member_name_pattern = pattern
    settings_row.save()
    _register_device(librenms_server, 6651, "stack")
    validation_url = reverse("plugins:netbox_librenms_plugin:device_validation_details", args=[6651])
    action_url = reverse("plugins:netbox_librenms_plugin:device_conflict_action", args=[6651])

    response = logged_in_client.get(validation_url, {"server_key": SERVER_KEY})
    assert response.status_code == 200
    assert response.context["validation"]["existing_device"] == member
    assert response.context["validation"]["name_matches"] is False
    assert (b'name="action" value="sync_name"' in response.content) is (expected is not None)
    assert response.context["validation"]["suggested_name"] == expected

    data = {"server_key": SERVER_KEY, "action": "sync_name", "existing_device_id": member.pk}
    logged_in_client.post(action_url, with_shown(logged_in_client, 6651, data))
    member.refresh_from_db()
    assert member.name == (expected or member_name)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("stored", "reported", "offered"),
    [("ABC123", "S/N ABC123", True), ("S/N ABC123", "S/N ABC123", False), ("OLD123", "12", False)],
    ids=["other-stored-form", "exact-stored-form", "no-identity"],
)
def test_the_import_dialog_offers_a_serial_sync_for_another_stored_form(
    logged_in_client, librenms_server, stored, reported, offered
):
    """A stored serial that names the LibreNMS hardware in another form is healed by the sync, as on the sync page."""
    from netbox_librenms_plugin.models import NormalizationRule

    device = make_device(f"import-stored-form-{offered}-{len(stored)}", serial=stored)
    NormalizationRule.objects.create(
        scope="serial", match_pattern=r"^S/N\s+(.+)$", replacement=r"\1", manufacturer=device.device_type.manufacturer
    )
    seed_mapping(device, SERVER_KEY, own=6653)
    _register_device(librenms_server, 6653, device.name, serial=reported)
    params = {"server_key": SERVER_KEY}

    response = logged_in_client.get(
        reverse("plugins:netbox_librenms_plugin:device_validation_details", args=[6653]), params
    )

    assert response.status_code == 200
    assert response.context["validation"]["existing_device"] == device
    assert (b'name="action" value="sync_serial"' in response.content) is offered
    if offered:
        logged_in_client.post(
            reverse("plugins:netbox_librenms_plugin:device_conflict_action", args=[6653]),
            with_shown(logged_in_client, 6653, {**params, "action": "sync_serial", "existing_device_id": device.pk}),
        )
        device.refresh_from_db()
        assert device.serial == reported


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("pattern", "expected"), [("-{serial}", "stack-OLD123"), ("-M{position}-{position:{serial[0]}>3}", "stack-M2-OO2")]
)
def test_vc_name_sync_keeps_both_pages_in_agreement_when_the_reported_serial_changes(
    logged_in_client, librenms_server, pattern, expected
):
    from dcim.models import Device

    from netbox_librenms_plugin.models import LibreNMSSettings

    chassis, (master, member) = make_virtual_chassis_members("rename-serial-drift")
    chassis.master = master
    chassis.save(update_fields=["master"])
    member.serial = "OLD123"
    member.save(update_fields=["serial"])
    seed_mapping(member, SERVER_KEY, own=6652)
    LibreNMSSettings.objects.update_or_create(pk=1, defaults={"vc_member_name_pattern": pattern})
    _register_device(librenms_server, 6652, "stack", serial="NEW456")
    validation_url = reverse("plugins:netbox_librenms_plugin:device_validation_details", args=[6652])
    import_action_url = reverse("plugins:netbox_librenms_plugin:device_conflict_action", args=[6652])
    sync_action_url = reverse("plugins:netbox_librenms_plugin:update_device_name", args=[member.pk])
    params = {"server_key": SERVER_KEY}

    dialog = logged_in_client.get(validation_url, params)
    sync_page = logged_in_client.get(_sync_url(member), params)
    assert dialog.status_code == sync_page.status_code == 200
    assert dialog.context["validation"]["suggested_name"] == sync_page.context["resolved_name"] == expected

    data = {**params, "action": "sync_name", "existing_device_id": member.pk}
    logged_in_client.post(import_action_url, with_shown(logged_in_client, 6652, data))
    member.refresh_from_db()
    assert (member.name, member.serial) == (expected, "OLD123")

    # The Sync page writes the same name itself, from another name, while LibreNMS still reports NEW456.
    Device.objects.filter(pk=member.pk).update(name="rename-serial-drift-old")
    sync_page = logged_in_client.get(_sync_url(member), params)
    assert f'action="{sync_action_url}"' in sync_page.content.decode()
    assert (
        logged_in_client.post(sync_action_url, _form_data(sync_page.content.decode(), sync_action_url)).status_code
        == 302
    )
    member.refresh_from_db()
    assert (member.name, member.serial) == (expected, "OLD123")
    sync_page = logged_in_client.get(_sync_url(member), params)
    assert f'action="{sync_action_url}"' not in sync_page.content.decode()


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


def _offered(content, name, device):
    return f'action="{reverse(f"plugins:netbox_librenms_plugin:{name}", args=[device.pk])}"' in content


@pytest.mark.django_db
def test_the_name_row_shows_the_writer_refusal_when_librenms_reports_no_name(logged_in_client, librenms_server):
    """The page offered a rename to the device-<id> fallback name, and the writer refused it."""
    from html import unescape

    from django.contrib.messages import get_messages

    from netbox_librenms_plugin.views.sync.device_fields import _NO_LIBRENMS_NAME

    device = make_device("sync-no-librenms-name", librenms_cf={SERVER_KEY: 6681})
    _register_device(librenms_server, 6681, "", sysName="", hostname="")

    page = logged_in_client.get(_sync_url(device), {"server_key": SERVER_KEY})
    response = logged_in_client.post(
        reverse("plugins:netbox_librenms_plugin:update_device_name", args=[device.pk]), {"server_key": SERVER_KEY}
    )

    content = unescape(page.content.decode())
    assert not _offered(content, "update_device_name", device)
    assert f"data-name-refusal>{_NO_LIBRENMS_NAME}<" in content
    assert [str(message) for message in get_messages(response.wsgi_request)] == [_NO_LIBRENMS_NAME]
    device.refresh_from_db()
    assert device.name == "sync-no-librenms-name"


@pytest.mark.django_db
@pytest.mark.parametrize("grant_set", ["plugin-view-only", "device-view-only"])
def test_the_field_rows_offer_no_sync_to_a_user_whom_the_writers_refuse(client, librenms_server, grant_set):
    """The writers need the plugin write permission and the change permission on the device, so the page does too."""
    from html import unescape

    from dcim.models import Device, DeviceType
    from django.contrib import messages
    from django.contrib.messages import get_messages

    from netbox_librenms_plugin.models import LibreNMSSettings
    from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms
    from netbox_librenms_plugin.views.sync.device_fields import FIELD_CHANGE_REFUSAL, FIELD_WRITE_REFUSAL

    device_id = 6682 + ["plugin-view-only", "device-view-only"].index(grant_set)
    device = make_device(
        f"sync-field-grants-{grant_set}", serial="OLD-GRANT-SERIAL", librenms_cf={SERVER_KEY: device_id}
    )
    # LibreNMS reports another type, so each of the three rows has a write to refuse.
    reported_type = DeviceType.objects.create(
        manufacturer=device.device_type.manufacturer,
        model=f"Field grants {grant_set}",
        slug=f"field-grants-{grant_set}",
    )
    _register_device(
        librenms_server,
        device_id,
        f"sync-field-grants-new-{grant_set}",
        serial="NEW-GRANT-SERIAL",
        hardware=reported_type.model,
    )
    if grant_set == "plugin-view-only":
        user = grant(
            make_user_with_perms(
                f"field-grants-{grant_set}", [("view", Device), ("change", Device)], plugin_write=False
            ),
            "view",
            LibreNMSSettings,
        )
        refusal = FIELD_WRITE_REFUSAL
    else:
        user = make_user_with_perms(f"field-grants-{grant_set}", [("view", Device)])
        refusal = FIELD_CHANGE_REFUSAL
    client.force_login(user)

    page = client.get(_sync_url(device), {"server_key": SERVER_KEY})
    before = (device.name, device.device_type_id, device.serial)
    posts = {
        name: client.post(
            reverse(f"plugins:netbox_librenms_plugin:{name}", args=[device.pk]), {"server_key": SERVER_KEY}
        )
        for name in ("update_device_name", "update_device_type", "update_device_serial")
    }

    assert page.status_code == 200
    content = unescape(page.content.decode())
    for name in ("update_device_name", "update_device_type", "update_device_serial"):
        assert not _offered(content, name, device)
    # The name, device type and serial rows each show the refusal.
    assert content.count(refusal) == 3
    # Each writer refuses on its own with one error message, and no field changes.
    for count, response in enumerate(posts.values(), start=1):
        refusals = [message.level for message in get_messages(response.wsgi_request)]
        assert (response.status_code, refusals) == (302, [messages.ERROR] * count)
    device.refresh_from_db()
    assert (device.name, device.device_type_id, device.serial) == before


@pytest.mark.django_db
@pytest.mark.parametrize("grant_set", ["plugin-view-only", "device-view-only"])
def test_the_field_rows_show_a_match_to_a_user_whom_the_writers_refuse(client, librenms_server, grant_set):
    """A field that matches needs no write, so the permission refusal must not hide the match."""
    from html import unescape

    from dcim.models import Device

    from netbox_librenms_plugin.models import LibreNMSSettings
    from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms
    from netbox_librenms_plugin.views.sync.device_fields import FIELD_CHANGE_REFUSAL, FIELD_WRITE_REFUSAL

    device_id = 6762 + ["plugin-view-only", "device-view-only"].index(grant_set)
    device = make_device(
        f"sync-field-match-{grant_set}", serial="MATCH-GRANT-SERIAL", librenms_cf={SERVER_KEY: device_id}
    )
    _register_device(librenms_server, device_id, device.name, serial="MATCH-GRANT-SERIAL")
    if grant_set == "plugin-view-only":
        user = grant(
            make_user_with_perms(
                f"field-match-{grant_set}", [("view", Device), ("change", Device)], plugin_write=False
            ),
            "view",
            LibreNMSSettings,
        )
    else:
        user = make_user_with_perms(f"field-match-{grant_set}", [("view", Device)])
    client.force_login(user)

    page = client.get(_sync_url(device), {"server_key": SERVER_KEY})

    assert page.status_code == 200
    synced = (page.context["name_synced"], page.context["device_type_synced"], page.context["serial_synced"])
    assert synced == (True, True, True)
    content = unescape(page.content.decode())
    assert FIELD_WRITE_REFUSAL not in content
    assert FIELD_CHANGE_REFUSAL not in content


@pytest.mark.django_db
def test_the_serial_row_shows_the_conflict_that_the_writer_refuses(logged_in_client, librenms_server):
    """Another device holds the LibreNMS serial, so the page shows the writer's conflict in place of the button."""
    from html import unescape

    from django.contrib.messages import get_messages

    device = make_device("sync-serial-conflict", serial="OLD-CONFLICT", librenms_cf={SERVER_KEY: 6684})
    holder = make_device("sync-serial-conflict-holder", serial="HELD-CONFLICT")
    _register_device(librenms_server, 6684, device.name, serial="HELD-CONFLICT")

    page = logged_in_client.get(_sync_url(device), {"server_key": SERVER_KEY})
    response = logged_in_client.post(
        reverse("plugins:netbox_librenms_plugin:update_device_serial", args=[device.pk]), {"server_key": SERVER_KEY}
    )

    conflict = f"Serial conflict: 'HELD-CONFLICT' is already assigned to device '{holder.name}' (ID: {holder.pk})"
    content = unescape(page.content.decode())
    assert not _offered(content, "update_device_serial", device)
    assert f"data-serial-refusal>{conflict}<" in content
    assert [str(message) for message in get_messages(response.wsgi_request)] == [conflict]
    device.refresh_from_db()
    assert device.serial == "OLD-CONFLICT"


@pytest.mark.django_db
def test_the_device_type_row_shows_the_retype_refusal_of_the_writer(logged_in_client, librenms_server):
    """Under the new type's rules another device holds the serial, so the page offers no type sync."""
    from html import unescape

    from dcim.models import Device, DeviceType, Manufacturer
    from django.contrib.messages import get_messages

    from netbox_librenms_plugin.models import NormalizationRule
    from netbox_librenms_plugin.serial_identity import RETYPE_HELD

    device = make_device("sync-retype-target", serial="XABC", librenms_cf={SERVER_KEY: 6685})
    NormalizationRule.objects.create(
        scope="serial", match_pattern=r"^X(AB)C$", replacement=r"\1", manufacturer=device.device_type.manufacturer
    )
    new_type = DeviceType.objects.create(
        manufacturer=Manufacturer.objects.create(name="Sync retype maker", slug="sync-retype-maker"),
        model="Sync retype model",
        slug="sync-retype-model",
        part_number="SYNC-RETYPE-HW",
    )
    holder = make_device("sync-retype-holder", serial="XABC")
    Device.objects.filter(pk=holder.pk).update(device_type=new_type)
    old_type_id = device.device_type_id
    _register_device(librenms_server, 6685, device.name, serial="XABC", hardware=new_type.part_number)

    page = logged_in_client.get(_sync_url(device), {"server_key": SERVER_KEY})
    response = logged_in_client.post(
        reverse("plugins:netbox_librenms_plugin:update_device_type", args=[device.pk]), {"server_key": SERVER_KEY}
    )

    content = unescape(page.content.decode())
    assert not _offered(content, "update_device_type", device)
    assert f"data-device-type-refusal>{RETYPE_HELD}<" in content
    assert [str(message) for message in get_messages(response.wsgi_request)] == [RETYPE_HELD]
    assert Device.objects.get(pk=device.pk).device_type_id == old_type_id


@pytest.mark.django_db
@pytest.mark.parametrize("may_view_rule", [True, False], ids=["rule-viewer", "other-rule-viewer"])
def test_the_device_type_row_names_the_broken_serial_rule_that_the_writer_stops_on(
    client, librenms_server, may_view_rule
):
    """The new type's rule does not conform, so the page and the writer refuse; only a viewer of that rule sees it."""
    from html import unescape

    from dcim.models import Device, DeviceType, Manufacturer
    from django.contrib.messages import get_messages

    from netbox_librenms_plugin.models import HIDDEN_RULE_ERROR_MESSAGE, NormalizationRule
    from netbox_librenms_plugin.serial_identity import RETYPE_HELD
    from netbox_librenms_plugin.tests.test_coverage_device_operations import _broken_serial_rule
    from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms

    device = make_device("sync-retype-broken-rule", serial="RETYPE-BROKEN-SN", librenms_cf={SERVER_KEY: 6688})
    new_type = DeviceType.objects.create(
        manufacturer=Manufacturer.objects.create(name="Sync retype broken maker", slug="sync-retype-broken-maker"),
        model="Sync retype broken model",
        slug="sync-retype-broken-model",
        part_number="SYNC-RETYPE-BROKEN-HW",
    )
    rule = _broken_serial_rule("sync-retype", manufacturer=new_type.manufacturer)
    old_type_id = device.device_type_id
    _register_device(librenms_server, 6688, device.name, serial="RETYPE-BROKEN-SN", hardware=new_type.part_number)
    other_rule = NormalizationRule.objects.create(
        scope="serial",
        manufacturer=Manufacturer.objects.create(name="Sync retype other maker", slug="sync-retype-other-maker"),
        match_pattern=r"^(.+)-OTHER$",
        replacement=r"\1",
    )
    user = make_user_with_perms(
        f"sync-retype-{'rule' if may_view_rule else 'other-rule'}-viewer",
        [("view", Device), ("change", Device), ("view", DeviceType)],
    )
    # Both users hold a rule view grant; only the object constraint differs.
    client.force_login(
        grant(user, "view", NormalizationRule, constraints={"pk": (rule if may_view_rule else other_rule).pk})
    )

    page = client.get(_sync_url(device), {"server_key": SERVER_KEY})
    response = client.post(
        reverse("plugins:netbox_librenms_plugin:update_device_type", args=[device.pk]), {"server_key": SERVER_KEY}
    )

    content = unescape(page.content.decode())
    refusal = re.search(r"data-device-type-refusal>(.*?)<", content).group(1)
    assert refusal != RETYPE_HELD
    if may_view_rule:
        assert f"(ID {rule.pk})" in refusal
    else:
        assert refusal == HIDDEN_RULE_ERROR_MESSAGE
        assert f"(ID {rule.pk})" not in content
        assert str(rule) not in content
    assert not _offered(content, "update_device_type", device)
    assert [str(message) for message in get_messages(response.wsgi_request)] == [refusal]
    assert Device.objects.get(pk=device.pk).device_type_id == old_type_id


@pytest.mark.django_db
def test_a_type_change_of_a_device_without_a_serial_reads_no_serial_rule(logged_in_client, librenms_server):
    """The new type's rule does not conform, but no serial needs a key, so the page offers the change and it saves."""
    from dcim.models import Device, DeviceType, Manufacturer

    from netbox_librenms_plugin.tests.test_coverage_device_operations import _broken_serial_rule

    device = make_device("sync-retype-no-serial", serial="", librenms_cf={SERVER_KEY: 6740})
    new_type = DeviceType.objects.create(
        manufacturer=Manufacturer.objects.create(name="Sync retype blank maker", slug="sync-retype-blank-maker"),
        model="Sync retype blank model",
        slug="sync-retype-blank-model",
        part_number="SYNC-RETYPE-BLANK-HW",
    )
    _broken_serial_rule("sync-retype-blank", manufacturer=new_type.manufacturer)
    _register_device(librenms_server, 6740, device.name, serial="", hardware=new_type.part_number)

    page = logged_in_client.get(_sync_url(device), {"server_key": SERVER_KEY})
    logged_in_client.post(
        reverse("plugins:netbox_librenms_plugin:update_device_type", args=[device.pk]), {"server_key": SERVER_KEY}
    )

    assert page.context["device_type_refusal"] == ""
    assert _offered(page.content.decode(), "update_device_type", device)
    assert Device.objects.get(pk=device.pk).device_type_id == new_type.pk


@pytest.mark.django_db
@pytest.mark.parametrize(("new_maker_rule", "saved"), [(False, True), (True, False)], ids=["same-rules", "new-rule"])
def test_a_type_change_keeps_a_serial_that_two_devices_share_when_the_rules_stay(
    logged_in_client, librenms_server, new_maker_rule, saved
):
    """Two devices store "ABC123"; a type with the same rules gives it no new holder, a type with a new rule does."""
    from dcim.models import Device, DeviceType, Manufacturer

    from netbox_librenms_plugin.models import NormalizationRule
    from netbox_librenms_plugin.serial_identity import RETYPE_HELD

    device = make_device(f"sync-retype-shared-{saved}", serial="ABC123", librenms_cf={SERVER_KEY: 6741})
    make_device(f"sync-retype-shared-peer-{saved}", serial="ABC123")
    new_maker = Manufacturer.objects.create(name=f"Sync retype shared {saved}", slug=f"sync-retype-shared-{saved}")
    if new_maker_rule:
        NormalizationRule.objects.create(
            scope="serial", match_pattern=r"^ABC(\d+)$", replacement=r"\1", manufacturer=new_maker
        )
    new_type = DeviceType.objects.create(
        manufacturer=new_maker, model="Sync retype shared model", slug="sync-retype-shared", part_number="SHARED-HW"
    )
    old_type_id = device.device_type_id
    _register_device(librenms_server, 6741, device.name, serial="ABC123", hardware=new_type.part_number)

    page = logged_in_client.get(_sync_url(device), {"server_key": SERVER_KEY})
    logged_in_client.post(
        reverse("plugins:netbox_librenms_plugin:update_device_type", args=[device.pk]), {"server_key": SERVER_KEY}
    )

    assert page.context["device_type_refusal"] == ("" if saved else RETYPE_HELD)
    assert _offered(page.content.decode(), "update_device_type", device) is saved
    assert Device.objects.get(pk=device.pk).device_type_id == (new_type.pk if saved else old_type_id)


@pytest.mark.django_db
def test_a_broken_serial_rule_of_another_manufacturer_refuses_only_the_serial_row(logged_in_client, librenms_server):
    """The holder lookup reads every manufacturer's rules; the page stays up and names the rule in the serial row."""
    from html import unescape

    from django.contrib.messages import get_messages

    from netbox_librenms_plugin.tests.test_coverage_device_operations import _broken_serial_rule

    device = make_device("sync-broken-rule", serial="OLD-BROKEN-RULE", librenms_cf={SERVER_KEY: 6686})
    _register_device(librenms_server, 6686, device.name, serial="NEW-BROKEN-RULE")
    rule = _broken_serial_rule("sync-page")

    page = logged_in_client.get(_sync_url(device), {"server_key": SERVER_KEY})
    response = logged_in_client.post(
        reverse("plugins:netbox_librenms_plugin:update_device_serial", args=[device.pk]), {"server_key": SERVER_KEY}
    )

    assert page.status_code == 200
    content = unescape(page.content.decode())
    refusal = re.search(r"data-serial-refusal>(.*?)<", content).group(1)
    assert f"(ID {rule.pk})" in refusal
    assert not _offered(content, "update_device_serial", device)
    # The other rows still decide, as the writers of the other fields read no serial rule.
    assert page.context["name_synced"] is True
    assert [str(message) for message in get_messages(response.wsgi_request)] == [refusal]
    device.refresh_from_db()
    assert device.serial == "OLD-BROKEN-RULE"


def _form_data(content, action):
    """Return the hidden inputs of the form that posts to *action*, as the browser submits them."""
    from html import unescape

    form = re.search(rf'<form[^>]*action="{re.escape(action)}".*?</form>', content, flags=re.S).group(0)
    return {
        unescape(name): unescape(value)
        for name, value in re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', form)
    }


@pytest.mark.django_db
def test_the_rename_form_posts_the_naming_options_of_its_preview(logged_in_client, librenms_server):
    """The page previews the short hostname under use_sysname=false and strip_domain=true; its form writes that name."""
    device = make_device("rename-preview-old", librenms_cf={SERVER_KEY: 6693})
    _register_device(
        librenms_server, 6693, "unused", hostname="host-name-preview.example.net", sysName="sys-name-preview"
    )
    action = reverse("plugins:netbox_librenms_plugin:update_device_name", args=[device.pk])

    # Both options differ from their defaults, so a form that drops either one writes another name.
    page = logged_in_client.get(
        _sync_url(device), {"server_key": SERVER_KEY, "use_sysname": "false", "strip_domain": "true"}
    )
    response = logged_in_client.post(action, _form_data(page.content.decode(), action), follow=True)

    assert page.context["resolved_name"] == "host-name-preview"
    assert response.redirect_chain[-1][1] == 302
    device.refresh_from_db()
    assert device.name == "host-name-preview"
    # The page after the rename names the device as the form did, so it offers no rename back to the sysName.
    assert (response.context["resolved_name"], response.context["name_synced"]) == ("host-name-preview", True)


@pytest.mark.django_db
def test_the_rename_of_a_chassis_member_with_a_legacy_id_refuses_when_a_sibling_is_the_sync_member(
    logged_in_client, librenms_server
):
    """A legacy ID on the member does not shadow the scoped ID of its sibling, so the member is not the sync member."""
    from django.contrib.messages import get_messages

    from netbox_librenms_plugin.views.sync.device_fields import CHASSIS_MEMBER_FIELDS_REFUSAL

    _chassis, (master, member) = make_virtual_chassis_members("rename-lookup")
    seed_stored_mapping(member, 6691, save=True)
    seed_mapping(master, SERVER_KEY, own=6692)
    _register_device(librenms_server, 6691, "legacy-lookup-name")
    _register_device(librenms_server, 6692, "scoped-lookup-name")

    page = logged_in_client.get(_sync_url(member), {"server_key": SERVER_KEY})
    response = logged_in_client.post(
        reverse("plugins:netbox_librenms_plugin:update_device_name", args=[member.pk]), {"server_key": SERVER_KEY}
    )

    assert page.context["viewable_sync_device"] == master
    # The member's own recorded mapping hides the chassis banner, so the page shows the reason itself.
    assert CHASSIS_MEMBER_FIELDS_REFUSAL in page.content.decode()
    assert [str(message) for message in get_messages(response.wsgi_request)] == [CHASSIS_MEMBER_FIELDS_REFUSAL]
    member.refresh_from_db()
    assert member.name == "rename-lookup-m2"


@pytest.mark.django_db
def test_the_chassis_member_refusal_and_its_link_read_the_sync_member_once(
    logged_in_client, librenms_server, monkeypatch
):
    """A mapping move after the first read of the sync member keeps the page on that member: data, refusal and link."""
    from django.utils.html import escape

    from netbox_librenms_plugin.views.base import librenms_sync_view
    from netbox_librenms_plugin.views.sync.device_fields import CHASSIS_MEMBER_FIELDS_REFUSAL, field_sync_device

    _chassis, (master, member) = make_virtual_chassis_members("refusal-once")
    seed_mapping(master, SERVER_KEY, own=6754)
    _register_device(librenms_server, 6754, "refusal-once-master-host")
    _register_device(librenms_server, 6753, "refusal-once-member-host")
    moved = []

    def read_then_move_the_mapping(device, server_key):
        found = field_sync_device(device, server_key=server_key)
        if not moved:
            # A fresh read now selects the page member: only it has a scoped ID.
            seed_stored_mapping(master, {}, save=True)
            moved.append(seed_mapping(member, SERVER_KEY, own=6753))
        return found

    monkeypatch.setattr(librenms_sync_view, "field_sync_device", read_then_move_the_mapping)

    page = logged_in_client.get(_sync_url(member), {"server_key": SERVER_KEY})

    assert moved
    assert page.context["librenms_device_details"]["librenms_device_hostname"] == "refusal-once-master-host"
    html = page.content.decode()
    start = html.index("data-chassis-member-refusal")
    refusal = html[start : html.index("</p>", start)]
    assert escape(CHASSIS_MEMBER_FIELDS_REFUSAL) in refusal
    assert f'href="{master.get_absolute_url()}"' in refusal


@pytest.mark.django_db
@pytest.mark.parametrize("may_view_sync_member", [True, False], ids=["viewable", "hidden"])
def test_the_chassis_member_reason_names_the_sync_member_only_to_its_viewer(
    client, librenms_server, may_view_sync_member
):
    """A viewer of the member who may not view the sync member gets the reason without its name and link."""
    from dcim.models import Device

    from netbox_librenms_plugin.tests.view_test_helpers import make_user_with_perms
    from netbox_librenms_plugin.views.sync.device_fields import CHASSIS_MEMBER_FIELDS_REFUSAL

    _chassis, (master, member) = make_virtual_chassis_members(f"reason-scope-{may_view_sync_member}")
    seed_stored_mapping(member, 6694, save=True)
    seed_mapping(master, SERVER_KEY, own=6695)
    _register_device(librenms_server, 6694, "reason-scope-legacy")
    _register_device(librenms_server, 6695, "reason-scope-scoped")
    viewable = [member.pk, master.pk] if may_view_sync_member else [member.pk]
    client.force_login(
        make_user_with_perms(
            f"reason-scope-{may_view_sync_member}", [("view", Device)], constraints={"pk__in": viewable}
        )
    )

    page = client.get(_sync_url(member), {"server_key": SERVER_KEY})

    reason = re.search(r"<p[^>]*data-chassis-member-refusal>(.*?)</p>", page.content.decode(), flags=re.S).group(1)
    assert CHASSIS_MEMBER_FIELDS_REFUSAL in reason
    assert (master.name in reason) is may_view_sync_member
    assert (master.get_absolute_url() in reason) is may_view_sync_member


@pytest.mark.django_db
@pytest.mark.parametrize("writer", ["update_device_name", "update_device_type", "update_device_serial"])
def test_a_field_writer_refuses_a_chassis_member_that_is_not_the_sync_member(logged_in_client, librenms_server, writer):
    """The page shows the field rows only for the sync member, so a POST for its sibling writes nothing."""
    from dcim.models import Device, DeviceType
    from django.contrib.messages import get_messages

    from netbox_librenms_plugin.views.sync.device_fields import CHASSIS_MEMBER_FIELDS_REFUSAL

    _chassis, (master, sibling) = make_virtual_chassis_members(f"b1-{writer}")
    seed_mapping(master, SERVER_KEY, own=6701)
    other_type = DeviceType.objects.create(
        manufacturer=master.device_type.manufacturer, model="B1 other model", slug=f"b1-other-{writer}"
    )
    _register_device(librenms_server, 6701, "b1-chassis", serial="B1-MASTER-NEW", hardware=other_type.model)
    before = Device.objects.filter(pk=sibling.pk).values("name", "serial", "device_type_id", "platform_id").get()

    page = logged_in_client.get(_sync_url(sibling), {"server_key": SERVER_KEY})
    response = logged_in_client.post(
        reverse(f"plugins:netbox_librenms_plugin:{writer}", args=[sibling.pk]), {"server_key": SERVER_KEY}
    )

    assert page.context["chassis_member_refusal"] == CHASSIS_MEMBER_FIELDS_REFUSAL
    assert response.status_code == 302
    assert [str(message) for message in get_messages(response.wsgi_request)] == [CHASSIS_MEMBER_FIELDS_REFUSAL]
    assert (
        Device.objects.filter(pk=sibling.pk).values("name", "serial", "device_type_id", "platform_id").get() == before
    )


def test_the_form_parser_collapses_ascii_whitespace_in_an_option_text_as_a_browser_does():
    """A browser strips and collapses ASCII whitespace in the text of an option without a value attribute."""
    from netbox_librenms_plugin.tests.view_test_helpers import module_tab_forms

    html = (
        '<form action="/assign/"><select name="member_id_1">'
        "<option selected>\n  Member \t  A\n</option><option>Member&nbsp; C</option>"
        '<option value=" Member   B ">B</option></select></form>'
    )

    (form,) = module_tab_forms(html).forms

    assert form["selects"]["member_id_1"]["options"] == {"Member A": True, "Member\xa0 C": True, " Member   B ": True}
    assert form["fields"] == {"member_id_1": "Member A"}


@pytest.mark.parametrize("select_disabled", [False, True], ids=["enabled-select", "disabled-select"])
def test_the_form_parser_keys_each_option_by_the_value_that_the_form_submits(select_disabled):
    """An option without a value attribute submits its text, so its enabled state is keyed by that text."""
    from netbox_librenms_plugin.tests.view_test_helpers import module_tab_forms

    html = (
        f'<form action="/assign/"><select name="member_id_1"{" disabled" if select_disabled else ""}>'
        '<option>Member A</option><option value="7" disabled>Member B</option></select></form>'
    )

    (form,) = module_tab_forms(html).forms

    assert form["selects"]["member_id_1"] == {
        "enabled": not select_disabled,
        "options": {"Member A": True, "7": False},
    }
    assert form["fields"] == ({} if select_disabled else {"member_id_1": "Member A"})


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
        # A mapping for a server that is gone renders its row with a Remove form for the owner.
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
    # Each place that names the sync member does so on its own, not only the member refusal line.
    (banner,) = re.findall(r"<div [^>]*data-vc-sync-banner>(.*?)</div>\s*</div>", content, flags=re.S)
    assert (sync_member.get_absolute_url() in banner) is shown
    assert (sync_member.name in banner) is shown
    if sync_member_state == "mapped":
        # The Remove form carries the pk of the owner, so it shows only to a viewer who may change the owner.
        remove_url = reverse("plugins:netbox_librenms_plugin:remove_server_mapping", args=[sync_member.pk])
        assert (remove_url in content) is (grant_on_sync_member == "change")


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
    assert page.context["mapping_owner_pk"] == owner.pk
    assert page.context["can_manage_server_preference"] is True
    assert f'action="{reverse(preference_url, args=[owner.pk])}"' in content
    assert reverse(preference_url, args=[hidden_member.pk]) not in content


@pytest.mark.django_db
def test_the_remove_form_posts_only_to_the_owner_of_the_mapping_table(logged_in_client, librenms_server):
    """Each member page posts Remove of a stale mapping to the owner of the mapping table."""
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
    assert f'action="{reverse(remove_url, args=[owner.pk])}"' in lookup_page
