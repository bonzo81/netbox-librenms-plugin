"""
An import action links a LibreNMS device to a NetBox object only when the live row can have that role.

Each test posts to a real view, with the database and the LibreNMS stub. The cached search row is no evidence.
"""

import pytest
from dcim.models import Device, DeviceType, Platform
from django.core.cache import cache
from django.db import connection, transaction

from netbox_librenms_plugin.identity_rule import REFUSALS, Reason
from netbox_librenms_plugin.import_utils import get_import_device_cache_key
from netbox_librenms_plugin.server_mappings import (
    MERGE_PREVIOUS_WINNER,
    MIGRATED_TO_FIELD,
    ChassisLinksChanged,
    persist_mapping,
)
from netbox_librenms_plugin.tests.conftest import (
    bind_librenms_server,
    make_device,
    make_superuser,
    make_virtual_chassis,
    make_vm,
    run_in_threads,
    transactional_db_with_all_apps,
)
from netbox_librenms_plugin.tests.import_action_cases import (
    ADDRESS,
    CASES,
    DONOR_ID,
    HIDDEN,
    HOST_ID,
    LINK,
    OOB,
    ROW_ID,
    SERIAL,
    SERVER,
    AttachCase,
    LinkCase,
    MergeCase,
    PromoteCase,
    hold_oob_ip,
    post,
    refused,
    serve,
    stored,
)
from netbox_librenms_plugin.tests.mapping_fixtures import (
    migration_marker,
    own_id_change,
    retire_into,
    seed_mapping,
    seed_stored_mapping,
)
from netbox_librenms_plugin.tests.view_test_helpers import with_shown, make_user_with_perms
from netbox_librenms_plugin.transactions import TRY_AGAIN_MESSAGE
from netbox_librenms_plugin.utils import advisory_lock_key
from netbox_librenms_plugin.views.imports.offers import NOT_OFFERED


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


