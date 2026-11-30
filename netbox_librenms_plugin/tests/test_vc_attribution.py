"""
Module-sync member attribution through its module interface, ``attribute_inventory``.

Plain ENTITY-MIB rows and real NetBox member Devices; the modules-tab tests in
``test_modules_view.py`` cover the same rules end to end.
"""

import re

import pytest

from netbox_librenms_plugin.import_utils.virtual_chassis import attribute_inventory
from netbox_librenms_plugin.tests.conftest import junos_vc_inventory, make_junos_vc_members

pytestmark = pytest.mark.django_db


def _owners(page, members, inventory):
    """Return ``{entPhysicalIndex: owning Device}``; an unowned row stays on *page*, as the modules tab shows it."""
    from netbox_librenms_plugin.serial_identity import SerialRules

    owners = attribute_inventory(inventory, members, SerialRules.load().for_device(page), "reported")
    return {row["entPhysicalIndex"]: member or page for row, (member, _source) in zip(inventory, owners, strict=True)}


def _attribution(page, members, row):
    """Return ``(member | None, source)`` for *row*, a member row of a stack whose other member rows have no serial."""
    from netbox_librenms_plugin.serial_identity import SerialRules

    taken = {row["entPhysicalParentRelPos"]}
    others = [
        _row(900 + member.vc_position + 1, "chassis", 900, position=member.vc_position)
        for member in members
        if member.vc_position not in taken
    ]
    inventory = [_row(900, "stack", 0), {**row, "entPhysicalClass": "chassis", "entPhysicalContainedIn": 900}, *others]
    return attribute_inventory(inventory, members, SerialRules.load().for_device(page), "reported")[1]


def _row(index, entity_class, contained_in, position=None, **fields):
    row = {"entPhysicalIndex": index, "entPhysicalClass": entity_class, "entPhysicalContainedIn": contained_in}
    if position is not None:
        row["entPhysicalParentRelPos"] = position
    return {"entPhysicalName": f"{entity_class} {index}", "entPhysicalModelName": "", **row, **fields}


def _vc_members(serials):
    """Return real VC members at positions 1, 2, ... with *serials*."""
    from dcim.models import VirtualChassis

    from netbox_librenms_plugin.tests.conftest import make_device

    vc = VirtualChassis.objects.create(name=f"vc-infer-{'-'.join(serials)}")
    members = []
    for pos, serial in enumerate(serials, start=1):
        dev = make_device(f"vc-infer-member-{serial}", serial=serial)
        dev.virtual_chassis = vc
        dev.vc_position = pos
        dev.save()
        members.append(dev)
    vc.master = members[0]
    vc.save()
    return members


def _zero_based_members(tag):
    """Return two real VC members at positions 0 and 1 whose NetBox serials are ``<tag>-0`` and ``<tag>-1``."""
    from netbox_librenms_plugin.tests.conftest import make_virtual_chassis_members

    _chassis, members = make_virtual_chassis_members(tag, count=2)
    for member in members:
        member.vc_position -= 1
        member.serial = f"{tag}-{member.vc_position}"
        member.save(update_fields=["vc_position", "serial"])
    return members


class TestSerialEvidence:
    """Only a member row's own serial names its member; serials can arrive as JSON numbers."""

    def test_numeric_item_serial_matches_the_member_stored_as_text(self):
        """An all-digit ENTITY serial arriving as an int must still resolve to its VC member instead of raising."""
        master, member2 = _vc_members(["100001", "100002"])
        item = {"entPhysicalIndex": 1, "entPhysicalSerialNum": 100002, "entPhysicalParentRelPos": 2}

        target, source = _attribution(master, [master, member2], item)

        assert target.pk == member2.pk
        assert source == "serial"

    def test_a_serial_without_three_letters_or_digits_is_no_serial_evidence(self):
        """A serial of JSON number 0 has no hardware identity, so it never attributes a row to a member."""
        from netbox_librenms_plugin.import_utils.virtual_chassis import UNATTRIBUTED_SOURCE

        master, member2 = _vc_members(["0", "100003"])
        item = {"entPhysicalIndex": 2, "entPhysicalSerialNum": 0, "entPhysicalParentRelPos": 1}

        assert _attribution(member2, [master, member2], item) == (None, UNATTRIBUTED_SOURCE)

    def test_a_decorated_serial_is_serial_evidence(self):
        """Juniper reports "S/N 100007"; the serial rules strip the mark, so it matches the stored "100007"."""
        from netbox_librenms_plugin.models import NormalizationRule

        NormalizationRule.objects.get_or_create(
            scope="serial", match_pattern=r"^S/N\s+(.+)$", manufacturer=None, defaults={"replacement": r"\1"}
        )
        first, second = _vc_members(["100006", "100007"])
        item = {"entPhysicalIndex": 6, "entPhysicalSerialNum": "S/N 100007", "entPhysicalParentRelPos": 2}

        target, source = _attribution(first, [first, second], item)

        assert target.pk == second.pk
        assert source == "serial"

    def test_a_default_serial_is_no_serial_evidence(self):
        """LibreNMS reports "default" for no serial, so a member stored with it claims nothing."""
        from netbox_librenms_plugin.import_utils.virtual_chassis import UNATTRIBUTED_SOURCE

        first, second = _vc_members(["100014", "default"])
        item = {"entPhysicalIndex": 7, "entPhysicalSerialNum": "default", "entPhysicalParentRelPos": 1}

        assert _attribution(second, [first, second], item) == (None, UNATTRIBUTED_SOURCE)

    @pytest.mark.parametrize("stored", [("100015", "S/N 100015"), ("S/N 100015", "100015")])
    def test_two_members_with_one_serial_key_are_no_serial_evidence(self, stored):
        """Both members normalize to one key, so the serial names neither, and the position names no member."""
        from netbox_librenms_plugin.import_utils.virtual_chassis import UNATTRIBUTED_SOURCE
        from netbox_librenms_plugin.models import NormalizationRule

        NormalizationRule.objects.get_or_create(
            scope="serial", match_pattern=r"^S/N\s+(.+)$", manufacturer=None, defaults={"replacement": r"\1"}
        )
        first, second = _vc_members(list(stored))
        item = {"entPhysicalIndex": 8, "entPhysicalSerialNum": "100015", "entPhysicalParentRelPos": 1}

        assert _attribution(second, [first, second], item) == (None, UNATTRIBUTED_SOURCE)


