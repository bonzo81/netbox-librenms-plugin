"""
Built-in units of a fixed platform that takes transceivers but no modules (Nokia 7250 IXR-X).

The system board reports itself as "Slot 1" (ioModule), "MDA 1/1" (mdaModule, below Slot 1) and "Slot A"
(cpmModule), all with the chassis part number and serial. The transceiver in port 1/1/c1 sits below MDA 1/1.
"""

from html.parser import HTMLParser
from urllib.parse import parse_qsl, urlsplit

import pytest
from django.urls import reverse

pytestmark = pytest.mark.django_db

SERVER_KEY = "default"
PART_NUMBER = "3HE15789AARF01"
OPTIC_MODEL = "QSFP-DD-400G-DR4"
CHASSIS, SLOT_1, MDA, OPTIC, SLOT_A = 1, 50, 60, 70, 80
BUILT_IN_UNITS = (SLOT_1, MDA, SLOT_A)


def ixr_inventory():
    """Return the ENTITY-MIB rows LibreNMS reports for the system board and one transceiver."""
    rows = [
        (CHASSIS, 0, "chassis", "Chassis", PART_NUMBER, "NS230961125"),
        (SLOT_1, CHASSIS, "ioModule", "Slot 1", PART_NUMBER, "NS230961125"),
        (MDA, SLOT_1, "mdaModule", "MDA 1/1", PART_NUMBER, "NS230961125"),
        (OPTIC, MDA, "port", "1/1/c1", OPTIC_MODEL, "OPTIC-SN-1"),
        (SLOT_A, CHASSIS, "cpmModule", "Slot A", PART_NUMBER, "NS230961125"),
    ]
    return [
        {
            "entPhysicalIndex": index,
            "entPhysicalContainedIn": parent,
            "entPhysicalClass": phys_class,
            "entPhysicalName": name,
            "entPhysicalDescr": name,
            "entPhysicalModelName": model,
            "entPhysicalSerialNum": serial,
            "entPhysicalParentRelPos": 1,
        }
        for index, parent, phys_class, name, model, serial in rows
    ]


def seed_snapshot(device, inventory):
    """Cache *inventory* as the device's LibreNMS snapshot, as a Modules refresh stores it."""
    from django.core.cache import cache

    from netbox_librenms_plugin.tests.view_test_helpers import trusted_module_inventory_payload
    from netbox_librenms_plugin.views.mixins import CacheMixin

    payload = trusted_module_inventory_payload(device, inventory, server_key=SERVER_KEY)
    cache.set(CacheMixin().get_cache_key(device, "inventory", server_key=SERVER_KEY), payload)


def ixr_device(name, *, part_number=PART_NUMBER):
    """Create a 7250 IXR-X with a device-level bay for port 1/1/c1 and cache its inventory snapshot."""
    from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays, make_module_type_with_bays

    device = make_device_with_module_bays(name, ["1/1/c1"])
    device.device_type.part_number = part_number
    device.device_type.save()
    make_module_type_with_bays(OPTIC_MODEL, manufacturer=device.device_type.manufacturer)
    seed_snapshot(device, ixr_inventory())
    return device


def model_rule(**fields):
    from netbox_librenms_plugin.models import InventoryIgnoreRule

    return InventoryIgnoreRule.objects.create(
        name="Fixed-platform built-in units",
        match_type="model_matches_device_type",
        pattern="",
        action="transparent",
        require_serial_match_parent=False,
        **fields,
    )


def tab_rows(device, *, user=None):
    """Build the Modules tab from its cached snapshot through the real view and return its rows by index."""
    from django.urls import reverse

    from netbox_librenms_plugin.tests.view_test_helpers import make_request
    from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

    request = make_request(
        "get",
        {"tab": "modules", "server_key": SERVER_KEY},
        user=user,
        path=reverse("plugins:netbox_librenms_plugin:device_librenms_sync", kwargs={"pk": device.pk}),
    )
    view = DeviceModuleTableView()
    view.setup(request, pk=device.pk)
    view.cache_only = True
    context = view.get_context_data(request, device, server_key=SERVER_KEY)
    return {row["ent_physical_index"]: row for row in context["table"].data}


class TestNestedBuiltInUnits:
    """The model rule looks through ancestors that are built-in units themselves."""

    def test_the_model_rule_hides_every_built_in_unit_and_lifts_the_transceiver(self):
        device = ixr_device("ixr-nested")
        model_rule()

        rows = tab_rows(device)

        assert set(rows) == {OPTIC}
        assert (rows[OPTIC]["depth"], rows[OPTIC]["module_bay"]) == (0, "1/1/c1")

    def test_without_the_part_number_the_built_in_units_stay_rows(self):
        device = ixr_device("ixr-no-part-number", part_number="")
        model_rule()

        rows = tab_rows(device)

        assert {SLOT_1, SLOT_A, OPTIC} <= set(rows)
        assert rows[OPTIC]["depth"] > 0

    def test_a_unit_below_a_real_module_is_not_matched(self):
        from netbox_librenms_plugin.views.base.modules_view import DeviceIdentity, _check_ignore_rules
        from netbox_librenms_plugin.serial_identity import plain_context

        rule = model_rule()
        inventory = {item["entPhysicalIndex"]: item for item in ixr_inventory()}
        # A line card of its own model holds the unit, so the unit is a real FRU on that card.
        inventory[SLOT_1] = {**inventory[SLOT_1], "entPhysicalModelName": "3HE16474AA"}
        identity = DeviceIdentity(
            type_models=frozenset({PART_NUMBER.casefold()}),
            serial_context=plain_context(),
            module_serial_context=plain_context(),
        )

        assert _check_ignore_rules(inventory[MDA], inventory[SLOT_1], [rule], inventory, identity) is None
        assert _check_ignore_rules(inventory[SLOT_1], inventory[CHASSIS], [rule], inventory, identity) is None

    def test_a_built_in_chain_must_end_at_the_chassis(self):
        from netbox_librenms_plugin.views.base.modules_view import DeviceIdentity, _check_ignore_rules
        from netbox_librenms_plugin.serial_identity import plain_context

        rule = model_rule()
        inventory = {item["entPhysicalIndex"]: item for item in ixr_inventory()}
        inventory[SLOT_1] = {**inventory[SLOT_1], "entPhysicalContainedIn": 999}
        identity = DeviceIdentity(
            type_models=frozenset({PART_NUMBER.casefold()}),
            serial_context=plain_context(),
            module_serial_context=plain_context(),
        )

        assert _check_ignore_rules(inventory[MDA], inventory[SLOT_1], [rule], inventory, identity) is None

    def test_the_serial_rule_still_takes_direct_chassis_children_only(self):
        from netbox_librenms_plugin.models import InventoryIgnoreRule

        device = ixr_device("ixr-serial-rule", part_number="")
        device.serial = "NS230961125"
        device.save()
        InventoryIgnoreRule.objects.create(
            name="Embedded board", match_type="serial_matches_device", pattern="", action="transparent"
        )

        rows = tab_rows(device)

        assert SLOT_1 not in rows
        assert SLOT_A not in rows
        assert MDA in rows

    def test_the_lifted_transceiver_installs_into_the_device_bay(self):
        from dcim.models import Module

        from netbox_librenms_plugin.tests.view_test_helpers import (
            make_request,
            post,
            render_module_tab,
            rendered_module_form,
        )
        from netbox_librenms_plugin.views.sync.modules import InstallModuleView

        device = ixr_device("ixr-install")
        model_rule()
        _action, fields = rendered_module_form(render_module_tab(device), "install-module", OPTIC)

        post(InstallModuleView(), make_request(data=fields), pk=device.pk)

        module = Module.objects.get(device=device, serial="OPTIC-SN-1")
        assert (module.module_bay.name, module.module_bay.module_id) == ("1/1/c1", None)


