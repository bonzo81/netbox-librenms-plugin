"""Real-model coverage for virtual chassis creation and naming helpers."""

import pytest

from netbox_librenms_plugin.tests.conftest import transactional_db_with_all_apps


@pytest.mark.django_db
class TestCreateVirtualChassisWithMembers:
    @staticmethod
    def _create(tag, members, *, server_key="default", master_serial="MASTER"):
        from netbox_librenms_plugin.tests.conftest import create_prepared_stack, make_device

        master = make_device(f"{tag}-master", serial=master_serial)
        master_row = {"serial": master_serial, "position": 1, "name": "Master"}
        virtual_chassis = create_prepared_stack(
            master, [master_row, *members], {"device_id": master.pk}, server_key=server_key
        )
        return master, virtual_chassis

    @pytest.mark.parametrize("second", [1, None, "2"], ids=["shared", "missing", "text"])
    def test_a_stack_whose_positions_are_not_numbered_for_import_is_refused_before_any_write(self, second):
        """Creation writes the prepared numbers; it never numbers a stack itself."""
        from dcim.models import VirtualChassis

        from netbox_librenms_plugin.import_utils.virtual_chassis import create_virtual_chassis_with_members
        from netbox_librenms_plugin.tests.conftest import make_device

        master = make_device("unnumbered-stack-master", serial="MASTER")
        members = [
            {"serial": "MASTER", "position": 1, "name": "Master", "is_master": True},
            {"serial": "MEMBER-2", "position": second, "name": "Member 2", "is_master": False},
        ]
        prepared = {"members": members, "device_type_id": master.device_type_id}

        with pytest.raises(ValueError, match="not numbered for import"):
            create_virtual_chassis_with_members(master, prepared, {"device_id": master.pk}, master_member=members[0])

        assert not VirtualChassis.objects.exists()

    def test_a_stack_prepared_for_another_device_type_is_refused_before_any_write(self):
        from dcim.models import DeviceType, VirtualChassis

        from netbox_librenms_plugin.import_utils.virtual_chassis import create_virtual_chassis_with_members
        from netbox_librenms_plugin.tests.conftest import make_device, prepared_stack

        master = make_device("other-type-stack-master", serial="MASTER")
        prepared, master_member = prepared_stack(
            master, [{"serial": "MASTER", "position": 1}, {"serial": "MEMBER-2", "position": 2}]
        )
        other = DeviceType.objects.create(manufacturer=master.device_type.manufacturer, model="Other", slug="other")

        with pytest.raises(ValueError, match="another device type"):
            create_virtual_chassis_with_members(
                master, {**prepared, "device_type_id": other.pk}, {"device_id": master.pk}, master_member=master_member
            )

        assert not VirtualChassis.objects.exists()

    @pytest.mark.parametrize("edit", ["rule-deleted", "type-renamed"])
    def test_a_stack_prepared_under_another_numbering_mode_is_refused_before_any_write(self, edit):
        """The rule numbered the stack from 1; a later rule or model edit gives the type the reported numbers."""
        import re

        from dcim.models import Device, DeviceType, VirtualChassis

        from netbox_librenms_plugin.import_utils.virtual_chassis import (
            STACK_NUMBERING_CHANGED,
            StackRefused,
            create_virtual_chassis_with_members,
        )
        from netbox_librenms_plugin.models import VCMemberNumberingRule
        from netbox_librenms_plugin.tests.conftest import make_device, prepared_stack

        master = make_device("numbering-changed-master", serial="MASTER")
        rule = VCMemberNumberingRule.objects.create(
            manufacturer=master.device_type.manufacturer,
            device_type_pattern=re.escape(master.device_type.model),
            numbering_mode="one_based",
        )
        prepared, master_member = prepared_stack(
            master, [{"serial": "MASTER", "position": 0}, {"serial": "MEMBER-2", "position": 1}]
        )
        assert [member["position"] for member in prepared["members"]] == [1, 2]
        if edit == "rule-deleted":
            rule.delete()
        else:
            DeviceType.objects.filter(pk=master.device_type_id).update(model="Renamed numbering type")
        devices_before = Device.objects.count()

        with pytest.raises(StackRefused, match=re.escape(STACK_NUMBERING_CHANGED)):
            create_virtual_chassis_with_members(master, prepared, {"device_id": master.pk}, master_member=master_member)

        assert not VirtualChassis.objects.exists()
        assert Device.objects.count() == devices_before

    def test_two_rows_with_the_master_serial_name_no_master(self):
        """No single member is the master, so the import creates no chassis and no duplicate device."""
        from netbox_librenms_plugin.import_utils.virtual_chassis import identify_vc_master
        from netbox_librenms_plugin.serial_identity import SerialRules

        members = [
            {"serial": "MASTER", "position": 1, "name": "Master"},
            {"serial": "MASTER", "position": 2, "name": "Duplicate master"},
            {"serial": "MEMBER", "position": 3, "name": "Member"},
        ]

        assert identify_vc_master(members, "MASTER", SerialRules.load().context(None)) is None

    def test_server_key_is_part_of_domain(self):
        master, virtual_chassis = self._create("server-domain", [], server_key="production")

        assert virtual_chassis.domain == f"librenms-production-{master.pk}"

    def test_omitted_server_key_uses_plain_domain_prefix(self):
        master, virtual_chassis = self._create("default-domain", [], server_key=None)

        assert virtual_chassis.domain == f"librenms-{master.pk}"


