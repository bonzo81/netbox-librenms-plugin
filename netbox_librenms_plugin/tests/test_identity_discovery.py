"""
Discovery binds a LibreNMS row to a NetBox object only when the row can be that object.

Each test goes through a real view, the database and the LibreNMS stub.
"""

import json
import re

import pytest
from dcim.models import ConsoleServerPort, Device, Interface
from django.contrib.messages import get_messages
from django.core.cache import cache
from django.urls import reverse
from virtualization.models import VirtualMachine

from netbox_librenms_plugin.librenms_api import librenms_id_cache_key
from netbox_librenms_plugin.sync_cache import TAB_SPECS, sync_snapshot_key
from netbox_librenms_plugin.tests.conftest import (
    bind_librenms_server,
    ip_on,
    make_device,
    make_interface,
    make_superuser,
    make_virtual_chassis_members,
    make_vm,
)
from netbox_librenms_plugin.tests.mapping_fixtures import seed_stored_mapping, stored_mapping_for_test
from netbox_librenms_plugin.tests.view_test_helpers import make_user_with_perms
from netbox_librenms_plugin.views.mixins import NOT_LINKED_MESSAGE

SERVER = "default"
FOUND_ID = 5501
ADDRESS = "198.51.100.55"


@pytest.fixture
def stub(settings, librenms_server):
    """Bind the plugin to the LibreNMS stub."""
    bind_librenms_server(settings, librenms_server, server_key=SERVER)
    return librenms_server


def _answer(stub, identifier, device_id=FOUND_ID, **row):
    """Let the stub answer *identifier* with one device row."""
    stub.register(
        f"/api/v0/devices/{identifier}",
        {"status": "ok", "devices": [{"device_id": device_id, **row}]},
        method="GET",
    )


def _set_oob_ip(device, address=ADDRESS, ifname="mgmt0"):
    device.oob_ip = ip_on(device, f"{address}/32", ifname)
    device.save()
    return device.oob_ip


def _status_list(client, obj, user):
    """Open the status list of *obj* and return its message texts."""
    client.force_login(user)
    url_name = "device_status_list" if isinstance(obj, Device) else "vm_status_list"
    response = client.get(reverse(f"plugins:netbox_librenms_plugin:{url_name}"), {"q": obj.name})
    assert response.status_code == 200
    return [str(message) for message in get_messages(response.wsgi_request)]


def _stored(obj):
    return (stored_mapping_for_test(type(obj).objects.get(pk=obj.pk)) or {}).get(SERVER)


@pytest.mark.django_db
class TestDiscoveryLookups:
    """What LibreNMS is asked for, and what it answers."""

    @pytest.mark.parametrize("name", [str(FOUND_ID), f"{FOUND_ID}?x", f"{FOUND_ID}#x"])
    def test_a_name_that_is_a_device_id_finds_no_device(self, client, stub, name):
        """LibreNMS reads digits as a device ID, so the answer is a device with another name."""
        device = make_device(name)
        _answer(stub, str(FOUND_ID), ip=ADDRESS, hostname="other.example.net")

        _status_list(client, device, make_superuser("discovery-digits-user"))

        assert _stored(device) is None

    def test_a_name_of_only_dots_finds_no_device(self, client, stub):
        """A URL path drops a "." segment, so the request would ask for the list of all devices."""
        device = make_device(".")
        _answer(stub, "", ip=ADDRESS, hostname="other.example.net")

        _status_list(client, device, make_superuser("discovery-dots-user"))

        assert _stored(device) is None

    def test_a_dns_name_that_is_a_device_id_finds_no_device(self, client, stub):
        device = make_device("discovery-digits-dns")
        address = ip_on(device, f"{ADDRESS}/32", "eth0")
        address.dns_name = str(FOUND_ID)
        address.save()
        device.primary_ip4 = address
        device.save()
        _answer(stub, str(FOUND_ID), ip="198.51.100.77", hostname="other.example.net")

        _status_list(client, device, make_superuser("discovery-digits-dns-user"))

        assert _stored(device) is None

    def test_a_switch_with_the_generic_word_in_its_management_name_is_found(self, client, stub):
        device = make_device("sw1.example.com")
        _answer(stub, device.name, ip=ADDRESS, hostname="sw1-oob.example.com", sysName=device.name)

        assert _status_list(client, device, make_superuser("discovery-switch-user")) == []

        assert _stored(device) == FOUND_ID

    def test_a_vendor_word_in_a_management_name_still_refuses(self, client, stub):
        device = make_device("srv1.example.com")
        _answer(stub, device.name, ip=ADDRESS, hostname="srv1-idrac.example.com", sysName=device.name)

        assert _status_list(client, device, make_superuser("discovery-vendor-user"))

        assert _stored(device) is None