# --- Mark built-in -----------------------------------------------------------------------------------


class _Controls(HTMLParser):
    """Collect each rendered "Mark built-in" control with the index of its table row."""

    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.row, self.controls = None, {}
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "tr" and "data-ent-index" in attrs:
            self.row = int(attrs["data-ent-index"])
        if attrs.get("data-action") == "mark-built-in":
            url = urlsplit(attrs.get("hx-get") or attrs.get("href"))
            self.controls[self.row] = (tag, url.path, dict(parse_qsl(url.query, keep_blank_values=True)))


def controls(device, *, user=None):
    from netbox_librenms_plugin.tests.view_test_helpers import render_module_tab

    return _Controls(render_module_tab(device, user=user)).controls


def modal_form(device, index, *, user=None):
    """Open the confirm modal of row *index* through the real view and return the fields its form posts."""
    from netbox_librenms_plugin.tests.view_test_helpers import get, make_request, rendered_module_form
    from netbox_librenms_plugin.views.sync.modules import MarkBuiltInView

    tag, _path, query = controls(device)[index]
    assert tag == "button"
    response = get(MarkBuiltInView(), make_request("get", query, user=user), pk=device.pk)
    assert response.status_code == 200, response.content
    action, fields = rendered_module_form(response.content.decode(), "mark-built-in", index)
    assert action == reverse("plugins:netbox_librenms_plugin:mark_built_in", kwargs={"pk": device.pk})
    return fields


def mark(device, fields, *, user=None):
    """POST the confirm form through the real view and return the request, for its messages."""
    from netbox_librenms_plugin.tests.view_test_helpers import make_request, post
    from netbox_librenms_plugin.views.sync.modules import MarkBuiltInView

    request = make_request(data=fields, user=user)
    post(MarkBuiltInView(), request, pk=device.pk)
    return request


def built_in_rules():
    from netbox_librenms_plugin.models import InventoryIgnoreRule

    return [rule for rule in InventoryIgnoreRule.objects.order_by("pk") if rule.hides_built_in_units]


def written(device):
    """Return what the action may write: the part number of the device type and every ignore rule."""
    from dcim.models import DeviceType

    from netbox_librenms_plugin.models import InventoryIgnoreRule

    return (
        DeviceType.objects.get(pk=device.device_type_id).part_number,
        list(InventoryIgnoreRule.objects.order_by("pk").values()),
    )


def user_with(name, *perms):
    from dcim.models import Device, Interface, ModuleBay

    from netbox_librenms_plugin.tests.view_test_helpers import make_user_with_perms

    return make_user_with_perms(name, [("view", Device), ("view", Interface), ("view", ModuleBay), *perms])


class TestCandidate:
    """built_in_candidate(): the one test that the table and the writer apply."""

    @staticmethod
    def _candidate(index, *, type_models=(), has_bay=False, **changes):
        from netbox_librenms_plugin.views.base.modules_view import DeviceIdentity, built_in_candidate
        from netbox_librenms_plugin.serial_identity import plain_context

        inventory = {item["entPhysicalIndex"]: item for item in ixr_inventory()}
        inventory[index] = {**inventory[index], **changes}
        identity = DeviceIdentity(
            type_models=frozenset(type_models), serial_context=plain_context(), module_serial_context=plain_context()
        )
        candidate = built_in_candidate(inventory[index], inventory, identity, has_bay=has_bay)
        return None if candidate is None else (candidate.model, candidate.records_part_number)

    def test_a_chassis_level_unit_without_a_bay_is_a_candidate(self):
        assert self._candidate(SLOT_1) == (PART_NUMBER, True)
        assert self._candidate(SLOT_A) == (PART_NUMBER, True)

    def test_a_unit_that_reports_the_device_type_needs_only_the_rule(self):
        assert self._candidate(SLOT_1, type_models={PART_NUMBER.casefold()}) == (PART_NUMBER, False)

    @pytest.mark.parametrize(
        ("index", "kwargs"),
        [
            (SLOT_1, {"has_bay": True}),
            (SLOT_1, {"entPhysicalModelName": ""}),
            (SLOT_1, {"entPhysicalClass": "powerSupply"}),
            (SLOT_1, {"_source": "oob"}),
            (SLOT_1, {"entPhysicalContainedIn": 999}),
            (MDA, {}),
            (OPTIC, {}),
            (CHASSIS, {}),
        ],
        ids=["bay", "no-model", "power-supply", "oob", "unknown-parent", "below-a-module", "port", "chassis"],
    )
    def test_other_rows_are_not_candidates(self, index, kwargs):
        assert self._candidate(index, **kwargs) is None

    def test_a_unit_of_another_model_below_a_built_in_unit_is_no_candidate(self):
        """Below the built-in board the device type already names the chassis: another model is no part number."""
        assert self._candidate(MDA, type_models={PART_NUMBER.casefold()}, entPhysicalModelName="3HE16474AA") is None

    def test_a_unit_of_the_device_type_below_a_built_in_unit_needs_only_the_rule(self):
        assert self._candidate(MDA, type_models={PART_NUMBER.casefold()}) == (PART_NUMBER, False)