class TestNumberingRefusals:
    """Rows of a virtual chassis get a member only from a stack whose member row serials agree with the positions."""

    @pytest.mark.parametrize(
        "inventory",
        [
            [_row(3, "module", 0, entPhysicalName="2/1/1")],
            [_row(3, "module", 0, entPhysicalName=2), _row(4, "module", 0, entPhysicalDescr=2)],
            [_row(5, "module", 0, entPhysicalName="0/0")],
            [_row(120, "module", 0, entPhysicalName="1/FPC0"), _row(121, "fan", 120, position=2)],
            [_row(130, "stack", 0), _row(131, "chassis", 130, position=2), _row(132, "module", 131)],
            [_row(140, "chassis", 0, position=0), _row(141, "chassis", 140, position=1), _row(142, "powerSupply", 141)],
            [_row(170, "container", 0, position=0), _row(171, "chassis", 170, position=1), _row(172, "fan", 171)],
            [_row(190, "chassis", 0, position=1), _row(191, "powerSupply", 190)],
        ],
        ids=[
            "lone-row",
            "numeric-name-hints",
            "zero-name-hint",
            "descendant-position",
            "one-chassis-under-a-stack",
            "one-chassis-under-a-chassis",
            "one-chassis-under-a-container",
            "lone-chassis",
        ],
    )
    def test_an_inventory_without_a_recognized_stack_is_refused(self, inventory):
        from netbox_librenms_plugin.import_utils.virtual_chassis import VCNumberingError
        from netbox_librenms_plugin.serial_identity import SerialRules

        page, member = _vc_members(["100010", "100011"])

        with pytest.raises(VCNumberingError):
            attribute_inventory(inventory, [page, member], SerialRules.load().for_device(page), "reported")

    def test_a_row_that_names_a_member_by_serial_is_refused_too(self):
        """A serial alone names no stack, so even a row that carries a member's serial gets no member."""
        from netbox_librenms_plugin.import_utils.virtual_chassis import VCNumberingError
        from netbox_librenms_plugin.serial_identity import SerialRules

        page, member = _vc_members(["100020", "100021"])

        with pytest.raises(VCNumberingError):
            attribute_inventory(
                [_row(3, "module", 0, entPhysicalSerialNum="100021")],
                [page, member],
                SerialRules.load().for_device(page),
                "reported",
            )

    def test_members_without_rows_are_not_refused(self):
        from netbox_librenms_plugin.serial_identity import SerialRules

        page, member = _vc_members(["100022", "100023"])

        assert attribute_inventory([], [page, member], SerialRules.load().for_device(page), "reported") == []

    @pytest.mark.parametrize("serial", ["", "100016"], ids=["blank", "member-serial"])
    def test_a_member_row_position_that_no_member_holds_names_no_member(self, serial):
        """No member is at 0; a serial-less row there is unattributed, and the serial of the member at 1 refuses."""
        from netbox_librenms_plugin.import_utils.virtual_chassis import (
            UNATTRIBUTED_SOURCE,
            VC_NUMBERING_MISMATCH,
            VCNumberingError,
        )
        from netbox_librenms_plugin.serial_identity import SerialRules

        page, member = _vc_members(["100016", "100017"])
        inventory = [
            _row(140, "stack", 0),
            _row(141, "chassis", 140, position=0, entPhysicalSerialNum=serial),
            _row(142, "chassis", 140, position=1),
        ]
        context = SerialRules.load().for_device(page)

        if serial:
            with pytest.raises(VCNumberingError, match=re.escape(VC_NUMBERING_MISMATCH)):
                attribute_inventory(inventory, [page, member], context, "reported")
            return
        owners = attribute_inventory(inventory, [page, member], context, "reported")
        assert owners[1:] == [(None, UNATTRIBUTED_SOURCE)] * 2

    @pytest.mark.parametrize(
        ("reported", "members", "serial"),
        [((1, 2), 3, ""), ((1, 2, 3), 3, ""), ((1, 2), 2, ""), ((1, 2), 3, "10040")],
        ids=["two-of-three", "a-complete-stack-numbered-from-1", "no-netbox-member-3", "a-member-serial-decides"],
    )
    def test_a_stack_without_member_0_gives_a_member_only_to_a_member_serial(self, reported, members, serial):
        """Under "Number from 1", reported 1 and 2 can be the members at 1 and 2, or at 2 and 3 without member 0.

        Only the member serial of a member row tells them apart, so a row without one is unattributed.
        """
        from netbox_librenms_plugin.import_utils.virtual_chassis import UNATTRIBUTED_SOURCE
        from netbox_librenms_plugin.serial_identity import SerialRules

        stored = _vc_members([f"1004{number}" for number in range(members)])
        inventory = [_row(160, "stack", 0)]
        for offset, position in enumerate(reported, start=1):
            inventory += [_row(160 + 2 * offset - 1, "chassis", 160, position=position)]
            inventory += [_row(160 + 2 * offset, "module", 160 + 2 * offset - 1)]
        # The first member row reports the serial of the member at 1.
        inventory[1]["entPhysicalSerialNum"] = serial

        owners = attribute_inventory(inventory, stored, SerialRules.load().for_device(stored[0]), "one_based")

        expected = [(stored[0], "ancestor-serial") if serial else (None, UNATTRIBUTED_SOURCE)]
        assert owners[2::2] == expected + [(None, UNATTRIBUTED_SOURCE)] * (len(reported) - 1)

    def test_a_member_row_without_an_index_refuses_the_inventory(self):
        from netbox_librenms_plugin.import_utils.virtual_chassis import VC_NUMBERING_UNRECOGNIZED, VCNumberingError
        from netbox_librenms_plugin.serial_identity import SerialRules

        page, member = _vc_members(["100050", "100051"])
        inventory = [
            _row(170, "stack", 0),
            _row(None, "chassis", 170, position=1),
            _row(172, "chassis", 170, position=2),
            _row(173, "module", 172),
        ]

        with pytest.raises(VCNumberingError, match=re.escape(VC_NUMBERING_UNRECOGNIZED)):
            attribute_inventory(inventory, [page, member], SerialRules.load().for_device(page), "reported")

    def test_the_numbering_mode_projects_the_member_rows(self):
        """Under "number from 1" the rows reported at 0 and 1 carry the serials of the members at 1 and 2."""
        from netbox_librenms_plugin.import_utils.virtual_chassis import VC_NUMBERING_MISMATCH, VCNumberingError
        from netbox_librenms_plugin.serial_identity import SerialRules

        page, member = _vc_members(["100018", "100019"])
        inventory = [
            _row(150, "stack", 0),
            _row(151, "chassis", 150, position=0, entPhysicalSerialNum="100018"),
            _row(152, "chassis", 150, position=1, entPhysicalSerialNum="100019"),
            _row(153, "module", 151),
        ]
        context = SerialRules.load().for_device(page)

        owners = attribute_inventory(inventory, [page, member], context, "one_based")

        assert [owner for owner, _source in owners] == [None, page, member, page]
        # Without the rule, the serial at 0 names the member at 1, which the cross-check refuses.
        with pytest.raises(VCNumberingError, match=re.escape(VC_NUMBERING_MISMATCH)):
            attribute_inventory(inventory, [page, member], context, "reported")

    def test_a_device_outside_a_virtual_chassis_keeps_every_row_on_its_page(self):
        owners = attribute_inventory([_row(3, "module", 0, entPhysicalName="2/1/1")], [], None, None)

        assert owners == [(None, "default")]