@pytest.mark.django_db
class TestDiscoveryRefusesARowThatIsNotTheObject:
    """The four discovery defects: a chassis second link, an own controller, a foreign controller."""

    def test_a_chassis_gets_no_second_link_holder(self, client, stub):
        """Another member holds the link of the chassis, so the list stores nothing on this member."""
        _chassis, (linked, unlinked) = make_virtual_chassis_members("discovery-chassis")
        seed_stored_mapping(linked, {SERVER: 41}, save=True)
        _answer(stub, unlinked.name, ip=ADDRESS)

        texts = _status_list(client, unlinked, make_superuser("discovery-chassis-user"))

        assert _stored(unlinked) is None
        assert _stored(linked) == 41
        assert texts

    @pytest.mark.parametrize("held", [{"oob": {"id": 42, "type": "idrac"}}, {"oob": {"type": "idrac"}}])
    def test_an_oob_link_on_another_member_is_a_held_link(self, client, stub, held):
        """An OOB link, also one with metadata only, makes the other member the link holder."""
        _chassis, (linked, unlinked) = make_virtual_chassis_members("discovery-chassis-oob")
        seed_stored_mapping(linked, {SERVER: held}, save=True)
        _answer(stub, unlinked.name, ip=ADDRESS)

        _status_list(client, unlinked, make_superuser("discovery-chassis-oob-user"))

        assert _stored(unlinked) is None

    def test_the_own_controller_id_is_no_host_id(self, client, stub):
        """The hostname finds the linked controller of the device itself."""
        device = make_device("discovery-own-controller", librenms_cf={SERVER: {"oob": {"id": FOUND_ID, "type": "bmc"}}})
        _answer(stub, device.name, ip=ADDRESS)

        texts = _status_list(client, device, make_superuser("discovery-own-controller-user"))

        assert _stored(device) == {"oob": {"id": FOUND_ID, "type": "bmc"}}
        assert texts

    def test_a_row_at_the_own_oob_ip_is_the_controller(self, client, stub):
        """The hostname answers from the management controller of the device."""
        device = make_device("discovery-own-oob-ip")
        _set_oob_ip(device)
        _answer(stub, device.name, ip=ADDRESS)

        texts = _status_list(client, device, make_superuser("discovery-own-oob-ip-user"))

        assert _stored(device) is None
        assert texts

    def test_a_lookup_address_of_a_foreign_controller_refuses_the_id(self, client, stub):
        """The row carries no address, but the address that found it is the OOB IP of another Device."""
        other = make_device("discovery-foreign-owner")
        _set_oob_ip(other)
        device = make_device("discovery-foreign-target")
        device.primary_ip4 = ip_on(device, f"{ADDRESS}/32", "eth0")
        device.save()
        _answer(stub, ADDRESS)
        # The hostname answers with the same ID: the address evidence of the first lookup stays.
        _answer(stub, device.name, ip="203.0.113.9")

        texts = _status_list(client, device, make_superuser("discovery-foreign-user"))

        assert _stored(device) is None
        assert texts
        assert not [text for text in texts if other.name in text or str(FOUND_ID) in text]

    @pytest.mark.parametrize("legacy_owner_model", ["device", "vm"])
    def test_a_legacy_owner_that_no_lookup_finds_keeps_its_id(self, client, stub, legacy_owner_model):
        """The stored text "55_01" reads as 5501 on every server, but no JSON query matches it."""
        owner = (
            make_vm("discovery-legacy-owner") if legacy_owner_model == "vm" else make_device("discovery-legacy-owner")
        )
        seed_stored_mapping(owner, "55_01", save=True)
        device = make_device("discovery-legacy-target")
        _answer(stub, device.name, ip=ADDRESS)

        texts = _status_list(client, device, make_superuser("discovery-legacy-user"))

        assert _stored(device) is None
        assert texts

    def test_a_controller_type_is_no_host(self, client, stub):
        """A row that LibreNMS polls as an iDRAC is not the server itself."""
        device = make_device("discovery-controller-type")
        _answer(stub, device.name, ip=ADDRESS, os="drac", hardware="iDRAC9")

        texts = _status_list(client, device, make_superuser("discovery-controller-type-user"))

        assert _stored(device) is None
        assert texts

    def test_a_row_without_any_address_is_not_stored(self, client, stub):
        """Without an address nothing proves that the row is not a controller."""
        device = make_device("discovery-no-address")
        _answer(stub, device.name)

        texts = _status_list(client, device, make_superuser("discovery-no-address-user"))

        assert _stored(device) is None
        assert texts


