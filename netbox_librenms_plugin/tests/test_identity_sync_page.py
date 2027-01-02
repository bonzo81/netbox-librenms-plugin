"""
The Sync page takes facts only from a LibreNMS row that can be the NetBox object.

A write refuses another row, and the page shows the refusal. Each test goes through a real view, the
database and the LibreNMS stub.
"""

import re
from html import unescape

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
    make_virtual_chassis,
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
@pytest.mark.parametrize("chassis", [False, True], ids=["standalone", "chassis"])
@pytest.mark.parametrize("view_name", ["update_device_type", "update_device_platform", "create_and_assign_platform"])
def test_a_write_that_ends_the_controller_model_of_the_object_is_refused(client, stub, view_name, chassis):
    """Only the old type or platform lets the object have the link, so the new one would make the link refused."""
    device = _linked("writer-own-controller")
    if view_name == "update_device_type":
        device.device_type = DeviceType.objects.create(
            manufacturer=device.device_type.manufacturer, model="iDRAC9", slug="writer-idrac9"
        )
    else:
        device.platform = Platform.objects.create(name="Dell iDRAC", slug="writer-dell-idrac")
    device.save()
    if chassis:
        make_virtual_chassis("writer-own-controller-vc", make_device("writer-first-member"), device)
    new_os = "writer-new-os" if view_name == "create_and_assign_platform" else OS_NAME
    _row(stub, os=new_os, hardware=HARDWARE if view_name == "update_device_type" else "iDRAC 9")
    if view_name == "update_device_type":
        _row(stub, os="idrac")
    before = _state(device)

    data = {"platform_name": new_os, "librenms_os": new_os}
    texts = _post(client, make_superuser("writer-own-controller-user"), view_name, device, data)

    assert _state(device) == before
    assert texts == [REFUSALS[Reason.CONTROLLER_TYPE]]
    assert not Platform.objects.filter(name="writer-new-os").exists()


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

    @pytest.mark.parametrize("view_name", [name for name in FIELD_WRITERS if name != "update_device_serial"])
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


DELETED_TEXT = "The object that was looked up in LibreNMS no longer exists."


@transactional_db_with_all_apps()
class TestADeviceThatIsDeletedDuringItsDiscovery:
    @pytest.fixture
    def device(self, stub):
        """Return an unlinked Device that another session deletes while LibreNMS answers its lookup."""
        device = make_device("discovery-deleted")
        row = {"device_id": HOST_ID, "ip": ADDRESS, "hostname": "from-librenms", "serial": "FROM-LIBRENMS"}
        row |= {"hardware": HARDWARE, "os": OS_NAME}

        def delete_then_answer(**_request):
            try:
                Device.objects.filter(pk=device.pk).delete()
            finally:
                connections.close_all()
            return 200, {"status": "ok", "devices": [row]}

        stub.register(f"/api/v0/devices/{device.name}", delete_then_answer)
        return device

    @pytest.mark.parametrize(
        ("view_name", "data"),
        [
            *((view_name, {}) for view_name in FIELD_WRITERS),
            ("create_and_assign_platform", {"platform_name": "Deleted OS", "librenms_os": OS_NAME}),
        ],
    )
    def test_a_field_write_says_that_it_no_longer_exists(self, client, device, view_name, data):
        texts = _post(client, make_superuser("discovery-deleted-user"), view_name, device, data)

        assert not Device.objects.filter(pk=device.pk).exists()
        assert not Platform.objects.filter(name="Deleted OS").exists()
        assert texts == [DELETED_TEXT]

    def test_the_page_says_that_it_no_longer_exists(self, client, device):
        page = _page(client, make_superuser("discovery-deleted-page-user"), device)

        assert not Device.objects.filter(pk=device.pk).exists()
        assert DELETED_TEXT in page


SECONDARY = "secondary"
# Values that occur nowhere else in a page.
HIDDEN_ID = 6204321
HIDDEN_OTHER_ID = 6205432
HIDDEN_PK = 7654321