class TestMarkBuiltIn:
    """The confirm modal and the POST that records the part number and makes sure the model rule covers it."""

    @pytest.mark.parametrize("resolution", ["normalization", "generic"])
    def test_a_fallback_module_type_keeps_an_incompatible_bay_out_of_the_mark(self, client, resolution):
        from dcim.models import DeviceType, Manufacturer

        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.tests.conftest import (
            make_module_bay,
            make_module_bay_type,
            make_module_type_with_bays,
            make_superuser,
        )
        from netbox_librenms_plugin.tests.view_test_helpers import message_texts
        from netbox_librenms_plugin.utils import netbox_constrains_module_bay_types

        if not netbox_constrains_module_bay_types():
            pytest.skip("NetBox constrains module bays by type from 4.7")
        device = ixr_device(f"ixr-fallback-{resolution}", part_number="")
        manufacturer = device.device_type.manufacturer
        if resolution == "normalization":
            model = "SYSTEM-BOARD"
            NormalizationRule.objects.create(
                scope="module_type",
                manufacturer=manufacturer,
                match_pattern=f"^{PART_NUMBER}$",
                replacement=model,
            )
        else:
            model = PART_NUMBER
            make_module_type_with_bays(model, manufacturer=manufacturer)
            manufacturer = Manufacturer.objects.create(name="Generic", slug="generic")
        module_type = make_module_type_with_bays(model, manufacturer=manufacturer)
        module_type.module_bay_types.set([make_module_bay_type("system-board")])
        make_module_bay(device, "Slot 1", bay_types=("line-card",))
        seed_snapshot(device, ixr_inventory())
        row = tab_rows(device)[SLOT_1]
        assert row["module_type_id"] == module_type.pk
        assert row["module_bay_id"] is None
        _tag, path, fields = controls(device)[SLOT_1]

        client.force_login(make_superuser())
        response = client.post(path, fields)

        assert message_texts(response.wsgi_request, "error") == []
        assert response.status_code == 302
        assert DeviceType.objects.get(pk=device.device_type_id).part_number == PART_NUMBER
        assert [rule.manufacturer_id for rule in built_in_rules()] == [device.device_type.manufacturer_id]

    def test_marking_records_the_part_number_and_creates_the_rule(self):
        from dcim.models import DeviceType

        from netbox_librenms_plugin.models import BUILT_IN_UNITS_RULE

        from netbox_librenms_plugin.tests.conftest import make_superuser
        from netbox_librenms_plugin.tests.view_test_helpers import queued_events

        device = ixr_device("ixr-mark", part_number="")
        assert set(controls(device)) == {SLOT_1, SLOT_A}
        fields = modal_form(device, SLOT_1)

        with queued_events(make_superuser("ixr-mark-events")) as queued:
            mark(device, fields)
            events = queued()

        assert DeviceType.objects.get(pk=device.device_type_id).part_number == PART_NUMBER
        (rule,) = built_in_rules()
        # The control: the writes that stay send their events.
        assert {("devicetype", device.device_type_id), ("inventoryignorerule", rule.pk)} <= events
        assert rule.manufacturer_id == device.device_type.manufacturer_id
        assert {field: getattr(rule, field) for field in BUILT_IN_UNITS_RULE} == BUILT_IN_UNITS_RULE
        rows = tab_rows(device)
        assert set(rows) == {OPTIC}
        assert (rows[OPTIC]["depth"], rows[OPTIC]["module_bay"]) == (0, "1/1/c1")
        assert controls(device) == {}

    @pytest.mark.parametrize(
        ("existing", "reused"),
        [
            ({}, True),
            ({"manufacturer": "device"}, True),
            ({"model_pattern": "^OTHER$"}, False),
            ({"enabled": False}, False),
        ],
        ids=["global", "manufacturer", "filtered", "disabled"],
    )
    def test_an_enabled_unfiltered_rule_is_reused(self, existing, reused):
        from netbox_librenms_plugin.models import InventoryIgnoreRule

        device = ixr_device(f"ixr-reuse-{'-'.join(existing) or 'global'}", part_number="")
        if existing.get("manufacturer"):
            existing = {**existing, "manufacturer": device.device_type.manufacturer}
        rule = model_rule(**existing)
        count = InventoryIgnoreRule.objects.count()

        mark(device, modal_form(device, SLOT_1))

        assert InventoryIgnoreRule.objects.count() == count + (0 if reused else 1)
        (covering,) = built_in_rules()
        assert (covering == rule) is reused
        assert set(tab_rows(device)) == {OPTIC}

    def test_a_second_device_type_reuses_the_rule_and_a_stale_form_is_refused(self):
        from dcim.models import DeviceType

        from netbox_librenms_plugin.module_grants import GrantRefusal
        from netbox_librenms_plugin.tests.view_test_helpers import message_texts

        first = ixr_device("ixr-first", part_number="")
        second = ixr_device("ixr-second", part_number="")
        stale = modal_form(second, SLOT_A)

        mark(first, modal_form(first, SLOT_1))
        before = written(second)
        refused = mark(second, stale)

        assert message_texts(refused, "error") == [GrantRefusal.POLICY.message]
        assert written(second) == before
        mark(second, modal_form(second, SLOT_A))
        assert DeviceType.objects.get(pk=second.device_type_id).part_number == PART_NUMBER
        assert len(built_in_rules()) == 1

    def test_a_virtual_chassis_row_marks_the_device_type_of_its_member(self):
        from dcim.models import DeviceType, Manufacturer, VirtualChassis

        from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays
        from netbox_librenms_plugin.tests.view_test_helpers import stack_inventory

        page = ixr_device("ixr-vc-page", part_number="")
        vendor = Manufacturer.objects.create(name="IXR member vendor", slug="ixr-member-vendor")
        member = make_device_with_module_bays("ixr-vc-member", [], manufacturer=vendor, serial="IXR-VC-MEMBER")
        chassis = VirtualChassis.objects.create(name="ixr-vc", master=page)
        for position, device in ((1, page), (2, member)):
            device.virtual_chassis, device.vc_position = chassis, position
            device.save(update_fields=["virtual_chassis", "vc_position"])
        member_board = {
            **ixr_inventory()[1],
            "entPhysicalIndex": 90,
            "entPhysicalContainedIn": 0,
            "entPhysicalParentRelPos": 2,
            "entPhysicalName": "Member board",
            "entPhysicalModelName": "MEMBER-BOARD",
        }
        seed_snapshot(page, stack_inventory([*ixr_inventory(), member_board], [page, member], on_member={90: 2}))
        assert tab_rows(page)[90]["selected_device_id"] == member.pk

        fields = modal_form(page, 90)
        mark(page, fields)

        assert fields["selected_device_id"] == str(member.pk)
        assert DeviceType.objects.get(pk=member.device_type_id).part_number == "MEMBER-BOARD"
        assert DeviceType.objects.get(pk=page.device_type_id).part_number == ""
        assert [rule.manufacturer_id for rule in built_in_rules()] == [vendor.pk]

    def test_a_bay_mapped_after_render_refuses_the_mark(self):
        """The policy fingerprint signs the bay mappings, so a mapping added after the render refuses the mark."""
        from netbox_librenms_plugin.models import ModuleBayMapping
        from netbox_librenms_plugin.module_grants import GrantRefusal
        from netbox_librenms_plugin.tests.conftest import make_module_bay
        from netbox_librenms_plugin.tests.view_test_helpers import message_texts

        device = ixr_device("ixr-mapped-later", part_number="")
        make_module_bay(device, "System Board")
        # The new bay drops the cached snapshot, so cache it again before the render.
        seed_snapshot(device, ixr_inventory())
        fields = modal_form(device, SLOT_1)
        ModuleBayMapping.objects.create(
            librenms_name="Slot 1", librenms_class="ioModule", netbox_bay_name="System Board", is_regex=False
        )
        before = written(device)

        refused = mark(device, fields)

        assert message_texts(refused, "error") == [GrantRefusal.POLICY.message]
        assert written(device) == before
        assert tab_rows(device)[SLOT_1]["module_bay"] == "System Board"

    def test_a_bay_that_a_vendor_bay_rule_names_after_render_refuses_the_mark(self):
        """The mark reads the module bay rules of the device's manufacturer, as the table does, so the new bay holds it."""
        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.module_grants import GrantRefusal
        from netbox_librenms_plugin.tests.conftest import make_module_bay
        from netbox_librenms_plugin.tests.view_test_helpers import message_texts

        device = ixr_device("ixr-vendor-bay-rule-later", part_number="")
        NormalizationRule.objects.create(
            scope="module_bay",
            manufacturer=device.device_type.manufacturer,
            match_pattern="^Slot 1$",
            replacement="System Board",
        )
        seed_snapshot(device, ixr_inventory())
        fields = modal_form(device, SLOT_1)
        make_module_bay(device, "System Board")
        # The new bay drops the cached snapshot, so cache the same inventory again.
        seed_snapshot(device, ixr_inventory())
        before = written(device)

        refused = mark(device, fields)

        assert message_texts(refused, "error") == [GrantRefusal.STALE.message]
        assert written(device) == before
        assert tab_rows(device)[SLOT_1]["module_bay"] == "System Board"

    def test_a_bay_that_two_modules_add_after_render_refuses_the_mark(self):
        """A name that two modules define places no install, but the table and the mark still count it as a bay."""
        from netbox_librenms_plugin.module_grants import GrantRefusal
        from netbox_librenms_plugin.tests.conftest import install_module, make_module_bay
        from netbox_librenms_plugin.tests.view_test_helpers import message_texts

        device = ixr_device("ixr-shared-bay-later", part_number="")
        for carrier in ("Carrier A", "Carrier B"):
            make_module_bay(device, carrier)
        seed_snapshot(device, ixr_inventory())
        fields = modal_form(device, SLOT_1)
        for carrier in ("Carrier A", "Carrier B"):
            install_module(device, carrier, f"CARRIER-{carrier[-1]}", child_bays=["Slot 1"])
        # The new bays drop the cached snapshot, so cache the same inventory again.
        seed_snapshot(device, ixr_inventory())
        before = written(device)

        refused = mark(device, fields)

        assert message_texts(refused, "error") == [GrantRefusal.STALE.message]
        assert written(device) == before
        assert tab_rows(device)[SLOT_1]["status"] == "Ambiguous Bay"

    def test_a_position_that_three_bays_share_after_render_refuses_the_mark(self):
        """The mark decides the bay with the table's function on the table's bays, so a shared position holds it."""
        from dcim.models import ModuleBay

        from netbox_librenms_plugin.module_grants import GrantRefusal
        from netbox_librenms_plugin.tests.conftest import install_module, make_module_bay
        from netbox_librenms_plugin.tests.view_test_helpers import message_texts
        from netbox_librenms_plugin.views.base.modules_view import AMBIGUOUS_BAY_POSITION_WARNING

        unit = 91
        rows = [
            {"entPhysicalIndex": CHASSIS, "entPhysicalContainedIn": 0, "entPhysicalClass": "chassis",
             "entPhysicalName": "Chassis", "entPhysicalModelName": PART_NUMBER, "entPhysicalSerialNum": "NS230961125"},
            {"entPhysicalIndex": 90, "entPhysicalContainedIn": CHASSIS, "entPhysicalClass": "container",
             "entPhysicalName": "", "entPhysicalModelName": "", "entPhysicalSerialNum": "",
             "entPhysicalParentRelPos": 1},
            {"entPhysicalIndex": unit, "entPhysicalContainedIn": 90, "entPhysicalClass": "ioModule",
             "entPhysicalName": "", "entPhysicalModelName": PART_NUMBER, "entPhysicalSerialNum": "NS230961125"},
        ]  # fmt: skip
        device = ixr_device("ixr-shared-position-later", part_number="")
        for carrier in ("Carrier A", "Carrier B"):
            make_module_bay(device, carrier)
        seed_snapshot(device, rows)
        fields = modal_form(device, unit)
        make_module_bay(device, "Uniq", position="1")
        for carrier in ("Carrier A", "Carrier B"):
            install_module(device, carrier, f"POSITION-CARRIER-{carrier[-1]}", child_bays=["Twin"])
        ModuleBay.objects.filter(device=device, name="Twin").update(position="1")
        # The new bays drop the cached snapshot, so cache the same inventory again.
        seed_snapshot(device, rows)
        before = written(device)

        refused = mark(device, fields)

        assert message_texts(refused, "error") == [GrantRefusal.STALE.message]
        assert written(device) == before
        row = tab_rows(device)[unit]
        assert (row["status"], row["model_warning"]) == ("Ambiguous Bay", AMBIGUOUS_BAY_POSITION_WARNING)

    def test_a_part_number_set_elsewhere_is_never_overwritten(self):
        """A grant signed for a device type that already has a part number still writes nothing."""
        from netbox_librenms_plugin.inventory_policy import load_inventory_policy
        from netbox_librenms_plugin.module_grants import (
            ACTION_MARK_BUILT_IN,
            RENDER_ATTRIBUTED,
            module_inventory_snapshot_digest,
            sign_module_grant,
        )

        device = ixr_device("ixr-signed-part-number", part_number="3HE00000AAAA01")
        token = sign_module_grant(
            page_device_id=device.pk,
            device_id=device.pk,
            server_key=SERVER_KEY,
            action=ACTION_MARK_BUILT_IN,
            ent_index=SLOT_1,
            action_target={"device_type_id": device.device_type_id},
            inventory_digest=module_inventory_snapshot_digest(ixr_inventory()),
            policy_fingerprint=load_inventory_policy(device.pk).fingerprint,
            render_mode=RENDER_ATTRIBUTED,
        )
        fields = {"server_key": SERVER_KEY, "selected_device_id": device.pk, "ent_index": SLOT_1}
        before = written(device)

        mark(device, {**fields, "inventory_binding": token})

        assert written(device) == before

    def test_the_created_rule_is_the_rule_migration_0026_seeds(self):
        import importlib

        from netbox_librenms_plugin.models import BUILT_IN_UNITS_RULE

        seeded = importlib.import_module("netbox_librenms_plugin.migrations.0026_seed_cisco_fixed_platform_rule")

        assert seeded.FIXED_PLATFORM_RULE == BUILT_IN_UNITS_RULE

    def test_an_entity_row_that_the_transceiver_api_confirms_is_no_candidate(self, settings, librenms_server):
        """A module-class optic below the chassis matched no bay, but the transceiver API names it an optic."""
        from netbox_librenms_plugin.librenms_api import LibreNMSAPI
        from netbox_librenms_plugin.tests.test_modules_view import configure_servers
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        optic = 90
        device = ixr_device("ixr-api-optic", part_number="")
        inventory = [
            *ixr_inventory(),
            {
                "entPhysicalIndex": optic,
                "entPhysicalContainedIn": CHASSIS,
                "entPhysicalClass": "module",
                "entPhysicalName": "SFP 1",
                "entPhysicalDescr": "SFP 1",
                "entPhysicalModelName": "SFP-10G-LR",
                "entPhysicalSerialNum": "OPT-SN-9",
                "entPhysicalParentRelPos": 2,
            },
        ]
        seed_snapshot(device, inventory)
        assert optic in controls(device)
        configure_servers(
            settings, {SERVER_KEY: {"librenms_url": librenms_server.url, "api_token": "t", "verify_ssl": False}}
        )
        view = object.__new__(BaseModuleTableView)
        view._device_manufacturer = None
        view.librenms_id = 101
        view._librenms_api = LibreNMSAPI(server_key=SERVER_KEY)
        transceiver = {"port_id": 99, "entity_physical_index": optic, "model": "SFP-10G-LR", "serial": "OPT-SN-9"}
        librenms_server.register(
            "/api/v0/devices/101/transceivers", {"status": "ok", "transceivers": [transceiver]}, method="GET"
        )
        librenms_server.register(
            "/api/v0/devices/101/ports", {"status": "ok", "ports": [{"port_id": 99, "ifName": "1/1/c2"}]}, method="GET"
        )
        from netbox_librenms_plugin.serial_identity import SerialRules

        merged, error, _ambiguous = view._merge_transceiver_data(
            inventory, serial_context=SerialRules.load().context(None)
        )
        assert error is None

        seed_snapshot(device, merged)

        assert set(controls(device)) == {SLOT_1, SLOT_A}


