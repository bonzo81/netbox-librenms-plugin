"""
An import action links a LibreNMS device to a NetBox object only when the live row can have that role.

Each test posts to a real view, with the database and the LibreNMS stub. The cached search row is no evidence.
"""

from html import unescape

import pytest
from dcim.models import Device, Platform
from django.core.cache import cache
from django.db import connection, transaction
from django.urls import reverse

from netbox_librenms_plugin.identity_rule import REFUSALS, Reason
from netbox_librenms_plugin.import_utils import get_import_device_cache_key
from netbox_librenms_plugin.server_mappings import ChassisLinksChanged, persist_mapping
from netbox_librenms_plugin.tests.conftest import (
    bind_librenms_server,
    ip_on,
    make_device,
    make_superuser,
    make_virtual_chassis,
    make_vm,
    run_in_threads,
    transactional_db_with_all_apps,
)
from netbox_librenms_plugin.tests.mapping_fixtures import (
    own_id_change,
    seed_mapping,
    seed_stored_mapping,
    stored_mapping_for_test,
)
from netbox_librenms_plugin.tests.view_test_helpers import make_user_with_perms
from netbox_librenms_plugin.transactions import TRY_AGAIN_MESSAGE
from netbox_librenms_plugin.utils import advisory_lock_key

SERVER = "default"
ROW_ID, HOST_ID, DONOR_ID = 6701, 6702, 6703
ADDRESS = "198.51.100.71"
SERIAL = "IDENTITY-ACTION-SERIAL"
HIDDEN = "identity-action-hidden"

LINK, OOB, PROMOTE, MERGE = (
    "device_conflict_action",
    "device_add_as_oob",
    "device_promote_to_host",
    "device_merge_netbox_devices",
)


@pytest.fixture
def server(settings, librenms_server):
    """Bind the plugin to the LibreNMS stub."""
    bind_librenms_server(settings, librenms_server, server_key=SERVER)
    return librenms_server


@pytest.fixture
def user(client):
    """Log a superuser in."""
    superuser = make_superuser("identity-action-user")
    client.force_login(superuser)
    return superuser


def _serve(server, device_id=ROW_ID, **row):
    """Let the stub answer *device_id* with one row of a host at a free address."""
    row = {"hostname": "row.example.net", "serial": "", "os": "ios", "hardware": "Test chassis", "version": "", **row}
    row.setdefault("sysName", row["hostname"])
    server.register_device_row(device_id, device_id, **{"ip": ADDRESS, **row})
    server.vc_inventory_callable(device_id, [], {})
    return {"device_id": device_id, "ip": ADDRESS, **row}


def _post(client, view_name, **data):
    """Post one import action of the row and return its text."""
    response = client.post(
        reverse(f"plugins:netbox_librenms_plugin:{view_name}", args=[ROW_ID]),
        {"server_key": SERVER, **data},
        headers={"HX-Request": "true"},
    )
    assert response.status_code == 200
    return unescape(response.content.decode())


def _stored(obj):
    return stored_mapping_for_test(type(obj).objects.get(pk=obj.pk))


class _Link:
    """An unlinked Device that has the name of the row."""

    view, role = LINK, "host"

    def __init__(self, server):
        self.target = make_device("link.example.net")
        self.row = {"hostname": self.target.name}
        self.data = {"action": "link", "existing_device_id": str(self.target.pk)}
        self.objects = [self.target]
        self.linked = {SERVER: ROW_ID}
        self.moved = {}


class _AddAsOOB:
    """A linked Device that has the serial of the controller row."""

    view, role = OOB, "controller"

    def __init__(self, server):
        self.target = seed_mapping(make_device("attach-host", serial=SERIAL), SERVER, own=HOST_ID)
        self.row = {"hostname": "attach-bmc.example.net", "serial": SERIAL, "os": "idrac"}
        self.data = {"existing_device_id": str(self.target.pk)}
        self.objects = [self.target]
        self.linked = {SERVER: {"id": HOST_ID, "oob": {"id": ROW_ID, "type": "idrac"}}}
        self.moved = {}


class _Promote:
    """A Device linked to its controller, which has the serial of the host row."""

    view, role = PROMOTE, "host"

    def __init__(self, server):
        self.target = seed_mapping(make_device("promote-idrac", serial=SERIAL), SERVER, own=HOST_ID)
        self.row = {"hostname": "promote.example.net", "serial": SERIAL}
        self.data = {"existing_device_id": str(self.target.pk)}
        self.objects = [self.target]
        self.linked = {SERVER: {"id": ROW_ID, "oob": {"id": HOST_ID, "type": "idrac"}}}
        self.moved = {HOST_ID: {"hostname": self.target.name, "os": "idrac", "ip": "198.51.100.72"}}
        for device_id, row in self.moved.items():
            _serve(server, device_id, **row)


