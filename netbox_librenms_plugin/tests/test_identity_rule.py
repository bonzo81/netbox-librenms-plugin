"""The identity rule: whether a LibreNMS row can be the host, or the OOB controller, of a NetBox Device or VM."""

import pytest
from dcim.models import Device, DeviceType, Platform
from virtualization.models import VirtualMachine

from netbox_librenms_plugin.constants import OOB_TYPES
from netbox_librenms_plugin.identity_rule import (
    PRECEDENCE,
    REFUSALS,
    Declared,
    Discovery,
    Kind,
    Reason,
    RowFacts,
    Signal,
    Slots,
    Transfer,
    address_scope,
    check_row,
    checked_host_row,
    host_verdict,
    merge_trigger_verdict,
    modelled_as_controller,
    oob_verdict,
    recheck,
    slots_of,
)
from netbox_librenms_plugin.server_mappings import MappingRole, assign_own, read_mapping
from netbox_librenms_plugin.tests.conftest import (
    bind_librenms_server,
    ip_on,
    make_device,
    make_interface,
    make_virtual_chassis,
    make_virtual_chassis_members,
    make_vm,
)
from netbox_librenms_plugin.tests.mapping_fixtures import (
    retire_into,
    seed_stored_mapping,
    seed_stored_mapping_row,
    stored_mapping_for_test,
)

SERVER = "default"
HOST_ID = 6101
OOB_ID = 6102
ADDRESS = "198.51.100.61"
OTHER_ADDRESS = "198.51.100.62"


def _row(device_id=HOST_ID, **fields):
    return {"device_id": device_id, "ip": ADDRESS, **fields}


def _verdict(obj, signal=Signal.NEW, **fields):
    return host_verdict(obj, SERVER, RowFacts.from_row(_row(**fields)), signal=signal)


def _set_oob_ip(device, address=ADDRESS):
    device.oob_ip = ip_on(device, f"{address}/32", "mgmt0")
    device.save()
    return device


def _link(obj, entry):
    return seed_stored_mapping(obj, {SERVER: entry}, save=True)


def _platform(name):
    return Platform.objects.create(name=name, slug=name.lower().replace(" ", "-"))


class TestRowFacts:
    """What a LibreNMS row says about the device that it describes."""

    @pytest.mark.parametrize(
        ("row", "lookup", "addresses"),
        [
            ({"ip": " 198.51.100.61 "}, None, {ADDRESS}),
            ({"ip": "2001:DB8:0:0::1"}, None, {"2001:db8::1"}),
            ({"ip": None, "hostname": ADDRESS}, None, {ADDRESS}),
            ({"ip": "", "hostname": "sw1.example.net"}, ADDRESS, {ADDRESS}),
            ({"ip": ADDRESS}, OTHER_ADDRESS, {ADDRESS, OTHER_ADDRESS}),
            ({"ip": ADDRESS}, "sw1.example.net", {ADDRESS}),
            ({"ip": 7, "hostname": ["x"], "sysName": None}, None, set()),
        ],
    )
    def test_the_addresses_are_the_ip_an_ip_hostname_and_the_lookup_address(self, row, lookup, addresses):
        assert RowFacts.from_row({"device_id": "7", **row}, lookup_address=lookup).addresses == addresses

    @pytest.mark.parametrize("device_id", [None, 0, -1, True, "abc", 7.0])
    def test_a_row_without_a_device_id_has_no_facts(self, device_id):
        with pytest.raises(ValueError):
            RowFacts.from_row({"device_id": device_id})

    def test_a_row_for_another_device_has_no_facts(self):
        with pytest.raises(ValueError):
            RowFacts.from_row(_row(), requested_id=OOB_ID)

    def test_the_facts_of_two_answers_for_one_device_add_up(self):
        first = RowFacts.from_row(_row(ip=OTHER_ADDRESS, hostname="a"))
        second = RowFacts.from_row(_row(hostname="b"))

        merged = second.merged(first)

        assert merged.addresses == {ADDRESS, OTHER_ADDRESS}
        assert set(merged.names) == {"a", "b"}
        with pytest.raises(ValueError):
            first.merged(RowFacts.from_row(_row(OOB_ID)))


def test_every_reason_has_a_place_and_a_text():
    """A reason without a place in the order would refuse without a text."""
    assert sorted(PRECEDENCE) == sorted(Reason)
    assert set(REFUSALS) == set(Reason)


