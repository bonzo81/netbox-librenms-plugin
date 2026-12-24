"""
A Sync page write takes facts only from a LibreNMS row that can be the NetBox object.

Each test posts to a real view, with the database and the LibreNMS stub behind it.
"""

import pytest
from dcim.models import Device, DeviceType, Manufacturer, Platform
from django.contrib.messages import get_messages
from django.db import connections
from django.urls import reverse

from netbox_librenms_plugin.identity_rule import REFUSALS, Reason
from netbox_librenms_plugin.tests.conftest import (
    bind_librenms_server,
    ip_on,
    make_device,
    make_superuser,
    make_virtual_chassis_members,
    transactional_db_with_all_apps,
)
from netbox_librenms_plugin.tests.mapping_fixtures import (
    seed_stored_mapping,
    seed_stored_mapping_row,
    stored_mapping_for_test,
)
from netbox_librenms_plugin.tests.view_test_helpers import make_user_with_perms

SERVER = "default"
HOST_ID = 6201
ADDRESS = "198.51.100.62"
OS_NAME = "identity-writer-os"
HARDWARE = "Identity Writer 9000"

FIELD_WRITERS = ["update_device_name", "update_device_serial", "update_device_type", "update_device_platform"]


@pytest.fixture
def stub(settings, librenms_server):
    """Bind the plugin to a LibreNMS stub, and give NetBox the platform and the type that its row names."""
    bind_librenms_server(settings, librenms_server, server_key=SERVER)
    Platform.objects.create(name=OS_NAME, slug=OS_NAME)
    vendor = Manufacturer.objects.create(name="Identity Writer Vendor", slug="identity-writer-vendor")
    DeviceType.objects.create(manufacturer=vendor, model=HARDWARE, slug="identity-writer-9000")
    return librenms_server


def _row(stub, **row):
    """Answer the stored ID with one row that differs from NetBox in every field."""
    facts = {"hostname": "from-librenms", "serial": "FROM-LIBRENMS", "hardware": HARDWARE, "os": OS_NAME}
    stub.register_device_row(HOST_ID, HOST_ID, **{"ip": ADDRESS, **facts, **row})


def _linked(name, **kwargs):
    return make_device(name, librenms_cf={SERVER: HOST_ID}, **kwargs)


def _set_oob_ip(device, address=ADDRESS):
    device.oob_ip = ip_on(device, f"{address}/32", "mgmt0")
    device.save()
    return device


def _post(client, user, view_name, device, data=None):
    """Post one write and return its message texts."""
    client.force_login(user)
    url = reverse(f"plugins:netbox_librenms_plugin:{view_name}", args=[device.pk])
    response = client.post(url, {"server_key": SERVER, **(data or {})})
    assert response.status_code == 302
    return [str(message) for message in get_messages(response.wsgi_request)]


def _state(device):
    device = Device.objects.get(pk=device.pk)
    platform, device_type = device.platform and device.platform.name, device.device_type.model
    return device.name, device.serial, device_type, platform, stored_mapping_for_test(device)


def _written(before, after):
    """Return which of name, serial, type, platform and mapping changed."""
    fields = ("name", "serial", "type", "platform", "mapping")
    return {field for field, old, new in zip(fields, before, after, strict=True) if old != new}


def _writes_to_librenms(stub):
    return [request for request in stub.requests if request["method"] != "GET"]