class _Merge:
    """A Device with the name of the row, and a donor with its serial."""

    view, role = MERGE, None

    def __init__(self, server):
        self.target = seed_mapping(make_device("merge.example.net"), SERVER, own=HOST_ID)
        self.donor = seed_mapping(make_device("merge-donor", serial=SERIAL), SERVER, own=DONOR_ID)
        self.row = {"hostname": self.target.name, "serial": SERIAL}
        self.data = {"winner_pk": str(self.target.pk)}
        self.objects = [self.target, self.donor]
        self.linked = {SERVER: {"id": HOST_ID, "oob": {"id": DONOR_ID, "type": "oob"}}}
        self.moved = {DONOR_ID: {"hostname": self.donor.name, "ip": "198.51.100.73"}}
        for device_id, row in self.moved.items():
            _serve(server, device_id, **row)


CASES = [_Link, _AddAsOOB, _Promote, _Merge]


def _refused(client, case, reason, **data):
    """Post the action of *case*, require the fixed text of *reason*, and require that no mapping changed."""
    before = [_stored(obj) for obj in case.objects]
    text = _post(client, case.view, **{**case.data, **data})
    assert REFUSALS[reason] in text
    assert [_stored(obj) for obj in case.objects] == before
    return text


def _log_in_without_vm_access(client):
    client.force_login(make_user_with_perms("identity-action-limited", [("view", Device), ("change", Device)]))