class TestRecognizedStack:
    """Only a member row's own serial gives it a member; its subtree inherits it."""

    @pytest.mark.parametrize("page_position", [0, 1])
    def test_chassis_stack_members_own_their_subtrees_from_any_page(self, page_position):
        """Each chassis member row owns its subtree by its serial, whichever member's page is open."""
        tag = f"chassis-stack-{page_position}"
        first, second = _zero_based_members(tag)
        page = (first, second)[page_position]
        inventory = [
            _row(180, "chassis", 0),
            _row(181, "chassis", 180, position=0, entPhysicalSerialNum=f"{tag}-0"),
            _row(182, "chassis", 180, position=1, entPhysicalSerialNum=f"{tag}-1"),
            _row(183, "powerSupply", 181, entPhysicalModelName="PSU-0"),
            _row(184, "powerSupply", 182, entPhysicalModelName="PSU-1"),
            # A row directly under the stack root is no member row, so its slot number is no member id.
            _row(185, "fan", 180, position=1, entPhysicalModelName="FAN"),
        ]

        owner = _owners(page, [first, second], inventory)

        assert (owner[181], owner[183]) == (first, first)
        assert (owner[182], owner[184]) == (second, second)
        assert owner[180] == page
        assert owner[185] == page

    def test_junos_member_attribution_skips_routing_engine_numbers(self):
        """A fan names its member in the description; a Routing Engine number is not a member id."""
        master, member = make_junos_vc_members("junos-attribution")

        owner = _owners(master, [master, member], junos_vc_inventory())

        # Fan tray parent positions are 10 and 11 for member 1, so only the description names it.
        assert owner[30] == member
        assert owner[121] == member
        assert owner[271] == master

    def test_a_junos_row_inherits_the_nearer_serial_over_its_fpc(self):
        """A module below FPC 0 that carries member 1's serial takes its serial-less child to member 1."""
        master, member = make_junos_vc_members("junos-nearer-serial")
        inventory = [
            *junos_vc_inventory(),
            _row(1201, "module", 120, position=0, entPhysicalSerialNum="12350", entPhysicalModelName="MOVED"),
            _row(1202, "powerSupply", 1201, entPhysicalModelName="PSU"),
        ]

        owner = _owners(master, [master, member], inventory)

        assert owner[1201] == member
        assert owner[1202] == member

    def test_an_fpc_whose_serial_names_the_member_at_another_position_is_refused(self):
        """NetBox numbers the members the other way round, so no row of the inventory gets a member."""
        from netbox_librenms_plugin.import_utils.virtual_chassis import VCNumberingError

        master, member = make_junos_vc_members("junos-swapped")
        # FPC 1 (slot 1, position 1) carries the serial of the NetBox device at position 0, and the reverse.
        master.serial, member.serial = "12350", "12345"
        for device in (master, member):
            device.save(update_fields=["serial"])

        with pytest.raises(VCNumberingError):
            _owners(member, [master, member], junos_vc_inventory())

    @pytest.mark.parametrize("reported", [False, True], ids=["row-order", "reported"])
    @pytest.mark.parametrize("reverse", [False, True], ids=["in-order", "reversed"])
    def test_a_position_does_not_attribute_a_member_row_with_a_short_serial(self, reported, reverse):
        """No position names a member of a serial without an identity, so its subtree is unattributed in any order."""
        from netbox_librenms_plugin.import_utils.virtual_chassis import UNATTRIBUTED_SOURCE
        from netbox_librenms_plugin.serial_identity import SerialRules

        first, second = _vc_members(["100031", "100032"])
        members = [
            _row(191, "chassis", 190, position=1 if reported else -1, entPhysicalSerialNum="AB-12"),
            _row(192, "chassis", 190, position=2 if reported else -1, entPhysicalSerialNum="CD-34"),
        ]
        inventory = [
            _row(190, "stack", 0),
            *(members[::-1] if reverse else members),
            _row(193, "powerSupply", 191, entPhysicalModelName="PSU-1"),
            _row(194, "powerSupply", 192, entPhysicalModelName="PSU-2"),
        ]

        owners = attribute_inventory(inventory, [first, second], SerialRules.load().for_device(first), "reported")

        owner = {row["entPhysicalIndex"]: found for row, found in zip(inventory, owners, strict=True)}
        assert {owner[index] for index in (191, 192, 193, 194)} == {(None, UNATTRIBUTED_SOURCE)}

    @pytest.mark.parametrize(
        "serials",
        [("100042", "NEW123"), ("100042", "AB-12"), ("100041", "")],
        ids=["unowned-identity-serial", "short-serial", "blank-serial"],
    )
    @pytest.mark.parametrize("reverse", [False, True], ids=["in-order", "reversed"])
    def test_a_row_order_position_attributes_no_member_row_without_a_member_serial(self, serials, reverse):
        """Switch 1 owns its member by serial; row order names no member for Switch 2, whatever it reports."""
        from netbox_librenms_plugin.import_utils.virtual_chassis import UNATTRIBUTED_SOURCE, VCNumberingError
        from netbox_librenms_plugin.serial_identity import SerialRules

        first, last = _vc_members(["100041", "100042"])
        owner_of = {"100041": first, "100042": last}
        members = [
            _row(201, "chassis", 200, position=-1, entPhysicalSerialNum=serials[0]),
            _row(202, "chassis", 200, position=-1, entPhysicalSerialNum=serials[1]),
        ]
        inventory = [
            _row(200, "stack", 0),
            *(members[::-1] if reverse else members),
            _row(203, "powerSupply", 201, entPhysicalModelName="PSU-1"),
            _row(204, "module", 202, entPhysicalModelName="CARD", entPhysicalSerialNum="12"),
            _row(205, "powerSupply", 202, entPhysicalModelName="PSU-2"),
        ]

        context = SerialRules.load().for_device(first)
        if owner_of[serials[0]].vc_position != (2 if reverse else 1):
            # Switch 1's serial names the member at another position than row order gives it.
            with pytest.raises(VCNumberingError):
                attribute_inventory(inventory, [first, last], context, "reported")
            return

        owners = attribute_inventory(inventory, [first, last], context, "reported")

        owner = {row["entPhysicalIndex"]: found for row, found in zip(inventory, owners, strict=True)}
        assert (owner[201], owner[203]) == ((owner_of[serials[0]], "serial"), (owner_of[serials[0]], "ancestor-serial"))
        assert {owner[index] for index in (202, 204, 205)} == {(None, UNATTRIBUTED_SOURCE)}

    @pytest.mark.parametrize("serial", ["NEW123", "", "100052"], ids=["new", "blank", "owned"])
    def test_a_member_row_that_names_no_netbox_member_gives_its_card_to_no_member(self, serial):
        """Member 3 is new to NetBox, so neither it nor its card goes to a member; member 2's serial there refuses."""
        from netbox_librenms_plugin.import_utils.virtual_chassis import UNATTRIBUTED_SOURCE, VCNumberingError
        from netbox_librenms_plugin.serial_identity import SerialRules

        first, second = _vc_members(["100051", "100052"])
        inventory = [
            _row(210, "stack", 0),
            _row(211, "chassis", 210, position=1, entPhysicalSerialNum="100051"),
            _row(212, "chassis", 210, position=2, entPhysicalSerialNum="CD-34"),
            _row(213, "chassis", 210, position=3, entPhysicalSerialNum=serial),
            _row(214, "powerSupply", 211, entPhysicalModelName="PSU-1"),
            _row(215, "module", 213, entPhysicalModelName="CARD", entPhysicalSerialNum="CARD123"),
        ]
        context = SerialRules.load().for_device(first)

        if serial == "100052":
            with pytest.raises(VCNumberingError):
                attribute_inventory(inventory, [first, second], context, "reported")
            return
        owners = attribute_inventory(inventory, [first, second], context, "reported")

        owner = {row["entPhysicalIndex"]: found for row, found in zip(inventory, owners, strict=True)}
        assert (owner[211], owner[214]) == ((first, "serial"), (first, "ancestor-serial"))
        assert {owner[index] for index in (212, 213, 215)} == {(None, UNATTRIBUTED_SOURCE)}

    @pytest.mark.parametrize(
        ("first_serial", "second_serial", "positions", "withheld"),
        [
            ("100062", "12", (1, 2), True),
            ("100062", "", (-1, -1), True),
            ("100061", "12", (1, 2), False),
            ("100061", "", (-1, -1), False),
        ],
        ids=["reported-owned", "row-order-owned", "reported-free", "row-order-free"],
    )
    def test_a_position_names_no_member_that_another_member_row_owns_by_serial(
        self, first_serial, second_serial, positions, withheld
    ):
        """Switch 1 reports member 2's serial, so position 2 can not give Switch 2 that member too."""
        from netbox_librenms_plugin.import_utils.virtual_chassis import UNATTRIBUTED_SOURCE, VCNumberingError
        from netbox_librenms_plugin.serial_identity import SerialRules

        first, second = _vc_members(["100061", "100062"])
        inventory = [
            _row(220, "stack", 0),
            _row(221, "chassis", 220, position=positions[0], entPhysicalSerialNum=first_serial),
            _row(222, "chassis", 220, position=positions[1], entPhysicalSerialNum=second_serial),
            _row(223, "module", 222, entPhysicalModelName="CARD", entPhysicalSerialNum="CARD123"),
        ]

        context = SerialRules.load().for_device(first)
        if withheld:
            # Switch 1 at position 1 names member 2 by serial, so the inventory refuses.
            with pytest.raises(VCNumberingError):
                attribute_inventory(inventory, [first, second], context, "reported")
            return

        owners = attribute_inventory(inventory, [first, second], context, "reported")

        owner = {row["entPhysicalIndex"]: found for row, found in zip(inventory, owners, strict=True)}
        assert owner[221] == (first, "serial")
        assert (owner[222], owner[223]) == ((None, UNATTRIBUTED_SOURCE), (None, UNATTRIBUTED_SOURCE))

    @pytest.mark.parametrize(("fpc_serial", "inherits"), [("12", False), ("ZZZ999", True)], ids=["short", "identity"])
    def test_a_row_inherits_no_member_across_a_junos_fpc_with_a_short_serial(self, fpc_serial, inherits):
        """FPC 1 reports "12", which turns off the stack shape, so the inventory refuses and no row inherits a member."""
        from netbox_librenms_plugin.import_utils.virtual_chassis import UNATTRIBUTED_SOURCE, VCNumberingError
        from netbox_librenms_plugin.serial_identity import SerialRules

        master, member = make_junos_vc_members(f"junos-short-fpc-{fpc_serial}")
        inventory = [
            {**row, "entPhysicalSerialNum": fpc_serial} if row["entPhysicalIndex"] == 121 else row
            for row in junos_vc_inventory()
        ]

        context = SerialRules.load().for_device(master)
        if not inherits:
            with pytest.raises(VCNumberingError):
                attribute_inventory(inventory, [master, member], context, "reported")
            return

        owners = attribute_inventory(inventory, [master, member], context, "reported")

        owner = {row["entPhysicalIndex"]: found for row, found in zip(inventory, owners, strict=True)}
        assert owner[120] == (master, "serial")
        # "ZZZ999" keeps the stack, but it names no member, so FPC 1 and its PIC go to no member.
        assert (owner[121], owner[1210]) == ((None, UNATTRIBUTED_SOURCE), (None, UNATTRIBUTED_SOURCE))

    @pytest.mark.parametrize(("fpc_serial", "linked"), [("12", False), ("12350", True)], ids=["short", "unchanged"])
    def test_a_junos_row_that_names_an_fpc_with_a_short_serial_is_unattributed(self, fpc_serial, linked):
        """The PSU and fan name FPC 1; when it reports "12" the inventory refuses, so they never take the root's serial."""
        from netbox_librenms_plugin.import_utils.virtual_chassis import VCNumberingError
        from netbox_librenms_plugin.serial_identity import SerialRules

        master, member = make_junos_vc_members(f"junos-short-link-{fpc_serial}")
        inventory = [
            *(
                {**row, "entPhysicalSerialNum": fpc_serial} if row["entPhysicalIndex"] == 121 else row
                for row in junos_vc_inventory()
            ),
            _row(41, "fan", 4, entPhysicalModelName="PSU-FAN"),
        ]

        context = SerialRules.load().for_device(master)
        if not linked:
            with pytest.raises(VCNumberingError):
                attribute_inventory(inventory, [master, member], context, "reported")
            return

        owners = attribute_inventory(inventory, [master, member], context, "reported")

        owner = {row["entPhysicalIndex"]: found for row, found in zip(inventory, owners, strict=True)}
        assert owner[2][0] == master
        assert (owner[4], owner[30]) == ((member, "junos-member"), (member, "junos-member"))
        assert owner[41] == (member, "parent-context")

    @pytest.mark.parametrize("padded", [False, True], ids=["plain", "padded"])
    def test_a_padded_fpc_description_keeps_the_stack(self, padded):
        """FPC 0's description carries spaces at both ends; the stack keeps both FPCs and the members stay the same."""
        from netbox_librenms_plugin.import_utils.virtual_chassis import extract_vc_members
        from netbox_librenms_plugin.serial_identity import SerialRules

        master, member = make_junos_vc_members(f"junos-padded-fpc-{padded}")
        inventory = [
            {**row, "entPhysicalDescr": f"  {row['entPhysicalDescr']}  "}
            if padded and row["entPhysicalIndex"] == 120
            else row
            for row in junos_vc_inventory()
        ]
        context = SerialRules.load().for_device(master)

        owners = attribute_inventory(inventory, [master, member], context, "reported")

        owner = {row["entPhysicalIndex"]: found for row, found in zip(inventory, owners, strict=True)}
        assert [found["index"] for found in extract_vc_members(inventory, [context])] == [120, 121]
        assert (owner[120], owner[121], owner[2], owner[4]) == (
            (master, "serial"),
            (member, "serial"),
            (master, "junos-member"),
            (member, "junos-member"),
        )

    def test_a_container_described_as_only_its_fpc_slot_is_an_fpc(self):
        """A container described "FPC 1" is FPC 1 itself, so the stack keeps both FPCs and its PSU follows FPC 1."""
        from netbox_librenms_plugin.serial_identity import SerialRules

        master, member = make_junos_vc_members("junos-slot-only-fpc")
        descrs = {120: "FPC 0", 121: "FPC 1"}
        inventory = [
            {**row, "entPhysicalDescr": descrs[row["entPhysicalIndex"]]} if row["entPhysicalIndex"] in descrs else row
            for row in junos_vc_inventory()
        ]

        owners = attribute_inventory(inventory, [master, member], SerialRules.load().for_device(master), "reported")

        owner = {row["entPhysicalIndex"]: found for row, found in zip(inventory, owners, strict=True)}
        assert (owner[120], owner[121]) == ((master, "serial"), (member, "serial"))
        assert owner[4] == (member, "junos-member")

    @pytest.mark.parametrize(
        "descr",
        ["FPC 1 Power Supply 0", " FPC 1 Power Supply 0 ", "FPC 1 ", "FPC 1"],
        ids=["plain", "padded", "slot-only-padded", "slot-only"],
    )
    def test_a_padded_fpc_link_names_the_slot_as_the_anonymizer_reads_it(self, descr):
        """The anonymizer trims the description, so a padded "FPC 1 ..." names FPC 1 and follows its member."""
        from netbox_librenms_plugin.serial_identity import SerialRules

        master, member = make_junos_vc_members(f"junos-padded-link-{len(descr)}")
        inventory = [
            {**row, "entPhysicalDescr": descr} if row["entPhysicalIndex"] == 4 else row for row in junos_vc_inventory()
        ]

        owners = attribute_inventory(inventory, [master, member], SerialRules.load().for_device(master), "reported")

        owner = {row["entPhysicalIndex"]: found for row, found in zip(inventory, owners, strict=True)}
        assert owner[4] == (member, "junos-member")

    @pytest.mark.parametrize("other_serial", ["", "SN-BBB"], ids=["blank", "mixed"])
    def test_fpcs_with_a_blank_serial_refuse_the_inventory(self, other_serial):
        """Both FPCs report slot 1 and FPC 0 reports no serial, so no stack holds and no row gets a member."""
        from netbox_librenms_plugin.import_utils.virtual_chassis import VCNumberingError
        from netbox_librenms_plugin.serial_identity import SerialRules

        master, member = make_junos_vc_members(f"junos-blank-slot-{other_serial or 'blank'}")
        inventory = [
            {**row, "entPhysicalSerialNum": "", "entPhysicalParentRelPos": 1}
            if row["entPhysicalIndex"] == 120
            else {**row, "entPhysicalSerialNum": other_serial if row["entPhysicalIndex"] == 121 else ""}
            for row in junos_vc_inventory()
        ]

        with pytest.raises(VCNumberingError):
            attribute_inventory(inventory, [master, member], SerialRules.load().for_device(master), "reported")

    @pytest.mark.parametrize("bay", [True, False], ids=["named-bay", "no-bay"])
    def test_a_container_that_names_an_fpc_is_no_fpc(self, bay):
        """ "FPC 1 Power Supply Bay" names FPC 1; it is no FPC row, so its PSU follows FPC 1 and not the root's serial."""
        from netbox_librenms_plugin.serial_identity import SerialRules

        master, member = make_junos_vc_members(f"junos-fpc-bay-{bay}")
        inventory = junos_vc_inventory()
        if bay:
            inventory += [
                _row(140, "container", 1, position=5, entPhysicalDescr="FPC 1 Power Supply Bay"),
                _row(141, "powerSupply", 140, entPhysicalDescr="Power Supply 1", entPhysicalSerialNum="PSU141X"),
            ]

        owners = attribute_inventory(inventory, [master, member], SerialRules.load().for_device(master), "reported")

        owner = {row["entPhysicalIndex"]: found for row, found in zip(inventory, owners, strict=True)}
        assert (owner[120], owner[121], owner[4]) == ((master, "serial"), (member, "serial"), (member, "junos-member"))
        if bay:
            assert (owner[140], owner[141]) == ((member, "junos-member"), (member, "parent-context"))

    @pytest.mark.parametrize("fpc_reported", [False, True], ids=["no-fpc-rows", "fpc-1-reported"])
    def test_a_junos_root_with_fewer_than_two_fpcs_refuses_the_inventory(self, fpc_reported):
        """The root reports the master's serial, but no stack holds, so "FPC 1 Power Supply 0" never takes that serial."""
        from netbox_librenms_plugin.import_utils.virtual_chassis import VCNumberingError
        from netbox_librenms_plugin.serial_identity import SerialRules

        master, member = make_junos_vc_members(f"junos-no-fpc-{fpc_reported}")
        inventory = [
            row
            for row in junos_vc_inventory()
            if row["entPhysicalIndex"] in {1, 4} | ({121} if fpc_reported else set())
        ]

        with pytest.raises(VCNumberingError):
            attribute_inventory(inventory, [master, member], SerialRules.load().for_device(master), "reported")

    @pytest.mark.parametrize("stack", [False, True], ids=["unrecognized", "recognized"])
    def test_a_junos_fpc_link_is_read_from_the_description_only(self, stack):
        """The anonymizer keeps "FPC <n>" only in descriptions, so a name-only link must give what replay gives."""
        from netbox_librenms_plugin.import_utils.virtual_chassis import VCNumberingError
        from netbox_librenms_plugin.serial_identity import SerialRules

        master, member = make_junos_vc_members(f"junos-name-link-{stack}")
        inventory = junos_vc_inventory()
        if not stack:
            fpc = {"entPhysicalName": "EX4400-24X-S", "entPhysicalModelName": "650-151094"}
            descr = "FPC: EX4400-24X @ 2/*/*"
            inventory.append(
                _row(122, "container", 1, position=2, entPhysicalDescr=descr, entPhysicalSerialNum="12", **fpc)
            )
        live = [
            {**row, "entPhysicalName": "FPC 1 Power Supply 0", "entPhysicalDescr": "Power Supply 0"}
            if row["entPhysicalIndex"] == 4
            else row
            for row in inventory
        ]
        replayed = [{**row, "entPhysicalName": "NAME-0004"} if row["entPhysicalIndex"] == 4 else row for row in live]
        rules = SerialRules.load()

        def owner_of_the_psu(rows):
            owners = attribute_inventory(rows, [master, member], rules.for_device(master), "reported")
            return next(found for row, found in zip(rows, owners, strict=True) if row["entPhysicalIndex"] == 4)

        if not stack:
            # FPC 2's "12" turns off the stack shape, so live inventory and replay both refuse.
            for rows in (live, replayed):
                with pytest.raises(VCNumberingError):
                    owner_of_the_psu(rows)
            return
        assert owner_of_the_psu(live) == owner_of_the_psu(replayed)

    @pytest.mark.parametrize("case", ["short-fpc-2", "short-fpc-1-without-slot", "blank-serials"])
    def test_a_junos_inventory_outside_a_recognized_stack_refuses(self, case):
        """Outside a recognized stack, "FPC 1 ..." rows never resolve through the root's serial: the inventory refuses."""
        from netbox_librenms_plugin.import_utils.virtual_chassis import VCNumberingError
        from netbox_librenms_plugin.serial_identity import SerialRules

        master, member = make_junos_vc_members(f"junos-fpc-link-{case}")
        inventory = junos_vc_inventory()
        if case == "short-fpc-2":
            fpc = {"entPhysicalName": "EX4400-24X-S", "entPhysicalModelName": "650-151094"}
            inventory.append(
                _row(
                    122,
                    "container",
                    1,
                    position=2,
                    entPhysicalDescr="FPC: EX4400-24X @ 2/*/*",
                    entPhysicalSerialNum="12",
                    **fpc,
                )
            )
        elif case == "short-fpc-1-without-slot":
            inventory = [
                {**row, "entPhysicalSerialNum": "12", "entPhysicalParentRelPos": -1}
                if row["entPhysicalIndex"] == 121
                else row
                for row in inventory
            ]
        else:
            inventory = [{**row, "entPhysicalSerialNum": ""} for row in inventory]

        with pytest.raises(VCNumberingError):
            attribute_inventory(inventory, [master, member], SerialRules.load().for_device(master), "reported")

    @pytest.mark.parametrize("serial", ["12", "CHASSIS999"], ids=["short", "identity"])
    def test_no_member_is_inherited_across_a_short_serial_row_that_has_a_position(self, serial):
        """A lone chassis at position 2 is no recognized stack, so the inventory refuses with any serial."""
        from netbox_librenms_plugin.import_utils.virtual_chassis import VC_NUMBERING_UNRECOGNIZED, VCNumberingError
        from netbox_librenms_plugin.serial_identity import SerialRules

        first, second = _vc_members(["100081", "100082"])
        inventory = [
            _row(240, "chassis", 0, position=2, entPhysicalSerialNum=serial),
            _row(241, "module", 240, entPhysicalModelName="CARD"),
        ]

        with pytest.raises(VCNumberingError, match=VC_NUMBERING_UNRECOGNIZED):
            attribute_inventory(inventory, [first, second], SerialRules.load().for_device(first), "reported")

    @pytest.mark.parametrize("serial", ["12", "BAY140X"], ids=["short", "identity"])
    def test_no_member_is_inherited_across_a_short_serial_fpc_link(self, serial):
        """A short-serial FPC 2 makes the stack unrecognized, so the inventory refuses and the bay's child takes no member."""
        from netbox_librenms_plugin.import_utils.virtual_chassis import VC_NUMBERING_UNRECOGNIZED, VCNumberingError
        from netbox_librenms_plugin.serial_identity import SerialRules

        master, member = make_junos_vc_members(f"junos-short-bay-{serial}")
        fpc = {"entPhysicalName": "EX4400-24X-S", "entPhysicalModelName": "650-151094"}
        inventory = junos_vc_inventory() + [
            # A short-serial FPC 2 makes the stack unrecognized.
            _row(
                122,
                "container",
                1,
                position=2,
                entPhysicalDescr="FPC: EX4400-24X @ 2/*/*",
                entPhysicalSerialNum="12",
                **fpc,
            ),
            _row(
                140, "container", 1, position=5, entPhysicalDescr="FPC 0 Power Supply Bay", entPhysicalSerialNum=serial
            ),
            _row(141, "powerSupply", 140, entPhysicalDescr="Power Supply 0"),
        ]

        with pytest.raises(VCNumberingError, match=VC_NUMBERING_UNRECOGNIZED):
            attribute_inventory(inventory, [master, member], SerialRules.load().for_device(master), "reported")

    @pytest.mark.parametrize("serial", ["12", "0", "CARD999"], ids=["short", "zero", "identity"])
    def test_a_non_member_row_with_a_short_serial_keeps_its_member_row(self, serial):
        """The stack shape names the member rows, so a carrier below Switch 1 that reports "12" is no member."""
        from netbox_librenms_plugin.serial_identity import SerialRules

        first, second = _vc_members(["100071", "100072"])
        inventory = [
            _row(230, "stack", 0),
            _row(231, "chassis", 230, position=1, entPhysicalSerialNum="100071"),
            _row(232, "chassis", 230, position=2, entPhysicalSerialNum="100072"),
            _row(233, "module", 231, entPhysicalModelName="CARRIER", entPhysicalSerialNum=serial),
            _row(234, "module", 233, entPhysicalModelName="CARD", entPhysicalSerialNum="CARD123"),
        ]

        owners = attribute_inventory(inventory, [first, second], SerialRules.load().for_device(first), "reported")

        owner = {row["entPhysicalIndex"]: found for row, found in zip(inventory, owners, strict=True)}
        assert owner[231] == (first, "serial")
        assert (owner[233], owner[234]) == ((first, "ancestor-serial"), (first, "ancestor-serial"))

    @pytest.mark.parametrize(
        "chain",
        ["missing-parent", "parent-loop", "root-level", "no-containment", "null-containment", "fractional-parent"],
    )
    def test_a_row_whose_walk_misses_the_stack_root_is_unattributed(self, chain):
        """Only a walk up to the stack root gives the open page device; any other end of the walk proves no member."""
        from netbox_librenms_plugin.import_utils.virtual_chassis import UNATTRIBUTED_SOURCE
        from netbox_librenms_plugin.serial_identity import SerialRules

        first, second = _vc_members(["100091", "100092"])
        parent = {"missing-parent": 299, "parent-loop": 251, "root-level": 0, "fractional-parent": 240.5}.get(chain)
        card = _row(250, "module", parent, entPhysicalModelName="CARD")
        if chain == "no-containment":
            del card["entPhysicalContainedIn"]
        inventory = [
            _row(240, "stack", 0),
            _row(241, "chassis", 240, position=1, entPhysicalSerialNum="100091"),
            _row(242, "chassis", 240, position=2, entPhysicalSerialNum="100092"),
            card,
            _row(251, "module", 250, entPhysicalModelName="SUBCARD"),
        ]

        owners = attribute_inventory(inventory, [first, second], SerialRules.load().for_device(first), "reported")

        owner = {row["entPhysicalIndex"]: found for row, found in zip(inventory, owners, strict=True)}
        assert (owner[250], owner[251]) == ((None, UNATTRIBUTED_SOURCE), (None, UNATTRIBUTED_SOURCE))

    def test_a_row_whose_walk_reaches_the_stack_root_belongs_to_the_page_device(self):
        from netbox_librenms_plugin.serial_identity import SerialRules

        first, second = _vc_members(["100093", "100094"])
        inventory = [
            _row(240, "stack", 0),
            _row(241, "chassis", 240, position=1, entPhysicalSerialNum="100093"),
            _row(242, "chassis", 240, position=2, entPhysicalSerialNum="100094"),
            _row(250, "module", 240, entPhysicalModelName="CARD"),
            _row(251, "module", 250, entPhysicalModelName="SUBCARD"),
        ]

        owners = attribute_inventory(inventory, [first, second], SerialRules.load().for_device(first), "reported")

        assert owners[0] == owners[3] == owners[4] == (None, "default")

    @pytest.mark.parametrize("stored", [("", ""), ("SN-AAA", "SN-BBB")], ids=["blank", "fpc-serials"])
    def test_junos_fpcs_sharing_a_slot_follow_only_their_serials(self, stored):
        """Two FPCs that both report slot 1 get positions from row order, which names no member of a serial FPC."""
        from netbox_librenms_plugin.import_utils.virtual_chassis import UNATTRIBUTED_SOURCE
        from netbox_librenms_plugin.serial_identity import SerialRules
        from netbox_librenms_plugin.tests.conftest import make_virtual_chassis_members

        _chassis, (first, second) = make_virtual_chassis_members("junos-shared-slot", count=2)
        for device, serial in zip((first, second), stored, strict=True):
            device.serial = serial
            device.save(update_fields=["serial"])
        fpc = {"entPhysicalDescr": "FPC: EX4400-24X @ 1/*/*", "entPhysicalName": "EX4400-24X-S"}
        inventory = [
            _row(1, "chassis", 0, entPhysicalDescr="Juniper Virtual Chassis Switch", entPhysicalSerialNum="SN-AAA"),
            _row(120, "container", 1, position=1, entPhysicalSerialNum="SN-AAA", **fpc),
            _row(121, "container", 1, position=1, entPhysicalSerialNum="SN-BBB", **fpc),
            _row(1210, "module", 121, position=2, entPhysicalModelName="PIC"),
            # "FPC 1" names a slot that two FPCs share, so no FPC gives it a member.
            _row(4, "powerSupply", 1, position=2, entPhysicalDescr="FPC 1 Power Supply 0", entPhysicalModelName="PSU"),
        ]

        owners = attribute_inventory(inventory, [first, second], SerialRules.load().for_device(second), "reported")

        owner = {row["entPhysicalIndex"]: found for row, found in zip(inventory, owners, strict=True)}
        assert owner[4] == (None, UNATTRIBUTED_SOURCE)
        if stored[0]:
            assert (owner[120], owner[121], owner[1210]) == (
                (first, "serial"),
                (second, "serial"),
                (second, "ancestor-serial"),
            )
        else:
            assert {owner[index] for index in (120, 121, 1210)} == {(None, UNATTRIBUTED_SOURCE)}