@pytest.mark.django_db
class TestChassisRules:
    """One member of a virtual chassis holds every link of the chassis."""

    def test_a_second_link_holder_is_refused_with_and_without_an_owner_link(self):
        _chassis, (first, second, third) = make_virtual_chassis_members("rule-chassis", count=3)
        _link(first, 41)

        assert _verdict(third).reasons == {Reason.LINK_HELD_ELSEWHERE}

        _link(second, {"oob": {"type": "bmc"}})

        assert _verdict(third).reasons == {Reason.CHASSIS_SPLIT, Reason.LINK_HELD_ELSEWHERE}

    @pytest.mark.parametrize("unreadable", [{"oob": 7}, {"oob": [7]}])
    def test_a_stored_link_beside_an_unreadable_one_is_a_split(self, unreadable):
        _chassis, (first, second) = make_virtual_chassis_members("rule-split")
        _link(first, HOST_ID)
        _link(second, unreadable)

        assert _verdict(first, Signal.STORED).reasons == {Reason.CHASSIS_SPLIT}

    def test_an_empty_oob_dict_holds_nothing(self):
        _chassis, (first, second) = make_virtual_chassis_members("rule-empty-oob")
        _link(first, HOST_ID)
        _link(second, {"oob": {}})

        assert _verdict(first, Signal.STORED).allowed

    def test_the_controller_of_the_link_owner_is_no_host_of_a_member(self):
        """The evidence does not depend on the chassis refusal."""
        _chassis, (owner, member) = make_virtual_chassis_members("rule-owner-oob")
        _link(owner, {"id": 41, "oob": {"id": HOST_ID, "type": "bmc"}})

        verdict = _verdict(member)

        assert Reason.OWN_CONTROLLER_ID in verdict.reasons
        assert verdict.controller_evidence


@pytest.mark.django_db
class TestOwnerRule:
    """One LibreNMS device belongs to one NetBox object."""

    @pytest.mark.parametrize("entry", [HOST_ID, {"id": 1, "oob": {"id": HOST_ID, "type": "bmc"}}])
    def test_an_id_held_in_either_role_is_owned(self, entry):
        _link(make_device("rule-id-owner"), entry)

        assert _verdict(make_device("rule-id-target")).reasons == {Reason.IDENTITY_OWNED}
        assert _verdict(make_vm("rule-id-target-vm")).reasons == {Reason.IDENTITY_OWNED}

    def test_an_unsaved_object_excludes_nothing_and_no_owner_is_no_reason(self):
        assert _verdict(Device(name="rule-unsaved")).allowed
        assert _verdict(VirtualMachine(name="rule-unsaved-vm")).allowed

        _link(make_device("rule-unsaved-owner"), HOST_ID)

        assert _verdict(Device(name="rule-unsaved")).reasons == {Reason.IDENTITY_OWNED}

    def test_an_interface_has_no_device_identity(self):
        with pytest.raises(TypeError):
            _verdict(make_interface(make_device("rule-port"), "Ethernet1"))