def _log_in_without_vm_access(client):
    client.force_login(make_user_with_perms("identity-action-limited", [("view", Device), ("change", Device)]))


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
class TestEachAction:
    @pytest.mark.parametrize("build", CASES)
    def test_a_row_that_can_have_the_role_is_linked(self, client, server, build):
        case = build(server)
        serve(server, **case.row)

        post(client, case.view, **case.data)

        assert stored(case.target) == case.linked

    @pytest.mark.parametrize("build", CASES)
    def test_a_row_at_the_oob_ip_of_another_device_is_refused(self, client, server, build):
        case = build(server)
        holder = hold_oob_ip()
        serve(server, **case.row)

        text = refused(client, case, Reason.FOREIGN_CONTROLLER_ADDRESS)

        assert holder.name not in text

    @pytest.mark.parametrize("build", [PromoteCase, MergeCase])
    def test_a_moved_id_is_decided_on_its_own_live_row(self, client, server, build):
        case = build(server)
        serve(server, **case.row)
        (row,) = case.moved.values()
        hold_oob_ip(row["ip"])

        refused(client, case, Reason.FOREIGN_CONTROLLER_ADDRESS)

    @pytest.mark.parametrize("build", [PromoteCase, MergeCase])
    def test_a_moved_id_without_a_live_row_is_refused(self, client, server, build):
        case = build(server)
        serve(server, **case.row)
        (device_id,) = case.moved
        server.register(f"/api/v0/devices/{device_id}", {"status": "error"}, status=404, method="GET")
        before = [stored(obj) for obj in case.objects]

        text = post(client, case.view, **case.data)

        assert "Device not found in LibreNMS." in text
        assert [stored(obj) for obj in case.objects] == before

    @pytest.mark.parametrize("build", [PromoteCase, MergeCase])
    def test_a_moved_id_that_a_third_object_also_holds_is_refused(self, client, server, build):
        """The user of this request may not view the third object, so the text does not name it."""
        case = build(server)
        _log_in_without_vm_access(client)
        serve(server, **case.row)
        (device_id,) = case.moved
        seed_mapping(make_vm(HIDDEN), SERVER, own=device_id)

        refused(client, case, Reason.IDENTITY_OWNED)

    @pytest.mark.parametrize("build", [LinkCase, PromoteCase])
    def test_a_controller_type_is_no_host(self, client, server, build):
        case = build(server)
        serve(server, **{**case.row, "os": "ilo"})

        refused(client, case, Reason.CONTROLLER_TYPE)

    def test_a_merge_does_not_make_a_controller_the_host(self, client, server):
        """The winner has no link, so the donor's ID becomes its host ID."""
        case = MergeCase(server)
        seed_stored_mapping(case.target, {}, save=True)
        serve(server, **case.row)
        serve(server, DONOR_ID, hostname=case.donor.name, os="ilo", ip="198.51.100.73")

        refused(client, case, Reason.CONTROLLER_TYPE)

    @pytest.mark.parametrize("side", ["target", "donor"])
    def test_a_merge_of_a_split_chassis_is_refused(self, client, server, side):
        case = MergeCase(server)
        sibling = seed_mapping(make_device("split-sibling"), SERVER, oob=DONOR_ID + 1)
        make_virtual_chassis("split-chassis", getattr(case, side), sibling)
        serve(server, **case.row)

        refused(client, case, Reason.CHASSIS_SPLIT)

        assert stored(sibling) == {SERVER: {"oob": {"id": DONOR_ID + 1, "type": "oob"}}}

    @pytest.mark.parametrize("side", ["target", "donor"])
    def test_a_merge_of_a_chassis_that_another_request_splits_is_refused(self, client, server, side):
        """The sibling gets its link after the offer, before the merge locks the members."""
        case = MergeCase(server)
        sibling = make_device("split-sibling")
        make_virtual_chassis("split-chassis", getattr(case, side), sibling)
        serve(server, **case.row)
        split = []

        def split_the_chassis(execute, sql, params, many, context):
            if "FOR UPDATE" in sql and not split:
                split.append(True)
                seed_mapping(sibling, SERVER, oob=DONOR_ID + 1)
            return execute(sql, params, many, context)

        with connection.execute_wrapper(split_the_chassis):
            refused(client, case, Reason.CHASSIS_SPLIT)

        assert split

    @pytest.mark.parametrize("when", ["before the preview", "before the lock"])
    @pytest.mark.parametrize(
        ("build", "side"), [*((build, "target") for build in CASES), (MergeCase, "donor")], ids=lambda value: str(value)
    )
    def test_a_chassis_that_a_merge_retired_takes_part_in_no_action(self, client, server, build, side, when):
        """A merge marks the member that held the link, so the marker can be on a member that no action names."""
        case = build(server)
        winner, sibling = make_device("retired-winner"), make_device("retired-sibling")
        make_virtual_chassis("retired-chassis", getattr(case, side), sibling)
        serve(server, **case.row)
        marked = []

        def mark(execute, sql, params, many, context):
            if "FOR UPDATE" in sql and not marked:
                marked.append(True)
                retire_into(sibling, winner, SERVER)
            return execute(sql, params, many, context)

        if when == "before the preview":
            retire_into(sibling, winner, SERVER)
            refused(client, case, Reason.MERGED)
        else:
            with connection.execute_wrapper(mark):
                refused(client, case, Reason.MERGED)
            assert marked

        assert stored(sibling) == {SERVER: {MIGRATED_TO_FIELD: migration_marker(winner, SERVER)}}

    def test_a_retry_of_a_merge_writes_nothing(self, client, server):
        case = MergeCase(server)
        serve(server, **case.row)
        post(client, case.view, **case.data)
        assert stored(case.donor)[SERVER][MIGRATED_TO_FIELD]["device_id"] == case.target.pk

        refused(client, case, Reason.MERGED)

    @pytest.mark.parametrize("member", [False, True], ids=["donor", "chassis member"])
    def test_the_winner_of_an_earlier_merge_is_no_donor(self, client, server, member):
        """The marker of the first donor would then name a retired device."""
        case = MergeCase(server)
        winner = case.donor
        if member:
            winner = make_device("chain-member")
            make_virtual_chassis("chain-chassis", case.donor, winner)
        first_donor = retire_into(make_device("chain-first-donor"), winner, SERVER)
        serve(server, **case.row)
        before = [stored(obj) for obj in case.objects]

        text = post(client, case.view, **case.data)

        assert MERGE_PREVIOUS_WINNER in text
        assert [stored(obj) for obj in case.objects] == before
        assert stored(first_donor)[SERVER][MIGRATED_TO_FIELD]["device_id"] == winner.pk

    @pytest.mark.parametrize("build", [LinkCase, AttachCase, PromoteCase])
    def test_an_id_that_another_object_got_after_the_match_is_refused(self, client, server, build, monkeypatch):
        """The user of this request may not view the owner, so the text does not name it."""
        from netbox_librenms_plugin.librenms_api import LibreNMSAPI

        case = build(server)
        serve(server, **case.row)
        owner = make_vm(HIDDEN)
        _log_in_without_vm_access(client)
        shown = with_shown(client, ROW_ID, {"server_key": SERVER})
        read = LibreNMSAPI.get_device_inventory

        def bind_during_the_read(api, *args, **kwargs):
            result = read(api, *args, **kwargs)
            seed_mapping(owner, SERVER, own=ROW_ID)
            return result

        monkeypatch.setattr(LibreNMSAPI, "get_device_inventory", bind_during_the_read)

        text = refused(client, case, Reason.IDENTITY_OWNED, **shown)

        assert owner.name not in text
        assert stored(owner) == {SERVER: ROW_ID}

    @pytest.mark.parametrize("build", CASES)
    def test_a_row_without_an_address_needs_the_answer_of_the_user(self, client, server, build):
        case = build(server)
        serve(server, **{**case.row, "ip": ""})

        refused(client, case, Reason.ADDRESS_UNKNOWN)
        post(client, case.view, **case.data, **{f"declared_{ROW_ID}": case.role or "host"})

        assert stored(case.target) == case.linked

    @pytest.mark.parametrize("build", [PromoteCase, MergeCase])
    def test_a_stored_link_that_an_action_moves_needs_no_address(self, client, server, build):
        case = build(server)
        serve(server, **case.row)
        for device_id, row in case.moved.items():
            serve(server, device_id, **{**row, "ip": ""})

        post(client, case.view, **case.data)

        assert stored(case.target) == case.linked

    def test_the_promoted_host_needs_an_address_or_the_answer(self, client, server):
        case = PromoteCase(server)
        serve(server, HOST_ID, **{**case.moved[HOST_ID], "ip": ""})
        serve(server, **{**case.row, "ip": ""})

        refused(client, case, Reason.ADDRESS_UNKNOWN)
        refused(client, case, Reason.CONTROLLER_TYPE, **{f"declared_{ROW_ID}": "controller"})
        post(client, case.view, **case.data, **{f"declared_{ROW_ID}": "host"})

        assert stored(case.target) == case.linked

    @pytest.mark.parametrize(
        ("build", "declared", "reason"),
        [(LinkCase, "controller", Reason.CONTROLLER_TYPE), (AttachCase, "host", Reason.ADDRESS_UNKNOWN)],
    )
    def test_the_answer_for_the_other_role_does_not_help(self, client, server, build, declared, reason):
        case = build(server)
        serve(server, **{**case.row, "ip": ""})

        refused(client, case, reason, **{f"declared_{ROW_ID}": declared})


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
        serve(server, hostname="renamed.example.net", serial="OTHER-SERIAL")
        before = [stored(obj) for obj in case.objects]

        post(client, case.view, **case.data)

        assert [stored(obj) for obj in case.objects] == before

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
        serve(server, hostname="renamed.example.net")

        post(client, view, existing_device_id=str(device.pk), device_pk=str(device.pk), **data)

        saved = Device.objects.get(pk=device.pk)
        assert (saved.name, saved.platform) == ("cached.example.net", None)

    @pytest.mark.parametrize("action", ["sync_name", "sync_serial", "update_type"])
    def test_a_field_write_refuses_the_row_of_a_controller(self, client, server, action):
        device = seed_mapping(make_device("field-host"), SERVER, own=ROW_ID)
        DeviceType.objects.create(manufacturer=device.device_type.manufacturer, model="Row type", slug="row-type")
        hold_oob_ip()
        serve(server, hostname="field-bmc.example.net", serial="BMC-SERIAL", hardware="Row type")

        text = post(client, LINK, action=action, existing_device_id=str(device.pk), force="on")

        saved = Device.objects.get(pk=device.pk)
        assert REFUSALS[Reason.FOREIGN_CONTROLLER_ADDRESS] in text
        assert (saved.name, saved.serial, saved.device_type) == ("field-host", "", device.device_type)

    def test_a_legacy_conversion_refuses_the_row_of_a_controller(self, client, server):
        device = make_device("legacy.example.net", serial=SERIAL, librenms_cf=ROW_ID)
        hold_oob_ip()
        serve(server, hostname=device.name, serial=SERIAL)

        text = post(client, LINK, action="migrate_librenms_id", existing_device_id=str(device.pk))

        assert REFUSALS[Reason.FOREIGN_CONTROLLER_ADDRESS] in text
        assert stored(device) == ROW_ID


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
class TestAChassisHasOneLinkHolder:
    def test_an_attach_to_a_member_is_stored_on_the_link_holder(self, client, server):
        holder = seed_mapping(make_device("chassis-holder"), SERVER, own=HOST_ID)
        member = make_device("chassis-member", serial=SERIAL)
        make_virtual_chassis("identity-action-vc", holder, member)
        serve(server, hostname="chassis-bmc.example.net", serial=SERIAL, os="idrac")

        post(client, OOB, existing_device_id=str(member.pk))

        assert stored(holder) == {SERVER: {"id": HOST_ID, "oob": {"id": ROW_ID, "type": "idrac"}}}
        assert stored(member) is None

    @pytest.mark.parametrize(
        ("row", "refusal"),
        [
            ({"hostname": "member.example.net"}, REFUSALS[Reason.LINK_HELD_ELSEWHERE]),
            ({"hostname": "member.example.net", "serial": SERIAL}, REFUSALS[Reason.LINK_HELD_ELSEWHERE]),
            # The chassis is linked to another ID, so this match offers only the controller role.
            ({"hostname": "renamed.example.net", "serial": "MEMBER-SERIAL"}, NOT_OFFERED),
        ],
        ids=["same name", "other serial", "other name"],
    )
    def test_a_member_beside_a_link_holder_is_refused(self, client, server, row, refusal):
        holder = seed_mapping(make_device(HIDDEN), SERVER, own=HOST_ID)
        member = make_device("member.example.net", serial="MEMBER-SERIAL")
        make_virtual_chassis("identity-action-vc", holder, member)
        serve(server, **{"serial": "MEMBER-SERIAL", **row})

        text = post(client, LINK, action="link", existing_device_id=str(member.pk))

        assert refusal in text
        assert holder.name not in text
        assert (stored(member), Device.objects.get(pk=member.pk).serial) == (None, "MEMBER-SERIAL")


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
        serve(server, hostname=second.name)
        data = {"action": "link", "existing_device_id": str(second.pk)}

        with transaction.atomic():
            _link(first, HOST_ID)
            during = _in_another_session(lambda: post(client, LINK, **data))

        assert TRY_AGAIN_MESSAGE in during
        assert stored(second) is None
        assert REFUSALS[Reason.LINK_HELD_ELSEWHERE] in post(client, LINK, **data)
        assert stored(second) is None
        assert stored(first) == {SERVER: HOST_ID}

    def test_a_verdict_from_before_the_other_link_is_no_permission(self, members):
        first, second = members

        with pytest.raises(ChassisLinksChanged), transaction.atomic():
            change = own_id_change(second, SERVER, ROW_ID)
            _in_another_session(lambda: _commit_link(first, HOST_ID))
            persist_mapping(second, change, write=_write)

        assert stored(second) is None

    def test_a_link_on_another_server_does_not_wait(self, members):
        first, second = members

        with transaction.atomic():
            _link(first, HOST_ID, server="other")
            _in_another_session(lambda: _commit_link(second, ROW_ID))

        assert stored(second) == {SERVER: ROW_ID}

    def test_a_change_of_the_id_of_the_holder_does_not_wait(self, members):
        first, _second = members
        _commit_link(first, HOST_ID)

        with transaction.atomic(), connection.cursor() as cursor:
            identity = f"netbox-librenms-plugin:chassis-links:{SERVER}:{first.virtual_chassis_id}"
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [advisory_lock_key(identity)])
            _in_another_session(lambda: _commit_link(first, ROW_ID))

        assert stored(first) == {SERVER: ROW_ID}


def _commit_link(device, device_id):
    with transaction.atomic():
        _link(device, device_id)