@pytest.mark.parametrize("stored", ["ABC-SMD", "S/N ABC-SMD"])
def test_serial_matches_device_keys_the_serial_of_the_attributed_member(stored):
    """A chassis-level "S/N ABC" row matches a member stored as "ABC" or as "S/N ABC" under the seeded rule."""
    from netbox_librenms_plugin.inventory_policy import load_inventory_policy
    from netbox_librenms_plugin.models import InventoryIgnoreRule, NormalizationRule
    from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView, _check_ignore_rules

    NormalizationRule.objects.get_or_create(
        scope="serial", match_pattern=r"^S/N\s+(.+)$", manufacturer=None, defaults={"replacement": r"\1"}
    )
    InventoryIgnoreRule.objects.all().delete()
    InventoryIgnoreRule.objects.create(
        name="Hide the member board", match_type="serial_matches_device", pattern="", action="skip"
    )
    page, member = _vc_members(["PAGE-SMD", stored])
    row = _row(5, "module", 900, entPhysicalSerialNum="S/N ABC-SMD")
    stack = [_row(900, "chassis", 0), _row(901, "chassis", 900, position=1), _row(902, "chassis", 900, position=2)]
    policy = load_inventory_policy(page.pk)

    _default, contexts = BaseModuleTableView._build_inventory_ignore_contexts(
        policy.page_device, [*stack, row], policy.vc_members, policy
    )

    context = contexts[("index", 5)]
    assert context["selected_device"].pk == member.pk
    index_map = {item["entPhysicalIndex"]: item for item in [*stack, row]}
    assert _check_ignore_rules(row, stack[0], context["ignore_rules"], index_map, context["device_identity"]) == "skip"