@pytest.mark.django_db
class TestAddressRules:
    """Who answers at the address of the row."""

    def test_the_own_oob_ip_refuses_only_a_new_link(self):
        """A switch that LibreNMS polls through its management port keeps its stored link."""
        device = _set_oob_ip(make_device("rule-own-address"))

        verdict = _verdict(device)
        assert verdict.reasons == {Reason.OWN_CONTROLLER_ADDRESS}
        assert verdict.controller_evidence

        _link(device, HOST_ID)
        verdict = _verdict(device, Signal.STORED)
        assert verdict.allowed
        assert not verdict.controller_evidence

    def test_the_oob_ip_of_another_member_is_an_own_address(self):
        _chassis, (linked, member) = make_virtual_chassis_members("rule-member-address")
        _set_oob_ip(member)

        assert _verdict(linked).reasons == {Reason.OWN_CONTROLLER_ADDRESS}
        _link(linked, HOST_ID)
        assert _verdict(linked, Signal.STORED).allowed

    def test_an_oob_ip_that_is_also_the_primary_ip_is_a_management_port(self):
        device = _set_oob_ip(make_device("rule-management-port"))
        device.primary_ip4 = device.oob_ip
        device.save()

        assert _verdict(device).allowed
        assert _verdict(device, os="drac").reasons == {Reason.CONTROLLER_TYPE}

    def test_the_primary_ip_of_another_member_makes_no_management_port(self):
        """Each Device is read by itself: the address must be both on one Device."""
        _chassis, (first, second) = make_virtual_chassis_members("rule-shared-address")
        _set_oob_ip(first)
        second.primary_ip4 = ip_on(second, f"{ADDRESS}/32", "eth0")
        second.save()

        assert _verdict(first).reasons == {Reason.OWN_CONTROLLER_ADDRESS}

    @pytest.mark.parametrize("signal", list(Signal))
    def test_the_oob_ip_of_another_device_refuses_every_signal(self, signal):
        _set_oob_ip(make_device("rule-foreign-owner"))
        device = _link(make_device("rule-foreign-target"), HOST_ID)

        verdict = _verdict(device, signal)

        assert verdict.reasons == {Reason.FOREIGN_CONTROLLER_ADDRESS}
        assert not verdict.controller_evidence

    def test_a_duplicate_address_of_the_object_and_of_another_device_refuses(self):
        """The row that belongs to the other Device counts, whichever row NetBox lists first."""
        device = _link(_set_oob_ip(make_device("rule-duplicate-own")), HOST_ID)
        _set_oob_ip(make_device("rule-duplicate-foreign"))

        assert _verdict(device, Signal.STORED).reasons == {Reason.FOREIGN_CONTROLLER_ADDRESS}

    def test_a_new_row_without_an_address_is_unknown(self):
        assert _verdict(make_device("rule-no-address"), Signal.NEW, ip=None).reasons == {Reason.ADDRESS_UNKNOWN}

    def test_the_text_of_a_declaration_counts_as_the_declaration(self):
        facts = RowFacts.from_row(_row(ip=None))
        device = make_device("address-declared-text")

        assert host_verdict(device, SERVER, facts, signal=Signal.NEW, declared="host").allowed
        controller = host_verdict(device, SERVER, facts, signal=Signal.NEW, declared="controller")
        assert controller.reasons == {Reason.CONTROLLER_TYPE}
        with pytest.raises(ValueError):
            host_verdict(device, SERVER, facts, signal=Signal.NEW, declared="switch")

    @pytest.mark.parametrize("signal", [Signal.STORED, Signal.CACHED])
    def test_a_link_is_not_refused_for_a_missing_address(self, signal):
        """A missing address contradicts nothing; a controller type does."""
        device = make_device("rule-linked-no-address")

        assert _verdict(device, signal, ip=None).allowed
        assert _verdict(device, signal, ip=None, os="drac").reasons == {Reason.CONTROLLER_TYPE}


@pytest.mark.django_db
class TestARetiredChassis:
    """A merge moved the links of the chassis to another device, so no member takes a new link."""

    @pytest.mark.parametrize("decide", [host_verdict, oob_verdict])
    @pytest.mark.parametrize("signal", [Signal.NEW, Signal.CACHED, Signal.STORED])
    def test_the_donor_and_its_chassis_get_no_link(self, decide, signal):
        _chassis, (donor, member) = make_virtual_chassis_members("rule-retired")
        winner = make_device("rule-retired-winner")
        facts = RowFacts.from_row(_row())
        assert decide(member, SERVER, facts, signal=signal).allowed
        retire_into(donor, winner, SERVER)

        for device in (donor, member):
            assert decide(device, SERVER, facts, signal=signal).reasons == {Reason.MERGED}
            assert decide(device, "secondary", facts, signal=signal).allowed
        assert decide(winner, SERVER, facts, signal=signal).allowed

    @pytest.mark.parametrize("side", [0, 1])
    def test_a_retired_chassis_takes_part_in_no_other_merge(self, side):
        pair = [make_device("trigger-kept"), make_device("trigger-serial")]
        sibling = retire_into(make_device("trigger-sibling"), make_device("trigger-earlier"), SERVER)
        make_virtual_chassis("trigger-chassis", pair[side], sibling)

        assert merge_trigger_verdict(RowFacts.from_row(_row()), pair, SERVER).reasons == {Reason.MERGED}


@pytest.mark.django_db
class TestAddressScope:
    """The Devices whose OOB IP belongs to an object."""

    def test_a_merge_chain_and_the_chassis_of_each_donor_are_in_the_scope(self):
        winner = make_device("scope-winner")
        _chassis, (donor, donor_member) = make_virtual_chassis_members("scope-donor")
        first_donor = make_device("scope-first-donor")
        retire_into(donor, winner, SERVER)
        retire_into(first_donor, donor_member, SERVER)
        make_device("scope-outsider")

        assert address_scope(winner, SERVER) == {winner.pk, donor.pk, donor_member.pk, first_donor.pk}

    def test_a_marker_cycle_ends(self):
        first, second = make_device("scope-cycle-a"), make_device("scope-cycle-b")
        retire_into(first, second, SERVER)
        retire_into(second, first, SERVER)

        assert address_scope(first, SERVER) == {first.pk, second.pk}

    def test_a_marker_beside_a_live_link_or_of_another_server_adds_nothing(self):
        winner = make_device("scope-plain-winner")
        retire_into(make_device("scope-live-donor"), winner, SERVER, id=9)
        retire_into(make_device("scope-other-server"), winner, "secondary")

        assert address_scope(winner, SERVER) == {winner.pk}

    def test_a_vm_and_an_unsaved_device_have_no_scope(self):
        assert address_scope(make_vm("scope-vm"), SERVER) == frozenset()
        assert address_scope(Device(name="scope-unsaved"), SERVER) == frozenset()

    def test_the_moved_link_stays_valid_when_the_oob_ip_stays_on_the_donor(self):
        """The first stored read after a merge must not refuse the link that the merge moved."""
        winner = _link(make_device("scope-merged-winner"), HOST_ID)
        donor = _set_oob_ip(make_device("scope-merged-donor"))
        retire_into(donor, winner, SERVER)

        assert _verdict(winner, Signal.STORED).allowed