def _page(client, user, device, **query):
    client.force_login(user)
    response = client.get(reverse("plugins:netbox_librenms_plugin:device_librenms_sync", args=[device.pk]), query)
    assert response.status_code == 200
    return unescape(response.content.decode())


def _banner(page):
    """Return the reason of the identity banner of *page*, or None without a banner."""
    found = re.findall(r'data-identity-refusal="([a-z_]*)"', page)
    assert len(found) <= 1
    return found[0] if found else None


@pytest.mark.django_db
class TestTheIdentityBanner:
    def test_a_foreign_controller_shows_once_and_costs_one_device_read(self, client, stub):
        other = _set_oob_ip(make_device("banner-foreign-owner"))
        device = _linked("banner-foreign-target")
        _row(stub)
        user = make_user_with_perms("banner-foreign-user", [("view", Device)], constraints={"pk": device.pk})

        page = _page(client, user, device)

        assert _banner(page) == Reason.FOREIGN_CONTROLLER_ADDRESS
        assert page.count(REFUSALS[Reason.FOREIGN_CONTROLLER_ADDRESS]) == 1
        assert other.name not in page
        assert [request["path"] for request in stub.requests].count(f"/api/v0/devices/{HOST_ID}") == 1

    def test_an_accepted_link_without_an_address_shows_no_banner(self, client, stub):
        device = _linked("banner-no-address")
        _row(stub, ip=None)

        assert _banner(_page(client, make_superuser("banner-no-address-user"), device)) is None

    def test_a_device_that_librenms_polls_at_its_own_oob_ip_shows_no_banner(self, client, stub):
        device = _set_oob_ip(_linked("banner-own-oob-ip"))
        _row(stub)

        assert _banner(_page(client, make_superuser("banner-own-oob-ip-user"), device)) is None

    def test_a_chassis_that_librenms_polls_at_the_oob_ip_of_another_member_shows_no_banner(self, client, stub):
        _chassis, (source, member) = make_virtual_chassis_members("banner-chassis-oob-ip")
        seed_stored_mapping(source, {SERVER: HOST_ID}, save=True)
        _set_oob_ip(member)
        _row(stub)

        assert _banner(_page(client, make_superuser("banner-chassis-oob-ip-user"), source)) is None

    def test_a_refused_discovery_shows_the_banner_and_offers_no_add(self, client, stub):
        """LibreNMS has a row for the name, so an add would make a duplicate."""
        device = _set_oob_ip(make_device("banner-discovery-refused"))
        stub.register_device_row(device.name, HOST_ID, ip=ADDRESS)

        page = _page(client, make_superuser("banner-discovery-refused-user"), device)

        assert _banner(page) == Reason.OWN_CONTROLLER_ADDRESS
        assert page.count(REFUSALS[Reason.OWN_CONTROLLER_ADDRESS]) == 1
        assert 'data-bs-target="#add-device-modal"' not in page
        assert stored_mapping_for_test(Device.objects.get(pk=device.pk)) is None

    @pytest.mark.parametrize(("may_change", "stored"), [(True, {SERVER: HOST_ID}), (False, None)])
    def test_the_page_stores_a_discovered_id_only_for_a_user_who_may_change_the_device(
        self, client, stub, may_change, stored
    ):
        device = make_device(f"banner-discovery-{may_change}")
        stub.register_device_row(device.name, HOST_ID, ip=ADDRESS, hostname=device.name)
        grants = [("view", Device), *([("change", Device)] if may_change else [])]

        page = _page(client, make_user_with_perms(f"banner-discovery-user-{may_change}", grants), device)

        assert _banner(page) is None
        assert stored_mapping_for_test(Device.objects.get(pk=device.pk)) == stored

    @pytest.mark.parametrize("known_by", ["name", "stored ID"])
    def test_the_location_object_of_librenms_shows_as_its_name(self, client, stub, known_by):
        """A discovered row and a row of a stored ID show the same location."""
        if known_by == "name":
            device = make_device("banner-location-name")
            identifier = device.name
        else:
            device = _linked("banner-location-id")
            identifier = HOST_ID
        location = {"id": 5, "location": device.site.name, "lat": 1.5}
        stub.register_device_row(identifier, HOST_ID, ip=ADDRESS, hostname=device.name, location=location)

        page = _page(client, make_superuser(f"banner-location-user-{device.pk}"), device)

        assert f"<div>{device.site.name}</div>" in page
        assert reverse("plugins:netbox_librenms_plugin:update_device_location", args=[device.pk]) not in page