class TestMarkBuiltInBelowABuiltInUnit:
    """The device type model names the chassis; a unit of another model below the built-in board is a real card."""

    @staticmethod
    def _device(name):
        device = ixr_device(name, part_number="")
        device.device_type.model = PART_NUMBER
        device.device_type.save()
        inventory = [
            {**item, "entPhysicalModelName": "3HE16474AA"} if item["entPhysicalIndex"] == MDA else item
            for item in ixr_inventory()
        ]
        seed_snapshot(device, inventory)
        model_rule()
        return device, inventory

    def test_the_card_is_a_row_without_the_action(self):
        device, _inventory = self._device("ixr-below-built-in")

        assert MDA in tab_rows(device)
        assert controls(device) == {}

    def test_a_signed_mark_of_the_card_records_no_part_number(self):
        device, inventory = self._device("ixr-below-built-in-signed")
        before = written(device)

        mark(device, signed_mark_query(device, MDA, inventory))

        assert written(device) == before


class TestMarkBuiltInWithAPartNumber:
    """A device type with another part number keeps it: the action opens a pre-filled rule form instead."""

    def test_the_link_prefills_a_narrow_rule_that_hides_the_unit(self):
        from netbox_librenms_plugin.models import InventoryIgnoreRule

        device = ixr_device("ixr-link", part_number="3HE00000AAAA01")
        before = written(device)
        tag, path, query = controls(device)[SLOT_1]

        assert (tag, path) == ("a", reverse("plugins:netbox_librenms_plugin:inventoryignorerule_add"))
        assert written(device) == before
        rule = InventoryIgnoreRule(
            name=query["name"],
            match_type=query["match_type"],
            pattern=query["pattern"],
            action=query["action"],
            model_pattern=query["model_pattern"],
            require_serial_match_parent=bool(query["require_serial_match_parent"]),
            manufacturer_id=int(query["manufacturer"]),
        )
        rule.full_clean()
        rule.save()
        rows = tab_rows(device)
        assert SLOT_1 not in rows
        # The rule names one class, so the cpmModule board keeps its own action.
        assert SLOT_A in rows

    def test_the_prefilled_rule_hides_a_unit_whose_model_carries_spaces(self):
        from netbox_librenms_plugin.models import InventoryIgnoreRule

        device = ixr_device("ixr-link-spaces", part_number="3HE00000AAAA01")
        inventory = ixr_inventory()
        next(row for row in inventory if row["entPhysicalIndex"] == SLOT_1)["entPhysicalModelName"] = f" {PART_NUMBER} "
        seed_snapshot(device, inventory)
        _tag, _path, query = controls(device)[SLOT_1]

        rule = InventoryIgnoreRule(
            name=query["name"],
            match_type=query["match_type"],
            pattern=query["pattern"],
            action=query["action"],
            model_pattern=query["model_pattern"],
            require_serial_match_parent=bool(query["require_serial_match_parent"]),
            manufacturer_id=int(query["manufacturer"]),
        )
        rule.full_clean()
        rule.save()

        assert SLOT_1 not in tab_rows(device)

    def test_the_rule_form_opens_with_the_prefilled_values(self, client):
        from netbox_librenms_plugin.tests.conftest import make_superuser

        device = ixr_device("ixr-link-form", part_number="3HE00000AAAA01")
        _tag, path, query = controls(device)[SLOT_1]
        client.force_login(make_superuser("ixr-link-form-user"))

        response = client.get(path, query)

        assert response.status_code == 200
        form = response.context["form"]
        assert {name: form[name].value() for name in ("match_type", "pattern", "action", "model_pattern")} == {
            "match_type": "class_is",
            "pattern": "ioModule",
            "action": "transparent",
            "model_pattern": rf"^\s*{PART_NUMBER}\s*$",
        }
        assert "checked" not in str(form["require_serial_match_parent"])
        assert str(form["manufacturer"].value()) == str(device.device_type.manufacturer_id)


