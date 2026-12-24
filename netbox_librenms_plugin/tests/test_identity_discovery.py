"""
Discovery binds a LibreNMS row to a NetBox object only when the row can be that object.

Each test goes through a real view, the database and the LibreNMS stub.
"""

import pytest
from dcim.models import Device
from django.contrib.messages import get_messages
from django.urls import reverse
from virtualization.models import VirtualMachine

from netbox_librenms_plugin.tests.conftest import (
    bind_librenms_server,
    ip_on,
    make_device,
    make_superuser,
    make_virtual_chassis_members,
    make_vm,
)
from netbox_librenms_plugin.tests.mapping_fixtures import seed_stored_mapping, stored_mapping_for_test
from netbox_librenms_plugin.tests.view_test_helpers import make_user_with_perms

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