@pytest.mark.django_db
class TestControllerTypeRules:
    """A row that reports a controller type is the host only of an object that is modelled as one."""

    @pytest.mark.parametrize("token", OOB_TYPES)
    def test_an_operating_system_or_hardware_token_refuses_every_signal(self, token):
        device = _link(make_device(f"rule-type-{token}"), HOST_ID)

        assert _verdict(device, Signal.STORED, os=token).reasons == {Reason.CONTROLLER_TYPE}
        assert _verdict(device, Signal.NEW, hardware=f"{token} 9").reasons == {Reason.CONTROLLER_TYPE}

    @pytest.mark.parametrize("names", [{"hostname": "srv1-idrac.example.net"}, {"sysName": "ILO-abc"}])
    def test_a_foreign_controller_name_refuses_only_a_new_link(self, names):
        device = make_device("rule-name")

        assert _verdict(device, **names).reasons == {Reason.CONTROLLER_TYPE}
        assert _verdict(device, Signal.STORED, **names).allowed

    @pytest.mark.parametrize("name", ["srv1-idrac", "SRV1-iDRAC.example.net"])
    def test_the_own_name_is_no_evidence(self, name):
        assert _verdict(make_device("srv1-idrac"), hostname=name).allowed

    def test_two_domains_are_two_names(self):
        device = make_device("srv1-idrac.a.example")

        assert _verdict(device, hostname="srv1-idrac.b.example").reasons == {Reason.CONTROLLER_TYPE}

    @pytest.mark.parametrize("modelled_by", ["platform", "device_type"])
    def test_an_object_modelled_as_a_controller_is_the_host(self, modelled_by):
        device = make_device("rule-modelled")
        if modelled_by == "platform":
            device.platform = _platform("Dell iDRAC 9")
        else:
            device.device_type = DeviceType.objects.create(
                manufacturer=device.device_type.manufacturer, model="HPE iLO5", slug="hpe-ilo5"
            )
        device.save()

        for signal in Signal:
            assert _verdict(device, signal, os="drac", hostname="other-idrac").allowed

    def test_a_vm_is_modelled_by_its_platform_only(self):
        vm = make_vm("bmc")
        assert not modelled_as_controller(vm)
        vm.platform = _platform("OpenBMC bmc")

        assert modelled_as_controller(vm)

    def test_a_version_platform_is_modelled_by_its_operating_system_platform(self):
        """A version platform can have only the version as its name."""
        device = make_device("rule-version-platform")
        parent = _platform("Dell iDRAC")
        middle = Platform.objects.create(name="7.10", slug="7-10", parent=parent)
        device.platform = Platform.objects.create(name="7.10.50", slug="7-10-50", parent=middle)
        device.save()

        assert _verdict(device, os="drac").allowed

    def test_an_ordinary_row_reads_no_ancestor_platforms(self):
        """The list pages check many rows, and only a row that looks like a controller needs the platform."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        device = make_device("rule-query-plain")

        def queries():
            with CaptureQueriesContext(connection) as captured:
                _verdict(device, os="linux")
            return len(captured)

        device.platform = _platform("Linux")
        without_parent = queries()
        device.platform = Platform.objects.create(name="6.1", slug="6-1", parent=device.platform)

        assert queries() == without_parent

    def test_the_generic_word_in_a_foreign_name_is_evidence_but_no_refusal(self):
        """A switch can have "oob" in its management name."""
        device = make_device("sw1.example.com")

        verdict = _verdict(device, hostname="sw1-oob.example.com")

        assert verdict.allowed
        assert verdict.controller_evidence
        assert not _verdict(device, hostname="sw1.mgmt.example.com").controller_evidence
        assert _verdict(device, hostname="sw1-oob-idrac.example.com").reasons == {Reason.CONTROLLER_TYPE}

    def test_the_generic_token_models_no_controller(self):
        """An out-of-band switch can have "oob" in the name of its platform."""
        device = make_device("rule-generic")
        device.platform = _platform("oob switch os")
        device.save()

        assert _verdict(device, os="drac").reasons == {Reason.CONTROLLER_TYPE}


def _oob_verdict(owner, device_id=OOB_ID, *, signal=Signal.NEW, ip=ADDRESS, **kwargs):
    return oob_verdict(owner, SERVER, RowFacts.from_row(_row(device_id, ip=ip)), signal=signal, **kwargs)


@pytest.mark.django_db
class TestControllerRole:
    """Whether a row can be the OOB controller of the object that holds the links of its chassis."""

    def test_a_free_slot_takes_a_controller_and_a_filled_slot_only_its_own(self):
        device = _link(make_device("oob-slot"), {"id": HOST_ID})
        assert _oob_verdict(device).slots_after == Slots(HOST_ID, OOB_ID)
        assert _oob_verdict(device).allowed

        _link(device, {"id": HOST_ID, "oob": {"id": OOB_ID, "type": "bmc"}})

        assert _oob_verdict(device, signal=Signal.STORED).allowed
        assert _oob_verdict(device, 41).reasons == {Reason.OOB_SLOT_TAKEN}

    def test_the_chassis_rules_hold_for_the_controller_too(self):
        _chassis, (first, second) = make_virtual_chassis_members("oob-chassis")
        _link(first, {"id": HOST_ID})
        assert _oob_verdict(second).reasons == {Reason.LINK_HELD_ELSEWHERE}

        _link(second, {"id": 41})

        assert _oob_verdict(first).reasons == {Reason.CHASSIS_SPLIT, Reason.LINK_HELD_ELSEWHERE}

    def test_the_host_is_not_also_the_controller_except_after_a_promotion(self):
        device = _link(make_device("oob-promote"), {"id": HOST_ID})

        assert _oob_verdict(device, HOST_ID).reasons == {Reason.OWN_HOST_ID}
        assert _oob_verdict(device, HOST_ID, slots_after=Slots(host=OOB_ID, oob=HOST_ID)).allowed

    def test_an_id_that_another_object_holds_is_owned(self):
        _link(make_vm("oob-owner"), {"id": OOB_ID})

        assert _oob_verdict(make_device("oob-owned")).reasons == {Reason.IDENTITY_OWNED}

    def test_a_new_row_without_an_address_needs_the_controller_answer(self):
        device = make_device("oob-no-address")

        assert _oob_verdict(device, ip="").reasons == {Reason.ADDRESS_UNKNOWN}
        assert _oob_verdict(device, ip="", declared=Declared.HOST).reasons == {Reason.ADDRESS_UNKNOWN}
        assert _oob_verdict(device, ip="", declared=Declared.CONTROLLER).allowed

    def test_the_oob_ip_of_a_chassis_member_is_accepted_and_of_another_device_refuses(self):
        _chassis, (owner, _second, third) = make_virtual_chassis_members("oob-address", count=3)
        _set_oob_ip(third)
        assert _oob_verdict(owner).allowed

        _set_oob_ip(make_device("oob-address-other"), OTHER_ADDRESS)

        assert _oob_verdict(owner, ip=OTHER_ADDRESS).reasons == {Reason.FOREIGN_CONTROLLER_ADDRESS}

    def test_the_verdict_of_one_role_does_not_cover_the_other(self):
        device = make_device("oob-role")
        verdict = _oob_verdict(device)

        assert verdict.covers(device, SERVER, OOB_ID, MappingRole.OOB, Slots(None, OOB_ID))
        assert not verdict.covers(device, SERVER, OOB_ID, MappingRole.OWN, Slots(None, OOB_ID))

    def test_a_recheck_decides_the_same_role_and_the_same_answer(self):
        device = _link(make_device("oob-recheck"), {"id": HOST_ID})
        checked = check_row(
            device,
            SERVER,
            _row(OOB_ID, ip=""),
            signal=Signal.NEW,
            kind=Kind.IMPORT,
            role=MappingRole.OOB,
            expected_slots=Slots(HOST_ID, None),
            declared=Declared.CONTROLLER,
        )

        assert checked.allowed
        assert checked.host_id is None
        assert recheck(checked, Device.objects.get(pk=device.pk)) == checked.verdict

        _link(device, {"id": HOST_ID, "oob": {"id": 41}})

        assert Reason.IDENTITY_CHANGED in recheck(checked, Device.objects.get(pk=device.pk)).reasons

    def test_a_recheck_of_a_stored_controller_compares_the_controller_link(self):
        """The host link of the object is another ID, so it says nothing about the controller."""
        device = _link(make_device("oob-recheck-stored"), {"id": HOST_ID, "oob": {"id": OOB_ID}})
        checked = check_row(device, SERVER, _row(OOB_ID), signal=Signal.STORED, kind=Kind.RESOLVE, role=MappingRole.OOB)

        assert recheck(checked, Device.objects.get(pk=device.pk)).allowed

        _link(device, {"id": HOST_ID, "oob": {"id": 41}})

        assert Reason.IDENTITY_CHANGED in recheck(checked, Device.objects.get(pk=device.pk)).reasons


@pytest.mark.django_db
class TestMergeTransfer:
    """A merge moves an ID out of its donor, so the donor is no other owner of that ID."""

    @pytest.mark.parametrize("decide", [host_verdict, oob_verdict])
    def test_the_donor_and_its_oob_ip_do_not_refuse_the_moved_id(self, decide):
        winner = make_device("transfer-winner")
        donor = _set_oob_ip(_link(make_device("transfer-donor"), {"id": HOST_ID}))
        facts = RowFacts.from_row(_row())
        transfer = Transfer(Device, donor.pk, HOST_ID, MappingRole.OWN)

        moved = decide(winner, SERVER, facts, signal=Signal.STORED, transfer=transfer)
        taken = decide(winner, SERVER, facts, signal=Signal.STORED)

        assert moved.allowed
        assert taken.reasons == {Reason.IDENTITY_OWNED, Reason.FOREIGN_CONTROLLER_ADDRESS}

    def test_the_controller_of_the_winner_does_not_become_its_host(self):
        winner = _set_oob_ip(make_device("transfer-winner"))
        donor = _link(make_device("transfer-donor"), {"id": HOST_ID})
        transfer = Transfer(Device, donor.pk, HOST_ID, MappingRole.OWN)

        verdict = host_verdict(winner, SERVER, RowFacts.from_row(_row()), signal=Signal.STORED, transfer=transfer)

        assert verdict.reasons == {Reason.OWN_CONTROLLER_ADDRESS}

    def test_a_transfer_of_another_id_is_a_caller_error(self):
        device = make_device("transfer-other")
        transfer = Transfer(Device, device.pk, OOB_ID, MappingRole.OWN)

        with pytest.raises(ValueError):
            host_verdict(device, SERVER, RowFacts.from_row(_row()), signal=Signal.STORED, transfer=transfer)

    def test_the_row_that_suggests_a_merge_is_not_the_controller_of_a_third_device(self):
        pair = [_set_oob_ip(make_device("trigger-winner")), make_device("trigger-donor")]
        _set_oob_ip(make_device("trigger-third"), OTHER_ADDRESS)

        def reasons(ip, **kwargs):
            return merge_trigger_verdict(RowFacts.from_row(_row(ip=ip)), pair, SERVER, **kwargs).reasons

        assert reasons(ADDRESS) == set()
        assert reasons(OTHER_ADDRESS) == {Reason.FOREIGN_CONTROLLER_ADDRESS}
        assert reasons("") == {Reason.ADDRESS_UNKNOWN}
        assert reasons("", declared=Declared.HOST) == set()


@pytest.mark.django_db
class TestVerdictBelongsToOneBinding:
    """A verdict allows only the binding and the mapping that it was decided for."""

    def _refused(self, obj, identity, verdict, server=SERVER):
        with pytest.raises(ValueError):
            assign_own(obj, server, identity, verdict=verdict)

    def test_the_binding_that_was_checked_is_built(self):
        device = _link(make_device("covers-target"), {"oob": {"id": OOB_ID, "type": "bmc"}})

        change = assign_own(device, SERVER, HOST_ID, verdict=_verdict(device))

        assert slots_of(change.after, SERVER) == Slots(HOST_ID, OOB_ID)

    def test_another_object_id_server_or_mapping_is_not_covered(self):
        device, other = make_device("covers-one"), make_device("covers-other")
        verdict = _verdict(device)

        self._refused(other, HOST_ID, verdict)
        self._refused(device, OOB_ID, verdict)
        self._refused(device, HOST_ID, verdict, server="secondary")
        _link(device, {"oob": {"id": OOB_ID, "type": "bmc"}})
        self._refused(device, HOST_ID, verdict)

    def test_an_unsaved_object_is_covered_by_its_instance(self):
        first, second = Device(name="covers-unsaved"), Device(name="covers-unsaved")
        verdict = _verdict(first)

        assert assign_own(first, SERVER, HOST_ID, verdict=verdict).changed
        self._refused(second, HOST_ID, verdict)

    def test_no_verdict_and_a_refused_verdict_build_nothing(self):
        device = make_device("covers-none")

        self._refused(device, HOST_ID, None)
        self._refused(device, HOST_ID, _verdict(device, os="drac"))
        with pytest.raises(TypeError):
            assign_own(device, SERVER, HOST_ID)


@pytest.mark.django_db
class TestRecheck:
    """The decision again, on the locked source, before a write."""

    @staticmethod
    def _checked(device, signal=Signal.STORED, kind=Kind.RESOLVE, **kwargs):
        return check_row(device, SERVER, _row(), signal=signal, kind=kind, **kwargs)

    def test_an_unchanged_source_keeps_its_verdict(self):
        device = _link(make_device("recheck-same"), HOST_ID)

        assert recheck(self._checked(device), Device.objects.get(pk=device.pk), destinations=[device]).allowed

    @pytest.mark.parametrize("stored", [None, {SERVER: OOB_ID}])
    def test_a_source_that_lost_or_changed_its_id_refuses(self, stored):
        device = _link(make_device("recheck-changed"), HOST_ID)
        checked = self._checked(device)
        seed_stored_mapping_row(device, stored)

        verdict = recheck(checked, Device.objects.get(pk=device.pk))

        assert verdict.reason is Reason.IDENTITY_CHANGED

    def test_a_fact_that_changed_in_netbox_refuses(self):
        device = _link(make_device("recheck-facts"), HOST_ID)
        checked = self._checked(device)
        _set_oob_ip(make_device("recheck-facts-foreign"))

        assert recheck(checked, device).reasons == {Reason.FOREIGN_CONTROLLER_ADDRESS}

    def test_an_import_compares_both_slots(self):
        """A confirmed replacement expects the current host that the user confirmed."""
        device = _link(make_device("recheck-import"), {"id": 41, "oob": {"id": OOB_ID, "type": "bmc"}})
        checked = self._checked(device, Signal.NEW, Kind.IMPORT, expected_slots=Slots(41, OOB_ID))

        assert recheck(checked, device).allowed

        _link(device, {"id": 42, "oob": {"id": OOB_ID, "type": "bmc"}})
        assert recheck(checked, device).reasons == {Reason.IDENTITY_CHANGED}

    def test_a_link_owner_writes_its_chassis_and_nothing_else(self):
        chassis, (owner, member) = make_virtual_chassis_members("recheck-chassis")
        _link(owner, HOST_ID)
        checked = self._checked(owner)

        assert recheck(checked, owner, destinations=[owner, member]).allowed

        outsider = make_device("recheck-outsider")
        assert recheck(checked, owner, destinations=[outsider]).reasons == {Reason.IDENTITY_CHANGED}
        member.virtual_chassis, member.vc_position = None, None
        member.save()
        assert recheck(checked, owner, destinations=[member]).reasons == {Reason.IDENTITY_CHANGED}

    def test_a_member_that_is_not_the_link_owner_writes_only_itself(self):
        _chassis, (first, second) = make_virtual_chassis_members("recheck-member")
        _link(first, 41)
        _link(second, HOST_ID)

        verdict = recheck(self._checked(second), second, destinations=[first])

        assert Reason.IDENTITY_CHANGED in verdict.reasons

    def test_another_source_or_a_row_for_another_device_is_a_caller_error(self):
        device, other = _link(make_device("recheck-source"), HOST_ID), make_device("recheck-other")

        with pytest.raises(ValueError):
            recheck(self._checked(device), other)
        mismatched = check_row(
            device, SERVER, _row(OOB_ID), signal=Signal.STORED, kind=Kind.RESOLVE, requested_id=HOST_ID
        )
        assert (mismatched.device_id, mismatched.verdict) == (None, None)
        assert mismatched.message
        with pytest.raises(ValueError):
            recheck(mismatched, device)


@pytest.mark.django_db
class TestCheckedHostRow:
    """The reader of the host row of an object, against the LibreNMS stub."""

    @pytest.fixture
    def api(self, settings, librenms_server):
        return bind_librenms_server(settings, librenms_server, server_key=SERVER)

    @staticmethod
    def _answer(server, identifier, *rows, status=200):
        server.register(f"/api/v0/devices/{identifier}", {"status": "ok", "devices": list(rows)}, status=status)

    def test_a_stored_id_gives_its_live_row(self, api, librenms_server):
        device = _link(make_device("reader-stored"), HOST_ID)
        self._answer(librenms_server, HOST_ID, _row(hostname="old"))
        checked_host_row(api, device, live=False, discovery=Discovery.NONE)
        self._answer(librenms_server, HOST_ID, _row(hostname="new"))

        assert checked_host_row(api, device, live=False, discovery=Discovery.NONE).row["hostname"] == "old"
        checked = checked_host_row(api, device, live=True, discovery=Discovery.NONE)

        assert checked.row["hostname"] == "new"
        assert (checked.host_id, checked.signal, checked.expected_binding) == (HOST_ID, Signal.STORED, HOST_ID)

    @pytest.mark.parametrize("held_by", ["mapping", "cache"])
    def test_a_refused_held_id_is_final(self, api, librenms_server, held_by):
        """The name of the object finds an allowed row, and the reader never asks for it."""
        from django.core.cache import cache

        device = make_device("reader-refused")
        if held_by == "mapping":
            _link(device, HOST_ID)
        else:
            cache.set(api._get_cache_key(device), HOST_ID)
        self._answer(librenms_server, HOST_ID, _row(os="drac"))
        self._answer(librenms_server, device.name, _row(OOB_ID))

        checked = checked_host_row(api, device, live=True, discovery=Discovery.STORE)

        assert (checked.host_id, checked.device_id) == (None, HOST_ID)
        assert checked.message == REFUSALS[Reason.CONTROLLER_TYPE]
        assert [request["path"] for request in librenms_server.requests] == [f"/api/v0/devices/{HOST_ID}"]

    def test_a_failed_lookup_differs_from_a_missing_device(self, api, librenms_server):
        device = _link(make_device("reader-failed"), HOST_ID)
        self._answer(librenms_server, HOST_ID, status=500)
        failed = checked_host_row(api, device, live=True, discovery=Discovery.READ)
        self._answer(librenms_server, HOST_ID, status=404)
        missing = checked_host_row(api, device, live=True, discovery=Discovery.READ)

        assert failed.host_id is None and failed.message
        assert missing.host_id is None and missing.message is None

    def test_a_row_for_another_device_is_no_answer(self, api, librenms_server):
        device = _link(make_device("reader-mismatch"), HOST_ID)
        self._answer(librenms_server, HOST_ID, _row(OOB_ID))

        checked = checked_host_row(api, device, live=True, discovery=Discovery.READ)

        assert checked.device_id is None and checked.message

    def test_the_discovery_mode_decides_what_an_unlinked_object_gets(self, api, librenms_server):
        device = make_device("reader-discovery")
        self._answer(librenms_server, device.name, _row())

        assert checked_host_row(api, device, live=True, discovery=Discovery.NONE).device_id is None
        assert librenms_server.requests == []

        read = checked_host_row(api, device, live=True, discovery=Discovery.READ)
        assert (read.host_id, read.expected_binding) == (HOST_ID, None)
        assert api.get_stored_librenms_id(Device.objects.get(pk=device.pk)) is None

        stored = checked_host_row(api, device, live=True, discovery=Discovery.STORE)
        assert (stored.host_id, stored.expected_binding, stored.signal) == (HOST_ID, HOST_ID, Signal.NEW)
        locked = Device.objects.get(pk=device.pk)
        assert read_mapping(locked).own_id(SERVER) == HOST_ID
        # A field write in the same request passes its own check of the new link.
        assert recheck(stored, locked).allowed
        # The read-only result assumed no link, so it no longer holds.
        assert recheck(read, locked).reasons == {Reason.IDENTITY_CHANGED}

    def test_a_refused_id_stays_refused_and_another_id_is_a_new_candidate(self, api, librenms_server):
        """The address lookup proves a foreign controller; the name lookup finds the real device."""
        _set_oob_ip(make_device("reader-foreign"))
        device = make_device("reader-candidates")
        device.primary_ip4 = ip_on(device, f"{ADDRESS}/32", "eth0")
        device.save()
        self._answer(librenms_server, ADDRESS, {"device_id": OOB_ID})
        self._answer(librenms_server, device.name, _row(ip=OTHER_ADDRESS))

        checked = checked_host_row(api, device, live=True, discovery=Discovery.STORE)

        assert checked.host_id == HOST_ID
        assert stored_mapping_for_test(Device.objects.get(pk=device.pk)) == {SERVER: HOST_ID}


@pytest.mark.django_db
def test_a_chassis_of_unlinked_members_links_through_any_member():
    first, second = make_device("rule-first-link-a"), make_device("rule-first-link-b")
    make_virtual_chassis("rule-first-link", first, second)

    assert _verdict(Device.objects.get(pk=second.pk)).allowed