@pytest.mark.django_db
class TestDiscoveryStoresAValidRow:
    """A valid row still links, and only for a user who may write it."""

    @pytest.mark.parametrize("kind", ["device", "vm"])
    def test_a_valid_row_is_stored(self, client, stub, kind):
        obj = make_vm("discovery-valid-vm") if kind == "vm" else make_device("discovery-valid-device")
        _answer(stub, obj.name, ip=ADDRESS)

        assert _status_list(client, obj, make_superuser("discovery-valid-user")) == []

        assert _stored(obj) == FOUND_ID

    def test_the_management_port_that_is_also_the_primary_ip_links(self, client, stub):
        """NetBox takes one address as OOB IP and primary IP of one Device, so no other controller answers there."""
        device = make_device("discovery-management-switch")
        address = _set_oob_ip(device)
        device.primary_ip4 = address
        device.full_clean()
        device.save()
        _answer(stub, ADDRESS, ip=ADDRESS)

        assert _status_list(client, device, make_superuser("discovery-management-user")) == []

        assert _stored(device) == FOUND_ID

    @pytest.mark.parametrize("kind", ["device", "vm"])
    @pytest.mark.parametrize("missing", ["plugin_write", "object_change"])
    def test_a_user_without_one_permission_stores_nothing(self, client, stub, kind, missing):
        """The list shows the object as found, and writes no mapping."""
        model = VirtualMachine if kind == "vm" else Device
        obj = make_vm("discovery-reader-vm") if kind == "vm" else make_device("discovery-reader-device")
        _answer(stub, obj.name, ip=ADDRESS)
        actions = ["view"] if missing == "object_change" else ["view", "change"]
        user = make_user_with_perms(
            f"discovery-reader-{kind}-{missing}",
            [(action, model) for action in actions],
            plugin_write=missing != "plugin_write",
        )
        if missing == "plugin_write":
            from netbox_librenms_plugin.models import LibreNMSSettings
            from netbox_librenms_plugin.tests.view_test_helpers import grant

            user = grant(user, "view", LibreNMSSettings, name="discovery-reader-plugin-view")

        assert _status_list(client, obj, user) == []

        assert _stored(obj) is None


DEVICE_TABS = ["interface", "cable", "ipaddress", "module", "vlan"]
CONTROLLER_ID = 5502


def _make(kind, name):
    return make_vm(name) if kind == "vm" else make_device(name)


def _sync_page(client, obj, **query):
    kind = "device" if isinstance(obj, Device) else "vm"
    response = client.get(reverse(f"plugins:netbox_librenms_plugin:{kind}_librenms_sync", args=[obj.pk]), query)
    assert response.status_code == 200
    return response.content.decode()


def _refresh(client, obj, tab):
    """Refresh one tab through its real endpoint and return its message texts."""
    kind = "device" if isinstance(obj, Device) else "vm"
    response = client.post(
        reverse(f"plugins:netbox_librenms_plugin:{kind}_{tab}_sync", args=[obj.pk]),
        {"server_key": SERVER},
        headers={"HX-Request": "true"},
    )
    assert response.status_code == 200
    return [str(message) for message in get_messages(response.wsgi_request)]


def _snapshots(obj):
    """Return the tab data types that hold a snapshot of *obj*."""
    types = [spec.data_type for spec in TAB_SPECS.values()]
    return [data_type for data_type in types if cache.get(sync_snapshot_key(obj, data_type, SERVER)) is not None]