def test_a_masterless_chassis_gives_no_ignore_contexts():
    """Without a master the numbering rule is unknown, so no row gets a member or a member's ignore rules."""
    from dcim.models import VirtualChassis

    from netbox_librenms_plugin.import_utils.virtual_chassis import VC_NUMBERING_NO_MASTER, VCNumberingError
    from netbox_librenms_plugin.inventory_policy import load_inventory_policy
    from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

    page, _member = _vc_members(["PAGE-MASTERLESS", "ABC-MASTERLESS"])
    VirtualChassis.objects.filter(pk=page.virtual_chassis_id).update(master=None)
    stack = [_row(900, "chassis", 0), _row(901, "chassis", 900, position=1), _row(902, "chassis", 900, position=2)]
    policy = load_inventory_policy(page.pk)

    with pytest.raises(VCNumberingError, match=VC_NUMBERING_NO_MASTER):
        BaseModuleTableView._build_inventory_ignore_contexts(policy.page_device, stack, policy.vc_members, policy)


def test_a_member_serial_names_its_owner_only_under_its_own_rules():
    """Only the page maker strips "TAG ", so "TAG ABC" names no member that stores "ABC", and no position names one."""
    from dcim.models import Device, DeviceType, Manufacturer

    from netbox_librenms_plugin.import_utils.virtual_chassis import UNATTRIBUTED_SOURCE, VCNumberingError
    from netbox_librenms_plugin.models import NormalizationRule
    from netbox_librenms_plugin.serial_identity import SerialRules

    page, member = _vc_members(["PAGE-POSN", "ABC-POSN"])
    NormalizationRule.objects.create(
        scope="serial", match_pattern=r"^TAG (.+)$", replacement=r"\1", manufacturer=page.device_type.manufacturer
    )
    other_maker = Manufacturer.objects.create(name="Positioned member maker", slug="positioned-member-maker")
    member_type = DeviceType.objects.create(
        manufacturer=other_maker, model="Positioned member", slug="positioned-member"
    )
    Device.objects.filter(pk=member.pk).update(device_type=member_type)
    member.refresh_from_db()
    inventory = [
        _row(900, "chassis", 0),
        _row(901, "chassis", 900, position=1, entPhysicalSerialNum="TAG ABC-POSN"),
        _row(902, "chassis", 900, position=2),
    ]
    rules = SerialRules.load()

    owners = attribute_inventory(
        inventory, [page, member], rules.for_device(page), "reported", member_context=rules.for_module_target
    )

    assert owners[1:] == [(None, UNATTRIBUTED_SOURCE)] * 2
    # Under the page rules for every member, the row at position 1 names the member at 2.
    with pytest.raises(VCNumberingError):
        attribute_inventory(inventory, [page, member], rules.for_device(page), "reported")