def signed_mark_query(device, index, inventory=None):
    """Return the query of a "Mark built-in" request for row *index* with a grant signed for the current state."""
    from netbox_librenms_plugin.inventory_policy import load_inventory_policy
    from netbox_librenms_plugin.module_grants import (
        ACTION_MARK_BUILT_IN,
        RENDER_ATTRIBUTED,
        module_inventory_snapshot_digest,
        sign_module_grant,
    )

    token = sign_module_grant(
        page_device_id=device.pk,
        device_id=device.pk,
        server_key=SERVER_KEY,
        action=ACTION_MARK_BUILT_IN,
        ent_index=index,
        action_target={"device_type_id": device.device_type_id},
        inventory_digest=module_inventory_snapshot_digest(inventory or ixr_inventory()),
        policy_fingerprint=load_inventory_policy(device.pk).fingerprint,
        render_mode=RENDER_ATTRIBUTED,
    )
    return {"server_key": SERVER_KEY, "selected_device_id": device.pk, "ent_index": index, "inventory_binding": token}


class TestMarkBuiltInRefusalText:
    def test_the_modal_refusal_escapes_the_device_type_name(self):
        from netbox_librenms_plugin.tests.view_test_helpers import get, make_request
        from netbox_librenms_plugin.views.sync.modules import MarkBuiltInView

        device = ixr_device("ixr-refusal-markup", part_number="3HE00000AAAA01")
        device.device_type.model = "IXR <img src=x onerror=alert(1)>"
        device.device_type.save()

        response = get(MarkBuiltInView(), make_request("get", signed_mark_query(device, SLOT_1)), pk=device.pk)

        body = response.content.decode()
        assert response.status_code == 400
        assert "<img" not in body
        assert "&lt;img src=x onerror=alert(1)&gt;" in body

    @pytest.mark.parametrize("device_type_grant", ["none", "view"])
    def test_the_modal_refusal_names_the_device_type_only_with_view_on_it(self, device_type_grant):
        from dcim.models import DeviceType

        from netbox_librenms_plugin.models import InventoryIgnoreRule
        from netbox_librenms_plugin.tests.view_test_helpers import get, grant, make_request
        from netbox_librenms_plugin.views.base.modules_view import RESTRICTED_DEVICE_TYPE_LABEL
        from netbox_librenms_plugin.views.sync.modules import MarkBuiltInView

        name = f"ixr-refusal-scope-{device_type_grant}"
        device = ixr_device(name, part_number="3HE00000AAAA01")
        user = user_with(name, ("add", InventoryIgnoreRule))
        if device_type_grant == "view":
            user = grant(user, "view", DeviceType)

        response = get(
            MarkBuiltInView(), make_request("get", signed_mark_query(device, SLOT_1), user=user), pk=device.pk
        )

        body = response.content.decode()
        assert response.status_code == 400
        assert (device.device_type.model in body) is (device_type_grant == "view")
        assert (RESTRICTED_DEVICE_TYPE_LABEL in body) is (device_type_grant == "none")