@pytest.mark.django_db
class TestAUserWhoMayNotLinkTheObject:
    """An unlinked object has no sync tabs until a user who may change it links it."""

    @pytest.fixture
    def login(self, client):
        """Log in a user who may view the object and write its interfaces, but not change the object."""
        grants = [("view", Device), ("view", VirtualMachine)]
        grants += [(action, Interface) for action in ("view", "add", "change")]
        user = make_user_with_perms("unlinked-reader", grants)
        client.force_login(user)
        return user

    @pytest.mark.parametrize("kind", ["device", "vm"])
    def test_the_page_tells_that_the_object_is_not_linked_and_has_no_tabs(self, client, stub, login, kind):
        obj = _make(kind, f"unlinked-page-{kind}")
        _answer(stub, obj.name, ip=ADDRESS)

        page = _sync_page(client, obj)

        assert "data-librenms-not-linked" in page
        assert 'id="librenms-sync-tabs"' not in page
        assert 'data-bs-target="#add-device-modal"' not in page
        assert _stored(obj) is None

    def test_the_page_keeps_the_text_for_a_device_that_librenms_does_not_have(self, client, stub, login):
        page = _sync_page(client, make_device("unlinked-absent"))

        assert "data-librenms-not-linked" not in page
        assert 'data-bs-target="#add-device-modal"' in page

    def test_the_page_shows_a_refused_device_as_refused(self, client, stub, login):
        device = make_device("unlinked-refused")
        _set_oob_ip(device)
        _answer(stub, device.name, ip=ADDRESS)

        page = _sync_page(client, device)

        assert "data-librenms-not-linked" not in page
        assert "data-identity-refusal" in page

    @pytest.mark.parametrize(
        ("kind", "tab"), [*(("device", tab) for tab in DEVICE_TABS), ("vm", "interface"), ("vm", "ipaddress")]
    )
    def test_a_tab_refresh_looks_nothing_up_and_caches_nothing(self, client, stub, login, kind, tab):
        obj = _make(kind, f"unlinked-refresh-{kind}-{tab}")
        _answer(stub, obj.name, ip=ADDRESS)

        texts = _refresh(client, obj, tab)

        assert [text for text in texts if NOT_LINKED_MESSAGE in text], texts
        assert stub.requests == []
        assert _snapshots(obj) == []
        assert _stored(obj) is None

    def test_the_tabs_work_after_another_user_opened_the_page(self, client, stub, login):
        device = make_device("unlinked-then-linked")
        make_interface(device, "Ethernet1", iface_type="1000base-t")
        row = {"device_id": FOUND_ID, "ip": ADDRESS, "hostname": device.name}
        _answer(stub, device.name, **row)
        _answer(stub, FOUND_ID, **row)
        port = {"port_id": 55010, "ifName": "Ethernet1", "ifDescr": "Ethernet1", "ifAlias": "from LibreNMS"}
        port |= {"ifType": "ethernetCsmacd", "ifAdminStatus": "up", "ifSpeed": 1000000000, "ifMtu": 1500}
        stub.ports_response(FOUND_ID, [{**port, "ifPhysAddress": None, "ifVlan": None, "ifTrunk": None}])
        client.force_login(make_superuser("unlinked-then-linked-owner"))
        assert 'id="librenms-sync-tabs"' in _sync_page(client, device)
        client.force_login(login)

        assert 'id="librenms-sync-tabs"' in _sync_page(client, device)
        _refresh(client, device, "interface")
        response = client.post(
            reverse("plugins:netbox_librenms_plugin:sync_selected_interfaces", args=["device", device.pk]),
            {"server_key": SERVER, "interface_name_field": "ifName", "select": "55010", "exclude_columns": "vlans"},
        )

        texts = [str(message) for message in get_messages(response.wsgi_request)]
        assert Interface.objects.get(device=device).description == "from LibreNMS", texts

    def test_the_location_update_finds_the_device_and_stores_no_link(self, client, stub):
        device = make_device("unlinked-location")
        _answer(stub, device.name, ip=ADDRESS)
        _answer(stub, FOUND_ID, ip=ADDRESS)
        stub.register(f"/api/v0/devices/{FOUND_ID}", {"status": "ok"}, method="PATCH")
        # This user may change the object, so only the view decides that nothing is stored.
        client.force_login(make_superuser("unlinked-location-user"))

        url = reverse("plugins:netbox_librenms_plugin:update_device_location", args=[device.pk])
        client.post(url, {"server_key": SERVER})

        patched = [request["path"] for request in stub.requests if request["method"] == "PATCH"]
        assert patched == [f"/api/v0/devices/{FOUND_ID}"]
        assert _stored(device) is None
        assert cache.get(librenms_id_cache_key(device, SERVER)) is None

    def test_a_controller_entry_without_an_id_is_no_link(self, client, stub, login):
        """The hidden console server port makes the cable refresh skip a source without an error."""
        device = make_device("unlinked-metadata", librenms_cf={SERVER: {"oob": {"type": "bmc"}}})
        ConsoleServerPort.objects.create(device=device, name="console 1")
        _answer(stub, device.name, ip=ADDRESS)

        texts = _refresh(client, device, "cable")

        assert cache.get(sync_snapshot_key(device, "links", SERVER)) is None
        assert [text for text in texts if NOT_LINKED_MESSAGE in text]

    def test_a_device_with_only_a_controller_link_keeps_the_cables_of_the_controller(self, client, stub, login):
        device = make_device("unlinked-controller", librenms_cf={SERVER: {"oob": {"id": CONTROLLER_ID, "type": "bmc"}}})
        _answer(stub, device.name, ip=ADDRESS)
        stub.ports_response(CONTROLLER_ID, [{"port_id": 55020, "ifName": "bmc0", "ifDescr": "bmc0"}])
        link = {"id": 1, "local_port_id": 55020, "local_device_id": CONTROLLER_ID, "protocol": "lldp"}
        link |= {"remote_hostname": "leaf-1", "remote_port": "Ethernet9", "remote_port_id": 9, "remote_device_id": 0}
        stub.register(f"/api/v0/devices/{CONTROLLER_ID}/links", {"status": "ok", "links": [link]})

        texts = _refresh(client, device, "cable")

        rows = cache.get(sync_snapshot_key(device, "links", SERVER))
        assert [row["remote_device"] for row in rows["links"]] == ["leaf-1"], texts
        assert not [text for text in texts if NOT_LINKED_MESSAGE in text]
        page = _sync_page(client, device)
        assert "data-librenms-not-linked" in page
        assert 'id="librenms-sync-tabs"' in page
        assert "leaf-1" in page
        assert _stored(device) == {"oob": {"id": CONTROLLER_ID, "type": "bmc"}}

    def test_a_failed_refresh_of_a_controller_names_the_controller(self, client, stub, login):
        device = make_device("controller-fails", librenms_cf={SERVER: {"oob": {"id": CONTROLLER_ID, "type": "bmc"}}})
        ConsoleServerPort.objects.create(device=device, name="console 1")
        stub.register(f"/api/v0/devices/{CONTROLLER_ID}/links", {"status": "error"}, status=500)

        texts = _refresh(client, device, "cable")

        assert [text for text in texts if "controller" in text], texts
        assert not [text for text in texts if "host mapping" in text]

    @pytest.mark.parametrize("finds", ["its own controller", "nothing"])
    def test_a_device_with_only_a_controller_link_keeps_its_tabs_without_a_host(self, client, stub, login, finds):
        device = make_device("controller-only", librenms_cf={SERVER: {"oob": {"id": CONTROLLER_ID, "type": "bmc"}}})
        if finds == "its own controller":
            _answer(stub, device.name, device_id=CONTROLLER_ID, ip=ADDRESS)

        page = _sync_page(client, device)

        assert ("data-identity-refusal" in page) is (finds == "its own controller")
        assert ("data-librenms-not-found" in page) is (finds == "nothing")
        assert 'id="librenms-sync-tabs"' in page
        assert re.findall(r'data-tab-id="(\w+)"', page) == ["cables"]
        # The browser code locks the page when a tab of this contract has no pane.
        [contract] = re.findall(r'<script id="librenms-sync-cache-contract"[^>]*>(.*?)</script>', page)
        assert list(json.loads(contract)["tabs"]) == ["cables"]
        # A tab link replaces this region, so the contract must be in it.
        assert page.index('id="librenms-sync-tabs"') < page.index('id="librenms-sync-cache-contract"')
        assert f'hx-post="{reverse("plugins:netbox_librenms_plugin:device_cable_sync", args=[device.pk])}"' in page