def test_a_masterless_junos_stack_is_detected_under_the_rules_of_any_member():
    """The page maker strips "TAG-" to a short value; the member's rules keep FPC 1's serial, so its PSU follows it."""
    from dcim.models import Device, DeviceType, Manufacturer

    from netbox_librenms_plugin.models import NormalizationRule
    from netbox_librenms_plugin.serial_identity import SerialRules

    page, member = make_junos_vc_members("junos-masterless-admits")
    # Under the page rules alone FPC 1 has no serial identity, so no stack is recognized and the numbering refuses.
    maker = Manufacturer.objects.create(name="Junos masterless member maker", slug="junos-masterless-member-maker")
    member_type = DeviceType.objects.create(manufacturer=maker, model="Junos masterless", slug="junos-masterless")
    Device.objects.filter(pk=member.pk).update(serial="TAG-AB", device_type=member_type)
    page.refresh_from_db()
    member.refresh_from_db()
    NormalizationRule.objects.create(
        scope="serial", match_pattern=r"^TAG-(.+)$", replacement=r"\1", manufacturer=page.device_type.manufacturer
    )
    inventory = [
        {**row, "entPhysicalSerialNum": "TAG-AB"} if row["entPhysicalSerialNum"] == "12350" else row
        for row in junos_vc_inventory()
    ]
    rules = SerialRules.load()

    owners = attribute_inventory(
        inventory, [page, member], rules.for_device(page), "reported", member_context=rules.for_module_target
    )

    owner = {row["entPhysicalIndex"]: found or page for row, (found, _source) in zip(inventory, owners, strict=True)}
    assert (owner[121], owner[4]) == (member, member)