@pytest.mark.django_db
class TestStackMemberSerials:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [(0, "0"), (123456, "123456"), (None, ""), ("-", ""), ("  SN-1  ", "SN-1")],
    )
    def test_member_creation_normalizes_serials(self, value, expected):
        from netbox_librenms_plugin.tests.conftest import create_prepared_stack, make_device

        master = make_device("serial-boundary-master", serial="MASTER")
        members = [
            {"serial": "MASTER", "position": 1, "name": "Master"},
            {"serial": value, "position": 2, "name": "Member 2"},
        ]
        virtual_chassis = create_prepared_stack(master, members, {"device_id": master.pk}, server_key="default")

        assert virtual_chassis.members.count() == 2
        assert virtual_chassis.members.get(vc_position=2).serial == expected

    def test_numeric_member_serials_that_compare_equal_keep_their_own_text(self):
        """The JSON numbers 123 and 123.0 are one Python dict key, but "123.0" is a serial another device holds."""
        from dcim.models import Device

        from netbox_librenms_plugin.tests.conftest import create_prepared_stack, make_device

        make_device("numeric-serial-holder", serial="123.0")
        master = make_device("numeric-serial-master", serial="MASTER")
        members = [
            {"serial": "MASTER", "position": 1, "name": "Master"},
            {"serial": 123, "position": 2, "name": "Member 2"},
            {"serial": 123.0, "position": 3, "name": "Member 3"},
        ]

        virtual_chassis = create_prepared_stack(master, members, {"device_id": master.pk}, server_key="default")

        assert sorted(virtual_chassis.members.values_list("serial", flat=True)) == ["123", "MASTER"]
        assert Device.objects.filter(serial="123.0").count() == 1


@pytest.mark.parametrize("serials", [["OTHER", "MEMBER"], ["MASTER", "MASTER"]])
def test_the_vc_modal_explains_that_no_unique_member_matches(serials):
    from django.template.loader import render_to_string

    members = [{"name": f"Member {index}", "serial": serial} for index, serial in enumerate(serials)]
    content = render_to_string(
        "netbox_librenms_plugin/htmx/device_vc_details.html",
        {
            "libre_device": {"hostname": "test-device"},
            "vc_data": {
                "is_stack": True,
                "numbering_available": True,
                "master_identified": False,
                "member_count": 2,
                "members": members,
            },
        },
    )

    assert "No unique member matches the device serial" in content


def _register_inventory(live_librenms, device_id, root, children):
    live_librenms.server.register(
        f"/api/v0/devices/{device_id}", {"status": "ok", "devices": [{"device_id": device_id, "hostname": "vc-rules"}]}
    )
    live_librenms.server.vc_inventory_callable(device_id, [root], {root["entPhysicalIndex"]: children})