class TestMarkBuiltInPermissions:
    """The writer needs change on the device type and add (or change, when it reuses one) on the rule."""

    @staticmethod
    def _perms(*names):
        from dcim.models import DeviceType

        from netbox_librenms_plugin.models import InventoryIgnoreRule

        known = {
            "change-device-type": ("change", DeviceType),
            "add-rule": ("add", InventoryIgnoreRule),
            "change-rule": ("change", InventoryIgnoreRule),
        }
        return [known[name] for name in names]

    @pytest.mark.parametrize(
        ("reuse", "perms", "allowed"),
        [
            (False, ("change-device-type", "add-rule"), True),
            (False, ("add-rule",), False),
            (False, ("change-device-type", "change-rule"), False),
            (True, ("change-device-type", "change-rule"), True),
            (True, ("change-device-type", "add-rule"), False),
        ],
        ids=["create", "create-without-device-type", "create-without-add-rule", "reuse", "reuse-without-change-rule"],
    )
    def test_each_permission_is_required(self, reuse, perms, allowed):
        from netbox_librenms_plugin.tests.conftest import make_superuser

        name = f"ixr-perm-{'reuse' if reuse else 'create'}-{'-'.join(perms)}"
        device = ixr_device(name, part_number="")
        if reuse:
            model_rule()
        user = user_with(name, *self._perms(*perms))
        fields = modal_form(device, SLOT_1, user=make_superuser(f"{name}-admin"))
        before = written(device)

        mark(device, fields, user=user)

        assert (written(device) != before) is allowed

    def test_every_object_permission_without_plugin_write_writes_nothing(self):
        from dcim.models import Device, Interface, ModuleBay

        from netbox_librenms_plugin.tests.conftest import make_superuser
        from netbox_librenms_plugin.tests.view_test_helpers import make_user_with_perms

        device = ixr_device("ixr-perm-no-plugin-write", part_number="")
        perms = [("view", Device), ("view", Interface), ("view", ModuleBay)]
        perms += self._perms("change-device-type", "add-rule", "change-rule")
        user = make_user_with_perms("ixr-perm-no-plugin-write", perms, plugin_write=False)
        fields = modal_form(device, SLOT_1, user=make_superuser("ixr-perm-no-plugin-write-admin"))
        before = written(device)

        mark(device, fields, user=user)

        assert written(device) == before

    @pytest.mark.parametrize(
        ("reuse", "perms"),
        [
            (False, ("add-rule",)),
            (False, ("change-device-type", "change-rule")),
            (True, ("change-device-type", "add-rule")),
        ],
        ids=["no-device-type", "no-add-rule", "no-change-rule"],
    )
    def test_the_table_hides_the_action_without_the_permissions(self, reuse, perms):
        name = f"ixr-hidden-{'reuse' if reuse else 'create'}-{'-'.join(perms)}"
        device = ixr_device(name, part_number="")
        if reuse:
            model_rule()

        assert controls(device, user=user_with(name, *self._perms(*perms))) == {}
        assert set(
            controls(
                device, user=user_with(f"{name}-ok", *self._perms("change-device-type", "add-rule", "change-rule"))
            )
        ) == {SLOT_1, SLOT_A}