@pytest.mark.parametrize("index", [None, 0], ids=["no-index", "root-sentinel"])
@pytest.mark.parametrize("missing", [(), (301,), (301, 302)], ids=["none", "one", "both"])
def test_a_member_row_without_an_index_refuses_the_inventory(missing, index):
    """A member row with no index holds no row below it, and index 0 would claim the root rows."""
    from netbox_librenms_plugin.import_utils.virtual_chassis import VC_NUMBERING_UNRECOGNIZED, VCNumberingError
    from netbox_librenms_plugin.serial_identity import SerialRules

    first, second = _vc_members(["100091", "100092"])
    # A member row gives a member only by its own serial.
    member_rows = [
        _row(301, "chassis", 300, position=1, entPhysicalSerialNum=first.serial),
        _row(302, "chassis", 300, position=2, entPhysicalSerialNum=second.serial),
    ]
    inventory = [
        _row(300, "stack", 0),
        *({**row, "entPhysicalIndex": index} if row["entPhysicalIndex"] in missing else row for row in member_rows),
        _row(311, "module", 302, entPhysicalModelName="CARD"),
        _row(320, "module", 0, entPhysicalModelName="ROOT-CARD"),
    ]
    context = SerialRules.load().for_device(first)

    if missing:
        with pytest.raises(VCNumberingError, match=VC_NUMBERING_UNRECOGNIZED):
            attribute_inventory(inventory, [first, second], context, "reported")
    else:
        owners = attribute_inventory(inventory, [first, second], context, "reported")
        assert [owner for owner, _source in owners[-2:]] == [
            second,
            None,
        ]


@pytest.mark.parametrize("stacked", [True, False], ids=["stack", "standalone"])
@pytest.mark.parametrize("index", [340, None], ids=["indexed", "no-index"])
def test_a_row_below_a_member_without_an_index_refuses_the_inventory(index, stacked):
    """A row without an index can hold no row below it, so every row of a stack inventory needs one."""
    from netbox_librenms_plugin.import_utils.virtual_chassis import VC_NUMBERING_UNRECOGNIZED, VCNumberingError
    from netbox_librenms_plugin.serial_identity import SerialRules

    members = _vc_members(["100095", "100096"])
    inventory = [
        _row(300, "stack", 0),
        _row(301, "chassis", 300, position=1, entPhysicalSerialNum=members[0].serial),
        _row(302, "chassis", 300, position=2, entPhysicalSerialNum=members[1].serial),
        _row(index, "fan", 302),
    ]
    vc_members = members if stacked else []
    context = SerialRules.load().for_device(members[0])

    if stacked and index is None:
        with pytest.raises(VCNumberingError, match=VC_NUMBERING_UNRECOGNIZED):
            attribute_inventory(inventory, vc_members, context, "reported")
    else:
        owner, _source = attribute_inventory(inventory, vc_members, context, "reported")[-1]
        assert owner == (members[1] if stacked else None)


@pytest.mark.parametrize("shape", ["positive", "container-at-0", "junos-root-at-0"])
def test_a_stack_row_at_index_0_refuses_the_inventory(shape):
    """Index 0 is the parent of the root rows, so a stack row at index 0 makes every root row's parent unknown."""
    from netbox_librenms_plugin.import_utils.virtual_chassis import VC_NUMBERING_UNRECOGNIZED, VCNumberingError
    from netbox_librenms_plugin.serial_identity import SerialRules

    if shape == "junos-root-at-0":
        members = list(make_junos_vc_members("junos-root-at-0"))
        moved = {"entPhysicalIndex": 0, "entPhysicalContainedIn": 0}
        inventory = [
            {key: moved.get(key, value) if value == 1 and key in moved else value for key, value in row.items()}
            for row in junos_vc_inventory()
        ]
    else:
        members = _vc_members(["100093", "100094"])
        inventory = [
            _row(300, "stack", 0),
            _row(301, "chassis", 300, position=1, entPhysicalSerialNum=members[0].serial),
            _row(302, "chassis", 300, position=2, entPhysicalSerialNum=members[1].serial),
            _row(0 if shape == "container-at-0" else 330, "container", 302),
            _row(320, "module", 0, entPhysicalModelName="ROOT-CARD"),
        ]
    context = SerialRules.load().for_device(members[0])

    if shape == "positive":
        owners = attribute_inventory(inventory, members, context, "reported")
        assert [owner for owner, _source in owners[-2:]] == [members[1], None]
    else:
        with pytest.raises(VCNumberingError, match=VC_NUMBERING_UNRECOGNIZED):
            attribute_inventory(inventory, members, context, "reported")