@pytest.mark.django_db
class TestARowOfAnotherControllerWritesNothing:
    """The stored ID answers at the OOB IP of another Device."""

    @pytest.mark.parametrize("view_name", [*FIELD_WRITERS, "update_device_location"])
    def test_a_field_write_is_refused(self, client, stub, view_name):
        other = _set_oob_ip(make_device("writer-foreign-owner"))
        device = _linked("writer-foreign-target")
        _row(stub)
        before = _state(device)

        texts = _post(client, make_superuser("writer-foreign-user"), view_name, device)

        assert _state(device) == before
        assert _writes_to_librenms(stub) == []
        assert texts == [REFUSALS[Reason.FOREIGN_CONTROLLER_ADDRESS]]
        assert other.name not in "".join(texts)

    def test_a_legacy_id_is_not_converted(self, client, stub):
        _set_oob_ip(make_device("writer-legacy-owner"))
        device = make_device("writer-legacy", serial="FROM-LIBRENMS", librenms_cf=HOST_ID)
        _row(stub)

        texts = _post(
            client,
            make_superuser("writer-legacy-user"),
            "convert_legacy_librenms_id",
            device,
            {"object_type": "device"},
        )

        assert stored_mapping_for_test(Device.objects.get(pk=device.pk)) == HOST_ID
        assert texts == [REFUSALS[Reason.FOREIGN_CONTROLLER_ADDRESS]]

    def test_no_chassis_serial_is_assigned(self, client, stub):
        _set_oob_ip(make_device("writer-vc-owner"))
        _chassis, (source, member) = make_virtual_chassis_members("writer-vc")
        seed_stored_mapping(source, {SERVER: HOST_ID}, save=True)
        _row(stub)

        texts = _post(
            client,
            make_superuser("writer-vc-user"),
            "assign_vc_serial",
            source,
            {"librenms_serial_1": "VC-SERIAL", "member_id_1": str(member.pk)},
        )

        assert Device.objects.get(pk=member.pk).serial == ""
        assert texts == [REFUSALS[Reason.FOREIGN_CONTROLLER_ADDRESS]]

    def test_a_viewer_who_cannot_see_the_other_device_learns_nothing_of_it(self, client, stub):
        other = _set_oob_ip(make_device("writer-hidden-owner"))
        device = _linked("writer-hidden-target")
        _row(stub)
        user = make_user_with_perms(
            "writer-hidden-user", [("view", Device), ("change", Device)], constraints={"pk": device.pk}
        )

        texts = _post(client, user, "update_device_name", device)

        assert Device.objects.get(pk=device.pk).name == "writer-hidden-target"
        assert texts == [REFUSALS[Reason.FOREIGN_CONTROLLER_ADDRESS]]
        assert other.name not in "".join(texts)


@pytest.mark.django_db
class TestAControllerRowWritesNothing:
    @pytest.mark.parametrize("ip", [ADDRESS, None])
    @pytest.mark.parametrize("view_name", [*FIELD_WRITERS, "update_device_location"])
    def test_a_host_that_is_not_modelled_as_a_controller_keeps_its_fields(self, client, stub, view_name, ip):
        """A platform sync must not make the object a controller, so it cannot repair its own refusal."""
        Platform.objects.create(name="drac", slug="drac")
        device = _linked("writer-controller-type")
        _row(stub, ip=ip, os="drac")
        before = _state(device)

        texts = _post(client, make_superuser("writer-controller-type-user"), view_name, device)

        assert _state(device) == before
        assert _writes_to_librenms(stub) == []
        assert texts == [REFUSALS[Reason.CONTROLLER_TYPE]]