def _hold_oob_ip(address=ADDRESS):
    """Give the address of a row to the OOB port of a Device that no action names."""
    holder = make_device(HIDDEN)
    holder.oob_ip = ip_on(holder, f"{address}/32", "mgmt0")
    holder.save()
    return holder


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
class TestEachAction:
    @pytest.mark.parametrize("build", CASES)
    def test_a_row_that_can_have_the_role_is_linked(self, client, server, build):
        case = build(server)
        _serve(server, **case.row)

        _post(client, case.view, **case.data)

        assert _stored(case.target) == case.linked

    @pytest.mark.parametrize("build", CASES)
    def test_a_row_at_the_oob_ip_of_another_device_is_refused(self, client, server, build):
        case = build(server)
        holder = _hold_oob_ip()
        _serve(server, **case.row)

        text = _refused(client, case, Reason.FOREIGN_CONTROLLER_ADDRESS)

        assert holder.name not in text

    @pytest.mark.parametrize("build", [_Promote, _Merge])
    def test_a_moved_id_is_decided_on_its_own_live_row(self, client, server, build):
        case = build(server)
        _serve(server, **case.row)
        (row,) = case.moved.values()
        _hold_oob_ip(row["ip"])

        _refused(client, case, Reason.FOREIGN_CONTROLLER_ADDRESS)

    @pytest.mark.parametrize("build", [_Promote, _Merge])
    def test_a_moved_id_without_a_live_row_is_refused(self, client, server, build):
        case = build(server)
        _serve(server, **case.row)
        (device_id,) = case.moved
        server.register(f"/api/v0/devices/{device_id}", {"status": "error"}, status=404, method="GET")
        before = [_stored(obj) for obj in case.objects]

        text = _post(client, case.view, **case.data)

        assert "Device not found in LibreNMS." in text
        assert [_stored(obj) for obj in case.objects] == before

    @pytest.mark.parametrize("build", [_Promote, _Merge])
    def test_a_moved_id_that_a_third_object_also_holds_is_refused(self, client, server, build):
        """The user of this request may not view the third object, so the text does not name it."""
        case = build(server)
        _log_in_without_vm_access(client)
        _serve(server, **case.row)
        (device_id,) = case.moved
        seed_mapping(make_vm(HIDDEN), SERVER, own=device_id)

        _refused(client, case, Reason.IDENTITY_OWNED)

    @pytest.mark.parametrize("build", [_Link, _Promote])
    def test_a_controller_type_is_no_host(self, client, server, build):
        case = build(server)
        _serve(server, **{**case.row, "os": "ilo"})

        _refused(client, case, Reason.CONTROLLER_TYPE)

    def test_a_merge_does_not_make_a_controller_the_host(self, client, server):
        """The winner has no link, so the donor's ID becomes its host ID."""
        case = _Merge(server)
        seed_stored_mapping(case.target, {}, save=True)
        _serve(server, **case.row)
        _serve(server, DONOR_ID, hostname=case.donor.name, os="ilo", ip="198.51.100.73")

        _refused(client, case, Reason.CONTROLLER_TYPE)

    @pytest.mark.parametrize("build", [_Link, _AddAsOOB, _Promote])
    def test_an_id_that_another_object_got_after_the_match_is_refused(self, client, server, build, monkeypatch):
        """The user of this request may not view the owner, so the text does not name it."""
        from netbox_librenms_plugin.librenms_api import LibreNMSAPI

        case = build(server)
        _serve(server, **case.row)
        owner = make_vm(HIDDEN)
        _log_in_without_vm_access(client)
        read = LibreNMSAPI.get_device_inventory

        def bind_during_the_read(api, *args, **kwargs):
            result = read(api, *args, **kwargs)
            seed_mapping(owner, SERVER, own=ROW_ID)
            return result

        monkeypatch.setattr(LibreNMSAPI, "get_device_inventory", bind_during_the_read)

        text = _refused(client, case, Reason.IDENTITY_OWNED)

        assert owner.name not in text
        assert _stored(owner) == {SERVER: ROW_ID}

    @pytest.mark.parametrize("build", CASES)
    def test_a_row_without_an_address_needs_the_answer_of_the_user(self, client, server, build):
        case = build(server)
        _serve(server, **{**case.row, "ip": ""})

        _refused(client, case, Reason.ADDRESS_UNKNOWN)
        _post(client, case.view, **case.data, **{f"declared_{ROW_ID}": case.role or "host"})

        assert _stored(case.target) == case.linked

    @pytest.mark.parametrize("build", [_Promote, _Merge])
    def test_a_stored_link_that_an_action_moves_needs_no_address(self, client, server, build):
        case = build(server)
        _serve(server, **case.row)
        for device_id, row in case.moved.items():
            _serve(server, device_id, **{**row, "ip": ""})

        _post(client, case.view, **case.data)

        assert _stored(case.target) == case.linked

    def test_the_promoted_host_needs_an_address_or_the_answer(self, client, server):
        case = _Promote(server)
        _serve(server, HOST_ID, **{**case.moved[HOST_ID], "ip": ""})
        _serve(server, **{**case.row, "ip": ""})

        _refused(client, case, Reason.ADDRESS_UNKNOWN)
        _refused(client, case, Reason.CONTROLLER_TYPE, **{f"declared_{ROW_ID}": "controller"})
        _post(client, case.view, **case.data, **{f"declared_{ROW_ID}": "host"})

        assert _stored(case.target) == case.linked

    @pytest.mark.parametrize(
        ("build", "declared", "reason"),
        [(_Link, "controller", Reason.CONTROLLER_TYPE), (_AddAsOOB, "host", Reason.ADDRESS_UNKNOWN)],
    )
    def test_the_answer_for_the_other_role_does_not_help(self, client, server, build, declared, reason):
        case = build(server)
        _serve(server, **{**case.row, "ip": ""})

        _refused(client, case, reason, **{f"declared_{ROW_ID}": declared})


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
class TestTheTargetComesFromTheLiveRow:
    """The cached search row matches the Device, and the live row does not."""

    def _cache(self, row):
        cache.set(get_import_device_cache_key(ROW_ID, SERVER), {"device_id": ROW_ID, "ip": ADDRESS, **row}, 300)

    @pytest.mark.parametrize("build", CASES)
    def test_a_match_of_only_the_cached_row_is_refused(self, client, server, build):
        case = build(server)
        self._cache({"os": "ios", "hardware": "Test chassis", "version": "", **case.row})
        _serve(server, hostname="renamed.example.net", serial="OTHER-SERIAL")
        before = [_stored(obj) for obj in case.objects]

        _post(client, case.view, **case.data)

        assert [_stored(obj) for obj in case.objects] == before

    @pytest.mark.parametrize(
        ("view", "data"),
        [
            (LINK, {"action": "sync_platform"}),
            ("create_platform_from_import", {"platform_name": "Live OS", "librenms_os": "ios"}),
        ],
    )
    def test_a_field_write_needs_the_live_match(self, client, server, view, data):
        device = make_device("cached.example.net")
        if view == LINK:
            Platform.objects.create(name="ios", slug="ios")
        self._cache({"hostname": device.name, "serial": "", "os": "ios", "hardware": "Test chassis", "version": ""})
        _serve(server, hostname="renamed.example.net")

        _post(client, view, existing_device_id=str(device.pk), device_pk=str(device.pk), **data)

        stored = Device.objects.get(pk=device.pk)
        assert (stored.name, stored.platform) == ("cached.example.net", None)

    @pytest.mark.parametrize("action", ["sync_name", "sync_serial", "update_type", "sync_device_type"])
    def test_a_field_write_refuses_the_row_of_a_controller(self, client, server, action):
        device = seed_mapping(make_device("field-host"), SERVER, own=ROW_ID)
        _hold_oob_ip()
        _serve(server, hostname="field-bmc.example.net", serial="BMC-SERIAL")

        text = _post(client, LINK, action=action, existing_device_id=str(device.pk), force="on")

        stored = Device.objects.get(pk=device.pk)
        assert REFUSALS[Reason.FOREIGN_CONTROLLER_ADDRESS] in text
        assert (stored.name, stored.serial, stored.device_type) == ("field-host", "", device.device_type)

    def test_a_legacy_conversion_refuses_the_row_of_a_controller(self, client, server):
        device = make_device("legacy.example.net", serial=SERIAL, librenms_cf=ROW_ID)
        _hold_oob_ip()
        _serve(server, hostname=device.name, serial=SERIAL)

        text = _post(client, LINK, action="migrate_librenms_id", existing_device_id=str(device.pk))

        assert REFUSALS[Reason.FOREIGN_CONTROLLER_ADDRESS] in text
        assert _stored(device) == ROW_ID


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
class TestAChassisHasOneLinkHolder:
    def test_an_attach_to_a_member_is_stored_on_the_link_holder(self, client, server):
        holder = seed_mapping(make_device("chassis-holder"), SERVER, own=HOST_ID)
        member = make_device("chassis-member", serial=SERIAL)
        make_virtual_chassis("identity-action-vc", holder, member)
        _serve(server, hostname="chassis-bmc.example.net", serial=SERIAL, os="idrac")

        _post(client, OOB, existing_device_id=str(member.pk))

        assert _stored(holder) == {SERVER: {"id": HOST_ID, "oob": {"id": ROW_ID, "type": "idrac"}}}
        assert _stored(member) is None

    @pytest.mark.parametrize("action", ["link", "update", "update_serial", "sync_name"])
    def test_a_member_beside_a_link_holder_is_refused(self, client, server, action):
        holder = seed_mapping(make_device(HIDDEN), SERVER, own=HOST_ID)
        member = make_device("member.example.net")
        make_virtual_chassis("identity-action-vc", holder, member)
        _serve(server, hostname=member.name, serial=SERIAL)

        text = _post(client, LINK, action=action, existing_device_id=str(member.pk))

        assert REFUSALS[Reason.LINK_HELD_ELSEWHERE] in text
        assert holder.name not in text
        assert (_stored(member), Device.objects.get(pk=member.pk).serial) == (None, "")