@pytest.mark.parametrize(
    ("root_serial", "row_serial", "unattributed"),
    [("", "", False), ("12", "", False), ("12", "34", True)],
    ids=["blank-root", "root-without-identity", "row-without-identity"],
)
def test_the_stack_root_serial_unattributes_no_row(root_serial, row_serial, unattributed):
    """The stack root owns no member, so its serial without an identity leaves the rows below it on the page device."""
    from netbox_librenms_plugin.import_utils.virtual_chassis import UNATTRIBUTED_SOURCE
    from netbox_librenms_plugin.serial_identity import SerialRules

    first, second = _vc_members([f"ROOT-ONE-{root_serial}{row_serial}", f"ROOT-TWO-{root_serial}{row_serial}"])
    inventory = [
        _row(900, "stack", 0, entPhysicalSerialNum=root_serial),
        _row(901, "chassis", 900, position=1, entPhysicalSerialNum=first.serial),
        _row(902, "chassis", 900, position=2, entPhysicalSerialNum=second.serial),
        _row(905, "module", 900, entPhysicalSerialNum=row_serial),
        # A row between the root and a module can be a member that NetBox does not hold.
        _row(906, "container", 900, entPhysicalSerialNum="56"),
        _row(907, "module", 906),
    ]

    owners = attribute_inventory(inventory, [first, second], SerialRules.load().for_device(first), "reported")

    owner = {row["entPhysicalIndex"]: found for row, found in zip(inventory, owners, strict=True)}
    assert owner[905] == ((None, UNATTRIBUTED_SOURCE) if unattributed else (None, "default"))
    assert owner[907] == (None, UNATTRIBUTED_SOURCE)


def _masterless_pair_with_a_member_rule(tag):
    """Return ``(page, member)`` at positions 1 and 2; only the member's maker strips a leading "X" of a serial."""
    from dcim.models import Device, DeviceType, Manufacturer

    from netbox_librenms_plugin.models import NormalizationRule

    page, member = _vc_members([f"MEM-A{tag}", f"MEM-B{tag}"])
    maker = Manufacturer.objects.create(name=f"X-strip maker {tag}", slug=f"x-strip-maker-{tag}".lower())
    member_type = DeviceType.objects.create(manufacturer=maker, model=f"X-strip {tag}", slug=f"x-strip-{tag}".lower())
    Device.objects.filter(pk=member.pk).update(device_type=member_type)
    NormalizationRule.objects.create(scope="serial", match_pattern=r"^X(.+)$", replacement=r"\1", manufacturer=maker)
    return page, member


def _contexts(page, stack):
    from netbox_librenms_plugin.inventory_policy import load_inventory_policy
    from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

    policy = load_inventory_policy(page.pk)
    _default, contexts = BaseModuleTableView._build_inventory_ignore_contexts(
        policy.page_device, stack, policy.vc_members, policy
    )
    return {
        index: (contexts[("index", index)]["selected_device"], contexts[("index", index)]["resolution_source"])
        for index in (row["entPhysicalIndex"] for row in stack[1:])
    }


def test_two_member_rows_that_claim_one_member_give_no_row_a_member():
    """Under the member's rules both member rows name it, so neither member row nor the card below them takes it."""
    page, member = _masterless_pair_with_a_member_rule("CLAIM1")
    stack = [
        _row(900, "chassis", 0),
        _row(5, "chassis", 900, position=1, entPhysicalSerialNum="XMEM-BCLAIM1"),
        _row(6, "chassis", 900, position=2, entPhysicalSerialNum="MEM-BCLAIM1"),
        _row(7, "module", 5),
        _row(8, "module", 6),
        # A card that repeats the contested member's serial names it no more than the member rows do.
        _row(9, "module", 900, entPhysicalSerialNum="MEM-BCLAIM1"),
        _row(10, "module", 5, entPhysicalSerialNum="XMEM-BCLAIM1"),
        _row(11, "port", 9),
    ]

    owners = _contexts(page, stack)

    assert {index: source for index, (_device, source) in owners.items()} == dict.fromkeys(
        (5, 6, 7, 8, 9, 10, 11), "unattributed"
    )


def test_one_member_row_that_claims_a_member_keeps_its_serial_owner():
    """Only row 6 names the member, so its serial decides and row 5 takes the page by its position."""
    page, member = _masterless_pair_with_a_member_rule("CLAIM2")
    stack = [
        _row(900, "chassis", 0),
        _row(5, "chassis", 900, position=1, entPhysicalSerialNum="MEM-ACLAIM2"),
        _row(6, "chassis", 900, position=2, entPhysicalSerialNum="XMEM-BCLAIM2"),
        _row(7, "module", 5),
        _row(8, "module", 6),
    ]

    owners = _contexts(page, stack)

    assert {index: (device.pk, source) for index, (device, source) in owners.items()} == {
        5: (page.pk, "serial"),
        6: (member.pk, "serial"),
        7: (page.pk, "ancestor-serial"),
        8: (member.pk, "ancestor-serial"),
    }


@pytest.mark.parametrize("contained_in", [900, 5], ids=["under-the-root", "under-a-member-row"])
def test_a_card_serial_of_two_members_gives_the_card_no_member(contained_in):
    """Both members store one serial key, so the card that reports it takes neither member, nor the page or its row."""
    from netbox_librenms_plugin.models import NormalizationRule
    from netbox_librenms_plugin.serial_identity import SerialRules

    NormalizationRule.objects.get_or_create(
        scope="serial", match_pattern=r"^S/N\s+(.+)$", manufacturer=None, defaults={"replacement": r"\1"}
    )
    first, second = _vc_members(["200017", "S/N 200017"])
    inventory = [
        _row(900, "stack", 0),
        _row(5, "chassis", 900, position=1),
        _row(6, "chassis", 900, position=2),
        _row(7, "module", contained_in, entPhysicalSerialNum="200017"),
        _row(8, "port", 7),
    ]

    owners = attribute_inventory(inventory, [first, second], SerialRules.load().for_device(first))

    assert owners[3:] == [(None, "unattributed"), (None, "unattributed")]


def test_a_member_row_serial_of_two_other_members_overrides_no_position():
    """Members 1 and 2 hold the serial that the member row at position 3 reports, so the row names no member."""
    from netbox_librenms_plugin.models import NormalizationRule
    from netbox_librenms_plugin.serial_identity import SerialRules

    NormalizationRule.objects.get_or_create(
        scope="serial", match_pattern=r"^S/N\s+(.+)$", manufacturer=None, defaults={"replacement": r"\1"}
    )
    members = _vc_members(["300019", "S/N 300019", "THIRD-300"])
    inventory = [
        _row(900, "stack", 0),
        _row(5, "chassis", 900, position=1),
        _row(6, "chassis", 900, position=2),
        _row(7, "chassis", 900, position=3, entPhysicalSerialNum="300019"),
        _row(8, "module", 7),
    ]

    owners = attribute_inventory(inventory, members, SerialRules.load().for_device(members[0]))

    assert owners[3:] == [(None, "unattributed"), (None, "unattributed")]


@pytest.mark.parametrize("claimed", ["contested", "shared"])
def test_a_stack_root_serial_of_no_one_member_gives_the_root_no_member(claimed):
    """The root reports the serial of a contested member or of two members, so the root row takes no member."""
    from netbox_librenms_plugin.inventory_policy import load_inventory_policy
    from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

    if claimed == "contested":
        page, member = _masterless_pair_with_a_member_rule("ROOT1")
        root_serial, serials = "MEM-BROOT1", ("XMEM-BROOT1", "MEM-BROOT1")
    else:
        from netbox_librenms_plugin.models import NormalizationRule

        NormalizationRule.objects.get_or_create(
            scope="serial", match_pattern=r"^S/N\s+(.+)$", manufacturer=None, defaults={"replacement": r"\1"}
        )
        page, member = _vc_members(["400023", "S/N 400023"])
        root_serial, serials = "400023", ("", "")
    stack = [
        _row(900, "chassis", 0, entPhysicalSerialNum=root_serial),
        _row(5, "chassis", 900, position=1, entPhysicalSerialNum=serials[0]),
        _row(6, "chassis", 900, position=2, entPhysicalSerialNum=serials[1]),
    ]
    policy = load_inventory_policy(page.pk)

    _default, contexts = BaseModuleTableView._build_inventory_ignore_contexts(
        policy.page_device, stack, policy.vc_members, policy
    )

    assert contexts[("index", 900)]["resolution_source"] == "unattributed"