@pytest.mark.django_db
class TestAValidRowWrites:
    EXPECTED = dict(zip(FIELD_WRITERS, ("name", "serial", "type", "platform"), strict=True))

    @pytest.mark.parametrize("view_name", FIELD_WRITERS)
    def test_a_link_without_an_address_writes(self, client, stub, view_name):
        """The link is confirmed, and a missing address contradicts nothing."""
        device = _linked("writer-no-address")
        _row(stub, ip=None)
        before = _state(device)

        texts = _post(client, make_superuser("writer-no-address-user"), view_name, device)

        assert _written(before, _state(device)) == {self.EXPECTED[view_name]}, texts

    @pytest.mark.parametrize("view_name", FIELD_WRITERS)
    def test_a_device_that_librenms_polls_at_its_own_oob_ip_writes(self, client, stub, view_name):
        device = _set_oob_ip(_linked("writer-own-oob-ip"))
        _row(stub)
        before = _state(device)

        texts = _post(client, make_superuser("writer-own-oob-ip-user"), view_name, device)

        assert _written(before, _state(device)) == {self.EXPECTED[view_name]}, texts

    @pytest.mark.parametrize("view_name", FIELD_WRITERS)
    def test_a_chassis_that_librenms_polls_at_the_oob_ip_of_another_member_writes(self, client, stub, view_name):
        _chassis, (source, member) = make_virtual_chassis_members("writer-chassis-oob-ip")
        seed_stored_mapping(source, {SERVER: HOST_ID}, save=True)
        _set_oob_ip(member)
        _row(stub)
        before = _state(source)

        texts = _post(client, make_superuser("writer-chassis-oob-ip-user"), view_name, source)

        assert _written(before, _state(source)) == {self.EXPECTED[view_name]}, texts

    def test_a_platform_sync_of_one_member_writes_the_whole_chassis(self, client, stub):
        """One member holds the link; the other two take the platform of the chassis row."""
        _chassis, members = make_virtual_chassis_members("writer-chassis-platform", count=3)
        seed_stored_mapping(members[1], {SERVER: HOST_ID}, save=True)
        _row(stub)

        texts = _post(client, make_superuser("writer-chassis-platform-user"), "update_device_platform", members[2])

        assert [_state(member)[3] for member in members] == [OS_NAME] * 3, texts

    def test_a_member_serial_needs_no_grant_on_the_sync_device(self, client, stub):
        """The write reads the sync device under a shared lock, so only the member needs the change grant."""
        _chassis, (source, member) = make_virtual_chassis_members("writer-member-serial")
        seed_stored_mapping(source, {SERVER: HOST_ID}, save=True)
        _row(stub)
        user = make_user_with_perms("writer-member-serial-user", [("change", Device)], constraints={"pk": member.pk})

        texts = _post(
            client,
            user,
            "assign_vc_serial",
            member,
            {"librenms_serial_1": "MEMBER-SERIAL", "member_id_1": str(member.pk)},
        )

        assert Device.objects.get(pk=member.pk).serial == "MEMBER-SERIAL", texts
        assert Device.objects.get(pk=source.pk).serial == ""

    def test_a_valid_legacy_id_is_converted(self, client, stub):
        device = make_device("writer-legacy-valid", serial="FROM-LIBRENMS", librenms_cf=HOST_ID)
        _row(stub)

        texts = _post(
            client,
            make_superuser("writer-legacy-valid-user"),
            "convert_legacy_librenms_id",
            device,
            {"object_type": "device"},
        )

        assert stored_mapping_for_test(Device.objects.get(pk=device.pk)) == {SERVER: HOST_ID}, texts


@pytest.mark.django_db
class TestADiscoveringWrite:
    """One request finds the row, stores its ID and writes a field."""

    def test_the_id_and_the_name_are_stored(self, client, stub):
        device = make_device("writer-discovers")
        stub.register_device_row(device.name, HOST_ID, ip=ADDRESS, hostname="from-librenms")

        texts = _post(client, make_superuser("writer-discovers-user"), "update_device_name", device)

        assert _state(device)[0] == "from-librenms", texts
        assert stored_mapping_for_test(Device.objects.get(pk=device.pk)) == {SERVER: HOST_ID}

    def test_a_refused_row_stores_and_writes_nothing(self, client, stub):
        device = _set_oob_ip(make_device("writer-discovers-refused"))
        stub.register_device_row(device.name, HOST_ID, ip=ADDRESS, hostname="from-librenms")
        before = _state(device)

        texts = _post(client, make_superuser("writer-discovers-refused-user"), "update_device_name", device)

        assert _state(device) == before
        assert texts == [REFUSALS[Reason.OWN_CONTROLLER_ADDRESS]]


@transactional_db_with_all_apps()
class TestALinkThatChangesDuringTheReadWritesNothing:
    @pytest.mark.parametrize("view_name", FIELD_WRITERS)
    def test_the_locked_object_holds_another_id(self, client, stub, view_name):
        device = _linked("writer-race")
        row = {"device_id": HOST_ID, "ip": ADDRESS, "hostname": "from-librenms", "serial": "FROM-LIBRENMS"}
        row |= {"hardware": HARDWARE, "os": OS_NAME}

        def relink_then_answer(**_request):
            try:
                seed_stored_mapping_row(device, {SERVER: 6299})
            finally:
                connections.close_all()
            return 200, {"status": "ok", "devices": [row]}

        stub.register(f"/api/v0/devices/{HOST_ID}", relink_then_answer)
        before = _state(device)

        texts = _post(client, make_superuser("writer-race-user"), view_name, device)

        assert _written(before, _state(device)) == {"mapping"}
        assert texts == [REFUSALS[Reason.IDENTITY_CHANGED]]