@pytest.mark.django_db
class TestAHiddenSyncMemberStaysHidden:
    """A member page delegates to a sync member that the viewer may not see."""

    @pytest.fixture
    def member(self, settings, stub):
        """Return the visible member of a chassis whose hidden member holds the links."""
        servers = settings.PLUGINS_CONFIG["netbox_librenms_plugin"]["servers"]
        servers[SECONDARY] = {**servers[SERVER], "display_name": "Secondary"}
        chassis, (member,) = make_virtual_chassis_members("hidden-sync", count=1)
        shared = {"device_type": member.device_type, "role": member.role, "site": member.site}
        self.hidden = Device.objects.create(
            pk=HIDDEN_PK, name="hidden-sync-owner", virtual_chassis=chassis, vc_position=7, **shared
        )
        return member

    def _assert_nothing_of_the_hidden_member(self, page):
        assert self.hidden.name not in page
        for value in (HIDDEN_ID, HIDDEN_OTHER_ID, HIDDEN_PK):
            assert str(value) not in page, page[page.index(str(value)) - 200 :][:400]

    def _viewer(self, member):
        return make_user_with_perms(
            "hidden-sync-viewer", [("view", Device), ("change", Device)], constraints={"pk": member.pk}
        )

    @pytest.mark.parametrize("answer", ["refused", "accepted", "missing", "failed"])
    @pytest.mark.parametrize("legacy", [False, True], ids=["mapping", "legacy"])
    def test_the_member_page_shows_no_id_url_or_pk(self, client, stub, member, answer, legacy):
        stored = HIDDEN_ID if legacy else {SERVER: HIDDEN_ID, SECONDARY: HIDDEN_OTHER_ID, "_preferred_server": SERVER}
        seed_stored_mapping(self.hidden, stored, save=True)
        if answer == "refused":
            _set_oob_ip(make_device("hidden-sync-controller-owner"))
        if answer in ("refused", "accepted"):
            stub.register_device_row(HIDDEN_ID, HIDDEN_ID, ip=ADDRESS, hostname="hidden-row", serial="HIDDEN-SERIAL")
        else:
            status = 404 if answer == "missing" else 500
            stub.register(f"/api/v0/devices/{HIDDEN_ID}", {"status": "error"}, status=status, method="GET")

        page = _page(client, self._viewer(member), member)

        self._assert_nothing_of_the_hidden_member(page)
        assert _banner(page) == (Reason.FOREIGN_CONTROLLER_ADDRESS if answer == "refused" else None)
        assert f"/api/v0/devices/{HIDDEN_ID}" in [request["path"] for request in stub.requests]

    def test_the_blocked_page_shows_no_id_url_or_pk(self, client, stub, member):
        seed_stored_mapping(self.hidden, {SERVER: HIDDEN_ID, "retired": HIDDEN_OTHER_ID}, save=True)

        page = _page(client, self._viewer(member), member, server_key="retired")

        self._assert_nothing_of_the_hidden_member(page)
        assert 'id="librenms-server-selector"' in page

    def test_a_viewer_who_may_see_the_sync_member_still_gets_its_link(self, client, stub, member):
        seed_stored_mapping(self.hidden, {SERVER: HIDDEN_ID}, save=True)
        stub.register_device_row(HIDDEN_ID, HIDDEN_ID, ip=ADDRESS, hostname="hidden-row")

        page = _page(client, make_superuser("hidden-sync-superuser"), member)

        assert f"/device/device={HIDDEN_ID}/" in page