class TestMarkBuiltInScope:
    """The writer checks what it wrote against constrained grants, and the device type it locked."""

    @staticmethod
    def _user(name, *specs):
        """Return a user with the tab's view grants and each ``(action, model, constraints)`` grant."""
        from netbox_librenms_plugin.tests.view_test_helpers import grant

        user = user_with(name)
        for action, model, constraints in specs:
            user = grant(user, action, model, constraints=constraints)
        return user

    def test_a_rule_outside_the_add_constraint_rolls_everything_back(self):
        from dcim.models import DeviceType

        from netbox_librenms_plugin.models import InventoryIgnoreRule
        from netbox_librenms_plugin.tests.view_test_helpers import queued_events

        device = ixr_device("ixr-scope-add", part_number="")
        user = self._user(
            "ixr-scope-add",
            ("change", DeviceType, None),
            ("add", InventoryIgnoreRule, {"manufacturer__slug": "another-vendor"}),
        )
        fields = modal_form(device, SLOT_1, user=user)
        before = written(device)

        with queued_events(user) as queued:
            mark(device, fields, user=user)
            events = queued()

        assert written(device) == before
        # The rolled-back writes must not send their events.
        assert {model for model, _pk in events}.isdisjoint({"devicetype", "inventoryignorerule"})

    def test_the_modal_does_not_show_a_reused_rule_outside_the_change_constraint(self):
        from dcim.models import DeviceType

        from netbox_librenms_plugin.models import InventoryIgnoreRule
        from netbox_librenms_plugin.tests.view_test_helpers import get, make_request
        from netbox_librenms_plugin.views.sync.modules import MarkBuiltInView

        device = ixr_device("ixr-scope-reused-rule", part_number="")
        rule = model_rule(manufacturer=device.device_type.manufacturer)
        user = self._user(
            "ixr-scope-reused-rule",
            ("change", DeviceType, None),
            ("change", InventoryIgnoreRule, {"manufacturer__slug": "another-vendor"}),
        )
        _tag, _path, query = controls(device, user=user)[SLOT_1]

        response = get(MarkBuiltInView(), make_request("get", query, user=user), pk=device.pk)

        assert response.status_code == 403
        body = response.content.decode()
        assert rule.name not in body
        assert rule.get_absolute_url() not in body

    def test_a_part_number_outside_the_change_constraint_rolls_everything_back(self):
        from dcim.models import DeviceType

        from netbox_librenms_plugin.models import InventoryIgnoreRule
        from netbox_librenms_plugin.tests.view_test_helpers import queued_events

        device = ixr_device("ixr-scope-change", part_number="")
        user = self._user(
            "ixr-scope-change",
            ("change", DeviceType, {"part_number": ""}),
            ("add", InventoryIgnoreRule, None),
        )
        fields = modal_form(device, SLOT_1, user=user)
        before = written(device)

        with queued_events(user) as queued:
            mark(device, fields, user=user)
            events = queued()

        assert written(device) == before
        # The rolled-back writes must not send their events.
        assert {model for model, _pk in events}.isdisjoint({"devicetype", "inventoryignorerule"})

    def test_a_manufacturer_changed_before_the_lock_refuses_the_mark(self):
        from dcim.models import DeviceType, Manufacturer
        from django.db import connection

        device = ixr_device("ixr-scope-manufacturer", part_number="")
        model_rule(manufacturer=device.device_type.manufacturer)
        other = Manufacturer.objects.create(name="IXR other vendor", slug="ixr-other-vendor")
        fields = modal_form(device, SLOT_1)
        changed = []

        def concurrent_edit(execute, sql, params, many, context):
            # Another session moves the device type to another manufacturer just before the writer locks it.
            if not changed and "FOR UPDATE" in sql and '"dcim_devicetype"' in sql:
                changed.append(sql)
                execute(
                    'UPDATE "dcim_devicetype" SET "manufacturer_id" = %s WHERE "id" = %s',
                    [other.pk, device.device_type_id],
                    False,
                    context,
                )
            return execute(sql, params, many, context)

        with connection.execute_wrapper(concurrent_edit):
            mark(device, fields)

        assert changed
        assert DeviceType.objects.get(pk=device.device_type_id).part_number == ""

    def test_a_reused_rule_disabled_before_the_lock_refuses_the_mark(self):
        from dcim.models import DeviceType
        from django.db import connection

        from netbox_librenms_plugin.models import InventoryIgnoreRule
        from netbox_librenms_plugin.module_grants import GrantRefusal
        from netbox_librenms_plugin.tests.view_test_helpers import message_texts

        device = ixr_device("ixr-scope-rule-disabled", part_number="")
        rule = model_rule(manufacturer=device.device_type.manufacturer)
        fields = modal_form(device, SLOT_1)
        changed = []

        def concurrent_edit(execute, sql, params, many, context):
            # Another session disables the reused rule just before the writer locks the device type.
            if not changed and "FOR UPDATE" in sql and '"dcim_devicetype"' in sql:
                changed.append(sql)
                table = InventoryIgnoreRule._meta.db_table
                execute(f'UPDATE "{table}" SET "enabled" = false WHERE "id" = %s', [rule.pk], False, context)
            return execute(sql, params, many, context)

        with connection.execute_wrapper(concurrent_edit):
            refused = mark(device, fields)

        assert changed
        assert message_texts(refused, "error") == [GrantRefusal.STALE.message]
        assert DeviceType.objects.get(pk=device.device_type_id).part_number == ""

    def test_a_device_moved_to_another_device_type_before_the_lock_refuses_the_mark(self):
        from dcim.models import DeviceType
        from django.db import connection

        from netbox_librenms_plugin.module_grants import GrantRefusal
        from netbox_librenms_plugin.tests.view_test_helpers import message_texts

        device = ixr_device("ixr-scope-retyped", part_number="")
        planned = device.device_type
        other = DeviceType.objects.create(manufacturer=planned.manufacturer, model="IXR retyped", slug="ixr-retyped")
        fields = modal_form(device, SLOT_1)
        changed = []

        def concurrent_edit(execute, sql, params, many, context):
            # Another session gives the device another device type just before the writer takes its first row lock.
            if not changed and "FOR UPDATE" in sql and ('"dcim_devicetype"' in sql or '"dcim_device"' in sql):
                changed.append(sql)
                execute(
                    'UPDATE "dcim_device" SET "device_type_id" = %s WHERE "id" = %s',
                    [other.pk, device.pk],
                    False,
                    context,
                )
            return execute(sql, params, many, context)

        with connection.execute_wrapper(concurrent_edit):
            refused = mark(device, fields)

        assert changed
        assert message_texts(refused, "error") == [GrantRefusal.STALE.message]
        assert DeviceType.objects.get(pk=planned.pk).part_number == ""
        assert built_in_rules() == []

    def test_a_refused_rule_names_the_rule_field(self, settings):
        from dcim.models import DeviceType

        from netbox_librenms_plugin.models import InventoryIgnoreRule
        from netbox_librenms_plugin.tests.test_validation_error_text_modules import _Refuses
        from netbox_librenms_plugin.tests.view_test_helpers import message_texts

        device = ixr_device("ixr-scope-rule-refused", part_number="")
        user = user_with("ixr-scope-rule-refused", ("change", DeviceType), ("add", InventoryIgnoreRule))
        fields = modal_form(device, SLOT_1, user=user)
        settings.CUSTOM_VALIDATORS = {"netbox_librenms_plugin.inventoryignorerule": [_Refuses("Refused.", "action")]}

        refused = mark(device, fields, user=user)

        assert message_texts(refused, "error") == [
            "Failed to mark the unit built-in: NetBox refuses the action field (only a superuser sees the message)"
        ]
        assert DeviceType.objects.get(pk=device.device_type_id).part_number == ""