def _row(index, row_class, descr, serial=""):
    return {
        "entPhysicalIndex": index,
        "entPhysicalClass": row_class,
        "entPhysicalDescr": descr,
        "entPhysicalName": descr,
        "entPhysicalSerialNum": serial,
        "entPhysicalParentRelPos": index - 1,
    }


@pytest.mark.django_db
@pytest.mark.parametrize("root_descr", ["Chassis", "Juniper EX4400 Virtual Chassis"], ids=["chassis", "junos-root"])
def test_a_root_with_one_psu_is_no_stack_beside_a_broken_serial_rule(live_librenms, root_descr):
    """The shape is no stack before any serial is compared, so a broken rule of another manufacturer is not read."""
    from netbox_librenms_plugin.import_utils.virtual_chassis import detect_virtual_chassis_from_inventory
    from netbox_librenms_plugin.tests.test_coverage_device_operations import _broken_serial_rule

    _broken_serial_rule("vc-psu")
    _register_inventory(
        live_librenms, 7101, _row(1, "chassis", root_descr, "ROOT-7101"), [_row(2, "powerSupply", "PSU 0")]
    )

    assert detect_virtual_chassis_from_inventory(live_librenms.api, 7101) is None


def _junos_inventory(live_librenms, device_id, root_serial):
    """Register a Junos VC whose FPCs report FPC-A and FPC-B, under a root that reports *root_serial*."""
    fpcs = [
        _row(2, "container", "FPC: EX4400 @ 0/*/*", f"FPC-A-{device_id}"),
        _row(3, "container", "FPC: EX4400 @ 1/*/*", f"FPC-B-{device_id}"),
    ]
    _register_inventory(
        live_librenms, device_id, _row(1, "chassis", "Juniper EX4400 Virtual Chassis", root_serial), fpcs
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("root_serial", "repaired", "is_stack"),
    [("FPC-A-7102", False, True), ("ZZ FPC-A-7102", False, False), ("ZZ FPC-A-7102", True, True)],
    ids=["global-rules-decide", "broken-rule-decides", "repaired-rule-decides"],
)
def test_a_junos_fpc_decision_reads_a_broken_rule_only_when_it_needs_it(live_librenms, root_serial, repaired, is_stack):
    """The global rules explain the first stack; only the vendor chain can explain the prefixed root, so it decides."""
    from netbox_librenms_plugin.import_utils.virtual_chassis import detect_virtual_chassis_from_inventory
    from netbox_librenms_plugin.models import HIDDEN_RULE_ERROR_MESSAGE, NormalizationRule
    from netbox_librenms_plugin.tests.test_coverage_device_operations import _broken_serial_rule

    rule = _broken_serial_rule("vc-fpc")
    if repaired:
        NormalizationRule.objects.filter(pk=rule.pk).update(match_pattern=r"^ZZ (.+)$", replacement=r"\1")
    _junos_inventory(live_librenms, 7102, root_serial)

    result = detect_virtual_chassis_from_inventory(live_librenms.api, 7102)

    assert bool(result and result["is_stack"]) is is_stack
    if is_stack:
        assert [member["serial"] for member in result["members"]] == ["FPC-A-7102", "FPC-B-7102"]
    else:
        # The rule error, not any other failure: the import marks a NetBox failure and names no rule.
        assert (result["detection_failed"], result["netbox_failed"]) == (True, True)
        assert result["detection_error"] == HIDDEN_RULE_ERROR_MESSAGE