def _link(device, device_id, *, server=SERVER):
    """Link *device* in the current transaction through the builder and the persistence of every writer."""
    row = Device.objects.get(pk=device.pk)
    persist_mapping(row, own_id_change(row, server, device_id), write=_write)


def _write(row, fields):
    row.save(update_fields=[*fields])


def _in_another_session(work):
    """Run *work* in a thread with its own database session, and return its result."""
    (result,) = run_in_threads(work, barriers=(), timeout=60)
    return result


@transactional_db_with_all_apps()
class TestTwoFirstLinksInOneChassis:
    """Two sessions link two members of one chassis to two LibreNMS devices, so no ID claim separates them."""

    @pytest.fixture
    def members(self):
        members = [make_device(f"two-links-{number}.example.net") for number in (1, 2)]
        make_virtual_chassis("two-links-vc", *members)
        return members

    def test_the_second_link_asks_for_a_retry_and_then_refuses(self, client, server, user, members):
        first, second = members
        _serve(server, hostname=second.name)
        data = {"action": "link", "existing_device_id": str(second.pk)}

        with transaction.atomic():
            _link(first, HOST_ID)
            during = _in_another_session(lambda: _post(client, LINK, **data))

        assert TRY_AGAIN_MESSAGE in during
        assert _stored(second) is None
        assert REFUSALS[Reason.LINK_HELD_ELSEWHERE] in _post(client, LINK, **data)
        assert _stored(second) is None
        assert _stored(first) == {SERVER: HOST_ID}

    def test_a_verdict_from_before_the_other_link_is_no_permission(self, members):
        first, second = members

        with pytest.raises(ChassisLinksChanged), transaction.atomic():
            change = own_id_change(second, SERVER, ROW_ID)
            _in_another_session(lambda: _commit_link(first, HOST_ID))
            persist_mapping(second, change, write=_write)

        assert _stored(second) is None

    def test_a_link_on_another_server_does_not_wait(self, members):
        first, second = members

        with transaction.atomic():
            _link(first, HOST_ID, server="other")
            _in_another_session(lambda: _commit_link(second, ROW_ID))

        assert _stored(second) == {SERVER: ROW_ID}

    def test_a_change_of_the_id_of_the_holder_does_not_wait(self, members):
        first, _second = members
        _commit_link(first, HOST_ID)

        with transaction.atomic(), connection.cursor() as cursor:
            identity = f"netbox-librenms-plugin:chassis-links:{SERVER}:{first.virtual_chassis_id}"
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [advisory_lock_key(identity)])
            _in_another_session(lambda: _commit_link(first, ROW_ID))

        assert _stored(first) == {SERVER: ROW_ID}


def _commit_link(device, device_id):
    with transaction.atomic():
        _link(device, device_id)