class TestMarkBuiltInRuleOnly:
    """A unit that already reports the device type's model or part number needs only the rule."""

    def test_the_rule_is_created_without_a_device_type_write(self):
        from dcim.models import DeviceType

        from netbox_librenms_plugin.models import InventoryIgnoreRule

        device = ixr_device("ixr-rule-only")
        user = user_with("ixr-rule-only", ("add", InventoryIgnoreRule))
        type_before = DeviceType.objects.filter(pk=device.device_type_id).values().get()
        assert set(controls(device, user=user)) == {SLOT_1, SLOT_A}

        mark(device, modal_form(device, SLOT_1, user=user), user=user)

        (rule,) = built_in_rules()
        assert rule.manufacturer_id == device.device_type.manufacturer_id
        assert DeviceType.objects.filter(pk=device.device_type_id).values().get() == type_before
        assert set(tab_rows(device)) == {OPTIC}

    @pytest.mark.parametrize("device_type_grant", ["none", "view", "change"])
    def test_the_modal_names_and_links_the_device_type_only_with_view_or_change_on_it(self, device_type_grant):
        """The rule-only mark needs no grant on the device type, so the modal shows it only to a user who may see it."""
        from dcim.models import DeviceType

        from netbox_librenms_plugin.models import InventoryIgnoreRule
        from netbox_librenms_plugin.tests.view_test_helpers import get, grant, make_request
        from netbox_librenms_plugin.views.base.modules_view import RESTRICTED_DEVICE_TYPE_LABEL
        from netbox_librenms_plugin.views.sync.modules import MarkBuiltInView

        name = f"ixr-rule-only-shown-{device_type_grant}"
        device = ixr_device(name)
        user = user_with(name, ("add", InventoryIgnoreRule))
        if device_type_grant != "none":
            user = grant(user, device_type_grant, DeviceType)
        _tag, _path, query = controls(device, user=user)[SLOT_1]

        response = get(MarkBuiltInView(), make_request("get", query, user=user), pk=device.pk)

        body = response.content.decode()
        shown = device_type_grant != "none"
        assert response.status_code == 200
        assert (device.device_type.model in body) is shown
        assert (device.device_type.get_absolute_url() in body) is shown
        assert (RESTRICTED_DEVICE_TYPE_LABEL in body) is (not shown)

    def test_the_rule_only_action_needs_the_add_permission(self):
        from dcim.models import DeviceType

        device = ixr_device("ixr-rule-only-denied")
        user = user_with("ixr-rule-only-denied", ("change", DeviceType))
        fields = modal_form(
            device, SLOT_1, user=user_with("ixr-rule-only-admin", *TestMarkBuiltInPermissions._perms("add-rule"))
        )
        before = written(device)

        assert controls(device, user=user) == {}
        mark(device, fields, user=user)

        assert written(device) == before