@pytest.mark.django_db
@pytest.mark.parametrize("failure", ["rule-read", "rule-error"])
def test_a_netbox_failure_stays_a_netbox_failure_when_the_cleanup_fails(live_librenms, monkeypatch, failure):
    """Redis refuses the cleanup after a NetBox failure; the device still reports a NetBox failure, not LibreNMS."""
    from django.core.cache import cache
    from django.db import DatabaseError
    from redis.exceptions import ConnectionError as RedisConnectionError

    from netbox_librenms_plugin.import_utils import virtual_chassis as vc_module
    from netbox_librenms_plugin.tests.test_coverage_device_operations import _broken_serial_rule

    _broken_serial_rule("vc-cleanup")
    _junos_inventory(live_librenms, 7103, "ZZ FPC-A-7103")
    if failure == "rule-read":

        def refuse(*_args, **_kwargs):
            raise DatabaseError("the serial rules could not be read")

        # The database is the boundary that fails here.
        monkeypatch.setattr(vc_module, "_vc_cache_key", refuse)

    class _DeleteRefusingCache:
        def __getattr__(self, name):
            return getattr(cache, name)

        def delete_pattern(self, *_args, **_kwargs):
            raise RedisConnectionError("the cache delete failed")

    # Redis is a true external boundary: only its delete fails.
    monkeypatch.setattr(vc_module, "cache", _DeleteRefusingCache())

    detection = vc_module.get_virtual_chassis_data(live_librenms.api, 7103, force_refresh=True)

    assert (detection["detection_failed"], detection.get("netbox_failed")) == (True, True)


@transactional_db_with_all_apps()
def test_member_creation_reads_the_master_maker_under_the_type_row_lock():
    """A maker change of the master type after the context read must wait, or "XMEMBER" would duplicate "MEMBER"."""
    from dcim.models import Device, DeviceType, Manufacturer
    from django.db import OperationalError, connection

    from netbox_librenms_plugin.import_utils.virtual_chassis import create_virtual_chassis_with_members
    from netbox_librenms_plugin.models import NormalizationRule
    from netbox_librenms_plugin.tests.conftest import make_device, prepared_stack
    from netbox_librenms_plugin.tests.lock_conflict_helpers import second_connection

    make_device("vc-type-race-holder", serial="MEMBER-VC-RACE")
    master = make_device("vc-type-race-master", serial="MASTER-VC-RACE")
    plain_maker = Manufacturer.objects.create(name="VC race plain maker", slug="vc-race-plain-maker")
    rule_maker = Manufacturer.objects.create(name="VC race rule maker", slug="vc-race-rule-maker")
    NormalizationRule.objects.create(
        scope="serial", match_pattern=r"^X(.+)$", replacement=r"\1", manufacturer=rule_maker
    )
    master.device_type = DeviceType.objects.create(
        manufacturer=plain_maker, model="VC race model", slug="vc-race-model"
    )
    master.save()
    members = [{"serial": "MASTER-VC-RACE", "position": 1}, {"serial": "XMEMBER-VC-RACE", "position": 2}]
    prepared, master_member = prepared_stack(master, members)
    attempts = []

    def change_after_the_type_read(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if not attempts and 'FROM "dcim_devicetype"' in sql and connection.in_atomic_block:
            with second_connection() as other, other.cursor() as cursor:
                cursor.execute("SET lock_timeout = '200ms'")
                try:
                    cursor.execute(
                        'UPDATE "dcim_devicetype" SET "manufacturer_id" = %s WHERE id = %s',
                        [rule_maker.pk, master.device_type_id],
                    )
                except OperationalError as exc:
                    # Only a lock timeout proves the wait; any other error fails the test.
                    if getattr(exc.__cause__, "sqlstate", None) != "55P03":
                        raise
                    attempts.append("waited")
                else:
                    other.commit()
                    attempts.append("committed")
        return result

    with connection.execute_wrapper(change_after_the_type_read):
        chassis = create_virtual_chassis_with_members(
            master, prepared, {"device_id": 7103}, server_key="default", master_member=master_member
        )

    # The type row lock holds the maker that decided the member context until the members exist.
    assert attempts == ["waited"]
    assert DeviceType.objects.get(pk=master.device_type_id).manufacturer_id == plain_maker.pk
    assert sorted(chassis.members.values_list("serial", flat=True)) == ["MASTER-VC-RACE", "XMEMBER-VC-RACE"]
    assert Device.objects.filter(serial="MEMBER-VC-RACE").count() == 1
