"""
Tests for BaseModuleTableView sync logic (modules_view.py).

Focuses on the bay-scope tracking in _build_context and the serial
comparison logic in _build_row.
"""

import re
from copy import deepcopy
from types import SimpleNamespace

import pytest

from netbox_librenms_plugin.serial_identity import plain_context
from netbox_librenms_plugin.tests.conftest import junos_vc_inventory, make_junos_vc_members
from netbox_librenms_plugin.tests.view_test_helpers import stack_inventory

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def netbox_moves_modules(monkeypatch):
    """Report a NetBox that moves a module subtree, so a Move offer test runs on every supported NetBox."""
    monkeypatch.setattr("netbox_librenms_plugin.views.base.modules_view.netbox_relocates_module_subtree", lambda: True)


def configure_servers(settings, servers):
    """Replace the configured servers and preserve the remaining plugin settings."""
    plugin_config = deepcopy(settings.PLUGINS_CONFIG)
    plugin_settings = plugin_config["netbox_librenms_plugin"]
    plugin_settings["servers"] = servers
    plugin_settings.pop("librenms_url", None)
    plugin_settings.pop("api_token", None)
    settings.PLUGINS_CONFIG = plugin_config


def _real_api_view(settings, server, *, librenms_id):
    """Build a table view that uses a real LibreNMS HTTP client."""
    from netbox_librenms_plugin.librenms_api import LibreNMSAPI
    from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

    configure_servers(
        settings,
        {
            "test-server": {
                "librenms_url": server.url,
                "api_token": "test-token",
                "verify_ssl": False,
            }
        },
    )
    view = _bare_view(BaseModuleTableView)
    view._device_manufacturer = None
    view.librenms_id = librenms_id
    view._librenms_api = LibreNMSAPI(server_key="test-server")
    return view


def _count_port_requests(server, librenms_id):
    """Register a ports route that records every hit so a test can prove no fetch happened."""
    hits = []

    def route(**request):
        hits.append(request)
        return 404, {"status": "error", "message": "No ports response configured"}

    server.register(f"/api/v0/devices/{librenms_id}/ports", route, method="GET")
    return hits


def _bare_view(view_class):
    """Instantiate *view_class* without __init__; its rows read no serial rules."""
    from netbox_librenms_plugin.serial_identity import SerialRules

    view = object.__new__(view_class)
    view._serial_rules = SerialRules(())
    return view


def _as_superuser(view):
    """Give *view* a request of a superuser, so its warnings read real permissions and name every object."""
    from django.test import RequestFactory

    from netbox_librenms_plugin.tests.conftest import make_superuser

    view.request = RequestFactory().get("/")
    view.request.user = make_superuser()
    return view


def _shown_to_all(obj):
    """Let the user see every bay and module type; the tests of a pure suggestion read no permission."""
    return True


def _make_view():
    """Instantiate BaseModuleTableView bypassing __init__."""
    from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

    view = _bare_view(BaseModuleTableView)
    view._device_manufacturer = None
    view._librenms_api = SimpleNamespace(server_key="test-server")
    view._exact_bay_mappings = []
    view._regex_bay_mappings = []
    view._norm_rules_bay = None
    view._norm_rules_type = None
    view._module_type_ambiguities = {}
    view._carrier_install_rules = []
    return view


def _captured_table_view(view):
    """Replace get_table with a version that captures the raw table_data list."""
    rows_store = {}

    def fake_get_table(table_data, obj):
        rows_store["rows"] = table_data

        class CapturedTable:
            # The capture keeps rows only, so it signs no grant.
            selection_allowed = False
            grants_enabled = False

            def __init__(self):
                self.attrs = {}

            def configure(self, request):
                self.request = request

        return CapturedTable()

    view.get_table = fake_get_table
    return rows_store


@pytest.mark.django_db
class TestInventoryClassIncludeRule:
    """
    Admit an entPhysicalClass through an include rule.

    A Juniper MX304 reports both Routing Engines with entPhysicalClass "other". Without a rule
    for "other", the modules tab showed neither of them.
    """

    def _inventory(self):
        """Return a chassis with the two Routing Engines that LibreNMS reports."""
        return [
            {
                "entPhysicalIndex": 1,
                "entPhysicalClass": "chassis",
                "entPhysicalName": "Chassis",
                "entPhysicalDescr": "MX304",
                "entPhysicalContainedIn": 0,
            },
            {
                "entPhysicalIndex": 38,
                "entPhysicalClass": "other",
                "entPhysicalName": "JNP304-RE-S",
                "entPhysicalModelName": "JNP304-RE-S",
                "entPhysicalDescr": "Routing Engine 0",
                "entPhysicalSerialNum": "S/N BCFB9793",
                "entPhysicalContainedIn": 1,
            },
            {
                "entPhysicalIndex": 39,
                "entPhysicalClass": "other",
                "entPhysicalName": "JNP304-RE-S",
                "entPhysicalModelName": "JNP304-RE-S",
                "entPhysicalDescr": "Routing Engine 1",
                "entPhysicalSerialNum": "S/N BCFB9751",
                "entPhysicalContainedIn": 1,
            },
        ]

    def _collect(self, items, rules):
        """Collect top-level rows the way _build_context does, cache included."""
        from netbox_librenms_plugin.views.base.modules_view import (
            BaseModuleTableView,
            DeviceIdentity,
            _check_ignore_rules,
        )
        from netbox_librenms_plugin.serial_identity import plain_context

        index_map = {item["entPhysicalIndex"]: item for item in items}
        # _collect_top_items reads this cache for any item carrying an index, so a test that
        # passed {} would report that no rule ever matched.
        ignore_cache = {
            item["entPhysicalIndex"]: _check_ignore_rules(
                item,
                index_map.get(item.get("entPhysicalContainedIn")),
                rules,
                index_map,
                DeviceIdentity(serial_context=plain_context(), module_serial_context=plain_context()),
            )
            for item in items
        }
        transparent = BaseModuleTableView._find_transparent_indices(items, ignore_cache)
        return BaseModuleTableView._collect_top_items(
            items,
            index_map,
            rules,
            DeviceIdentity(serial_context=plain_context(), module_serial_context=plain_context()),
            transparent,
            ignore_cache,
        )

    def _include_rule(self, pattern="other"):
        from netbox_librenms_plugin.models import InventoryIgnoreRule

        # Migration 0025 sets prefer_description on every include rule of a class outside the old list.
        return InventoryIgnoreRule.objects.create(
            name="Routing engines reported as other",
            match_type=InventoryIgnoreRule.MATCH_CLASS_IS,
            pattern=pattern,
            action=InventoryIgnoreRule.ACTION_INCLUDE,
            require_serial_match_parent=False,
            prefer_description=True,
        )

    def test_without_a_rule_the_class_is_dropped(self):
        """An item whose class no include rule admits is no row."""
        assert self._collect(self._inventory(), []) == []

    def test_an_include_rule_admits_every_item_of_that_class(self):
        collected = self._collect(self._inventory(), [self._include_rule()])

        assert [item["entPhysicalIndex"] for item in collected] == [38, 39]

    def test_rule_admitted_row_leaves_the_cached_inventory_unchanged(self, settings, librenms_server):
        """Display annotations must not change the snapshot whose digest authorizes a later action."""
        from copy import deepcopy

        from netbox_librenms_plugin.tests.conftest import make_device

        inventory = self._inventory()
        cached = deepcopy(inventory)
        view = _real_api_view(settings, librenms_server, librenms_id=304)

        rows = _run_build_context_real(view, inventory, make_device("included-class-digest"))
        row = next(row for row in rows if row["ent_physical_index"] == 38)

        assert row["name"] == "Routing Engine 0"
        assert inventory == cached

    def test_a_rule_for_another_class_admits_nothing(self):
        assert self._collect(self._inventory(), [self._include_rule(pattern="sensor")]) == []

    def test_a_numeric_class_value_still_matches_the_rule(self):
        """A numeric entPhysicalClass must reach matches_class as text, not raise."""
        items = self._inventory()
        for item in items[1:]:
            item["entPhysicalClass"] = 7

        collected = self._collect(items, [self._include_rule(pattern="7")])

        assert [item["entPhysicalIndex"] for item in collected] == [38, 39]

    def test_the_class_match_is_case_insensitive(self):
        collected = self._collect(self._inventory(), [self._include_rule(pattern="Other")])

        assert [item["entPhysicalIndex"] for item in collected] == [38, 39]

    def test_the_migration_seeds_the_rule_that_admits_routing_engines(self):
        """The fix ships working: a fresh install admits the class without operator setup."""
        from netbox_librenms_plugin.models import InventoryIgnoreRule

        seeded = InventoryIgnoreRule.objects.filter(
            match_type=InventoryIgnoreRule.MATCH_CLASS_IS,
            action=InventoryIgnoreRule.ACTION_INCLUDE,
            pattern="other",
        )

        assert seeded.exists()
        assert seeded.get().enabled is True

    def test_the_row_name_falls_back_to_the_description(self):
        """
        Both Routing Engines report entPhysicalName "JNP304-RE-S", so the name cannot
        tell them apart. The description carries "Routing Engine 0" and "1"."""
        collected = self._collect(self._inventory(), [self._include_rule()])
        view = _make_view()
        names = [
            view._build_row(item, {item["entPhysicalIndex"]: item for item in collected}, {}, {})["name"]
            for item in collected
        ]

        assert names == ["Routing Engine 0", "Routing Engine 1"]

    def test_a_numeric_description_still_names_the_rule_admitted_row(self):
        """
        LibreNMS sends an all-digit entPhysicalDescr as a JSON number, which the name
        fallback stripped directly."""
        inventory = self._inventory()
        inventory[1]["entPhysicalDescr"] = 20250907
        collected = self._collect(inventory, [self._include_rule()])
        view = _make_view()

        row = view._build_row(collected[0], {item["entPhysicalIndex"]: item for item in collected}, {}, {})

        assert row["name"] == "20250907"
        assert row["description"] == "20250907"

    def test_a_child_of_a_rule_admitted_parent_is_not_also_a_top_row(self):
        """
        The ancestor walk recognised only built-in classes.

        A standard-class child of a rule-admitted parent therefore reached top level while
        _get_sub_components() also rendered it under that parent: one duplicated row, and one
        duplicated install candidate.
        """
        items = [
            {
                "entPhysicalIndex": 38,
                "entPhysicalClass": "other",
                "entPhysicalName": "JNP304-RE-S",
                "entPhysicalModelName": "JNP304-RE-S",
                "entPhysicalContainedIn": 0,
            },
            {
                "entPhysicalIndex": 50,
                "entPhysicalClass": "module",
                "entPhysicalName": "RE daughter card",
                "entPhysicalModelName": "RE-DAUGHTER",
                "entPhysicalContainedIn": 38,
            },
        ]

        from netbox_librenms_plugin.tests.conftest import default_inventory_include_rules

        collected = self._collect(items, [*default_inventory_include_rules(), self._include_rule()])

        assert [item["entPhysicalIndex"] for item in collected] == [38]

    def test_a_skip_rule_still_wins_over_the_allowlist_admission(self):
        """An operator must still be able to drop an item the include rule let through."""
        from netbox_librenms_plugin.models import InventoryIgnoreRule

        skip = InventoryIgnoreRule.objects.create(
            name="Drop RE 1",
            match_type=InventoryIgnoreRule.MATCH_CONTAINS,
            pattern="JNP304-RE-S",
            action=InventoryIgnoreRule.ACTION_SKIP,
            require_serial_match_parent=False,
        )

        assert self._collect(self._inventory(), [self._include_rule(), skip]) == []


@pytest.mark.django_db
class TestSerialRulesFollowTheTargetDevice:
    """
    Serial rules are manufacturer-scoped, so the device a row targets picks them.

    A virtual-chassis row can resolve to a member whose manufacturer differs from the page
    device's. Normalizing the whole snapshot up front with the page manufacturer gave those
    rows a serial normalized under the wrong vendor's rules.
    """

    def _rule_for(self, manufacturer):
        from netbox_librenms_plugin.models import NormalizationRule

        return NormalizationRule.objects.create(
            scope=NormalizationRule.SCOPE_SERIAL,
            manufacturer=manufacturer,
            match_pattern=r"^BBB-(.+)$",
            replacement=r"\1",
            priority=10,
        )

    def _item(self):
        return {
            "entPhysicalIndex": 5,
            "entPhysicalClass": "module",
            "entPhysicalName": "Slot 1",
            "entPhysicalModelName": "WS-X4748",
            "entPhysicalSerialNum": "BBB-12345",
            "entPhysicalContainedIn": 0,
        }

    def _serial_for(self, target_manufacturer, page_manufacturer=None):
        from netbox_librenms_plugin.serial_identity import SerialRules, naming_token

        view = _make_view()
        view._serial_rules = SerialRules.load()
        view._current_manufacturer = target_manufacturer
        return naming_token(self._item()["entPhysicalSerialNum"], view._row_serial_context(page_manufacturer))

    def test_the_targets_own_rule_normalizes_the_serial(self):
        from dcim.models import Manufacturer

        owner = Manufacturer.objects.create(name="Serial Rule Owner", slug="serial-rule-owner")
        self._rule_for(owner)

        assert self._serial_for(owner) == "12345"

    def test_the_page_manufacturers_rule_does_not_reach_another_members_row(self):
        """The page device owns the rule; a VC row resolving to another vendor keeps the raw value."""
        from dcim.models import Manufacturer

        page = Manufacturer.objects.create(name="Page Vendor", slug="page-vendor")
        member = Manufacturer.objects.create(name="Member Vendor", slug="member-vendor")
        self._rule_for(page)

        assert self._serial_for(member, page_manufacturer=page) == "BBB-12345"

    def test_module_type_matching_uses_the_targets_manufacturer(self):
        """
        Type mappings are manufacturer-scoped too.

        The member vendor maps this LibreNMS model to its own type; the page device has no such
        mapping. Matching against the page manufacturer therefore resolves nothing at all, and a
        virtual-chassis row lost the type its own member declares.
        """
        from dcim.models import Manufacturer, ModuleType

        from netbox_librenms_plugin.models import ModuleTypeMapping
        from netbox_librenms_plugin.utils import get_module_types_indexed

        page = Manufacturer.objects.create(name="Page Vendor MT", slug="page-vendor-mt")
        member = Manufacturer.objects.create(name="Member Vendor MT", slug="member-vendor-mt")
        member_type = ModuleType.objects.create(manufacturer=member, model="MEMBER-TYPE")
        ModuleTypeMapping.objects.create(
            librenms_model="RAW-MODEL",
            netbox_module_type=member_type,
            manufacturer=member,
        )
        module_types = get_module_types_indexed()

        item = {
            "entPhysicalIndex": 7,
            "entPhysicalClass": "module",
            "entPhysicalName": "Slot 1",
            "entPhysicalModelName": "RAW-MODEL",
            "entPhysicalContainedIn": 0,
        }

        def row_for(target_manufacturer):
            view = _make_view()
            view._current_manufacturer = target_manufacturer
            return view._build_row(item, {item["entPhysicalIndex"]: item}, {}, module_types, manufacturer=page)

        assert row_for(member)["module_type_id"] == member_type.pk
        # The control: the page vendor declares no mapping, so nothing should resolve for it.
        assert row_for(page)["module_type_id"] is None

    def test_a_member_rule_applies_without_another_rule_query(self, django_assert_num_queries):
        """The page reads every serial rule once, so a member row's own rule needs no query of its own."""
        from dcim.models import Manufacturer

        from netbox_librenms_plugin.serial_identity import SerialRules, naming_token

        page = Manufacturer.objects.create(name="Preload Page Vendor", slug="preload-page-vendor")
        member = Manufacturer.objects.create(name="Preload Member Vendor", slug="preload-member-vendor")
        self._rule_for(member)
        view = _make_view()
        view._serial_rules = SerialRules.load()
        # The page reads the rules with its first serial decision.
        view._serial_rules.candidates()
        view._current_manufacturer = member

        with django_assert_num_queries(0):
            assert naming_token(self._item()["entPhysicalSerialNum"], view._row_serial_context(page)) == "12345"

    def test_build_row_shows_the_librenms_serial_text(self):
        """The row shows the text that LibreNMS reports, not the identity key that the row's rule extracts."""
        from dcim.models import Manufacturer

        from netbox_librenms_plugin.serial_identity import SerialRules, naming_token

        owner = Manufacturer.objects.create(name="Row Text Vendor", slug="row-text-vendor")
        self._rule_for(owner)
        view = _make_view()
        view._serial_rules = SerialRules.load()
        view._serial_rules.candidates()
        view._current_manufacturer = owner
        item = self._item()
        # The control: under the row's rule the identity key is not the LibreNMS text.
        assert naming_token(item["entPhysicalSerialNum"], view._row_serial_context()) == "12345"

        row = view._build_row(item, {item["entPhysicalIndex"]: item}, {}, {})

        assert row["serial"] == "BBB-12345"


class TestRowOrderIsStableAcrossAnInstall:
    """
    Installing a module must not move its row.

    The rows used to be grouped by status, and installing a module flips its status to
    "Installed", which pulled the row to the top of the table under the user.
    """

    def _rows(self, *statuses):
        """One top-level row per status, each carrying a child, in inventory order."""
        rows = []
        for index, status in enumerate(statuses):
            rows.append({"name": f"bay{index}", "status": status, "depth": 0})
            rows.append({"name": f"bay{index}-child", "status": "Unmatched", "depth": 1})
        return rows

    def test_rows_keep_their_inventory_order(self):
        view = _make_view()
        rows = self._rows("Unmatched", "Matched", "Installed", "Serial Mismatch")

        assert [row["name"] for row in view._group_children_under_parents(rows)] == [row["name"] for row in rows]

    def test_installing_a_module_does_not_move_its_row(self):
        """The same table before and after one bay's status becomes Installed."""
        view = _make_view()
        # Statuses chosen so the old status sort genuinely reordered them: installing bay1
        # moved it from last to second.
        before = self._rows("Installed", "Unmatched", "Matched")
        after = self._rows("Installed", "Installed", "Matched")

        order_before = [row["name"] for row in view._group_children_under_parents(before)]
        order_after = [row["name"] for row in view._group_children_under_parents(after)]

        assert order_before == order_after

    def test_children_stay_under_their_own_parent(self):
        view = _make_view()
        rows = self._rows("Installed", "Unmatched")

        result = view._group_children_under_parents(rows)

        assert [(row["name"], row["depth"]) for row in result] == [
            ("bay0", 0),
            ("bay0-child", 1),
            ("bay1", 0),
            ("bay1-child", 1),
        ]


@pytest.mark.django_db
class TestFpcSlotMatchesOnSlashedPositions:
    """
    A Juniper module bay position is "fpc/pic", so the guard must read the FPC from it.

    Reported from live NetBox: an MX304 MIC sits in bay LCMIC0 at position "0/0", which the
    device-type library needs so the module type's "Transceiver {module}/N" template expands to
    "Transceiver 0/0/0". int("0/0") raises, and the guard turned that into "no match", so every
    transceiver bay under the MIC was silently discarded.
    """

    def _child_bay(self, parent_position):
        """Build a real transceiver bay nested under a module installed at *parent_position*."""
        from dcim.models import Module, ModuleBay

        from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays, make_module_type

        device = make_device_with_module_bays(f"mx304-{parent_position.replace('/', '-')}", [])
        parent_bay = ModuleBay.objects.create(device=device, name="LCMIC0", position=parent_position)
        module = Module.objects.create(
            device=device, module_bay=parent_bay, module_type=make_module_type("JNP-MIC1"), status="active"
        )
        return ModuleBay.objects.create(device=device, module=module, name="Transceiver 0/0/0", position="0")

    def test_a_slashed_parent_position_still_matches_its_own_fpc(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        bay = self._child_bay("0/0")

        assert BaseModuleTableView._fpc_slot_matches("QSFP56-DD @ 0/0/0", bay) is True

    def test_the_second_pic_of_the_same_fpc_still_matches(self):
        """Only the FPC is compared, so pic 1 under fpc 0 is the same slot for this guard."""
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        bay = self._child_bay("0/1")

        assert BaseModuleTableView._fpc_slot_matches("QSFP56-DD @ 0/1/3", bay) is True

    def test_a_different_fpc_is_still_rejected(self):
        """The guard exists to drop an orphan belonging to another FPC. That must survive."""
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        bay = self._child_bay("0/0")

        assert BaseModuleTableView._fpc_slot_matches("QSFP56-DD @ 1/0/2", bay) is False

    def test_a_bare_integer_position_keeps_working(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        bay = self._child_bay("2")

        assert BaseModuleTableView._fpc_slot_matches("QSFP @ 2/0/1", bay) is True
        assert BaseModuleTableView._fpc_slot_matches("QSFP @ 3/0/1", bay) is False

    @pytest.mark.parametrize("position", ["01A", "02A", "03D", "PCIe1", "swp3", "FPC1", "PSU0"])
    def test_a_digit_bearing_but_non_numeric_position_fails_closed(self, position):
        """
        These are real bay positions, and none of them names an FPC.

        A fix that pulled the leading digits out of "01A" would read FPC 1 and match a
        descriptor for a different slot. Only a wholly numeric component counts.
        """
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        bay = self._child_bay(position)

        assert BaseModuleTableView._fpc_slot_matches("QSFP @ 0/0/1", bay) is False
        assert BaseModuleTableView._fpc_slot_matches("QSFP @ 1/0/1", bay) is False

    @pytest.mark.parametrize(
        "position",
        ["0/FT0", "0/PM0", "0/RP0", "0/RP1", "0/IMD", "0/PS0/M0", "2/x1", "1/1/c1"],
    )
    def test_a_compound_position_whose_tail_is_not_numeric_fails_closed(self, position):
        """
        Real shipping positions: fan trays, power modules, route processors, Nokia XIOM.

        The leading digit is a chassis index, not an FPC, so reading it alone would accept a
        transceiver descriptor against a fan tray bay. Only a wholly numeric fpc/pic counts.

        "2/x1" is the case that separates a leading-segment parse from a whole-position one:
        it is a live parent bay carrying 34 nested bays, so it really reaches this guard.
        """
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        bay = self._child_bay(position)

        assert BaseModuleTableView._fpc_slot_matches("QSFP @ 0/0/1", bay) is False

    def test_the_regex_mapping_resolves_through_to_the_bay(self):
        """
        The whole sequence: the mapping resolves the bay name, then the guard keeps it.

        This is the shape the bug actually broke. The mapping matched and produced the right
        bay name, and the guard then discarded it, so the lookup returned None.
        """
        from dcim.models import Manufacturer

        from netbox_librenms_plugin.models import ModuleBayMapping
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        bay = self._child_bay("0/0")
        manufacturer = Manufacturer.objects.get(pk=bay.device.device_type.manufacturer_id)
        mapping = ModuleBayMapping.objects.create(
            librenms_name=r"^.+ @ (\d+/\d+/\d+)$",
            netbox_bay_name=r"Transceiver \1",
            librenms_class="port",
            is_regex=True,
            manufacturer=manufacturer,
        )

        item = {"entPhysicalIndex": 7, "entPhysicalName": "QSFP56-DD @ 0/0/0", "entPhysicalClass": "port"}
        resolved = BaseModuleTableView.decide_bay(
            item,
            {7: item},
            {bay.name: bay},
            exact_mappings=[],
            regex_mappings=[mapping],
            manufacturer=manufacturer,
            norm_rules_bay={},
            foreign_indices=frozenset(),
        )

        assert resolved.bay == bay

    def test_an_unparseable_position_still_fails_closed(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        bay = self._child_bay("slot-a")

        assert BaseModuleTableView._fpc_slot_matches("QSFP @ 0/0/1", bay) is False

    @pytest.mark.parametrize(
        ("name", "positions", "decided"),
        [
            ("QSFP @ 0/0/1", ("0", "1"), "shared"),
            ("QSFP @ 1/0/1", ("0", "1"), "shared"),
            ("QSFP @ 0/0/1", ("0/0", "0/1"), "shared"),
            ("QSFP 1", ("0", "1"), "shared"),
            ("QSFP @ 0/0/1", ("1",), None),
            ("QSFP @ 1/0/1", ("1",), "1"),
        ],
        ids=["locator-fpc-0", "locator-fpc-1", "two-pics-of-fpc-0", "no-locator", "other-fpc", "own-fpc"],
    )
    @pytest.mark.parametrize("path", ["mapping", "name"])
    def test_a_locator_only_refuses_a_bay_of_another_fpc(self, name, positions, decided, path):
        """The locator reads the FPC only, so it picks none of two bays of one name; it refuses a bay of another FPC."""
        from collections import ChainMap

        from dcim.models import Module, ModuleBay

        from netbox_librenms_plugin.models import ModuleBayMapping
        from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays, make_module_type
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        bay_name = "Transceiver 1" if path == "mapping" else name
        device = make_device_with_module_bays(f"fpc-locator-{path}-{name}-{'-'.join(positions)}".replace("/", "-"), [])
        bays = {}
        mpc = make_module_type("FPC-LOCATOR-MPC")
        for number, position in enumerate(positions):
            parent_bay = ModuleBay.objects.create(device=device, name=f"FPC {number}", position=position)
            module = Module.objects.create(device=device, module_bay=parent_bay, module_type=mpc, status="active")
            bays[position] = ModuleBay.objects.create(device=device, module=module, name=bay_name, position="1")
        mappings = []
        if path == "mapping":
            mappings = [ModuleBayMapping.objects.create(librenms_name=name, netbox_bay_name=bay_name)]
        item = {"entPhysicalIndex": 7, "entPhysicalName": name, "entPhysicalClass": "port"}

        decision = BaseModuleTableView.decide_bay(
            item,
            {7: item},
            ChainMap(*({bay.name: bay} for bay in bays.values())),
            exact_mappings=mappings,
            regex_mappings=[],
            manufacturer=None,
            norm_rules_bay={},
            foreign_indices=frozenset(),
        )

        assert decision.bay == bays.get(decided)
        assert decision.ambiguous is (decided == "shared")

    @pytest.mark.parametrize("path", ["mapping", "name"])
    def test_a_later_candidate_without_a_locator_keeps_the_rows_fpc(self, path):
        """The row names FPC 2, so its description takes no bay of FPC 0, also after the bay of a mapping refuses."""
        from collections import ChainMap

        from dcim.models import Module, ModuleBay

        from netbox_librenms_plugin.models import ModuleBayMapping
        from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays, make_module_type
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        device = make_device_with_module_bays(f"fpc-locator-later-{path}", [])
        mpc = make_module_type("FPC-LOCATOR-LATER-MPC")
        parent_bay = ModuleBay.objects.create(device=device, name="FPC 0", position="0")
        module = Module.objects.create(device=device, module_bay=parent_bay, module_type=mpc, status="active")
        bays = [
            ModuleBay.objects.create(device=device, module=module, name="Cage 1", position="1"),
            ModuleBay.objects.create(device=device, module=module, name="Port 1", position="2"),
        ]
        mappings = []
        if path == "mapping":
            mappings = [
                ModuleBayMapping.objects.create(librenms_name="QSFP @ 2/0/1", netbox_bay_name="Cage 1"),
                ModuleBayMapping.objects.create(librenms_name="Port 1", netbox_bay_name="Port 1"),
            ]
        item = {"entPhysicalIndex": 7, "entPhysicalName": "QSFP @ 2/0/1", "entPhysicalDescr": "Port 1"}

        decision = BaseModuleTableView.decide_bay(
            item,
            {7: item},
            ChainMap(*({bay.name: bay} for bay in bays)),
            exact_mappings=mappings,
            regex_mappings=[],
            manufacturer=None,
            norm_rules_bay={},
            foreign_indices=frozenset(),
        )

        assert (decision.bay, decision.ambiguous) == (None, False)

    @pytest.mark.parametrize("mapped", [True, False], ids=["mapping-of-fpc-0", "no-mapping"])
    def test_a_mapping_that_the_locator_refuses_takes_no_bay_by_name(self, mapped):
        """The mapping names "Cage 1" of FPC 0, so the row of FPC 2 takes no bay, also not its "Port 1" of FPC 2."""
        from collections import ChainMap

        from dcim.models import Module, ModuleBay

        from netbox_librenms_plugin.models import ModuleBayMapping
        from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays, make_module_type
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        device = make_device_with_module_bays(f"fpc-locator-mapped-{mapped}", [])
        mpc = make_module_type("FPC-LOCATOR-MAPPED-MPC")
        cards = {}
        for position in ("0", "2"):
            parent_bay = ModuleBay.objects.create(device=device, name=f"FPC {position}", position=position)
            cards[position] = Module.objects.create(
                device=device, module_bay=parent_bay, module_type=mpc, status="active"
            )
        cage = ModuleBay.objects.create(device=device, module=cards["0"], name="Cage 1", position="1")
        port = ModuleBay.objects.create(device=device, module=cards["2"], name="Port 1", position="1")
        mappings = []
        if mapped:
            mappings = [ModuleBayMapping.objects.create(librenms_name="QSFP @ 2/0/1", netbox_bay_name="Cage 1")]
        item = {"entPhysicalIndex": 7, "entPhysicalName": "QSFP @ 2/0/1", "entPhysicalDescr": "Port 1"}

        decision = BaseModuleTableView.decide_bay(
            item,
            {7: item},
            ChainMap({cage.name: cage}, {port.name: port}),
            exact_mappings=mappings,
            regex_mappings=[],
            manufacturer=None,
            norm_rules_bay={},
            foreign_indices=frozenset(),
        )

        assert (decision.bay, decision.ambiguous) == ((None if mapped else port), False)

    @pytest.mark.parametrize(("name", "placed"), [("QSFP @ 2/0/1", False), ("QSFP @ 0/0/1", True)])
    def test_the_locator_refuses_a_bay_that_the_position_decides(self, name, placed):
        """The first container below the card gives "Port 1" of FPC 0, which a row of FPC 2 does not take."""
        from dcim.models import Module, ModuleBay

        from netbox_librenms_plugin.import_utils.virtual_chassis import inventory_parents
        from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays, make_module_type
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        device = make_device_with_module_bays(f"fpc-locator-position-{placed}", [])
        parent_bay = ModuleBay.objects.create(device=device, name="FPC 0", position="0")
        module = Module.objects.create(
            device=device,
            module_bay=parent_bay,
            module_type=make_module_type("FPC-LOCATOR-POSITION-MPC"),
            status="active",
        )
        bay = ModuleBay.objects.create(device=device, module=module, name="Port 1", position="1")
        rows = [
            {
                "entPhysicalIndex": 1,
                "entPhysicalName": "Linecard",
                "entPhysicalClass": "module",
                "entPhysicalModelName": "MPC-X",
            },
            {
                "entPhysicalIndex": 2,
                "entPhysicalName": "",
                "entPhysicalClass": "container",
                "entPhysicalContainedIn": 1,
                "entPhysicalParentRelPos": 1,
            },
            {"entPhysicalIndex": 3, "entPhysicalName": name, "entPhysicalClass": "port", "entPhysicalContainedIn": 2},
        ]

        decision = BaseModuleTableView.decide_bay(
            rows[2],
            inventory_parents(rows),
            {bay.name: bay},
            exact_mappings=[],
            regex_mappings=[],
            manufacturer=None,
            norm_rules_bay={},
            foreign_indices=frozenset(),
        )

        assert (decision.bay, decision.ambiguous) == (bay if placed else None, False)

    @pytest.mark.parametrize("rule", [False, True], ids=["no-rule", "fpc-rewrite-rule"])
    @pytest.mark.parametrize("path", ["mapping", "name"])
    def test_the_locator_comes_from_the_reported_name_not_a_lookup_alias(self, path, rule):
        """A bay rule that rewrites "@ 1/" to "@ 0/" for the lookup does not move the row to FPC 0."""
        from dcim.models import Module, ModuleBay

        from netbox_librenms_plugin.models import ModuleBayMapping, NormalizationRule
        from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays, make_module_type
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        name = "QSFP @ 1/0/1"
        # With the rule only the alias finds the bay: the bay or the mapping carries the alias, not the reported name.
        lookup = "QSFP @ 0/0/1" if rule else name
        device = make_device_with_module_bays(f"fpc-locator-alias-{path}-{rule}", [])
        parent_bay = ModuleBay.objects.create(device=device, name="FPC 1", position="1")
        module = Module.objects.create(
            device=device, module_bay=parent_bay, module_type=make_module_type("FPC-LOCATOR-ALIAS-MPC"), status="active"
        )
        bay = ModuleBay.objects.create(
            device=device, module=module, name="Cage 1" if path == "mapping" else lookup, position="1"
        )
        if rule:
            NormalizationRule.objects.create(
                scope="module_bay", match_pattern=r"^QSFP @ \d+/(\d+/\d+)$", replacement=r"QSFP @ 0/\1"
            )
        mappings = (
            [ModuleBayMapping.objects.create(librenms_name=lookup, netbox_bay_name="Cage 1")]
            if path == "mapping"
            else []
        )
        item = {"entPhysicalIndex": 7, "entPhysicalName": name, "entPhysicalClass": "port"}

        decision = BaseModuleTableView.decide_bay(
            item,
            {7: item},
            {bay.name: bay},
            exact_mappings=mappings,
            regex_mappings=[],
            manufacturer=None,
            norm_rules_bay=None,
            foreign_indices=frozenset(),
        )

        assert (decision.bay, decision.ambiguous) == (bay, False)

    def test_the_mapping_of_the_reported_name_comes_before_the_mapping_of_its_alias(self):
        """A bay rule makes "PSU2" an alias of "Power Supply 2"; each name maps to a bay, and the reported name wins."""
        from dcim.models import ModuleBay

        from netbox_librenms_plugin.models import ModuleBayMapping, NormalizationRule
        from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        device = make_device_with_module_bays("bay-alias-precedence", [])
        reported_bay = ModuleBay.objects.create(device=device, name="Bay A", position="1")
        alias_bay = ModuleBay.objects.create(device=device, name="Bay B", position="2")
        NormalizationRule.objects.create(
            scope="module_bay", match_pattern=r"^Power Supply (\d+)$", replacement=r"PSU\1"
        )
        # The alias mapping is first in the list, so only the name order decides.
        mappings = [
            ModuleBayMapping.objects.create(librenms_name="PSU2", netbox_bay_name="Bay B"),
            ModuleBayMapping.objects.create(librenms_name="Power Supply 2", netbox_bay_name="Bay A"),
        ]
        item = {"entPhysicalIndex": 7, "entPhysicalName": "Power Supply 2", "entPhysicalClass": "module"}

        decision = BaseModuleTableView.decide_bay(
            item,
            {7: item},
            {bay.name: bay for bay in (reported_bay, alias_bay)},
            exact_mappings=mappings,
            regex_mappings=[],
            manufacturer=None,
            norm_rules_bay=None,
            foreign_indices=frozenset(),
        )

        assert (decision.bay, decision.ambiguous) == (reported_bay, False)


@pytest.mark.django_db
class TestMergeTransceiverDataPortIdentity:
    """Transceiver merge should preserve stable port identity metadata."""

    def test_invalid_transceiver_http_bodies_return_errors_without_mutating_inventory(self, settings, librenms_server):
        """Surface a malformed transceiver body as an error string so the caller skips the cache and warns."""
        view = _real_api_view(settings, librenms_server, librenms_id=100)
        seed = [{"entPhysicalIndex": 1, "entPhysicalName": "Gi0/1"}]

        def assert_malformed(body, expected_error):
            # Deep-copy the seed so a mutation of the SHARED inner dict by _merge_transceiver_data
            # can't also mutate `seed` and make the "untouched" assertion pass vacuously.
            from netbox_librenms_plugin.serial_identity import SerialRules

            candidate = deepcopy(seed)
            librenms_server.register(
                "/api/v0/devices/100/transceivers",
                body,
                method="GET",
            )
            inventory, error = view._merge_transceiver_data(candidate, serial_context=SerialRules.load().context(None))
            assert inventory == seed
            assert error == expected_error

        unexpected_format = "Unexpected transceivers response format for device 100"
        assert_malformed(
            {"status": "ok", "transceivers": {"unexpected": "dict"}},
            unexpected_format,
        )
        assert_malformed(
            {
                "status": "ok",
                "transceivers": [{"entity_physical_index": 2}, "bad"],
            },
            "Malformed transceiver entry in response for device 100",
        )
        assert_malformed({"status": "ok"}, unexpected_format)

    def test_synthetic_item_includes_port_identity_metadata(self, settings, librenms_server):
        from netbox_librenms_plugin.serial_identity import SerialRules

        view = _real_api_view(settings, librenms_server, librenms_id=100)
        librenms_server.register(
            "/api/v0/devices/100/transceivers",
            {
                "status": "ok",
                "transceivers": [
                    {
                        "entity_physical_index": 200,
                        "model": "SFP-10G-SR",
                        "serial": "TX-200",
                        "type": "SFP",
                        "port_id": 42,
                    }
                ],
            },
            method="GET",
        )
        librenms_server.register(
            "/api/v0/devices/100/ports",
            {"status": "ok", "ports": [{"port_id": 42, "ifName": "Te1/0/1"}]},
            method="GET",
        )

        inventory, error = view._merge_transceiver_data([], serial_context=SerialRules.load().context(None))

        assert error is None
        assert len(inventory) == 1
        item = inventory[0]
        assert item["_from_transceiver_api"] is True
        assert item["_librenms_port_id"] == 42
        assert item["_librenms_ifname"] == "Te1/0/1"
        assert item["entPhysicalName"] == "Te1/0/1"
        port_requests = [request for request in librenms_server.requests if request["path"].endswith("/ports")]
        assert len(port_requests) == 1
        assert "with" not in port_requests[0]["query"]

    def test_existing_inventory_item_gets_port_identity_metadata(self, settings, librenms_server):
        from netbox_librenms_plugin.serial_identity import SerialRules

        view = _real_api_view(settings, librenms_server, librenms_id=101)
        librenms_server.register(
            "/api/v0/devices/101/transceivers",
            {
                "status": "ok",
                "transceivers": [
                    {
                        "entity_physical_index": 300,
                        "model": "",
                        "serial": "",
                        "type": "SFP",
                        "port_id": 99,
                    }
                ],
            },
            method="GET",
        )
        librenms_server.register(
            "/api/v0/devices/101/ports",
            {"status": "ok", "ports": [{"port_id": 99, "ifName": "Eth2/1"}]},
            method="GET",
        )
        inventory_seed = [
            {
                "entPhysicalIndex": 300,
                "entPhysicalName": "Transceiver slot",
                "entPhysicalModelName": "builtin",
                "entPhysicalSerialNum": "-",
                "entPhysicalClass": "port",
                "entPhysicalContainedIn": 0,
            }
        ]

        inventory, error = view._merge_transceiver_data(inventory_seed, serial_context=SerialRules.load().context(None))

        assert error is None
        assert len(inventory) == 1
        item = inventory[0]
        assert item["_librenms_port_id"] == 99
        assert item["_librenms_ifname"] == "Eth2/1"

    def test_numeric_transceiver_serial_is_coerced_to_a_string(self, settings, librenms_server):
        """An all-digit transceiver serial arrives as an int; the merge must coerce it before stripping instead of raising."""
        from netbox_librenms_plugin.serial_identity import SerialRules

        view = _real_api_view(settings, librenms_server, librenms_id=104)
        librenms_server.register(
            "/api/v0/devices/104/transceivers",
            {
                "status": "ok",
                "transceivers": [
                    {
                        "entity_physical_index": 400,
                        "model": "SFP-10G-SR",
                        "serial": 987654,
                        "type": "SFP",
                        "port_id": 8,
                    }
                ],
            },
            method="GET",
        )
        librenms_server.register(
            "/api/v0/devices/104/ports",
            {"status": "ok", "ports": [{"port_id": 8, "ifName": "Eth4/1"}]},
            method="GET",
        )

        inventory, error = view._merge_transceiver_data([], serial_context=SerialRules.load().context(None))

        assert error is None
        assert len(inventory) == 1
        assert inventory[0]["entPhysicalSerialNum"] == "987654"

    def test_zero_transceiver_serial_is_preserved(self, settings, librenms_server):
        """A transceiver serial of JSON number 0 is a real serial and must survive as "0", not be dropped as falsey."""
        from netbox_librenms_plugin.serial_identity import SerialRules

        view = _real_api_view(settings, librenms_server, librenms_id=104)
        librenms_server.register(
            "/api/v0/devices/104/transceivers",
            {
                "status": "ok",
                "transceivers": [
                    {
                        "entity_physical_index": 401,
                        "model": "SFP-10G-SR",
                        "serial": 0,
                        "type": "SFP",
                        "port_id": 9,
                    }
                ],
            },
            method="GET",
        )
        librenms_server.register(
            "/api/v0/devices/104/ports",
            {"status": "ok", "ports": [{"port_id": 9, "ifName": "Eth5/1"}]},
            method="GET",
        )

        inventory, error = view._merge_transceiver_data([], serial_context=SerialRules.load().context(None))

        assert error is None
        assert len(inventory) == 1
        assert inventory[0]["entPhysicalSerialNum"] == "0"

    def test_numeric_transceiver_model_and_type_are_coerced_to_strings(self, settings, librenms_server):
        """An all-digit model/type arrives as a JSON number too; stripping it raw would 500 the modules refresh."""
        from netbox_librenms_plugin.serial_identity import SerialRules

        view = _real_api_view(settings, librenms_server, librenms_id=105)
        librenms_server.register(
            "/api/v0/devices/105/transceivers",
            {
                "status": "ok",
                "transceivers": [
                    {
                        "entity_physical_index": 402,
                        "model": 1000,
                        "serial": "TX-402",
                        "type": 40,
                        "port_id": 10,
                    }
                ],
            },
            method="GET",
        )
        librenms_server.register(
            "/api/v0/devices/105/ports",
            {"status": "ok", "ports": [{"port_id": 10, "ifName": "Eth6/1"}]},
            method="GET",
        )

        inventory, error = view._merge_transceiver_data([], serial_context=SerialRules.load().context(None))

        assert error is None
        assert len(inventory) == 1
        assert inventory[0]["entPhysicalModelName"] == "1000"
        assert inventory[0]["entPhysicalDescr"] == "40"

    def test_numeric_entity_values_on_the_existing_item_are_coerced(self, settings, librenms_server):
        """The ENTITY-MIB side of the merge can carry numeric model/serial values as well."""
        from netbox_librenms_plugin.serial_identity import SerialRules

        view = _real_api_view(settings, librenms_server, librenms_id=106)
        librenms_server.register(
            "/api/v0/devices/106/transceivers",
            {
                "status": "ok",
                "transceivers": [
                    {
                        "entity_physical_index": 403,
                        "model": "SFP-10G-SR",
                        "serial": "4242",
                        "type": "SFP",
                        "port_id": 11,
                    }
                ],
            },
            method="GET",
        )
        librenms_server.register(
            "/api/v0/devices/106/ports",
            {"status": "ok", "ports": [{"port_id": 11, "ifName": "Eth7/1"}]},
            method="GET",
        )
        inventory_seed = [
            {
                "entPhysicalIndex": 403,
                "entPhysicalName": "Transceiver slot",
                "entPhysicalModelName": 1000,  # all-digit model from ENTITY-MIB, delivered as a number
                "entPhysicalSerialNum": 4242,
                "entPhysicalClass": "port",
                "entPhysicalContainedIn": 0,
            }
        ]

        inventory, error = view._merge_transceiver_data(inventory_seed, serial_context=SerialRules.load().context(None))

        assert error is None
        assert len(inventory) == 1
        # Both existing values are real (not placeholders), so the transceiver data must not overwrite them.
        assert inventory[0]["entPhysicalModelName"] == 1000
        assert inventory[0]["entPhysicalSerialNum"] == 4242
        # The port ID proves that the merge matched the row and reached supplementation.
        assert inventory[0]["_librenms_port_id"] == 11

    def test_string_index_matches_int_transceiver_index_no_duplicate(self, settings, librenms_server):
        """LibreNMS may report the ENTITY index as a string while the transceiver API returns an int; coercing both sides matches the existing row instead of caching a duplicate."""
        from netbox_librenms_plugin.serial_identity import SerialRules

        view = _real_api_view(settings, librenms_server, librenms_id=103)
        librenms_server.register(
            "/api/v0/devices/103/transceivers",
            {
                "status": "ok",
                "transceivers": [
                    {
                        "entity_physical_index": 300,
                        "model": "SFP-10G-SR",
                        "serial": "TX-300",
                        "type": "SFP",
                        "port_id": 7,
                    }
                ],
            },
            method="GET",
        )
        librenms_server.register(
            "/api/v0/devices/103/ports",
            {"status": "ok", "ports": [{"port_id": 7, "ifName": "Eth3/1"}]},
            method="GET",
        )
        inventory_seed = [
            {
                "entPhysicalIndex": "300",  # string index from ENTITY-MIB
                "entPhysicalName": "Transceiver slot",
                "entPhysicalModelName": "builtin",
                "entPhysicalSerialNum": "-",
                "entPhysicalClass": "port",
                "entPhysicalContainedIn": 0,
            }
        ]

        inventory, error = view._merge_transceiver_data(inventory_seed, serial_context=SerialRules.load().context(None))

        assert error is None
        assert len(inventory) == 1  # supplemented in place, NOT duplicated
        item = inventory[0]
        assert item["entPhysicalModelName"] == "SFP-10G-SR"
        assert item["_librenms_port_id"] == 7

    def test_shared_entity_ifindex_links_the_transceiver_to_neither_entity(self, settings, librenms_server):
        """Two entities with the port's ifIndex leave the transceiver as its own synthetic row."""
        from netbox_librenms_plugin.serial_identity import SerialRules

        view = _real_api_view(settings, librenms_server, librenms_id=104)
        librenms_server.register(
            "/api/v0/devices/104/transceivers",
            {
                "status": "ok",
                "transceivers": [{"entity_physical_index": 50, "model": "SFP-10G-SR", "serial": "TX-50", "port_id": 8}],
            },
            method="GET",
        )
        librenms_server.register(
            "/api/v0/devices/104/ports",
            {"status": "ok", "ports": [{"port_id": 8, "ifName": "Eth8", "ifIndex": 50}]},
            method="GET",
        )
        inventory_seed = [
            {"entPhysicalIndex": index, "entPhysicalName": f"Port {index}", "entPhysicalClass": "port", "ifIndex": 50}
            for index in (10, 11)
        ]

        inventory, error = view._merge_transceiver_data(
            deepcopy(inventory_seed), serial_context=SerialRules.load().context(None)
        )

        assert error is None
        assert inventory[:2] == inventory_seed
        assert [(item["entPhysicalIndex"], item["_librenms_port_id"]) for item in inventory[2:]] == [(50, 8)]

    def test_entity_index_of_an_unrelated_entity_adds_no_row(self, settings, librenms_server):
        """A transceiver whose entity index names another port's entity adds no row with that index."""
        from netbox_librenms_plugin.serial_identity import SerialRules

        view = _real_api_view(settings, librenms_server, librenms_id=105)
        librenms_server.register(
            "/api/v0/devices/105/transceivers",
            {
                "status": "ok",
                "transceivers": [{"entity_physical_index": 640, "model": "SFP-10G-SR", "serial": "NEW", "port_id": 9}],
            },
            method="GET",
        )
        librenms_server.register(
            "/api/v0/devices/105/ports",
            {"status": "ok", "ports": [{"port_id": 9, "ifName": "xe-0/0/3:2", "ifIndex": 640}]},
            method="GET",
        )
        inventory_seed = [{"entPhysicalIndex": 640, "entPhysicalName": "Optic 0/5/0", "ifIndex": 600}]

        inventory, error = view._merge_transceiver_data(
            deepcopy(inventory_seed), serial_context=SerialRules.load().context(None)
        )

        assert error is None
        assert inventory == inventory_seed

    # "TX-50" has no identity, so only the fan's class tells that it is not the optic.
    @pytest.mark.parametrize("transceiver_serial", ["TXR-50", "TX-50"])
    @pytest.mark.parametrize("port_ifindex", [50, None])
    def test_entity_at_the_index_with_another_serial_is_not_the_optic(
        self, settings, librenms_server, port_ifindex, transceiver_serial
    ):
        """An entity at the transceiver's index that has a different serial is another part and keeps its data."""
        from netbox_librenms_plugin.serial_identity import SerialRules

        view = _real_api_view(settings, librenms_server, librenms_id=108)
        librenms_server.register(
            "/api/v0/devices/108/transceivers",
            {
                "status": "ok",
                "transceivers": [
                    {"entity_physical_index": 50, "model": "SFP-10G-SR", "serial": transceiver_serial, "port_id": 9}
                ],
            },
            method="GET",
        )
        librenms_server.register(
            "/api/v0/devices/108/ports",
            {"status": "ok", "ports": [{"port_id": 9, "ifName": "xe-0/0/9", "ifIndex": port_ifindex}]},
            method="GET",
        )
        inventory_seed = [
            {
                "entPhysicalIndex": 50,
                "entPhysicalName": "Fan 1",
                "entPhysicalClass": "fan",
                "entPhysicalSerialNum": "FAN-50",
            }
        ]

        inventory, error = view._merge_transceiver_data(
            deepcopy(inventory_seed), serial_context=SerialRules.load().context(None)
        )

        assert error is None
        # The index is the fan's, so a synthetic row would duplicate it.
        assert inventory == inventory_seed

    # "AB-12" has no identity, so its equal text does not prove one part.
    @pytest.mark.parametrize(
        ("entity_serial", "transceiver_serial", "merged"),
        [
            ("PORT-50", "TXR-50", False),
            ("TXR-50", "TXR-50", True),
            ("AB-12", "AB-12", False),
            ("", "AB-12", True),
        ],
        ids=["other", "same", "same-text-without-identity", "port-without-serial"],
    )
    def test_a_port_at_the_index_merges_the_optic_only_with_its_serial(
        self, settings, librenms_server, entity_serial, transceiver_serial, merged
    ):
        """A port at the transceiver's index and ifIndex is the optic only when the two serials name one part."""
        from netbox_librenms_plugin.serial_identity import SerialRules

        view = _real_api_view(settings, librenms_server, librenms_id=115)
        librenms_server.register(
            "/api/v0/devices/115/transceivers",
            {
                "status": "ok",
                "transceivers": [
                    {"entity_physical_index": 50, "model": "SFP-10G-SR", "serial": transceiver_serial, "port_id": 9}
                ],
            },
            method="GET",
        )
        librenms_server.register(
            "/api/v0/devices/115/ports",
            {"status": "ok", "ports": [{"port_id": 9, "ifName": "xe-0/0/9", "ifIndex": 50}]},
            method="GET",
        )
        port = {
            "entPhysicalIndex": 50,
            "entPhysicalName": "xe-0/0/9",
            "entPhysicalClass": "port",
            "entPhysicalSerialNum": entity_serial,
            "ifIndex": 50,
        }

        inventory, error = view._merge_transceiver_data([dict(port)], serial_context=SerialRules.load().context(None))

        assert error is None
        # Serials that do not prove one part keep the port's data and add no row; the same part takes the port metadata.
        assert len(inventory) == 1
        assert inventory[0].get("_librenms_port_id") == (9 if merged else None)
        if not merged:
            assert inventory == [port]

    @pytest.mark.parametrize(("entity_index", "added"), [(77, [(77, "TX-77", 9)]), (12, [])])
    def test_port_ifindex_alone_does_not_merge_another_serial(self, settings, librenms_server, entity_index, added):
        """An entity that has the port's ifIndex but a different serial is not the optic."""
        from netbox_librenms_plugin.serial_identity import SerialRules

        view = _real_api_view(settings, librenms_server, librenms_id=107)
        librenms_server.register(
            "/api/v0/devices/107/transceivers",
            {
                "status": "ok",
                "transceivers": [
                    {"entity_physical_index": entity_index, "model": "SFP-10G-SR", "serial": "TX-77", "port_id": 9}
                ],
            },
            method="GET",
        )
        librenms_server.register(
            "/api/v0/devices/107/ports",
            {"status": "ok", "ports": [{"port_id": 9, "ifName": "Eth9", "ifIndex": 50}]},
            method="GET",
        )
        inventory_seed = [
            {
                "entPhysicalIndex": 10,
                "entPhysicalName": "Port 9",
                "entPhysicalClass": "port",
                "entPhysicalModelName": "PORT-MODEL",
                "entPhysicalSerialNum": "PORT-SERIAL",
                "ifIndex": 50,
            },
            {"entPhysicalIndex": 12, "entPhysicalName": "Fan 1", "entPhysicalClass": "fan", "ifIndex": 51},
        ]

        inventory, error = view._merge_transceiver_data(
            deepcopy(inventory_seed), serial_context=SerialRules.load().context(None)
        )

        assert error is None
        assert inventory[:2] == inventory_seed
        assert [
            (item["entPhysicalIndex"], item["entPhysicalSerialNum"], item["_librenms_port_id"])
            for item in inventory[2:]
        ] == added

    def test_port_ifindex_alone_does_not_merge_onto_a_short_reported_serial(self, settings, librenms_server):
        """An entity that reports a serial without an identity and no model is not a blank holder of the optic."""
        from netbox_librenms_plugin.serial_identity import SerialRules

        view = _real_api_view(settings, librenms_server, librenms_id=109)
        librenms_server.register(
            "/api/v0/devices/109/transceivers",
            {
                "status": "ok",
                "transceivers": [
                    {"entity_physical_index": 77, "model": "SFP-10G-SR", "serial": "OPTIC123", "port_id": 9}
                ],
            },
            method="GET",
        )
        librenms_server.register(
            "/api/v0/devices/109/ports",
            {"status": "ok", "ports": [{"port_id": 9, "ifName": "Eth9", "ifIndex": 50}]},
            method="GET",
        )
        inventory_seed = [
            {
                "entPhysicalIndex": 10,
                "entPhysicalName": "Port 9",
                "entPhysicalClass": "port",
                "entPhysicalSerialNum": "AB-12",
                "ifIndex": 50,
            }
        ]

        inventory, error = view._merge_transceiver_data(
            deepcopy(inventory_seed), serial_context=SerialRules.load().context(None)
        )

        assert error is None
        assert inventory[:1] == inventory_seed
        assert [
            (item["entPhysicalIndex"], item["entPhysicalSerialNum"], item["_librenms_port_id"])
            for item in inventory[1:]
        ] == [(77, "OPTIC123", 9)]

    @pytest.mark.parametrize(
        ("port_serial", "optic_serial"),
        [("AB-12", "OPTIC123"), ("PORT123", "AB-12")],
        ids=["short-port", "short-optic"],
    )
    def test_a_coincident_entity_index_does_not_merge_a_short_serial(
        self, settings, librenms_server, port_serial, optic_serial
    ):
        """Junos reports the port ifIndex as the optic index; a short serial on either side names another part."""
        from netbox_librenms_plugin.serial_identity import SerialRules

        view = _real_api_view(settings, librenms_server, librenms_id=110)
        librenms_server.register(
            "/api/v0/devices/110/transceivers",
            {
                "status": "ok",
                "transceivers": [
                    {"entity_physical_index": 50, "model": "SFP-10G-SR", "serial": optic_serial, "port_id": 9}
                ],
            },
            method="GET",
        )
        librenms_server.register(
            "/api/v0/devices/110/ports",
            {"status": "ok", "ports": [{"port_id": 9, "ifName": "Eth9", "ifIndex": 50}]},
            method="GET",
        )
        inventory_seed = [
            {
                "entPhysicalIndex": 50,
                "entPhysicalName": "Port 9",
                "entPhysicalClass": "port",
                "entPhysicalSerialNum": port_serial,
                "ifIndex": 50,
            }
        ]

        inventory, error = view._merge_transceiver_data(
            deepcopy(inventory_seed), serial_context=SerialRules.load().context(None)
        )

        assert error is None
        assert inventory == inventory_seed

    def test_an_entity_index_match_takes_no_optic_when_both_report_one_short_serial(self, settings, librenms_server):
        """Both APIs report AB-12 at one entity index; a serial without an identity proves no part, so nothing merges."""
        from netbox_librenms_plugin.serial_identity import SerialRules

        view = _real_api_view(settings, librenms_server, librenms_id=111)
        librenms_server.register(
            "/api/v0/devices/111/transceivers",
            {
                "status": "ok",
                "transceivers": [
                    {"entity_physical_index": 300, "model": "SFP-10G-SR", "serial": " AB-12 ", "port_id": 42}
                ],
            },
            method="GET",
        )
        librenms_server.register(
            "/api/v0/devices/111/ports",
            {"status": "ok", "ports": [{"port_id": 42, "ifName": "Eth9", "ifIndex": 9}]},
            method="GET",
        )
        inventory_seed = [
            {"entPhysicalIndex": 300, "entPhysicalClass": "port", "entPhysicalSerialNum": "AB-12", "ifIndex": 9}
        ]

        inventory, error = view._merge_transceiver_data(
            deepcopy(inventory_seed), serial_context=SerialRules.load().context(None)
        )

        assert error is None
        # The entity keeps its data, and a synthetic row would duplicate its index.
        assert inventory == inventory_seed

    @pytest.mark.parametrize("port_serial", ["AB-12", "CD-34"], ids=["same-short-serial", "other-short-serial"])
    def test_a_port_ifindex_match_takes_no_optic_by_a_short_serial(self, settings, librenms_server, port_serial):
        """The optic index names a PSU; the port at the optic's ifIndex reports short serial text, which names no part."""
        from netbox_librenms_plugin.serial_identity import SerialRules

        view = _real_api_view(settings, librenms_server, librenms_id=112)
        librenms_server.register(
            "/api/v0/devices/112/transceivers",
            {
                "status": "ok",
                "transceivers": [
                    {"entity_physical_index": 300, "model": "SFP-10G-SR", "serial": "AB-12", "port_id": 42}
                ],
            },
            method="GET",
        )
        librenms_server.register(
            "/api/v0/devices/112/ports",
            {"status": "ok", "ports": [{"port_id": 42, "ifName": "Eth9", "ifIndex": 9}]},
            method="GET",
        )
        inventory_seed = [
            {"entPhysicalIndex": 300, "entPhysicalClass": "powerSupply", "entPhysicalSerialNum": "PSU123"},
            {"entPhysicalIndex": 10, "entPhysicalClass": "port", "entPhysicalSerialNum": port_serial, "ifIndex": 9},
        ]

        inventory, error = view._merge_transceiver_data(
            deepcopy(inventory_seed), serial_context=SerialRules.load().context(None)
        )

        assert error is None
        assert inventory[0] == inventory_seed[0]
        assert len(inventory) == 2
        assert (inventory[1].get("entPhysicalModelName"), inventory[1].get("_librenms_port_id")) == (None, None)

    @pytest.mark.parametrize(
        ("entity_class", "entity_model"),
        [("port", "SFP-10G-SR"), ("port", ""), ("powerSupply", "SFP-10G-SR"), ("port", "QSFP")],
        ids=["same-optic", "optic-without-model", "non-optic", "other-model"],
    )
    def test_an_optic_at_a_free_index_with_the_short_serial_text_of_an_entity_keeps_its_own_row(
        self, settings, librenms_server, entity_class, entity_model
    ):
        """Without an index link, the same short serial text names no part, so the merge adds the optic's own row."""
        from netbox_librenms_plugin.serial_identity import SerialRules

        view = _real_api_view(settings, librenms_server, librenms_id=113)
        librenms_server.register(
            "/api/v0/devices/113/transceivers",
            {
                "status": "ok",
                "transceivers": [{"entity_physical_index": 99, "model": "SFP-10G-SR", "serial": "AB-12"}],
            },
            method="GET",
        )
        librenms_server.register("/api/v0/devices/113/ports", {"status": "ok", "ports": []}, method="GET")
        inventory_seed = [
            {
                "entPhysicalIndex": 10,
                "entPhysicalClass": entity_class,
                "entPhysicalModelName": entity_model,
                "entPhysicalSerialNum": "AB-12",
            }
        ]

        inventory, error = view._merge_transceiver_data(
            deepcopy(inventory_seed), serial_context=SerialRules.load().context(None)
        )

        assert error is None
        assert inventory[:1] == inventory_seed
        assert [
            (item["entPhysicalIndex"], item["entPhysicalSerialNum"], item["_from_transceiver_api"])
            for item in inventory[1:]
        ] == [(99, "AB-12", True)]

    @pytest.mark.parametrize("index_match_first", [True, False], ids=["index-first", "free-index-first"])
    def test_an_optic_with_a_short_serial_at_a_free_index_keeps_its_own_row_in_any_order(
        self, settings, librenms_server, index_match_first
    ):
        """Two optics report serial 0, which proves no part: the entity keeps its data, the other optic its own row."""
        from netbox_librenms_plugin.serial_identity import SerialRules, display, is_identity

        context = SerialRules.load().context(None)
        assert display("0") and not is_identity("0", context)
        view = _real_api_view(settings, librenms_server, librenms_id=114)
        transceivers = [
            {"entity_physical_index": 10, "model": "SFP-10G-SR", "serial": "0", "port_id": 1},
            {"entity_physical_index": 20, "model": "SFP-10G-SR", "serial": "0", "port_id": 2},
        ]
        librenms_server.register(
            "/api/v0/devices/114/transceivers",
            {"status": "ok", "transceivers": transceivers if index_match_first else transceivers[::-1]},
            method="GET",
        )
        librenms_server.register(
            "/api/v0/devices/114/ports",
            {"status": "ok", "ports": [{"port_id": 1, "ifName": "Eth1"}, {"port_id": 2, "ifName": "Eth2"}]},
            method="GET",
        )
        inventory_seed = [
            {
                "entPhysicalIndex": 10,
                "entPhysicalClass": "port",
                "entPhysicalModelName": "SFP-10G-SR",
                "entPhysicalSerialNum": "0",
            }
        ]

        inventory, error = view._merge_transceiver_data(deepcopy(inventory_seed), serial_context=context)

        assert error is None
        assert sorted(
            (item["entPhysicalIndex"], item.get("_librenms_port_id"), bool(item.get("_from_transceiver_api")))
            for item in inventory
        ) == [(10, None, False), (20, 2, True)]

    @staticmethod
    def _adoptable_interface(device, occupant):
        """Add an "xcvr" template to the occupant's type after the install, and a standalone "xcvr" it can adopt."""
        from dcim.models import InterfaceTemplate

        from netbox_librenms_plugin.tests.conftest import make_interface

        InterfaceTemplate.objects.create(module_type=occupant.module_type, name="xcvr", type="10gbase-x-sfpp")
        make_interface(device, "xcvr")

    @staticmethod
    def _mismatched_interface(device, occupant):
        """Add an "xcvr" template to the occupant's type after the install, and an occupant "xcvr" of another type."""
        from dcim.models import Interface, InterfaceTemplate

        InterfaceTemplate.objects.create(module_type=occupant.module_type, name="xcvr", type="10gbase-x-sfpp")
        Interface.objects.create(device=device, module=occupant, name="xcvr", type="1000base-t")

    @staticmethod
    def _render_unlinked_optic_tab(
        client,
        settings,
        recording_server,
        name,
        optic_serial,
        *,
        occupant_model=None,
        occupant_serial="OCCUPANT9876",
        optic_type=True,
        entity=None,
        port=None,
        bay=None,
        prepare=None,
    ):
        """Render the Modules tab of a device whose optic no entity links to; return the content and the optic index.

        *entity* overrides fields of the one inventory entity; *port* is a LibreNMS port that the optic reports.
        *bay* names the one device bay; *prepare* edits the device and the occupant (or None) before the render.
        """
        from django.urls import reverse

        from netbox_librenms_plugin.tests.conftest import (
            configure_librenms_servers,
            install_module,
            make_device_with_module_bays,
            make_module_type_with_bays,
            make_superuser,
            map_device_to_librenms,
        )

        librenms_id, server_key, optic = 4300, "optic-tab", 99
        bay = bay or (port["ifName"] if port else f"Transceiver {optic}")
        device = make_device_with_module_bays(name, [bay])
        if optic_type:
            make_module_type_with_bays("SFP-10G-SR")
        occupant = install_module(device, bay, occupant_model, serial=occupant_serial) if occupant_model else None
        if prepare:
            prepare(device, occupant)
        entity = {
            "entPhysicalIndex": 10,
            "entPhysicalContainedIn": 0,
            "entPhysicalClass": "port",
            "entPhysicalName": "Port 1",
            "entPhysicalModelName": "SFP-10G-SR",
            "entPhysicalSerialNum": "AB-12",
            **(entity or {}),
        }
        transceiver = {"entity_physical_index": optic, "model": "SFP-10G-SR", "serial": optic_serial}
        recording = {
            "device_id": librenms_id,
            "responses": {
                f"GET /api/v0/inventory/{librenms_id}/all": {"status": "ok", "inventory": [entity]},
                f"GET /api/v0/devices/{librenms_id}/ports": {"status": "ok", "ports": [port] if port else []},
                f"GET /api/v0/devices/{librenms_id}/transceivers": {
                    "status": "ok",
                    "transceivers": [{**transceiver, "port_id": port["port_id"]} if port else transceiver],
                },
            },
        }
        server, _api = recording_server(recording, server_key=server_key)
        configure_librenms_servers(
            settings, {server_key: {"librenms_url": server.url, "api_token": "optic-token", "verify_ssl": False}}
        )
        map_device_to_librenms(device, librenms_id, server_key=server_key)
        client.force_login(make_superuser("optic-tab-ui"))

        response = client.post(
            reverse("plugins:netbox_librenms_plugin:device_module_sync", args=[device.pk]),
            {"server_key": server_key},
            HTTP_HX_REQUEST="true",
        )

        assert response.status_code == 200
        return response.content.decode(), optic

    @pytest.mark.parametrize(
        ("optic_serial", "install_offered"),
        [("AB-12", False), ("OPTIC12345", True), ("", True)],
        ids=["short-serial", "identity-serial", "blank-serial"],
    )
    def test_the_modules_tab_offers_no_install_of_an_unlinked_optic_with_a_short_serial(
        self, client, settings, recording_server, optic_serial, install_offered
    ):
        """The entity reports the optic's short serial text, but nothing links the two, so Install is withheld."""
        from netbox_librenms_plugin.tests.view_test_helpers import module_tab_forms

        content, optic = self._render_unlinked_optic_tab(
            client, settings, recording_server, f"optic-tab-{optic_serial or 'blank'}", optic_serial
        )
        installs = [
            form
            for form in module_tab_forms(content).forms
            if "install-module" in form["action"] and form["fields"].get("ent_index") == str(optic)
        ]
        (row,) = re.findall(rf'<tr[^>]*data-ent-index="{optic}".*?</tr>', content, flags=re.S)
        (checkbox,) = re.findall(rf'<input type="checkbox" name="select" value="{optic}"[^>]*>', row)
        assert len(installs) == int(install_offered)
        assert ("data-serial-fit-refusal" in row) is (not install_offered)
        assert (" disabled" in checkbox) is (not install_offered)

    @pytest.mark.parametrize(
        ("optic_serial", "install_offered"),
        [("AB-12", False), ("OPTIC12345", True)],
        ids=["short-serial", "identity-serial"],
    )
    def test_a_port_at_the_optic_ifindex_with_the_same_short_serial_text_is_no_optic(
        self, client, settings, recording_server, optic_serial, install_offered
    ):
        """The cage and the optic share the port ifIndex and report "AB-12"; equal short text names no part."""
        from netbox_librenms_plugin.tests.view_test_helpers import module_tab_forms

        content, optic = self._render_unlinked_optic_tab(
            client,
            settings,
            recording_server,
            f"optic-cage-{optic_serial}",
            optic_serial,
            entity={"entPhysicalModelName": "PORT-CAGE", "ifIndex": 9},
            port={"port_id": 42, "ifIndex": 9, "ifName": "Eth9"},
        )
        installs = [
            form
            for form in module_tab_forms(content).forms
            if "install-module" in form["action"] and form["fields"].get("ent_index") == str(optic)
        ]
        (cage,) = re.findall(r'<tr[^>]*data-ent-index="10".*?</tr>', content, flags=re.S)
        (row,) = re.findall(rf'<tr[^>]*data-ent-index="{optic}".*?</tr>', content, flags=re.S)
        assert "PORT-CAGE" in cage
        assert "SFP-10G-SR" in row
        assert len(installs) == int(install_offered)
        assert ("data-serial-fit-refusal" in row) is (not install_offered)

    @pytest.mark.parametrize(
        ("optic_serial", "replace_offered"),
        [("AB-12", False), ("OPTIC12345", True)],
        ids=["short-serial", "identity-serial"],
    )
    def test_the_modules_tab_offers_no_replace_of_another_type_by_an_unlinked_optic_with_a_short_serial(
        self, client, settings, recording_server, optic_serial, replace_offered
    ):
        """A Replace deletes the occupant of another type and installs the optic, so a short serial offers none."""
        from netbox_librenms_plugin.tests.view_test_helpers import module_tab_forms

        content, optic = self._render_unlinked_optic_tab(
            client,
            settings,
            recording_server,
            f"optic-replace-{optic_serial}",
            optic_serial,
            occupant_model="QSFP-OTHER",
        )
        replaces = [
            link
            for link in module_tab_forms(content).links
            if "module-mismatch-preview" in link.get("hx-get", "") and f"ent_index={optic}" in link["hx-get"]
        ]
        (row,) = re.findall(rf'<tr[^>]*data-ent-index="{optic}".*?</tr>', content, flags=re.S)
        assert "Type Mismatch" in row
        assert len(replaces) == int(replace_offered)
        assert ("data-serial-fit-refusal" in row) is (not replace_offered)

    @pytest.mark.parametrize(
        ("optic_serial", "refused"), [("AB-12", True), ("OPTIC12345", False)], ids=["short-serial", "identity-serial"]
    )
    def test_an_unlinked_optic_with_a_short_serial_adopts_no_interface_into_the_occupant(
        self, client, settings, recording_server, optic_serial, refused
    ):
        """The occupant has the optic's type, but nothing links the optic to it, so Update Interface is withheld.

        A short serial gets a grant signed for the rendered snapshot and policy, so the writer refuses it on its own.
        """
        from dcim.models import Device, Interface, Module
        from django.contrib.messages import get_messages
        from django.urls import reverse

        from netbox_librenms_plugin.module_grants import (
            ACTION_INSTALL_SELECTED,
            ACTION_UPDATE_INTERFACE,
            installed_module_target,
            read_module_grant,
            sign_module_grant,
        )
        from netbox_librenms_plugin.tests.view_test_helpers import module_tab_forms, rendered_module_form
        from netbox_librenms_plugin.views.base.modules_view import UNLINKED_OPTIC_REFUSAL

        name = f"optic-adopt-{optic_serial}"
        content, optic = self._render_unlinked_optic_tab(
            client,
            settings,
            recording_server,
            name,
            optic_serial,
            occupant_model="SFP-10G-SR",
            # The occupant is the optic's own module, so only the missing link refuses the adoption.
            occupant_serial=optic_serial,
            prepare=self._adoptable_interface,
        )
        device = Device.objects.get(name=name)
        occupant = Module.objects.get(device=device)
        forms = [form for form in module_tab_forms(content).forms if "update-module-interface" in form["action"]]
        assert len(forms) == int(not refused)
        if refused:
            _action, selected = rendered_module_form(content, "install-selected")
            rendered = read_module_grant(
                selected["inventory_binding"],
                action=ACTION_INSTALL_SELECTED,
                page_device_id=device.pk,
                server_key="optic-tab",
            )
            action = reverse("plugins:netbox_librenms_plugin:update_module_interface", kwargs={"pk": device.pk})
            fields = {
                "server_key": "optic-tab",
                "selected_device_id": str(device.pk),
                "module_id": str(occupant.pk),
                "ent_index": str(optic),
                "inventory_binding": sign_module_grant(
                    page_device_id=device.pk,
                    device_id=device.pk,
                    server_key="optic-tab",
                    action=ACTION_UPDATE_INTERFACE,
                    ent_index=optic,
                    action_target=installed_module_target(occupant.pk, occupant.module_bay_id),
                    inventory_digest=rendered.inventory_digest,
                    policy_fingerprint=rendered.policy_fingerprint,
                    render_mode=rendered.render_mode,
                ),
            }
        else:
            ((action, fields),) = [(form["action"], dict(form["fields"])) for form in forms]

        response = client.post(action, fields)

        assert Interface.objects.get(device=device, name="xcvr").module_id == (None if refused else occupant.pk)
        texts = [str(message.message) for message in get_messages(response.wsgi_request)]
        assert (UNLINKED_OPTIC_REFUSAL in texts) is refused, texts

    @pytest.mark.parametrize(
        ("optic_serial", "offered"), [("AB-12", False), ("OPTIC12345", True)], ids=["short-serial", "identity-serial"]
    )
    def test_an_unlinked_optic_with_a_short_serial_offers_no_interface_type_review_of_the_occupant(
        self, client, settings, recording_server, optic_serial, offered
    ):
        """Apply Selected Types writes the occupant's interfaces, and nothing links the optic to it; the badge stays."""
        content, optic = self._render_unlinked_optic_tab(
            client,
            settings,
            recording_server,
            f"optic-review-{optic_serial}",
            optic_serial,
            occupant_model="SFP-10G-SR",
            prepare=self._mismatched_interface,
        )
        (row,) = re.findall(rf'<tr[^>]*data-ent-index="{optic}".*?</tr>', content, flags=re.S)
        (status,) = re.findall(r'<td data-col="status">.*?</td>', row, flags=re.S)

        assert "mdi-swap-vertical" in status
        assert ('data-action="review-interface-types"' in row) is offered

    @pytest.mark.parametrize(
        ("optic_serial", "offered"), [("AB-12", False), ("OPTIC12345", True)], ids=["short-serial", "identity-serial"]
    )
    def test_an_unlinked_optic_with_a_short_serial_offers_no_carrier_install(
        self, client, settings, recording_server, optic_serial, offered
    ):
        """A carrier rule matches the optic's class and name, but the optic can be another row's part."""
        from dcim.models import Device, Module

        from netbox_librenms_plugin.models import CarrierAutoInstallRule
        from netbox_librenms_plugin.tests.conftest import make_module_type_with_bays
        from netbox_librenms_plugin.tests.view_test_helpers import module_tab_forms

        CarrierAutoInstallRule.objects.create(
            librenms_child_class="port",
            librenms_child_name_pattern=r"Transceiver \d+",
            netbox_bay_name_pattern="Carrier Bay",
            carrier_module_type=make_module_type_with_bays("OPTIC-CARRIER"),
        )
        name = f"optic-carrier-{optic_serial}"
        content, optic = self._render_unlinked_optic_tab(
            client, settings, recording_server, name, optic_serial, bay="Carrier Bay"
        )
        (row,) = re.findall(rf'<tr[^>]*data-ent-index="{optic}".*?</tr>', content, flags=re.S)
        # A carrier install form posts to install-module without an inventory row.
        carriers = [
            form
            for form in module_tab_forms(row).forms
            if "/install-module/" in form["action"] and "ent_index" not in form["fields"]
        ]

        assert "No Bay" in row
        assert len(carriers) == int(offered)
        for form in carriers:
            client.post(form["action"], form["fields"])
        installed = Module.objects.filter(device=Device.objects.get(name=name), module_type__model="OPTIC-CARRIER")
        assert installed.exists() is offered

    @pytest.mark.parametrize("netbox_change", ["type-added", "occupant-removed"])
    @pytest.mark.parametrize(
        ("optic_serial", "refused"), [("AB-12", True), ("OPTIC12345", False)], ids=["short-serial", "identity-serial"]
    )
    def test_install_selected_installs_no_unlinked_optic_with_a_short_serial_after_a_netbox_change(
        self, client, settings, recording_server, netbox_change, optic_serial, refused
    ):
        """A ModuleType added or an occupant removed after the render must not let the optic install."""
        from dcim.models import Device, Module
        from django.contrib.messages import get_messages

        from netbox_librenms_plugin.tests.conftest import make_module_type_with_bays
        from netbox_librenms_plugin.tests.view_test_helpers import rendered_module_form

        name = f"optic-stale-{netbox_change}-{optic_serial}"
        content, optic = self._render_unlinked_optic_tab(
            client,
            settings,
            recording_server,
            name,
            optic_serial,
            # Only the optic's own module leaves the occupied row selectable.
            occupant_model="SFP-10G-SR" if netbox_change == "occupant-removed" else None,
            occupant_serial=optic_serial,
            optic_type=netbox_change != "type-added",
        )
        device = Device.objects.get(name=name)
        if netbox_change == "type-added":
            make_module_type_with_bays("SFP-10G-SR")
        else:
            Module.objects.get(device=device, module_type__model="SFP-10G-SR").delete()
        action, fields = rendered_module_form(content, "install-selected")
        (checkbox,) = re.findall(rf'<input type="checkbox" name="select" value="{optic}"[^>]*>', content)

        response = client.post(action, {**fields, "select": [str(optic)]})

        installed = Module.objects.filter(device=device, module_type__model="SFP-10G-SR")
        assert installed.exists() is (not refused)
        assert (" disabled" in checkbox) is refused
        texts = [str(message.message) for message in get_messages(response.wsgi_request)]
        assert any(text.startswith("Nothing was installed") for text in texts) is refused, texts

    def test_a_replay_of_the_anonymized_recording_merges_the_optic_as_the_live_data_does(
        self, settings, librenms_server
    ):
        """Anonymization keeps a serial without an identity reported, so the port stays apart from the optic."""
        from netbox_librenms_plugin.data_shapes.anonymize import anonymize_recording
        from netbox_librenms_plugin.serial_identity import SerialRules, display, is_identity

        live = {
            "device_id": 110,
            "responses": {
                "GET /api/v0/inventory/110/all": {
                    "status": "ok",
                    "inventory": [
                        {
                            "entPhysicalIndex": 10,
                            "entPhysicalName": "Port 9",
                            "entPhysicalClass": "port",
                            "entPhysicalSerialNum": "AB-12",
                            "ifIndex": 50,
                        }
                    ],
                },
                "GET /api/v0/devices/110/transceivers": {
                    "status": "ok",
                    "transceivers": [
                        {"entity_physical_index": 77, "model": "SFP-10G-SR", "serial": "OPTIC123", "port_id": 9}
                    ],
                },
                "GET /api/v0/devices/110/ports": {
                    "status": "ok",
                    "ports": [{"port_id": 9, "ifName": "Eth9", "ifIndex": 50}],
                },
            },
        }

        def merged(recording):
            device_id = recording["device_id"]
            librenms_server.load_recording(recording)
            view = _real_api_view(settings, librenms_server, librenms_id=device_id)
            inventory = recording["responses"][f"GET /api/v0/inventory/{device_id}/all"]["inventory"]
            serial_context = SerialRules.load().context(None)
            result, error = view._merge_transceiver_data(deepcopy(inventory), serial_context=serial_context)
            assert error is None
            return [
                (
                    item["entPhysicalIndex"],
                    bool(display(item.get("entPhysicalSerialNum"))),
                    is_identity(item.get("entPhysicalSerialNum"), serial_context),
                    "_librenms_port_id" in item,
                )
                for item in result
            ]

        assert merged(live) == [(10, True, False, False), (77, True, True, True)]
        assert merged(anonymize_recording(live, salt="replay")) == merged(live)

    def test_enrich_inventory_port_identity_backfills_port_rows_from_ports_api(self, settings, librenms_server):
        view = _real_api_view(settings, librenms_server, librenms_id=102)
        librenms_server.register(
            "/api/v0/devices/102/ports",
            {
                "status": "ok",
                "ports": [
                    {
                        "port_id": 56284,
                        "ifName": "TenGigabitEthernet1/1/1",
                        "ifDescr": "Te1/1/1",
                    }
                ],
            },
            method="GET",
        )

        inventory = [
            {
                "entPhysicalClass": "port",
                "entPhysicalName": "Te1/1/1",
                "entPhysicalDescr": "TenGigabitEthernet1/1/1",
            }
        ]

        view._enrich_inventory_port_identity(inventory)

        assert inventory[0]["_librenms_port_id"] == 56284
        assert inventory[0]["_librenms_ifname"] == "TenGigabitEthernet1/1/1"
        assert inventory[0]["_librenms_ifdescr"] == "Te1/1/1"
        port_requests = [request for request in librenms_server.requests if request["path"].endswith("/ports")]
        assert len(port_requests) == 1
        assert "with" not in port_requests[0]["query"]

    def test_enrich_inventory_port_identity_skips_ambiguous_labels(self, settings, librenms_server):
        view = _real_api_view(settings, librenms_server, librenms_id=103)
        librenms_server.register(
            "/api/v0/devices/103/ports",
            {
                "status": "ok",
                "ports": [
                    {"port_id": 10, "ifName": "Te1/1/1", "ifDescr": "Uplink A"},
                    {"port_id": 11, "ifName": "Te1/1/1", "ifDescr": "Uplink B"},
                ],
            },
            method="GET",
        )

        inventory = [{"entPhysicalClass": "port", "entPhysicalName": "Te1/1/1"}]

        view._enrich_inventory_port_identity(inventory)

        assert "_librenms_port_id" not in inventory[0]

    def test_build_port_name_map_uses_provided_ports_payload_without_api_fetch(self, settings, librenms_server):
        view = _real_api_view(settings, librenms_server, librenms_id=104)
        port_requests = _count_port_requests(librenms_server, 104)

        port_map = view._build_port_name_map(
            [{"port_id": 42}],
            ports_data={
                "ports": [
                    {
                        "port_id": 42,
                        "ifName": "Te1/0/1",
                        "ifDescr": "TenGigabitEthernet1/0/1",
                    }
                ]
            },
        )

        assert port_map[42]["ifName"] == "Te1/0/1"
        assert port_map[42]["ifDescr"] == "TenGigabitEthernet1/0/1"
        assert port_requests == []

    def test_enrich_inventory_port_identity_uses_provided_ports_payload_without_api_fetch(
        self, settings, librenms_server
    ):
        view = _real_api_view(settings, librenms_server, librenms_id=105)
        port_requests = _count_port_requests(librenms_server, 105)

        inventory = [{"entPhysicalClass": "port", "entPhysicalName": "Te1/1/1"}]
        view._enrich_inventory_port_identity(
            inventory,
            ports_data={
                "ports": [
                    {
                        "port_id": 56284,
                        "ifName": "TenGigabitEthernet1/1/1",
                        "ifDescr": "Te1/1/1",
                    }
                ]
            },
        )

        assert inventory[0]["_librenms_port_id"] == 56284
        assert inventory[0]["_librenms_ifname"] == "TenGigabitEthernet1/1/1"
        assert inventory[0]["_librenms_ifdescr"] == "Te1/1/1"
        assert port_requests == []


def _two_server_keys(settings, server, prefix):
    """Configure two real servers on the stub and return their keys."""
    config = {"librenms_url": server.url, "api_token": "test-token", "verify_ssl": False}
    primary, secondary = f"{prefix}-primary", f"{prefix}-secondary"
    configure_servers(settings, {primary: dict(config), secondary: dict(config)})
    return primary, secondary


def _refresh_module_rows(device, server_key):
    """POST a Modules refresh through the real view and return the rendered table rows."""
    from django.test.signals import template_rendered

    from netbox_librenms_plugin.tests.view_test_helpers import make_request, post
    from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

    view = DeviceModuleTableView()
    tables = []

    def capture(sender, template, context, **kwargs):
        if template.name == view.partial_template_name:
            tables.append(context["module_sync"]["table"])

    template_rendered.connect(capture)
    try:
        response = post(view, make_request("post", {"server_key": server_key}), pk=device.pk)
    finally:
        template_rendered.disconnect(capture)
    assert response.status_code == 200
    (table,) = tables
    return list(table.data)


def _mapped_device(name, server_key, librenms_id=777):
    """Create a real device carrying a real LibreNMS mapping under *server_key*."""
    from netbox_librenms_plugin.tests.conftest import make_device
    from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping

    device = make_device(name)
    seed_mapping(device, server_key, own=librenms_id)
    return device


def _seed_snapshot(view, device, server_key, *, inventory=None, librenms_id=777, oob_librenms_id=None):
    """Store a real inventory snapshot in the real cache and return its key and payload."""
    from django.core.cache import cache

    from netbox_librenms_plugin.tests.view_test_helpers import trusted_module_inventory_payload

    payload = trusted_module_inventory_payload(
        device,
        [{"entPhysicalIndex": 12}] if inventory is None else inventory,
        server_key=server_key,
        librenms_id=librenms_id,
    )
    payload["oob_librenms_id"] = oob_librenms_id
    cache_key = view.get_cache_key(device, "inventory", server_key=server_key)
    cache.set(cache_key, payload)
    return cache_key, payload


@pytest.mark.django_db
class TestPostInventoryRefresh:
    """Inventory refreshes must persist only complete snapshots for the active server."""

    @pytest.fixture
    def server_keys(self, settings, librenms_server):
        return _two_server_keys(settings, librenms_server, "inventory")

    @staticmethod
    def _register_successful_refresh(librenms_server, inventory=None, transceivers=None, ports=None):
        librenms_server.register(
            "/api/v0/inventory/777/all",
            {"status": "ok", "inventory": inventory if inventory is not None else []},
            method="GET",
        )
        librenms_server.register(
            "/api/v0/devices/777/transceivers",
            {"status": "ok", "transceivers": transceivers if transceivers is not None else []},
            method="GET",
        )
        librenms_server.register(
            "/api/v0/devices/777/ports",
            {"status": "ok", "ports": ports if ports is not None else []},
            method="GET",
        )

    def test_post_saves_no_discovered_id_on_a_master_outside_the_chassis(self, librenms_server, server_keys):
        """The chassis names an outside master with a primary IP; ID discovery must not write that device."""
        from dcim.models import Device, VirtualChassis

        from netbox_librenms_plugin.tests.conftest import make_device, make_interface, make_ip, make_virtual_chassis
        from netbox_librenms_plugin.tests.mapping_fixtures import stored_mapping_for_test
        from netbox_librenms_plugin.tests.view_test_helpers import make_request, post
        from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

        server_key, _ = server_keys
        page = make_device("module-outside-master-page")
        member = make_device("module-outside-master-member")
        chassis = make_virtual_chassis("module-outside-master-vc", page, member)
        outside = make_device("module-outside-master")
        address = make_ip("198.18.52.9/24", assigned_object=make_interface(outside, "eth0"))
        Device.objects.filter(pk=outside.pk).update(primary_ip4=address)
        VirtualChassis.objects.filter(pk=chassis.pk).update(master=outside)
        librenms_server.register(
            "/api/v0/devices/198.18.52.9", {"status": "ok", "devices": [{"device_id": 777}]}, method="GET"
        )
        self._register_successful_refresh(librenms_server)

        response = post(DeviceModuleTableView(), make_request("post", {"server_key": server_key}), pk=page.pk)

        assert response.status_code == 200
        assert stored_mapping_for_test(Device.objects.get(pk=outside.pk)) is None

    @pytest.mark.parametrize("entity_index", [300, 7], ids=["entity-index", "port-ifindex"])
    def test_post_compares_optic_serials_with_the_device_manufacturer_rules(
        self, librenms_server, server_keys, entity_index
    ):
        from django.core.cache import cache

        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.tests.view_test_helpers import make_request, post
        from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

        server_key, _ = server_keys
        device = _mapped_device("normalized-optic", server_key)
        NormalizationRule.objects.create(
            scope="serial",
            manufacturer=device.device_type.manufacturer,
            match_pattern=r"^TAG (.+)$",
            replacement=r"\1",
        )
        inventory = [
            {
                "entPhysicalIndex": 300,
                "ifIndex": 7,
                "entPhysicalClass": "port",
                "entPhysicalName": "Unlabelled optic",
                "entPhysicalModelName": "",
                "entPhysicalSerialNum": "TAG OPTIC-7",
                "entPhysicalContainedIn": 0,
            }
        ]
        self._register_successful_refresh(
            librenms_server,
            inventory=inventory,
            transceivers=[
                {
                    "entity_physical_index": entity_index,
                    "port_id": 42,
                    "model": "SFP-10G-LR",
                    "serial": "OPTIC-7",
                    "type": "SFP+",
                }
            ],
            ports=[{"port_id": 42, "ifIndex": 7, "ifName": "xe-0/0/0", "ifDescr": "uplink"}],
        )
        view = DeviceModuleTableView()

        response = post(view, make_request("post", {"server_key": server_key}), pk=device.pk)

        assert response.status_code == 200
        snapshot = cache.get(view.get_cache_key(device, "inventory", server_key=server_key))
        optic = next(item for item in snapshot["inventory"] if item["entPhysicalIndex"] == 300)
        assert optic.get("_librenms_port_id") == 42
        assert optic["entPhysicalModelName"] == "SFP-10G-LR"
        assert optic["entPhysicalSerialNum"] == "TAG OPTIC-7"

    def test_an_entity_with_a_bool_serial_takes_no_optic_data(self, librenms_server, server_keys):
        """Junos names the port ifIndex as the optic index; a control card there with a JSON false serial is no optic."""
        server_key, _ = server_keys
        device = _mapped_device("bool-serial-card", server_key)
        card = {
            "entPhysicalIndex": 50,
            "entPhysicalClass": "module",
            "entPhysicalName": "Routing Engine 0",
            "entPhysicalModelName": "RE-S-1800X4",
            "entPhysicalSerialNum": False,
            "entPhysicalContainedIn": 0,
        }
        # A port entity that reports no serial at all still takes the optic data.
        port = {"entPhysicalIndex": 60, "entPhysicalClass": "port", "entPhysicalName": "xe-0/0/1"}
        self._register_successful_refresh(
            librenms_server,
            inventory=[card, port],
            transceivers=[
                {"entity_physical_index": index, "port_id": port_id, "model": "SFP-10G-SR", "serial": f"OPTIC-{index}"}
                for index, port_id in ((50, 42), (60, 43))
            ],
            ports=[
                {"port_id": 42, "ifIndex": 50, "ifName": "xe-0/0/0"},
                {"port_id": 43, "ifIndex": 60, "ifName": "xe-0/0/1"},
            ],
        )

        rows = {row["ent_physical_index"]: row for row in _refresh_module_rows(device, server_key)}

        assert (rows[50]["model"], rows[50]["serial"], rows[50]["librenms_port_id"]) == ("RE-S-1800X4", "-", None)
        assert (rows[60]["serial"], rows[60]["librenms_port_id"]) == ("OPTIC-60", 43)

    def test_the_optic_entity_at_its_index_takes_the_optic_data_when_its_child_port_names_the_port(
        self, librenms_server, server_keys
    ):
        """A module entity at the transceiver index with its port below it (IOS XE) takes the optic serial and port."""
        server_key, _ = server_keys
        device = _mapped_device("optic-with-child-port", server_key)
        optic = {
            "entPhysicalIndex": 50,
            "entPhysicalClass": "module",
            "entPhysicalName": "subslot 0/0 transceiver 4",
            "entPhysicalModelName": "SFP-10G-SR",
            "entPhysicalContainedIn": 0,
        }
        port = {
            "entPhysicalIndex": 51,
            "entPhysicalClass": "port",
            "entPhysicalName": "Te0/0/4",
            "ifIndex": 5,
            "entPhysicalContainedIn": 50,
        }
        self._register_successful_refresh(
            librenms_server,
            inventory=[optic, port],
            transceivers=[{"entity_physical_index": 50, "port_id": 42, "model": "SFP-10G-SR", "serial": "OPTIC-50"}],
            ports=[{"port_id": 42, "ifIndex": 5, "ifName": "Te0/0/4"}],
        )

        rows = {row["ent_physical_index"]: row for row in _refresh_module_rows(device, server_key)}

        assert (rows[50]["serial"], rows[50]["librenms_port_id"]) == ("OPTIC-50", 42)
        assert rows.get(51, {}).get("serial") in (None, "-")

    def test_an_optic_keeps_its_own_row_when_the_port_entity_has_a_bool_serial(self, librenms_server, server_keys):
        """A port entity that the port ifIndex names but that has a JSON false serial leaves the optic its own row."""
        server_key, _ = server_keys
        device = _mapped_device("bool-serial-port", server_key)
        port = {
            "entPhysicalIndex": 77,
            "entPhysicalClass": "port",
            "entPhysicalName": "xe-0/0/0",
            "entPhysicalSerialNum": False,
            "ifIndex": 50,
        }
        self._register_successful_refresh(
            librenms_server,
            inventory=[port],
            transceivers=[{"entity_physical_index": 90, "port_id": 42, "model": "SFP-10G-SR", "serial": "OPTIC-90"}],
            ports=[{"port_id": 42, "ifIndex": 50, "ifName": "xe-0/0/0"}],
        )

        rows = _refresh_module_rows(device, server_key)

        assert [
            (row["ent_physical_index"], row["librenms_port_id"]) for row in rows if row["serial"] == "OPTIC-90"
        ] == [(90, 42)]

    def test_post_deduplicates_optics_with_the_device_manufacturer_serial_rules(self, librenms_server, server_keys):
        import sys

        from django.core.cache import cache

        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.serial_identity import SerialGroups
        from netbox_librenms_plugin.tests.view_test_helpers import make_request, post
        from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

        server_key, _ = server_keys
        device = _mapped_device("deduplicated-optic", server_key)
        NormalizationRule.objects.create(
            scope="serial",
            manufacturer=device.device_type.manufacturer,
            match_pattern=r"^TAG (.+)$",
            replacement=r"\1",
        )
        entity_indexes = range(300, 332)
        port_ids = range(42, 46)
        inventory = [
            {
                "entPhysicalIndex": index,
                "entPhysicalClass": "port",
                "entPhysicalName": f"Existing optic {index}",
                "entPhysicalModelName": "SFP-10G-LR",
                "entPhysicalSerialNum": "TAG OPTIC-7",
                "entPhysicalContainedIn": 0,
            }
            for index in entity_indexes
        ]
        self._register_successful_refresh(
            librenms_server,
            inventory=inventory,
            transceivers=[
                {
                    "entity_physical_index": 400 + port_id,
                    "port_id": port_id,
                    "model": "SFP-10G-LR",
                    "serial": "OPTIC-7",
                    "type": "SFP+",
                }
                for port_id in port_ids
            ],
            ports=[{"port_id": port_id, "ifName": f"xe-0/0/{port_id}", "ifIndex": port_id} for port_id in port_ids],
        )
        view = DeviceModuleTableView()
        find_code = SerialGroups.find.__code__
        find_calls = 0

        def profile(frame, event, _arg):
            nonlocal find_calls
            if event == "call" and frame.f_code is find_code:
                find_calls += 1

        request = make_request("post", {"server_key": server_key})
        previous_profiler = sys.getprofile()
        sys.setprofile(profile)
        try:
            response = post(view, request, pk=device.pk)
        finally:
            sys.setprofile(previous_profiler)

        assert response.status_code == 200
        snapshot = cache.get(view.get_cache_key(device, "inventory", server_key=server_key))
        assert [item["entPhysicalIndex"] for item in snapshot["inventory"]] == list(entity_indexes)
        assert find_calls == 0
        supplemented = {"_transceiver_api_match", "_librenms_port_id", "_librenms_ifname", "_librenms_ifdescr"}
        assert [sorted(supplemented & item.keys()) for item in snapshot["inventory"]] == [[]] * len(entity_indexes)

    @pytest.mark.parametrize("existing_entity", [False, True], ids=["synthetic", "existing-entity"])
    def test_post_keeps_both_optics_when_the_serial_rules_remove_their_identities(
        self, librenms_server, server_keys, existing_entity
    ):
        from django.core.cache import cache

        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.tests.view_test_helpers import make_request, post
        from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

        server_key, _ = server_keys
        device = _mapped_device("unknown-optic-serials", server_key)
        NormalizationRule.objects.create(
            scope="serial",
            manufacturer=device.device_type.manufacturer,
            match_pattern=r"^TAG (.+)$",
            replacement=r"\1",
        )
        inventory = (
            [
                {
                    "entPhysicalIndex": 400,
                    "entPhysicalClass": "port",
                    "entPhysicalName": "Existing optic",
                    "entPhysicalModelName": "",
                    "entPhysicalSerialNum": "",
                    "entPhysicalContainedIn": 0,
                }
            ]
            if existing_entity
            else []
        )
        self._register_successful_refresh(
            librenms_server,
            inventory=inventory,
            transceivers=[
                {
                    "entity_physical_index": 400,
                    "port_id": 42,
                    "model": "SFP-10G-LR",
                    "serial": "TAG unknown",
                    "type": "SFP+",
                },
                {
                    "entity_physical_index": 401,
                    "port_id": 43,
                    "model": "SFP-10G-LR",
                    "serial": "TAG n/a",
                    "type": "SFP+",
                },
            ],
            ports=[{"port_id": 42, "ifName": "xe-0/0/0"}, {"port_id": 43, "ifName": "xe-0/0/1"}],
        )
        view = DeviceModuleTableView()

        response = post(view, make_request("post", {"server_key": server_key}), pk=device.pk)

        assert response.status_code == 200
        snapshot = cache.get(view.get_cache_key(device, "inventory", server_key=server_key))
        assert [item["entPhysicalIndex"] for item in snapshot["inventory"]] == [400, 401]

    def test_post_fetches_ports_once_and_reuses_payload(self, librenms_server, server_keys):
        from django.core.cache import cache

        from netbox_librenms_plugin.tests.view_test_helpers import make_request, message_texts, post
        from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

        server_key, _ = server_keys
        device = _mapped_device("module-refresh-port-reuse", server_key)
        inventory = [
            {
                "entPhysicalIndex": 1,
                "entPhysicalName": "Gi0/1",
                "entPhysicalDescr": "Host port",
                "entPhysicalClass": "port",
                "entPhysicalModelName": "HOST-PORT",
                "entPhysicalSerialNum": "PORT-1",
                "entPhysicalContainedIn": 0,
            }
        ]
        transceivers = [
            {
                "entity_physical_index": 2,
                "model": "SFP-10G-SR",
                "serial": "TX-2",
                "type": "SFP",
                "port_id": 42,
            }
        ]
        port_requests = []

        def ports_route(**request_data):
            port_requests.append(request_data)
            return 200, {
                "status": "ok",
                "ports": [
                    {"port_id": 10, "ifName": "Gi0/1", "ifDescr": "Host port"},
                    {"port_id": 42, "ifName": "Gi0/2", "ifDescr": "Transceiver port"},
                ],
            }

        librenms_server.register(
            "/api/v0/inventory/777/all",
            {"status": "ok", "inventory": inventory},
            method="GET",
        )
        librenms_server.register(
            "/api/v0/devices/777/transceivers",
            {"status": "ok", "transceivers": transceivers},
            method="GET",
        )
        librenms_server.register("/api/v0/devices/777/ports", ports_route, method="GET")

        view = DeviceModuleTableView()
        request = make_request("post", {"server_key": server_key})
        response = post(view, request, pk=device.pk)

        assert response.status_code == 200
        assert len(port_requests) == 1
        assert "with" not in port_requests[0]["query"]
        cached = cache.get(view.get_cache_key(device, "inventory", server_key=server_key))
        main_item = next(item for item in cached["inventory"] if item["entPhysicalIndex"] == 1)
        transceiver_item = next(item for item in cached["inventory"] if item["entPhysicalIndex"] == 2)
        assert main_item["_librenms_port_id"] == 10
        assert transceiver_item["_librenms_port_id"] == 42
        assert transceiver_item["_librenms_ifname"] == "Gi0/2"
        assert message_texts(request, "success") == ["Inventory data refreshed successfully."]

    def test_post_links_junos_optics_to_their_own_ports(self, librenms_server, server_keys):
        """Junos reports a transceiver's ifIndex as its entity index; xe-0/0/3:2 has ifIndex 640, which is also the 0/5/0 optic's entity index."""
        from django.core.cache import cache

        from netbox_librenms_plugin.data_shapes.recordings_store import load_recording
        from netbox_librenms_plugin.tests.view_test_helpers import make_request, post
        from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

        recording = load_recording("junos-subinterfaces")
        librenms_id = recording["device_id"]
        responses = recording["responses"]
        librenms_server.load_recording(recording)
        server_key, _ = server_keys
        device = _mapped_device("module-refresh-junos-optics", server_key, librenms_id=librenms_id)
        port_by_ifindex = {
            port["ifIndex"]: port for port in responses[f"GET /api/v0/devices/{librenms_id}/ports"]["ports"]
        }
        entities = responses[f"GET /api/v0/inventory/{librenms_id}/all"]["inventory"]
        optics = [entity for entity in entities if entity["entPhysicalIndex"] in (640, 642)]
        assert [(entity["ifIndex"], port_by_ifindex[entity["entPhysicalIndex"]]["ifName"]) for entity in optics] == [
            (600, "xe-0/0/3:2"),
            (591, "xe-0/0/3:3"),
        ]

        view = DeviceModuleTableView()
        response = post(view, make_request("post", {"server_key": server_key}), pk=device.pk)

        assert response.status_code == 200
        inventory = cache.get(view.get_cache_key(device, "inventory", server_key=server_key))["inventory"]
        indexes = [item["entPhysicalIndex"] for item in inventory]
        assert len(indexes) == len(set(indexes))
        by_index = {item["entPhysicalIndex"]: item for item in inventory}
        for entity in optics:
            port = port_by_ifindex[entity["ifIndex"]]
            item = by_index[entity["entPhysicalIndex"]]
            assert item["entPhysicalName"] == entity["entPhysicalName"]
            assert (item["_librenms_port_id"], item["_librenms_ifname"]) == (port["port_id"], port["ifName"])

    @pytest.mark.parametrize(
        "recording_name",
        ["arcos-lag-transceivers", "iosxe-subinterfaces", "junos-subinterfaces", "nokia-timos-transceivers"],
    )
    def test_post_keeps_every_recorded_optic(self, librenms_server, server_keys, recording_name):
        """Every recorded transceiver serial reaches the cached inventory, bound to its own port when it is unique."""
        from collections import Counter

        from django.core.cache import cache

        from netbox_librenms_plugin.data_shapes.recordings_store import load_recording
        from netbox_librenms_plugin.tests.view_test_helpers import make_request, post
        from netbox_librenms_plugin.views.base.modules_view import _clean_librenms_value
        from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

        recording = load_recording(recording_name)
        librenms_id = recording["device_id"]
        librenms_server.load_recording(recording)
        server_key, _ = server_keys
        device = _mapped_device(f"module-refresh-{recording_name}", server_key, librenms_id=librenms_id)
        transceivers = recording["responses"][f"GET /api/v0/devices/{librenms_id}/transceivers"]["transceivers"]
        serials = Counter(_clean_librenms_value(transceiver.get("serial")) for transceiver in transceivers)

        view = DeviceModuleTableView()
        response = post(view, make_request("post", {"server_key": server_key}), pk=device.pk)

        assert response.status_code == 200
        inventory = cache.get(view.get_cache_key(device, "inventory", server_key=server_key))["inventory"]
        bound = {
            (_clean_librenms_value(item.get("entPhysicalSerialNum")), item.get("_librenms_port_id"))
            for item in inventory
        }
        cached_serials = {serial for serial, _port_id in bound}
        assert set(serials) - {""} <= cached_serials
        unique = [
            transceiver
            for transceiver in transceivers
            if serials[_clean_librenms_value(transceiver.get("serial"))] == 1
        ]
        assert unique
        for transceiver in unique:
            assert (_clean_librenms_value(transceiver["serial"]), transceiver["port_id"]) in bound

    def test_post_treats_non_list_inventory_as_fetch_failure(self, librenms_server, server_keys):
        """get_device_inventory is an external boundary. A non-list inventory body is a fetch failure."""
        from django.core.cache import cache

        from netbox_librenms_plugin.tests.view_test_helpers import make_request, message_texts, post
        from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

        server_key, _ = server_keys
        device = _mapped_device("module-refresh-non-list-inventory", server_key)
        view = DeviceModuleTableView()
        cache_key, _ = _seed_snapshot(view, device, server_key)
        port_requests = _count_port_requests(librenms_server, 777)
        librenms_server.register(
            "/api/v0/inventory/777/all",
            {"status": "ok", "inventory": {"error": "weird shape"}},
            method="GET",
        )

        request = make_request("post", {"server_key": server_key})
        response = post(view, request, pk=device.pk)

        assert response.status_code == 200
        assert message_texts(request, "error") == [
            "Failed to fetch inventory from LibreNMS; see server logs for details."
        ]
        assert cache.get(cache_key) is None
        assert port_requests == []

    def test_post_stale_server_key_resolves_migrated_context_with_session_key(self, server_keys):
        """When the POSTed server_key is stale, resolve migrated context under the active session key. Using the stale key would miss the marker and re-enable a donor's sync controls."""
        from django.test.signals import template_rendered

        from netbox_librenms_plugin.librenms_api import LibreNMSAPI
        from netbox_librenms_plugin.tests.conftest import make_device
        from netbox_librenms_plugin.tests.view_test_helpers import make_request, message_texts, post
        from netbox_librenms_plugin.server_mappings import mark_migrated
        from netbox_librenms_plugin.tests.mapping_fixtures import apply_mapping_change
        from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

        active_key, _ = server_keys
        donor = make_device("module-refresh-stale-server-donor")
        winner = make_device("module-refresh-stale-server-winner")
        apply_mapping_change(donor, mark_migrated(donor, winner.pk, active_key))
        donor.save(update_fields=["custom_field_data"])
        view = DeviceModuleTableView()
        view._librenms_api = LibreNMSAPI(server_key=active_key)
        request = make_request("post", {"server_key": "retired-inventory-server"})

        rendered_contexts = []

        def capture_context(sender, template, context, **kwargs):
            if template.name == view.partial_template_name:
                rendered_contexts.append(context.flatten())

        template_rendered.connect(capture_context)
        try:
            response = post(view, request, pk=donor.pk)
        finally:
            template_rendered.disconnect(capture_context)

        assert response.status_code == 200
        assert view.active_server_key == active_key
        assert message_texts(request, "error") == ["Selected LibreNMS server is no longer configured."]
        assert len(rendered_contexts) == 1
        assert rendered_contexts[0]["migrated_to_marker"].server_key == active_key
        assert rendered_contexts[0]["migrated_to_marker"].device_id == winner.pk
        assert rendered_contexts[0]["migrated_to_winner"] == winner

    def test_post_treats_non_dict_inventory_entry_as_fetch_failure(self, librenms_server, server_keys):
        """A list payload that carries non-dict entries, such as None, is a fetch failure."""
        from django.core.cache import cache

        from netbox_librenms_plugin.tests.view_test_helpers import make_request, message_texts, post
        from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

        server_key, _ = server_keys
        device = _mapped_device("module-refresh-non-dict-inventory", server_key)
        view = DeviceModuleTableView()
        cache_key, _ = _seed_snapshot(view, device, server_key)
        port_requests = _count_port_requests(librenms_server, 777)
        librenms_server.register(
            "/api/v0/inventory/777/all",
            {"status": "ok", "inventory": [{"entPhysicalIndex": 1}, None]},
            method="GET",
        )

        request = make_request("post", {"server_key": server_key})
        response = post(view, request, pk=device.pk)

        assert response.status_code == 200
        assert message_texts(request, "error") == [
            "Failed to fetch inventory from LibreNMS; see server logs for details."
        ]
        assert cache.get(cache_key) is None
        assert port_requests == []

    def test_get_context_data_rejects_malformed_cached_inventory(self, server_keys):
        """post() now fails closed on malformed inventory before caching, but a stale pre-fix cache entry like {"inventory": [None]} can still be read."""
        from django.core.cache import cache

        from netbox_librenms_plugin.serial_identity import SerialRules
        from netbox_librenms_plugin.sync_cache import module_inventory_cache_payload
        from netbox_librenms_plugin.tests.view_test_helpers import bind_and_call, make_request
        from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

        server_key, _ = server_keys
        device = _mapped_device("module-cache-malformed-inventory", server_key, librenms_id=1)
        view = DeviceModuleTableView()
        cache_key = view.get_cache_key(device, "inventory", server_key=server_key)
        # Keep both identity fingerprints valid. This makes the malformed inventory guard the
        # only reason the snapshot is rejected.
        cache.set(
            cache_key,
            module_inventory_cache_payload([None], 1, None, serial_context=SerialRules.load().for_device(device)),
        )
        request = make_request("get", {"server_key": server_key})

        result = bind_and_call(view, request, "get_context_data", obj=device)

        assert result["table"] is None
        assert result["object"].pk == device.pk
        assert result["server_key"] == server_key

    def test_get_context_data_keys_cache_on_resolved_scoped_server(self, server_keys):
        """The cache read keys on the scoped server returned by the resolver, not the previously bound API server."""
        from django.core.cache import cache

        from netbox_librenms_plugin.librenms_api import LibreNMSAPI
        from netbox_librenms_plugin.tests.view_test_helpers import (
            bind_and_call,
            make_request,
            trusted_module_inventory_payload,
        )
        from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

        bound_key, scoped_key = server_keys
        device = _mapped_device("module-cache-scoped-server", scoped_key, librenms_id=1)
        view = DeviceModuleTableView()
        view._librenms_api = LibreNMSAPI(server_key=bound_key)
        payload = trusted_module_inventory_payload(device, [], server_key=scoped_key, librenms_id=1)
        scoped_cache_key = view.get_cache_key(device, "inventory", server_key=scoped_key)
        cache.set(scoped_cache_key, payload)
        request = make_request("get", {"server_key": scoped_key})

        result = bind_and_call(view, request, "get_context_data", obj=device)

        assert result["table"] is not None
        assert result["server_key"] == scoped_key
        assert view.librenms_api.server_key == scoped_key
        assert cache.get(scoped_cache_key) == payload

    def test_get_context_data_scopes_sync_device_to_resolved_server(self, server_keys):
        """The VC sync-device resolution uses the resolved server explicitly. It must not rely on the prior API binding."""
        from django.core.cache import cache

        from netbox_librenms_plugin.librenms_api import LibreNMSAPI
        from netbox_librenms_plugin.tests.conftest import make_virtual_chassis_members
        from netbox_librenms_plugin.tests.view_test_helpers import (
            bind_and_call,
            make_request,
            trusted_module_inventory_payload,
        )
        from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
        from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

        bound_key, scoped_key = server_keys
        _, members = make_virtual_chassis_members("module-cache-scoped-vc", count=2)
        bound_device, scoped_device = members
        seed_mapping(bound_device, bound_key, own=701)
        payload = trusted_module_inventory_payload(scoped_device, [], server_key=scoped_key, librenms_id=777)
        view = DeviceModuleTableView()
        view._librenms_api = LibreNMSAPI(server_key=bound_key)
        scoped_cache_key = view.get_cache_key(scoped_device, "inventory", server_key=scoped_key)
        cache.set(scoped_cache_key, payload)
        request = make_request("get", {"server_key": scoped_key})

        result = bind_and_call(view, request, "get_context_data", obj=bound_device)

        assert result["table"] is not None
        assert result["server_key"] == scoped_key
        assert cache.get(scoped_cache_key) == payload
        assert cache.get(view.get_cache_key(bound_device, "inventory", server_key=scoped_key)) is None

    def test_post_warns_when_ports_fetch_fails(self, librenms_server, server_keys):
        from django.core.cache import cache

        from netbox_librenms_plugin.tests.view_test_helpers import make_request, message_texts, post
        from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

        server_key, _ = server_keys
        device = _mapped_device("module-refresh-ports-failure", server_key)
        view = DeviceModuleTableView()
        cache_key, _ = _seed_snapshot(view, device, server_key)
        self._register_successful_refresh(librenms_server)
        librenms_server.register(
            "/api/v0/devices/777/ports",
            {"status": "error", "message": "ports api unavailable"},
            status=503,
            method="GET",
        )
        request = make_request("post", {"server_key": server_key})

        response = post(view, request, pk=device.pk)

        assert response.status_code == 200
        assert cache.get(cache_key) is None
        assert message_texts(request, "warning") == [
            "Inventory refresh was incomplete: port metadata fetch failed, so no module rows were"
            " loaded. Refresh Modules to try again. See server logs for details."
        ]
        assert message_texts(request, "success") == []

    def test_post_treats_malformed_ports_payload_as_fetch_failure(self, librenms_server, server_keys):
        """get_ports() can return success with a dict whose "ports" is missing, None, or contains non-dict entries. Port-id enrichment would otherwise silently do nothing."""
        from django.core.cache import cache

        from netbox_librenms_plugin.tests.view_test_helpers import make_request, message_texts, post
        from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

        server_key, _ = server_keys
        device = _mapped_device("module-refresh-malformed-ports", server_key)
        view = DeviceModuleTableView()
        cache_key, _ = _seed_snapshot(view, device, server_key)
        self._register_successful_refresh(librenms_server)
        # get_ports() returns the decoded JSON body verbatim. This malformed payload reaches post().
        librenms_server.register(
            "/api/v0/devices/777/ports",
            {"status": "ok", "ports": None},
            method="GET",
        )
        request = make_request("post", {"server_key": server_key})

        response = post(view, request, pk=device.pk)

        assert response.status_code == 200
        assert cache.get(cache_key) is None
        assert message_texts(request, "warning") == [
            "Inventory refresh was incomplete: port metadata fetch failed, so no module rows were"
            " loaded. Refresh Modules to try again. See server logs for details."
        ]
        assert message_texts(request, "success") == []

    def test_post_skips_cache_on_oob_inventory_failure(self, librenms_server, server_keys):
        """When the OOB inventory fetch fails, do not cache the main-only snapshot under the current OOB fingerprint. Otherwise get_context_data() accepts it as complete, and the OOB rows and warning vanish until TTL or manual refresh."""
        from django.core.cache import cache

        from netbox_librenms_plugin.tests.view_test_helpers import make_request, message_texts, post
        from netbox_librenms_plugin.tests.mapping_fixtures import oob_change
        from netbox_librenms_plugin.tests.mapping_fixtures import apply_mapping_change
        from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

        server_key, _ = server_keys
        device = _mapped_device("module-refresh-oob-failure", server_key)
        apply_mapping_change(device, oob_change(device, server_key, 999, oob_type="idrac9"))
        device.save(update_fields=["custom_field_data"])
        view = DeviceModuleTableView()
        cache_key, _ = _seed_snapshot(view, device, server_key, oob_librenms_id=999)
        self._register_successful_refresh(librenms_server)
        librenms_server.register(
            "/api/v0/inventory/999/all",
            {"status": "error", "message": "oob inventory unavailable"},
            status=503,
            method="GET",
        )
        request = make_request("post", {"server_key": server_key})

        response = post(view, request, pk=device.pk)

        assert response.status_code == 200
        assert cache.get(cache_key) is None
        warnings = message_texts(request, "warning")
        assert warnings == [
            "Inventory refresh was incomplete: OOB controller inventory fetch failed, so no module rows"
            " were loaded. Refresh Modules to try again. See server logs for details."
        ]
        # The toast must stay generic. Internal LibreNMS ids belong only in the server log.
        warning = warnings[0]
        assert "777" not in warning and "999" not in warning and "OOB id" not in warning
        assert message_texts(request, "success") == []

    def test_post_treats_non_dict_oob_inventory_entry_as_fetch_failure(self, librenms_server, server_keys):
        """The OOB inventory merge offsets indices and sets item["_source"] on every entry. A response with non-dict elements, such as None, must fail before that merge."""
        from django.core.cache import cache

        from netbox_librenms_plugin.tests.view_test_helpers import make_request, message_texts, post
        from netbox_librenms_plugin.tests.mapping_fixtures import oob_change
        from netbox_librenms_plugin.tests.mapping_fixtures import apply_mapping_change
        from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

        server_key, _ = server_keys
        device = _mapped_device("module-refresh-oob-non-dict", server_key)
        apply_mapping_change(device, oob_change(device, server_key, 999, oob_type="idrac9"))
        device.save(update_fields=["custom_field_data"])
        view = DeviceModuleTableView()
        cache_key, _ = _seed_snapshot(view, device, server_key, oob_librenms_id=999)
        self._register_successful_refresh(librenms_server)
        librenms_server.register(
            "/api/v0/inventory/999/all",
            {"status": "ok", "inventory": [{"entPhysicalIndex": 1}, None]},
            method="GET",
        )
        request = make_request("post", {"server_key": server_key})

        response = post(view, request, pk=device.pk)

        assert response.status_code == 200
        assert cache.get(cache_key) is None
        assert message_texts(request, "warning") == [
            "Inventory refresh was incomplete: OOB controller inventory fetch failed, so no module rows"
            " were loaded. Refresh Modules to try again. See server logs for details."
        ]
        assert message_texts(request, "success") == []

    def test_post_corrupt_oob_id_fails_closed(self, librenms_server, server_keys):
        """A linked OOB controller whose stored id is Boolean or non-numeric must fail closed like the interfaces and cables tabs. Do not fetch the garbage id or cache a host-only snapshot. Warn the user instead. A falsy check would conflate this state with no OOB link and silently drop the controller rows until TTL."""
        from django.core.cache import cache

        from netbox_librenms_plugin.tests.mapping_fixtures import seed_stored_mapping, stored_mapping_for_test
        from netbox_librenms_plugin.tests.view_test_helpers import make_request, message_texts, post
        from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

        server_key, _ = server_keys
        device = _mapped_device("module-refresh-corrupt-oob", server_key)
        view = DeviceModuleTableView()
        cache_key, stale_payload = _seed_snapshot(view, device, server_key)
        # The custom field is user-editable through the NetBox UI and API, so a corrupt value is real state.
        seed_stored_mapping(
            device,
            {**stored_mapping_for_test(device), server_key: {"id": 777, "oob": {"id": "not-a-number", "type": "oob"}}},
            save=True,
        )
        cache.set(cache_key, stale_payload)
        self._register_successful_refresh(librenms_server)
        corrupt_oob_requests = []

        def corrupt_oob_route(**request_data):
            corrupt_oob_requests.append(request_data)
            return 200, {"status": "ok", "inventory": []}

        librenms_server.register(
            "/api/v0/inventory/not-a-number/all",
            corrupt_oob_route,
            method="GET",
        )
        request = make_request("post", {"server_key": server_key})

        response = post(view, request, pk=device.pk)

        assert response.status_code == 200
        assert corrupt_oob_requests == []
        assert cache.get(cache_key) is None
        assert message_texts(request, "warning") == [
            "Inventory refresh was incomplete: OOB controller inventory fetch failed, so no module rows"
            " were loaded. Refresh Modules to try again. See server logs for details."
        ]
        assert message_texts(request, "success") == []

    def test_post_poisoned_bool_librenms_id_fails_closed(self, librenms_server, server_keys):
        """A poisoned Boolean device id must never be fired at LibreNMS. post() fails closed and drops the stale snapshot."""
        from django.core.cache import cache

        from netbox_librenms_plugin.librenms_api import LibreNMSAPI
        from netbox_librenms_plugin.serial_identity import SerialRules
        from netbox_librenms_plugin.sync_cache import module_inventory_cache_payload
        from netbox_librenms_plugin.tests.conftest import make_device
        from netbox_librenms_plugin.tests.view_test_helpers import make_request, message_texts, post
        from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

        server_key, _ = server_keys
        device = make_device("module-refresh-poisoned-bool")
        api = LibreNMSAPI(server_key=server_key)
        # The device-id cache path returns its value verbatim, which is why the Boolean guard exists.
        cache.set(api._get_cache_key(device, server_key=server_key), True)
        view = DeviceModuleTableView()
        cache_key = view.get_cache_key(device, "inventory", server_key=server_key)
        cache.set(
            cache_key, module_inventory_cache_payload([], 1, None, serial_context=SerialRules.load().for_device(device))
        )
        inventory_requests = []

        def any_inventory_route(**request_data):
            inventory_requests.append(request_data)
            return 200, {"status": "ok", "inventory": []}

        for poisoned_path in ("/api/v0/inventory/True/all", "/api/v0/inventory/1/all"):
            librenms_server.register(poisoned_path, any_inventory_route, method="GET")
        request = make_request("post", {"server_key": server_key})

        response = post(view, request, pk=device.pk)

        assert response.status_code == 200
        assert inventory_requests == []
        assert cache.get(cache_key) is None
        assert message_texts(request) == ["Device not found in LibreNMS."]

    def test_post_no_oob_linked_stays_clean_success(self, librenms_server, server_keys):
        """No OOB link means get_librenms_oob returns None. This is not a failure. Show a clean success toast and cache the snapshot."""
        from django.core.cache import cache

        from netbox_librenms_plugin.serial_identity import SerialRules
        from netbox_librenms_plugin.tests.view_test_helpers import make_request, message_texts, post
        from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

        server_key, _ = server_keys
        device = _mapped_device("module-refresh-no-oob", server_key)
        self._register_successful_refresh(librenms_server)
        view = DeviceModuleTableView()
        request = make_request("post", {"server_key": server_key})

        response = post(view, request, pk=device.pk)

        assert response.status_code == 200
        assert message_texts(request, "success") == ["Inventory data refreshed successfully."]
        assert message_texts(request, "warning") == []
        assert cache.get(view.get_cache_key(device, "inventory", server_key=server_key)) == {
            "inventory": [],
            "librenms_id": 777,
            "oob_librenms_id": None,
            "serial_context": SerialRules.load().for_device(device).fingerprint,
        }

    def test_a_main_row_never_takes_a_controller_row_as_its_parent(self, librenms_server, server_keys):
        """The card names missing parent 1002; the controller's "Slot 2" at 2 must not land on that index."""
        from django.core.cache import cache

        from netbox_librenms_plugin.tests.conftest import make_module_bay, make_module_type
        from netbox_librenms_plugin.tests.mapping_fixtures import apply_mapping_change, oob_change
        from netbox_librenms_plugin.tests.view_test_helpers import make_request, post
        from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

        server_key, _ = server_keys
        device = _mapped_device("module-refresh-split-sources", server_key)
        make_module_bay(device, "Slot 2")
        make_module_type("HOST-CARD", manufacturer=device.device_type.manufacturer)
        apply_mapping_change(device, oob_change(device, server_key, 999, oob_type="idrac9"))
        device.save(update_fields=["custom_field_data"])
        card = {
            "entPhysicalIndex": 5,
            "entPhysicalName": "Host card",
            "entPhysicalClass": "module",
            "entPhysicalModelName": "HOST-CARD",
            "entPhysicalSerialNum": "SN-HOST-CARD",
            "entPhysicalContainedIn": 1002,
        }
        self._register_successful_refresh(librenms_server, inventory=[card])
        librenms_server.register(
            "/api/v0/inventory/999/all",
            {
                "status": "ok",
                "inventory": [
                    {
                        "entPhysicalIndex": 2,
                        "entPhysicalName": "Slot 2",
                        "entPhysicalClass": "container",
                        "entPhysicalContainedIn": 0,
                    },
                ],
            },
            method="GET",
        )
        view = DeviceModuleTableView()

        response = post(view, make_request("post", {"server_key": server_key}), pk=device.pk)

        assert response.status_code == 200
        snapshot = cache.get(view.get_cache_key(device, "inventory", server_key=server_key))
        controller_indexes = {row["entPhysicalIndex"] for row in snapshot["inventory"] if row.get("_source") == "oob"}
        assert controller_indexes
        assert 1002 not in controller_indexes
        # The controller's "Slot 2" names no bay of the host card.
        request = make_request("get", {"server_key": server_key})
        view = DeviceModuleTableView()
        view.setup(request)
        rows = list(view.get_context_data(request, device, server_key=server_key)["table"].data)
        assert next(row for row in rows if row["name"] == "Host card")["module_bay"] == "-"

    def test_post_treats_non_int_main_index_as_fetch_failure(self, librenms_server, server_keys):
        """A main inventory row with a string index fails closed before the OOB offset."""
        from django.core.cache import cache

        from netbox_librenms_plugin.sync_cache import SyncCacheConsistency, SyncTab, SyncTabState
        from netbox_librenms_plugin.tests.view_test_helpers import make_request, message_texts, post
        from netbox_librenms_plugin.tests.mapping_fixtures import oob_change
        from netbox_librenms_plugin.tests.mapping_fixtures import apply_mapping_change
        from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

        server_key, _ = server_keys
        device = _mapped_device("module-refresh-main-string-index", server_key)
        apply_mapping_change(device, oob_change(device, server_key, 999, oob_type="idrac9"))
        device.save(update_fields=["custom_field_data"])
        view = DeviceModuleTableView()
        cache_key, _ = _seed_snapshot(view, device, server_key, oob_librenms_id=999)
        self._register_successful_refresh(
            librenms_server,
            inventory=[
                {
                    "entPhysicalIndex": "5",
                    "entPhysicalName": "main-fan",
                    "entPhysicalClass": "fan",
                    "entPhysicalContainedIn": 0,
                }
            ],
        )
        librenms_server.register(
            "/api/v0/inventory/999/all",
            {
                "status": "ok",
                "inventory": [{"entPhysicalIndex": 1, "entPhysicalName": "oob-fan"}],
            },
            method="GET",
        )
        request = make_request("post", {"server_key": server_key})

        response = post(view, request, pk=device.pk)

        assert response.status_code == 200
        assert message_texts(request, "error") == [
            "Failed to fetch inventory from LibreNMS; see server logs for details."
        ]
        assert message_texts(request, "success") == []
        status = SyncCacheConsistency(device).status(server_key)[SyncTab.MODULES.value]
        assert status["state"] == SyncTabState.REFRESH_FAILED.value
        assert cache.get(cache_key) is None

    def test_post_treats_non_int_oob_index_as_fetch_failure(self, librenms_server, server_keys):
        """An OOB inventory row with a non-int entPhysicalIndex fails closed. It must not raise an offset TypeError or cache a partial snapshot."""
        from django.core.cache import cache

        from netbox_librenms_plugin.tests.view_test_helpers import make_request, message_texts, post
        from netbox_librenms_plugin.tests.mapping_fixtures import oob_change
        from netbox_librenms_plugin.tests.mapping_fixtures import apply_mapping_change
        from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

        server_key, _ = server_keys
        device = _mapped_device("module-refresh-oob-string-index", server_key)
        apply_mapping_change(device, oob_change(device, server_key, 999, oob_type="idrac9"))
        device.save(update_fields=["custom_field_data"])
        view = DeviceModuleTableView()
        cache_key, _ = _seed_snapshot(view, device, server_key, oob_librenms_id=999)
        self._register_successful_refresh(librenms_server)
        # The offset arithmetic would evaluate "5" + offset and return HTTP 500 without the guard.
        librenms_server.register(
            "/api/v0/inventory/999/all",
            {
                "status": "ok",
                "inventory": [{"entPhysicalIndex": "5", "entPhysicalName": "oob-fan"}],
            },
            method="GET",
        )
        request = make_request("post", {"server_key": server_key})

        response = post(view, request, pk=device.pk)

        assert response.status_code == 200
        assert cache.get(cache_key) is None
        assert message_texts(request, "warning") == [
            "Inventory refresh was incomplete: OOB controller inventory fetch failed, so no module rows"
            " were loaded. Refresh Modules to try again. See server logs for details."
        ]
        assert message_texts(request, "success") == []

    def test_get_context_data_oob_fingerprint_equates_int_and_string(self, server_keys):
        """A cached int OOB id and a current string id with the same value compare equal. Do not invalidate the snapshot."""
        from django.core.cache import cache

        from netbox_librenms_plugin.tests.view_test_helpers import (
            bind_and_call,
            make_request,
            trusted_module_inventory_payload,
        )
        from netbox_librenms_plugin.tests.mapping_fixtures import oob_change
        from netbox_librenms_plugin.tests.mapping_fixtures import (
            apply_mapping_change,
            seed_stored_mapping,
            stored_mapping_for_test,
        )
        from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

        server_key, _ = server_keys
        device = _mapped_device("module-cache-oob-string-id", server_key, librenms_id=1)
        apply_mapping_change(device, oob_change(device, server_key, 5, oob_type="idrac9"))
        device.save(update_fields=["custom_field_data"])
        payload = trusted_module_inventory_payload(device, [], server_key=server_key, librenms_id=1)
        payload["oob_librenms_id"] = 5
        view = DeviceModuleTableView()
        cache_key = view.get_cache_key(device, "inventory", server_key=server_key)
        cache.set(cache_key, payload)
        # The custom field is user-editable, and the UI or API can store the numeric id as a string.
        stored = stored_mapping_for_test(device)
        stored[server_key]["oob"]["id"] = "5"
        seed_stored_mapping(device, stored, save=True)
        cache.set(cache_key, payload)
        request = make_request("get", {"server_key": server_key})

        result = bind_and_call(view, request, "get_context_data", obj=device)

        assert result["table"] is not None
        assert result["server_key"] == server_key
        assert cache.get(cache_key) == payload

    def test_post_skips_cache_on_transceiver_failure(self, librenms_server, server_keys):
        """A transceiver-enrichment failure drops synthetic transceiver rows. Do not cache the truncated inventory, for the same reason as an OOB failure."""
        from django.core.cache import cache

        from netbox_librenms_plugin.tests.view_test_helpers import make_request, message_texts, post
        from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

        server_key, _ = server_keys
        device = _mapped_device("module-refresh-transceiver-failure", server_key)
        view = DeviceModuleTableView()
        cache_key, _ = _seed_snapshot(view, device, server_key)
        self._register_successful_refresh(librenms_server)
        librenms_server.register(
            "/api/v0/devices/777/transceivers",
            {"status": "error", "message": "transceiver fetch failed"},
            status=503,
            method="GET",
        )
        request = make_request("post", {"server_key": server_key})

        response = post(view, request, pk=device.pk)

        assert response.status_code == 200
        assert cache.get(cache_key) is None
        assert message_texts(request, "warning") == [
            "Inventory refresh was incomplete: transceiver fetch failed, so no module rows were loaded."
            " Refresh Modules to try again. See server logs for details."
        ]
        assert message_texts(request, "success") == []


# ---------------------------------------------------------------------------
# Inventory data factories
# ---------------------------------------------------------------------------


def _linecard_inventory():
    """Return linecard inventory with installed and uninstalled sibling converters."""
    return [
        {
            "entPhysicalIndex": 1,
            "entPhysicalName": "Slot 3",
            "entPhysicalModelName": "WS-X4908",
            "entPhysicalClass": "module",
            "entPhysicalContainedIn": 0,
            "entPhysicalSerialNum": "S_LINECARD",
            "entPhysicalParentRelPos": 3,
        },
        # --- X2 Port 2 branch (installed CVR) ---
        {
            "entPhysicalIndex": 10,
            "entPhysicalName": "X2 Port 2",
            "entPhysicalModelName": "",
            "entPhysicalClass": "container",
            "entPhysicalContainedIn": 1,
            "entPhysicalSerialNum": "",
            "entPhysicalParentRelPos": 2,
        },
        {
            "entPhysicalIndex": 11,
            "entPhysicalName": "Converter 3/2",
            "entPhysicalModelName": "CVR-X2-SFP",
            "entPhysicalClass": "other",
            "entPhysicalContainedIn": 10,
            "entPhysicalSerialNum": "FDO_CVR2",
            "entPhysicalParentRelPos": 1,
        },
        {
            "entPhysicalIndex": 12,
            "entPhysicalName": "SFP slot",
            "entPhysicalModelName": "",
            "entPhysicalClass": "container",
            "entPhysicalContainedIn": 11,
            "entPhysicalSerialNum": "",
            "entPhysicalParentRelPos": 1,
        },
        {
            "entPhysicalIndex": 13,
            "entPhysicalName": "GigabitEthernet3/11",
            "entPhysicalModelName": "GLC-TE",
            "entPhysicalClass": "port",
            "entPhysicalContainedIn": 12,
            "entPhysicalSerialNum": "MTC213403BB",
            "entPhysicalParentRelPos": 1,
        },
        # --- X2 Port 4 branch (NOT installed CVR) ---
        {
            "entPhysicalIndex": 20,
            "entPhysicalName": "X2 Port 4",
            "entPhysicalModelName": "",
            "entPhysicalClass": "container",
            "entPhysicalContainedIn": 1,
            "entPhysicalSerialNum": "",
            "entPhysicalParentRelPos": 4,
        },
        {
            "entPhysicalIndex": 21,
            "entPhysicalName": "Converter 3/4",
            "entPhysicalModelName": "CVR-X2-SFP",
            "entPhysicalClass": "other",
            "entPhysicalContainedIn": 20,
            "entPhysicalSerialNum": "FDO_CVR4",
            "entPhysicalParentRelPos": 1,
        },
        {
            "entPhysicalIndex": 22,
            "entPhysicalName": "SFP slot 4",
            "entPhysicalModelName": "",
            "entPhysicalClass": "container",
            "entPhysicalContainedIn": 21,
            "entPhysicalSerialNum": "",
            "entPhysicalParentRelPos": 1,
        },
        {
            "entPhysicalIndex": 23,
            "entPhysicalName": "GigabitEthernet3/15",
            "entPhysicalModelName": "GLC-T",
            "entPhysicalClass": "port",
            "entPhysicalContainedIn": 22,
            "entPhysicalSerialNum": "MTC19330SQC",
            "entPhysicalParentRelPos": 1,
        },
    ]


# ---------------------------------------------------------------------------
# Real-DB scenario builders (replace the MagicMock _bay_setup / _module_types)
# ---------------------------------------------------------------------------


def _build_linecard_device(*, with_cvr6=False):
    """Real-DB equivalent of ``_bay_setup()`` + ``_module_types()``."""
    from netbox_librenms_plugin.tests.conftest import (
        install_module,
        make_device_with_module_bays,
        make_module_type_with_bays,
    )

    linecard_bays = ["X2 Port 2", "X2 Port 4"] + (["X2 Port 6"] if with_cvr6 else [])
    dev = make_device_with_module_bays("lc-dev", ["Slot 3"])
    install_module(dev, "Slot 3", "WS-X4908", serial="S_LINECARD", child_bays=linecard_bays)
    install_module(dev, "X2 Port 2", "CVR-X2-SFP", serial="FDO_CVR2", child_bays=["SFP 1", "SFP 2"])
    install_module(dev, "SFP 1", "GLC-TE", serial="MTC213403BB")
    make_module_type_with_bays("GLC-T")  # exists for matching the uninstalled converter's child
    if with_cvr6:
        # A third converter (installed) at X2 Port 6 with its own SFP 1 holding a GLC-TE.
        cvr6 = install_module(dev, "X2 Port 6", "CVR-X2-SFP", serial="FDO_CVR6")
        install_module(dev, "SFP 1", "GLC-TE", serial="SFP6_SERIAL", parent_module=cvr6)
    return dev


def _run_build_context_real(view, inventory_data, device):
    """Drive ``_build_context`` against a REAL device — real ``_get_module_bays`` / ``_get_module_types`` and the real bay-matching algorithm; only ``get_table`` is captured."""
    from netbox_librenms_plugin.tests.view_test_helpers import make_request

    rows_store = _captured_table_view(view)
    view._build_context(make_request("get"), device, inventory_data)
    return rows_store.get("rows", [])


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestBayDepthScopeWithUninstalledParent:
    """Verify an uninstalled converter clears stale child-bay scope between sibling converters."""

    def _build_rows(self):
        view = _make_view()
        device = _build_linecard_device()
        return _run_build_context_real(view, _linecard_inventory(), device)

    def _row(self, rows, name):
        for r in rows:
            if r.get("name") == name:
                return r
        return None

    def test_glc_t_under_installed_converter_is_installed(self):
        """GLC-TE under the installed Converter 3/2 must show 'Installed'."""
        rows = self._build_rows()
        row = self._row(rows, "GigabitEthernet3/11")
        assert row is not None, "GigabitEthernet3/11 row not found"
        assert row["status"] == "Installed", (
            f"Expected 'Installed' but got {row['status']!r} — GLC-TE under an installed CVR should be Installed"
        )

    def test_glc_t_under_uninstalled_converter_is_no_bay_not_serial_mismatch(self):
        """Verify an uninstalled converter yields "No Bay" instead of a stale "Serial Mismatch"."""
        rows = self._build_rows()
        row = self._row(rows, "GigabitEthernet3/15")
        assert row is not None, "GigabitEthernet3/15 row not found"
        assert row["status"] != "Serial Mismatch", (
            "GigabitEthernet3/15 shows 'Serial Mismatch' — stale bays_by_depth scope "
            "leaking from Converter 3/2 into Converter 3/4's child items (regression)"
        )
        assert row["status"] == "No Bay", (
            f"Expected 'No Bay' but got {row['status']!r}; "
            "the parent converter is not installed so child SFPs cannot be matched"
        )

    def test_uninstalled_converter_itself_shows_matched(self):
        """Converter 3/4 is matched to X2 Port 4 but not yet installed → 'Matched'."""
        rows = self._build_rows()
        row = self._row(rows, "Converter 3/4")
        assert row is not None, "Converter 3/4 row not found"
        assert row["status"] == "Matched", f"Expected 'Matched' but got {row['status']!r} for uninstalled converter"

    def test_installed_converter_itself_shows_installed(self):
        """Converter 3/2 is installed in X2 Port 2 with matching serial → 'Installed'."""
        rows = self._build_rows()
        row = self._row(rows, "Converter 3/2")
        assert row is not None, "Converter 3/2 row not found"
        assert row["status"] == "Installed", f"Expected 'Installed' but got {row['status']!r} for installed converter"

    def test_no_stale_scope_across_multiple_siblings(self):
        """Verify child-bay scope resets for each sibling converter."""
        # Add a second installed converter at X2 Port 6 and verify its SFP
        # also shows correct status, unaffected by the reset for X2 Port 4.
        inventory = _linecard_inventory() + [
            {
                "entPhysicalIndex": 30,
                "entPhysicalName": "X2 Port 6",
                "entPhysicalModelName": "",
                "entPhysicalClass": "container",
                "entPhysicalContainedIn": 1,
                "entPhysicalSerialNum": "",
                "entPhysicalParentRelPos": 6,
            },
            {
                "entPhysicalIndex": 31,
                "entPhysicalName": "Converter 3/6",
                "entPhysicalModelName": "CVR-X2-SFP",
                "entPhysicalClass": "other",
                "entPhysicalContainedIn": 30,
                "entPhysicalSerialNum": "FDO_CVR6",
                "entPhysicalParentRelPos": 1,
            },
            {
                "entPhysicalIndex": 32,
                "entPhysicalName": "SFP slot 6",
                "entPhysicalModelName": "",
                "entPhysicalClass": "container",
                "entPhysicalContainedIn": 31,
                "entPhysicalSerialNum": "",
                "entPhysicalParentRelPos": 1,
            },
            {
                "entPhysicalIndex": 33,
                "entPhysicalName": "GigabitEthernet3/22",
                "entPhysicalModelName": "GLC-TE",
                "entPhysicalClass": "port",
                "entPhysicalContainedIn": 32,
                "entPhysicalSerialNum": "SFP6_SERIAL",
                "entPhysicalParentRelPos": 1,
            },
        ]

        view = _make_view()
        # Real device with the extra installed CVR at X2 Port 6 (its own SFP 1 holds a GLC-TE).
        device = _build_linecard_device(with_cvr6=True)

        rows = _run_build_context_real(view, inventory, device)

        def _row(name):
            return next((r for r in rows if r.get("name") == name), None)

        # The GE3/22 under the 3rd converter (installed) should be Installed
        row6 = _row("GigabitEthernet3/22")
        assert row6 is not None, "GigabitEthernet3/22 not found"
        assert row6["status"] == "Installed", (
            f"Expected 'Installed' but got {row6['status']!r} — "
            "GLC-TE under installed Converter 3/6 should be Installed"
        )
        # And GE3/15 under the uninstalled converter is still No Bay
        row15 = _row("GigabitEthernet3/15")
        assert row15["status"] == "No Bay", f"GigabitEthernet3/15 status {row15['status']!r} — should still be No Bay"


# ---------------------------------------------------------------------------
# Production-shape inventory factories
# ---------------------------------------------------------------------------


def _prod_inventory_ws_x4908():
    """Return Cisco WS-X4908-10GE inventory that exercises regex and positional bay matching."""
    return [
        {
            "entPhysicalIndex": 1,
            "entPhysicalName": "Switch System",
            "entPhysicalModelName": "MIDPLANE",
            "entPhysicalClass": "chassis",
            "entPhysicalContainedIn": 0,
            "entPhysicalSerialNum": "S_CHASSIS",
            "entPhysicalParentRelPos": 1,
        },
        {
            "entPhysicalIndex": 4,
            "entPhysicalName": "Slot 3",
            "entPhysicalModelName": "",
            "entPhysicalClass": "container",
            "entPhysicalContainedIn": 1,
            "entPhysicalSerialNum": "",
            "entPhysicalParentRelPos": 3,
        },
        {
            "entPhysicalIndex": 3000,
            "entPhysicalName": "Linecard(slot 3)",
            "entPhysicalModelName": "WS-X4908-10GE",
            "entPhysicalClass": "module",
            "entPhysicalContainedIn": 4,
            "entPhysicalSerialNum": "S_LINECARD",
            "entPhysicalParentRelPos": 1,
        },
        {
            "entPhysicalIndex": 3003,
            "entPhysicalName": "Port Container 3/2",
            "entPhysicalDescr": "Port Container",
            "entPhysicalModelName": "",
            "entPhysicalClass": "container",
            "entPhysicalContainedIn": 3000,
            "entPhysicalSerialNum": "",
            "entPhysicalParentRelPos": 3,
        },
        {
            "entPhysicalIndex": 3019,
            "entPhysicalName": "Converter 3/2",
            "entPhysicalDescr": "Converter Module",
            "entPhysicalModelName": "CVR-X2-SFP",
            "entPhysicalClass": "other",
            "entPhysicalContainedIn": 3003,
            "entPhysicalSerialNum": "S_CVR2",
            "entPhysicalParentRelPos": 1,
        },
        {
            "entPhysicalIndex": 3028,
            "entPhysicalName": "Port Container 3/11",
            "entPhysicalDescr": "Port Container",
            "entPhysicalModelName": "",
            "entPhysicalClass": "container",
            "entPhysicalContainedIn": 3019,
            "entPhysicalSerialNum": "",
            "entPhysicalParentRelPos": 9,
        },
        {
            "entPhysicalIndex": 3044,
            "entPhysicalName": "GigabitEthernet3/11",
            "entPhysicalDescr": "1000BaseT",
            "entPhysicalModelName": "GLC-TE",
            "entPhysicalClass": "port",
            "entPhysicalContainedIn": 3028,
            "entPhysicalSerialNum": "MTC213403BB",
            "entPhysicalParentRelPos": 1,
        },
        {
            "entPhysicalIndex": 3029,
            "entPhysicalName": "Port Container 3/12",
            "entPhysicalDescr": "Port Container",
            "entPhysicalModelName": "",
            "entPhysicalClass": "container",
            "entPhysicalContainedIn": 3019,
            "entPhysicalSerialNum": "",
            "entPhysicalParentRelPos": 10,
        },
        {
            "entPhysicalIndex": 3045,
            "entPhysicalName": "GigabitEthernet3/12",
            "entPhysicalDescr": "1000BaseT",
            "entPhysicalModelName": "GLC-T",
            "entPhysicalClass": "port",
            "entPhysicalContainedIn": 3029,
            "entPhysicalSerialNum": "GE12_SERIAL",
            "entPhysicalParentRelPos": 1,
        },
    ]


def _build_prod_ws4908_device(*, cvr_installed=True):
    """Real-DB equivalent of ``_prod_bay_setup_ws_x4908``: a prod-lab03-sw4-shaped device."""
    from netbox_librenms_plugin.tests.conftest import (
        install_module,
        make_device_with_module_bays,
        make_module_type_with_bays,
    )

    dev = make_device_with_module_bays("prod-sw4", ["Slot 3"])
    install_module(
        dev,
        "Slot 3",
        "WS-X4908-10GE",
        serial="S_LINECARD",
        child_bays=[f"X2 Port {n}" for n in range(1, 9)],
    )
    if cvr_installed:
        install_module(dev, "X2 Port 2", "CVR-X2-SFP", serial="S_CVR2", child_bays=["SFP 1", "SFP 2"])
    # Transceiver module types exist so resolve_module_type can match the port rows.
    make_module_type_with_bays("GLC-TE")
    make_module_type_with_bays("GLC-T")
    return dev


@pytest.mark.django_db
class TestProdShapeWS4908Matching:
    """Bay matching against real production data shape from a Cisco WS-X4908-10GE."""

    def _build_rows(self, cvr_installed=True):
        from netbox_librenms_plugin.tests.conftest import load_contrib_bay_mappings

        view = _make_view()
        load_contrib_bay_mappings()  # real ModuleBayMapping rows drive load_bay_mappings()
        device = _build_prod_ws4908_device(cvr_installed=cvr_installed)
        return _run_build_context_real(view, _prod_inventory_ws_x4908(), device)

    def _row(self, rows, name):
        for r in rows:
            if r.get("name") == name:
                return r
        return None

    def test_linecard_matches_slot_via_regex(self):
        """`Linecard(slot 3)` resolves to device-bay `Slot 3` via the Linecard regex."""
        rows = self._build_rows()
        row = self._row(rows, "Linecard(slot 3)")
        assert row is not None, "Linecard(slot 3) row not found"
        assert row["module_bay"] == "Slot 3", (
            f"Expected module_bay='Slot 3' but got {row['module_bay']!r} — "
            r"the `^Linecard\(slot (\d+)\)$` regex should resolve to `Slot N`"
        )

    def test_converter_matches_x2_port_via_parent_regex(self):
        """`Converter 3/2`'s parent `Port Container 3/2` resolves to `X2 Port 2`."""
        rows = self._build_rows()
        row = self._row(rows, "Converter 3/2")
        assert row is not None, "Converter 3/2 row not found"
        assert row["module_bay"] == "X2 Port 2", (
            f"Expected module_bay='X2 Port 2' but got {row['module_bay']!r} — "
            r"parent name `Port Container 3/2` should regex-resolve to `X2 Port \2` = X2 Port 2"
        )

    def test_ge_matches_sfp1_via_positional_fallback(self):
        """Verify positional fallback maps the first converter child to SFP 1 by sibling order."""
        rows = self._build_rows()
        row = self._row(rows, "GigabitEthernet3/11")
        assert row is not None, "GigabitEthernet3/11 row not found"
        assert row["module_bay"] == "SFP 1", (
            f"Expected module_bay='SFP 1' but got {row['module_bay']!r} — "
            "positional fallback should map the 1st port-container child of CVR-X2-SFP to SFP 1"
        )

    def test_ge_second_port_matches_sfp2_via_positional_fallback(self):
        """`GigabitEthernet3/12` (2nd port-container child of CVR) matches `SFP 2`."""
        rows = self._build_rows()
        row = self._row(rows, "GigabitEthernet3/12")
        assert row is not None, "GigabitEthernet3/12 row not found"
        assert row["module_bay"] == "SFP 2", (
            f"Expected module_bay='SFP 2' but got {row['module_bay']!r} — "
            "positional fallback should map the 2nd port-container child of CVR-X2-SFP to SFP 2"
        )

    def test_a_sibling_cage_at_index_0_still_counts_for_the_second_optic(self):
        """The first cage reports index 0; it is still a sibling below the converter, so the second optic keeps SFP 2."""
        from netbox_librenms_plugin.tests.conftest import load_contrib_bay_mappings

        load_contrib_bay_mappings()
        device = _build_prod_ws4908_device()
        inventory = [
            {**row, "entPhysicalIndex": 0} if row["entPhysicalIndex"] == 3028 else row
            for row in _prod_inventory_ws_x4908()
        ]

        row = self._row(_run_build_context_real(_make_view(), inventory, device), "GigabitEthernet3/12")

        assert row["module_bay"] == "SFP 2"

    def test_ge_no_bay_when_cvr_not_installed_in_netbox(self):
        """Verify a matched bay without an installed converter leaves its child transceiver with no bay."""
        rows = self._build_rows(cvr_installed=False)
        row = self._row(rows, "GigabitEthernet3/11")
        assert row is not None, "GigabitEthernet3/11 row not found"
        assert row["module_bay"] == "-", (
            f"Expected no bay match (got {row['module_bay']!r}) — "
            "without an installed CVR there is no SFP scope for positional fallback"
        )
        assert row["status"] == "No Bay", f"Expected status='No Bay' but got {row['status']!r}"

    def test_no_cvr_entry_does_not_match_via_grandparent_walking(self):
        """Verify a transceiver does not match its converter bay through model-less ancestor containers."""
        no_cvr_inventory = [
            {
                "entPhysicalIndex": 1,
                "entPhysicalName": "Switch System",
                "entPhysicalModelName": "MIDPLANE",
                "entPhysicalClass": "chassis",
                "entPhysicalContainedIn": 0,
                "entPhysicalSerialNum": "S_CHASSIS",
                "entPhysicalParentRelPos": 1,
            },
            {
                "entPhysicalIndex": 4,
                "entPhysicalName": "Slot 3",
                "entPhysicalModelName": "",
                "entPhysicalClass": "container",
                "entPhysicalContainedIn": 1,
                "entPhysicalSerialNum": "",
                "entPhysicalParentRelPos": 3,
            },
            {
                "entPhysicalIndex": 3000,
                "entPhysicalName": "Linecard(slot 3)",
                "entPhysicalModelName": "WS-X4908-10GE",
                "entPhysicalClass": "module",
                "entPhysicalContainedIn": 4,
                "entPhysicalSerialNum": "S_LINECARD",
                "entPhysicalParentRelPos": 1,
            },
            {
                "entPhysicalIndex": 3003,
                "entPhysicalName": "Port Container 3/2",
                "entPhysicalModelName": "",
                "entPhysicalClass": "container",
                "entPhysicalContainedIn": 3000,
                "entPhysicalSerialNum": "",
                "entPhysicalParentRelPos": 3,
            },
            {
                "entPhysicalIndex": 3028,
                "entPhysicalName": "Port Container 3/11",
                "entPhysicalModelName": "",
                "entPhysicalClass": "container",
                "entPhysicalContainedIn": 3003,
                "entPhysicalSerialNum": "",
                "entPhysicalParentRelPos": 9,
            },
            {
                "entPhysicalIndex": 3044,
                "entPhysicalName": "GigabitEthernet3/11",
                "entPhysicalModelName": "GLC-TE",
                "entPhysicalClass": "port",
                "entPhysicalContainedIn": 3028,
                "entPhysicalSerialNum": "MTC213403BB",
                "entPhysicalParentRelPos": 1,
            },
        ]
        from netbox_librenms_plugin.tests.conftest import load_contrib_bay_mappings

        view = _make_view()
        load_contrib_bay_mappings()
        device = _build_prod_ws4908_device(cvr_installed=True)
        rows = _run_build_context_real(view, no_cvr_inventory, device)
        row = self._row(rows, "GigabitEthernet3/11")
        assert row is not None, "GigabitEthernet3/11 row not found"
        assert row["module_bay"] != "X2 Port 2", (
            "GE3/11 matched X2 Port 2 — that bay holds the parent CVR module, "
            "not a transceiver.  An ancestor-walking matcher (reverted 216fb84) "
            "would resolve `Port Container 3/2` (grandparent) to `X2 Port 2` "
            "and incorrectly land the transceiver in the CVR's own bay."
        )


def _requires_module_bay_types(test):
    from netbox_librenms_plugin.utils import netbox_constrains_module_bay_types

    return pytest.mark.skipif(
        not netbox_constrains_module_bay_types(), reason="NetBox constrains module bays by type from 4.7"
    )(test)


@pytest.mark.django_db
class TestGuessedBayMustFitTheModule:
    """A guessed bay must accept the item, so an optic never lands in a power supply bay."""

    # The fixed IOS XE recording: the first optic of subslot 0/1 sits in the first unnamed cage.
    OPTIC_INDEX = 1332
    OPTIC_MODEL = "MODEL-933e72"
    CAGE_NAME = "entity-2a75ab"

    def _optic_row(self, device_name, bays, optic_bay_types=()):
        from netbox_librenms_plugin.data_shapes.recordings_store import load_recording
        from netbox_librenms_plugin.tests.conftest import (
            make_device,
            make_module_bay,
            make_module_bay_type,
            make_module_type_with_bays,
        )

        recording = load_recording("iosxe-subinterfaces")
        inventory = recording["responses"][f"GET /api/v0/inventory/{recording['device_id']}/all"]["inventory"]
        device = make_device(device_name)
        for name, position, bay_types in bays:
            make_module_bay(device, name, position=position, bay_types=bay_types)
        module_type = make_module_type_with_bays(self.OPTIC_MODEL)
        if optic_bay_types:
            module_type.module_bay_types.set([make_module_bay_type(slug) for slug in optic_bay_types])
        rows = _run_build_context_real(_make_view(), inventory, device)
        return next(row for row in rows if row["ent_physical_index"] == self.OPTIC_INDEX)

    def test_an_optic_skips_a_power_supply_bay_at_its_cage_position(self):
        row = self._optic_row("fit-psu-name", [("Power Supply Module 1", "1", ())])

        assert row["module_bay"] == "-"

    def test_an_optic_skips_a_short_power_supply_name_at_a_shared_position(self):
        """With the fan bay excluded, "PS1" must not become the one bay left at position 1."""
        row = self._optic_row("fit-ps-short-name", [("PS1", "1", ()), ("Fan Tray 1", "1", ())])

        assert row["module_bay"] == "-"

    @_requires_module_bay_types
    def test_shared_bay_types_outrank_a_reserved_bay_name(self):
        """A module-class fan tray may report the class "module"; explicit bay types decide then."""
        row = self._optic_row(
            "fit-types-outrank-name", [("Fan Tray 1", "1", ("sfp-plus",))], optic_bay_types=("sfp-plus",)
        )

        assert row["module_bay"] == "Fan Tray 1"

    @_requires_module_bay_types
    def test_module_type_bay_types_load_in_one_query_per_render(self):
        from dcim.models import ModuleType
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from netbox_librenms_plugin.tests.conftest import make_module_bay_type, make_module_type_with_bays

        # Both subslots of the recording carry their own model, so three typed module types match rows.
        for model in ("MODEL-394abd", "MODEL-d95c12"):
            make_module_type_with_bays(model).module_bay_types.set([make_module_bay_type("epa")])
        through_table = ModuleType.module_bay_types.through._meta.db_table

        with CaptureQueriesContext(connection) as queries:
            row = self._optic_row("fit-type-one-query", [("Module 1", "1", ("psu",))], optic_bay_types=("sfp-plus",))

        assert row["module_bay"] == "-"
        sql = [query["sql"] for query in queries.captured_queries]
        # One read of the whole map, and no read of one module type's bay types.
        assert sum(statement.startswith(f'SELECT "{through_table}"."moduletype_id"') for statement in sql) == 1
        assert not [
            statement
            for statement in sql
            if re.match(r'SELECT "dcim_modulebaytype"\."id"(?: AS "pk")? FROM', statement)
        ]

    @_requires_module_bay_types
    def test_bay_types_refuse_a_bay_at_the_cage_position(self):
        row = self._optic_row("fit-type-refused", [("Module 1", "1", ("psu",))], optic_bay_types=("sfp-plus",))

        assert row["module_bay"] == "-"

    @_requires_module_bay_types
    def test_bay_types_pick_the_fitting_bay_among_bays_at_one_position(self):
        bays = [("Module 1", "1", ("psu",)), ("Optic 1", "1", ("sfp-plus",))]

        row = self._optic_row("fit-type-picks", bays, optic_bay_types=("sfp-plus",))

        assert row["module_bay"] == "Optic 1"

    @_requires_module_bay_types
    def test_a_module_type_without_bay_types_fits_a_typed_bay(self):
        row = self._optic_row("fit-type-unconstrained", [("Module 1", "1", ("psu",))])

        assert row["module_bay"] == "Module 1"

    @_requires_module_bay_types
    def test_bay_types_refuse_a_bay_named_like_the_cage(self):
        row = self._optic_row("fit-type-named", [(self.CAGE_NAME, "", ("psu",))], optic_bay_types=("sfp-plus",))

        assert row["module_bay"] == "-"


@pytest.mark.django_db
class TestPositionalMatchScaffoldingChain:
    """Verify positional fallback stops at model-less module scaffolding before chassis bays."""

    def _scaffolding_inventory(self):
        return [
            {
                "entPhysicalIndex": 8384513,
                "entPhysicalName": "Rack 0",
                "entPhysicalModelName": "ASR-9904",
                "entPhysicalClass": "chassis",
                "entPhysicalContainedIn": 0,
                "entPhysicalSerialNum": "FOX2128PLQ8",
                "entPhysicalParentRelPos": -1,
            },
            {
                "entPhysicalIndex": 8384552,
                "entPhysicalName": "Rack 0-Line Card Slot 0",
                "entPhysicalModelName": "N/A",
                "entPhysicalClass": "container",
                "entPhysicalContainedIn": 8384513,
                "entPhysicalParentRelPos": 3,
            },
            {
                "entPhysicalIndex": 1,
                "entPhysicalName": "0/0",
                "entPhysicalModelName": "A9K-24X10GE-1G-TR",
                "entPhysicalClass": "module",
                "entPhysicalContainedIn": 8384552,
                "entPhysicalSerialNum": "DEVICE_SERIAL",  # matches device serial below
                "entPhysicalParentRelPos": 0,
            },
            {
                "entPhysicalIndex": 30,
                "entPhysicalName": "0/0-Motherboard",
                "entPhysicalModelName": "N/A",
                "entPhysicalClass": "module",
                "entPhysicalContainedIn": 1,
                "entPhysicalParentRelPos": 0,
            },
            {
                "entPhysicalIndex": 35,
                "entPhysicalName": "0/0-Slice 0",
                "entPhysicalModelName": "N/A",
                "entPhysicalClass": "module",
                "entPhysicalContainedIn": 30,
                "entPhysicalParentRelPos": 4,
            },
            {
                "entPhysicalIndex": 330,
                "entPhysicalName": "0/0-Slice 0 EZChip",
                "entPhysicalModelName": "N/A",
                "entPhysicalClass": "module",
                "entPhysicalContainedIn": 35,
                "entPhysicalParentRelPos": 0,
            },
            {
                "entPhysicalIndex": 601,
                "entPhysicalName": "0/0-Slice 0 SFP Port Module #0",
                "entPhysicalModelName": "N/A",
                "entPhysicalClass": "module",
                "entPhysicalContainedIn": 330,
                "entPhysicalParentRelPos": 0,
            },
            {
                "entPhysicalIndex": 801,
                "entPhysicalName": "0/0-SFP+ bay 0",
                "entPhysicalModelName": "N/A",
                "entPhysicalClass": "container",
                "entPhysicalContainedIn": 601,
                "entPhysicalParentRelPos": 0,
            },
            {
                "entPhysicalIndex": 409601,
                "entPhysicalName": "TenGigE0/0/0/0",
                "entPhysicalModelName": "SFP-10G-SR",
                "entPhysicalClass": "module",
                "entPhysicalContainedIn": 801,
                "entPhysicalSerialNum": "SFP_SERIAL_0",
                "entPhysicalParentRelPos": 0,
            },
            {
                "entPhysicalIndex": 602,
                "entPhysicalName": "0/0-Slice 0 SFP Port Module #1",
                "entPhysicalModelName": "N/A",
                "entPhysicalClass": "module",
                "entPhysicalContainedIn": 330,
                "entPhysicalParentRelPos": 1,
            },
            {
                "entPhysicalIndex": 802,
                "entPhysicalName": "0/0-SFP+ bay 1",
                "entPhysicalModelName": "N/A",
                "entPhysicalClass": "container",
                "entPhysicalContainedIn": 602,
                "entPhysicalParentRelPos": 0,
            },
            {
                "entPhysicalIndex": 413697,
                "entPhysicalName": "TenGigE0/0/0/1",
                "entPhysicalModelName": "SFP-10G-SR",
                "entPhysicalClass": "module",
                "entPhysicalContainedIn": 802,
                "entPhysicalSerialNum": "SFP_SERIAL_1",
                "entPhysicalParentRelPos": 0,
            },
        ]

    def _build_rows(self, device_serial="DEVICE_SERIAL"):
        from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays, make_module_type

        view = _make_view()
        # Need the seeded transparent rule to fire on serial_matches_device, like prod.
        # Device-serial matches the linecard's serial, so the linecard becomes transparent.
        device = make_device_with_module_bays(
            "positional-scaffolding",
            [f"Slot {n}" for n in range(0, 4)],
            serial=device_serial,
        )
        make_module_type("SFP-10G-SR", manufacturer=device.device_type.manufacturer)

        return _run_build_context_real(view, self._scaffolding_inventory(), device)

    def _row(self, rows, name):
        for r in rows:
            if r.get("name") == name:
                return r
        return None

    def test_tengig_does_not_match_chassis_slot_via_scaffolding_walk(self):
        """Verify TenGigE ports below model-less modules do not match a chassis bay."""
        rows = self._build_rows()
        for name in ("TenGigE0/0/0/0", "TenGigE0/0/0/1"):
            row = self._row(rows, name)
            assert row is not None, f"{name} row not found"
            assert row["module_bay"] != "Slot 1", (
                f"{name} matched 'Slot 1' on the chassis — that bay holds the "
                "RSP line card, not a transceiver.  Positional fallback walked "
                "through model-less module-class scaffolding (Motherboard, "
                "Slice 0, EZChip, SFP Port Module) before stopping at the "
                "0/0 linecard, conflating every TenGigE to position=1."
            )

    def test_tengig_shows_no_bay_when_only_scaffolding_above(self):
        """Verify transceivers below model-less module scaffolding show "No Bay"."""
        rows = self._build_rows()
        row = self._row(rows, "TenGigE0/0/0/0")
        assert row is not None
        assert row["status"] == "No Bay", (
            f"Expected 'No Bay' but got {row['status']!r}.  With only chassis "
            "Slot 0..3 bays in scope and modelless module scaffolding above the "
            "transceiver, the positional fallback should bail rather than "
            "confidently mismatching."
        )

    def test_tengig_siblings_resolve_independently(self):
        """Verify sibling TenGigE ports do not collapse to duplicate bay assignments."""
        rows = self._build_rows()
        bays = {r.get("name"): r.get("module_bay") for r in rows if r.get("name", "").startswith("TenGigE")}
        # Either both resolve to "-" (no bay) or to distinct bays.  They must
        # NOT all share the same chassis bay.
        non_dash = [b for b in bays.values() if b and b != "-"]
        assert len(set(non_dash)) == len(non_dash), (
            f"TenGigE ports collapsed to duplicate bay assignments: {bays}.  "
            "Positional fallback walked through scaffolding and produced the "
            "same container_idx for siblings that have different physical positions."
        )


class TestCollectDescendants:
    """Tests for _collect_descendants depth tracking."""

    def _view(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        return _bare_view(BaseModuleTableView)

    def test_empty_container_children_at_same_depth(self):
        """Children of a no-model container are returned at the same depth as the container."""
        inventory = [
            {"entPhysicalIndex": 1, "entPhysicalModelName": "", "entPhysicalContainedIn": 0},
            {"entPhysicalIndex": 2, "entPhysicalModelName": "REAL-MODULE", "entPhysicalContainedIn": 1},
        ]
        children_by_parent = {}
        index_map = {}
        for item in inventory:
            p = item.get("entPhysicalContainedIn")
            if p is not None:
                children_by_parent.setdefault(p, []).append(item)
            idx = item.get("entPhysicalIndex")
            if idx is not None:
                index_map[idx] = item
        view = self._view()
        results = []
        view._collect_descendants(0, children_by_parent, index_map, ignore_rules=[], depth=1, results=results)
        assert len(results) == 1
        depth, item = results[0]
        assert depth == 1, "Child of modelless container must be at the same depth"
        assert item["entPhysicalModelName"] == "REAL-MODULE"

    def test_model_children_at_incremented_depth(self):
        """Children of a model-bearing item are at depth+1."""
        inventory = [
            {"entPhysicalIndex": 1, "entPhysicalModelName": "PARENT", "entPhysicalContainedIn": 0},
            {"entPhysicalIndex": 2, "entPhysicalModelName": "CHILD", "entPhysicalContainedIn": 1},
        ]
        children_by_parent = {}
        index_map = {}
        for item in inventory:
            p = item.get("entPhysicalContainedIn")
            if p is not None:
                children_by_parent.setdefault(p, []).append(item)
            idx = item.get("entPhysicalIndex")
            if idx is not None:
                index_map[idx] = item
        view = self._view()
        results = []
        view._collect_descendants(0, children_by_parent, index_map, ignore_rules=[], depth=1, results=results)
        depths = [d for d, _ in results]
        assert depths == [1, 2], f"Expected [1, 2] but got {depths}"

    @pytest.mark.parametrize("model_value", [0, 123456])
    def test_numeric_model_child_is_collected(self, model_value):
        """An all-digit descendant model decoded as an int remains a real hardware row."""
        child = {
            "entPhysicalIndex": 1,
            "entPhysicalModelName": model_value,
            "entPhysicalContainedIn": 0,
        }
        view = self._view()
        results = []

        view._collect_descendants(
            0,
            {0: [child]},
            {1: child},
            ignore_rules=[],
            depth=1,
            results=results,
        )

        assert results == [(1, child)]


class TestDetermineStatus:
    """Tests for _determine_status logic."""

    def _view(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        return _bare_view(BaseModuleTableView)

    def test_matched_bay_and_type(self):
        import types

        view = self._view()
        assert view._determine_status(types.SimpleNamespace(id=1), types.SimpleNamespace(id=1), "S1") == "Matched"

    def test_no_bay(self):
        import types

        view = self._view()
        assert view._determine_status(None, types.SimpleNamespace(id=1), "S1") == "No Bay"

    def test_no_type(self):
        import types

        view = self._view()
        assert view._determine_status(types.SimpleNamespace(id=1), None, "S1") == "No Type"

    def test_unmatched_fallback(self):
        view = self._view()
        assert view._determine_status(None, None, "S1") == "No Bay"


@pytest.mark.django_db
class TestBuildRowSerialMismatch:
    """Tests for serial mismatch detection and can_update_serial flag in _build_row."""

    def _view(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        view = _bare_view(BaseModuleTableView)
        view._device_manufacturer = None
        return view

    def _make_installed_rows(
        self,
        installed_serial,
        *,
        installed_model="XCM-7s-b",
        matched_model="XCM-7s-b",
    ):
        """Create a real device-level bay, installed module, and matched module type."""
        from netbox_librenms_plugin.tests.conftest import (
            install_module,
            make_device_with_module_bays,
            make_module_type,
        )

        device = make_device_with_module_bays("build-row-serial", ["Slot 1"])
        installed = install_module(device, "Slot 1", installed_model, serial=installed_serial)
        if installed_model == matched_model:
            matched_type = installed.module_type
        else:
            matched_type = make_module_type(matched_model)
        module_bays = {bay.name: bay for bay in device.modulebays.filter(module__isnull=True)}
        module_types = {matched_type.model: matched_type}
        return installed, module_bays, module_types

    def _make_item(self, model_name="XCM-7s-b", serial="NS225161205"):
        return {
            "entPhysicalModelName": model_name,
            "entPhysicalSerialNum": serial,
            "entPhysicalName": "Slot 1",
            "entPhysicalDescr": "",
            "entPhysicalClass": "module",
            "entPhysicalIndex": 100,
        }

    @pytest.mark.parametrize(("raw_serial", "expected"), [(123456, "123456"), (0, "0")])
    def test_numeric_inventory_serial_is_preserved_as_text(self, raw_serial, expected):
        """LibreNMS JSON may decode all-digit serials as numbers; row construction must not crash or discard zero."""
        view = self._view()
        item = self._make_item(serial=raw_serial)
        item["_source"] = "oob"  # the real informational-row path needs no bay/type fixtures

        row = view._build_row(item, {}, {}, {})

        assert row["serial"] == expected

    def test_serial_match_sets_installed_status(self):
        """When ENTITY-MIB serial matches NetBox serial, status is Installed."""
        view = self._view()
        _installed, module_bays, module_types = self._make_installed_rows("NS225161205")

        row = view._build_row(
            self._make_item(serial="NS225161205"),
            {},
            module_bays,
            module_types,
        )

        assert row["status"] == "Installed"
        assert "row_class" not in row
        assert not row.get("can_update_serial")

    def test_installed_row_sets_update_interface_when_template_matches_exist(self):
        """Installed non-port rows expose Update Interface when standalone template matches exist."""
        from dcim.models import Interface, InterfaceTemplate

        view = self._view()
        installed, module_bays, module_types = self._make_installed_rows("NS225161205")
        for name in ("TenGigabitEthernet1/1/1", "TenGigabitEthernet1/1/2"):
            InterfaceTemplate.objects.create(module_type=installed.module_type, name=name, type="other")
            Interface.objects.create(device=installed.device, name=name, type="other")

        row = view._build_row(
            self._make_item(serial="NS225161205"),
            {},
            module_bays,
            module_types,
        )

        assert row["status"] == "Installed"
        assert row["can_update_interface_binding"] is True
        assert row["adoptable_interface_count"] == 2

    def test_count_adoptable_template_interfaces_uses_vc_aware_names(self):
        from dcim.models import Interface, InterfaceTemplate

        from netbox_librenms_plugin.tests.conftest import (
            install_module,
            make_module_bay,
            make_virtual_chassis_members,
        )

        view = self._view()
        _virtual_chassis, members = make_virtual_chassis_members("build-row-vc", count=3)
        device = members[2]
        make_module_bay(device, "Slot 1")
        module = install_module(device, "Slot 1", "VC-AWARE-MODULE")
        InterfaceTemplate.objects.create(
            module_type=module.module_type,
            name="TenGigabitEthernet1/1/1",
            type="other",
        )
        Interface.objects.create(device=device, name="TenGigabitEthernet3/1/1", type="other")

        result = view._count_adoptable_template_interfaces(module)

        assert result == 1

    def test_serial_mismatch_sets_can_update_serial(self):
        """When serials differ, can_update_serial=True and installed_module_id set."""
        view = self._view()
        installed, module_bays, module_types = self._make_installed_rows("TESTSRL")

        row = view._build_row(
            self._make_item(serial="NS225161205"),
            {},
            module_bays,
            module_types,
        )

        assert row["status"] == "Serial Mismatch"
        assert "row_class" not in row
        assert row.get("can_update_serial") is True
        assert row.get("installed_module_id") == installed.pk

    def test_empty_netbox_serial_flags_mismatch(self):
        """When NetBox serial is empty but LibreNMS has one, status is Serial Mismatch."""
        view = self._view()
        _installed, module_bays, module_types = self._make_installed_rows("")

        row = view._build_row(
            self._make_item(serial="NS225161205"),
            {},
            module_bays,
            module_types,
        )

        assert row["status"] == "Serial Mismatch"
        assert row.get("can_update_serial")
        assert row.get("can_replace")

    def test_oob_row_short_circuits_before_host_matching(self):
        """An OOB-controller item whose model/name WOULD match a host bay+type must not be compared against the host: it short-circuits to a neutral read-only row (status 'OOB', '-' bay/type, no action flags) before any bay/type/status resolution runs."""
        view = self._view()
        # This bay+type would produce a "Serial Mismatch"/"Installed" match for a host row,
        # so a regression that drops the early return would surface a host status here.
        _installed, module_bays, module_types = self._make_installed_rows("TESTSRL")

        oob_item = self._make_item(serial="NS225161205")
        oob_item["_source"] = "oob"
        assert view._match_module_bay(oob_item, {}, module_bays).bay is module_bays["Slot 1"]

        row = view._build_row(
            oob_item,
            {},
            module_bays,
            module_types,
        )

        # Host matching never ran, so the row carries neutral bay/type/status and no actions.
        assert row["_source"] == "oob"
        assert row["status"] == "OOB"
        assert row["module_bay"] == "-"
        assert row["module_type"] == "-"
        assert row["module_bay_id"] is None
        assert row["module_type_id"] is None
        assert row["can_install"] is False
        for flag in ("can_replace", "can_update_serial", "can_update_interface_binding"):
            assert not row.get(flag)
        for key in ("model_suggestion", "type_suggestion", "module_type_create", "installed_module_id"):
            assert key not in row

    def test_oob_row_with_integrating_ancestor_still_reports_oob(self):
        """An OOB item that also looks like an integrated-child duplicate must stay 'OOB', not flip to 'Integrated'."""
        view = self._view()
        oob_item = self._make_item(serial="NS225161205")
        oob_item["_source"] = "oob"
        oob_item["entPhysicalContainedIn"] = 1
        ancestor = {
            "entPhysicalName": "P",
            "entPhysicalIndex": 1,
            "entPhysicalClass": "xioModule",
            "entPhysicalModelName": "XCM-7s-b",
            "entPhysicalSerialNum": "NS225161205",
            "entPhysicalContainedIn": 0,
        }
        index_map = {1: ancestor, 100: oob_item}
        assert view._find_integrating_ancestor(oob_item, index_map, plain_context()) is ancestor

        row = view._build_row(oob_item, index_map, {}, {})

        assert row["status"] == "OOB"
        assert row["_source"] == "oob"
        # OOB returns before the integrated-child check even consults the ancestor.

    def test_type_mismatch_sets_type_mismatch_status(self):
        """When installed module type differs from LibreNMS type, status is Type Mismatch."""
        view = self._view()
        # The installed and matched rows use different real module types.
        _installed, module_bays, module_types = self._make_installed_rows(
            "S1",
            installed_model="INSTALLED-XCM-7S-B",
            matched_model="XCM-7s-b",
        )

        row = view._build_row(
            self._make_item(model_name="XCM-7s-b", serial="NS225161205"),
            {},
            module_bays,
            module_types,
        )

        assert row["status"] == "Type Mismatch"
        assert "row_class" not in row

    def test_type_mismatch_sets_can_replace(self):
        """Type Mismatch row has can_replace=True and installed_module_id set."""
        view = self._view()
        installed, module_bays, module_types = self._make_installed_rows(
            "S1",
            installed_model="INSTALLED-XCM-7S-B",
            matched_model="XCM-7s-b",
        )

        row = view._build_row(
            self._make_item(model_name="XCM-7s-b", serial="NS225161205"),
            {},
            module_bays,
            module_types,
        )

        assert row.get("can_replace") is True
        assert row.get("installed_module_id") == installed.pk

    def test_serial_mismatch_also_sets_can_replace(self):
        """Serial Mismatch rows also get can_replace=True (same type)."""
        view = self._view()
        _installed, module_bays, module_types = self._make_installed_rows("TESTSRL")

        row = view._build_row(
            self._make_item(serial="NS225161205"),
            {},
            module_bays,
            module_types,
        )

        assert row["status"] == "Serial Mismatch"
        assert row.get("can_replace") is True
        assert row.get("can_update_serial") is True

    def test_same_type_same_serial_no_replace(self):
        """Clean Installed row has neither can_replace nor can_update_serial."""
        view = self._view()
        _installed, module_bays, module_types = self._make_installed_rows("NS225161205")

        row = view._build_row(
            self._make_item(serial="NS225161205"),
            {},
            module_bays,
            module_types,
        )

        assert row["status"] == "Installed"
        assert not row.get("can_replace")
        assert not row.get("can_update_serial")

    def test_librenms_dash_serial_with_empty_installed_gives_installed(self):
        """LibreNMS serial '-' normalizes to empty; both empty -> Installed, not mismatch."""
        view = self._view()
        _installed, module_bays, module_types = self._make_installed_rows("")

        row = view._build_row(
            self._make_item(serial="-"),
            {},
            module_bays,
            module_types,
        )

        assert row["status"] == "Installed"
        assert "row_class" not in row
        assert not row.get("can_update_serial")

    def test_librenms_dash_serial_with_real_installed_gives_installed(self):
        """LibreNMS serial '-' normalizes to empty; only NetBox has serial -> no mismatch."""
        view = self._view()
        _installed, module_bays, module_types = self._make_installed_rows("REAL123")

        row = view._build_row(
            self._make_item(serial="-"),
            {},
            module_bays,
            module_types,
        )

        assert row["status"] == "Installed"
        assert "row_class" not in row
        assert not row.get("can_update_serial")

    @pytest.mark.parametrize("placeholder", ["BUILTIN", "none", "null", "unspecified", "Not Available"])
    def test_a_placeholder_librenms_serial_is_no_serial_mismatch(self, placeholder):
        """A serial that names no hardware must not offer to overwrite the blank NetBox serial."""
        view = self._view()
        _installed, module_bays, module_types = self._make_installed_rows("")

        row = view._build_row(self._make_item(serial=placeholder), {}, module_bays, module_types)

        assert row["status"] == "Installed"
        assert not row.get("can_update_serial")


@pytest.mark.django_db
class TestDetectSerialConflicts:
    """Tests for BaseModuleTableView._detect_serial_conflicts()."""

    def _view(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        return _bare_view(BaseModuleTableView)

    def _make_module(self, tag, serial):
        from netbox_librenms_plugin.tests.conftest import install_module, make_device_with_module_bays

        device = make_device_with_module_bays(f"serial-conflict-{tag}", ["Slot 1"])
        return install_module(device, "Slot 1", f"SERIAL-CONFLICT-{tag}", serial=serial)

    def test_rows_without_a_usable_serial_do_no_query(self, django_assert_num_queries):
        """A blank or placeholder serial carries no identity, so it must not cost a query."""
        view = self._view()
        table_data = [{"serial": "", "status": "Installed"}, {"serial": "n/a", "status": "No Bay"}]
        with django_assert_num_queries(0):
            view._detect_serial_conflicts(table_data)
        assert "serial_conflict_module" not in table_data[0]
        assert "serial_conflict_module" not in table_data[1]

    @pytest.mark.parametrize("placeholder", ["BUILTIN", "none", "Not Available"])
    def test_a_placeholder_serial_names_no_installed_module(self, placeholder):
        """A NetBox module stored with a placeholder serial is not the part another row reports."""
        view = self._view()
        self._make_module(f"placeholder-{len(placeholder)}", placeholder)
        row = {"can_install": True, "serial": placeholder, "status": "Matched"}

        view._detect_serial_conflicts([row])

        assert "serial_conflict_module" not in row
        assert row["can_install"] is True

    def test_a_row_with_no_action_flags_is_still_checked(self):
        """Identity must not depend on bay matching having succeeded — that was the defect."""
        view = self._view()
        conflict = self._make_module("nobay", "NOBAY_SERIAL")

        row = {"serial": "NOBAY_SERIAL", "status": "No Bay", "_serial_context": view._row_serial_context()}
        view._detect_serial_conflicts([row])

        assert row.get("serial_conflict_module") == conflict

    def test_conflict_detected_for_can_replace_row(self):
        """When a conflicting module exists, serial_conflict_module is set on the row."""
        view = self._view()
        conflict = self._make_module("replace", "CONFLICT_SERIAL")

        row = {
            "can_replace": True,
            "serial": "CONFLICT_SERIAL",
            "installed_module_id": conflict.pk + 1,  # different from conflict.pk
            "_serial_context": view._row_serial_context(),
        }

        view._detect_serial_conflicts([row])

        assert row.get("serial_conflict_module") == conflict
        # The table Move removes no occupant, so an occupied bay offers none; the dialog covers it.
        assert "can_move_from" not in row

    def test_no_conflict_when_conflict_is_same_module(self):
        """When the only module with the serial IS the installed module, no conflict is set."""
        view = self._view()
        # An admitted serial, so only the own-module exclusion keeps the row free of a conflict.
        conflict = self._make_module("same", "SAME-SERIAL")

        row = {
            "can_replace": True,
            "serial": "SAME-SERIAL",
            "installed_module_id": conflict.pk,  # Same as the conflicting module.
        }

        view._detect_serial_conflicts([row])

        assert "serial_conflict_module" not in row
        assert not row.get("can_move_from")

    def test_numeric_serials_are_looked_up_by_their_text(self):
        """LibreNMS sends 123 and 123.0 as JSON numbers; they are one dict key but two serials."""
        from netbox_librenms_plugin.serial_identity import SerialRules

        conflict = self._make_module("numeric-text", "123.0")
        view = _make_view()
        view._serial_rules = SerialRules.load()
        rows = [
            view._build_row({"entPhysicalIndex": index, "entPhysicalSerialNum": serial}, {}, {}, {})
            for index, serial in ((1, 123), (2, 123.0))
        ]

        view._detect_serial_conflicts(rows)

        assert [row["serial"] for row in rows] == ["123", "123.0"]
        assert "serial_conflict_module" not in rows[0]
        assert rows[1].get("serial_conflict_module") == conflict

    @pytest.mark.usefixtures("netbox_moves_modules")
    def test_conflict_detected_for_can_install_row(self):
        """Serial conflicts are also detected for empty-bay (can_install) rows."""
        from netbox_librenms_plugin.tests.conftest import make_device, make_superuser
        from netbox_librenms_plugin.tests.view_test_helpers import make_request

        from netbox_librenms_plugin.inventory_policy import load_inventory_policy

        view = self._view()
        # The Move offer reads the user's change scope, so the view needs a request.
        view.request = make_request("get", user=make_superuser())
        conflict = self._make_module("install", "CONFLICT_SERIAL")
        target = make_device("serial-conflict-install-target")
        # The table build loads the policy that its Move tokens sign.
        view._inventory_policy = load_inventory_policy(target.pk)

        row = {
            "can_install": True,
            "serial": "CONFLICT_SERIAL",
            # The Move offer checks the destination Device as the Move POST does.
            "selected_device_id": target.pk,
            "_serial_context": view._row_serial_context(),
            "_holder_other": False,
            # No installed_module_id — bay is empty
        }

        view._detect_serial_conflicts([row])

        assert row.get("serial_conflict_module") == conflict
        assert row.get("can_move_from") is True

    def test_the_move_offer_follows_the_running_netbox_version(self):
        """Below NetBox 4.7 a Move leaves the subtree behind, so the table offers it only where NetBox moves it."""
        from netbox_librenms_plugin.inventory_policy import load_inventory_policy
        from netbox_librenms_plugin.tests.conftest import make_device, make_superuser
        from django.conf import settings

        from netbox_librenms_plugin.tests.view_test_helpers import make_request

        view = self._view()
        view.request = make_request("get", user=make_superuser())
        self._make_module("version-gate", "VERSION_GATE_SERIAL")
        target = make_device("serial-conflict-version-gate-target")
        view._inventory_policy = load_inventory_policy(target.pk)
        row = {
            "can_install": True,
            "serial": "VERSION_GATE_SERIAL",
            "selected_device_id": target.pk,
            "_serial_context": view._row_serial_context(),
            "_holder_other": False,
        }

        view._detect_serial_conflicts([row])

        # NetBox moves the subtree of a module from 4.7.
        major, minor = (int(part) for part in settings.RELEASE.version.split(".")[:2])
        assert bool(row.get("can_move_from")) is ((major, minor) >= (4, 7))

    @pytest.mark.usefixtures("netbox_moves_modules")
    def test_a_holder_deleted_during_the_render_gets_no_move_offer(self):
        """Another request deletes the holder after the serial lookup; the table offers no Move for it."""
        from unittest.mock import patch

        from dcim.models import Module

        from netbox_librenms_plugin.inventory_policy import load_inventory_policy
        from netbox_librenms_plugin.serial_identity import module_subtrees
        from netbox_librenms_plugin.tests.conftest import make_device, make_superuser
        from netbox_librenms_plugin.tests.view_test_helpers import make_request

        view = self._view()
        view.request = make_request("get", user=make_superuser())
        conflict = self._make_module("deleted-holder", "DELETED_HOLDER_SERIAL")
        target = make_device("serial-conflict-deleted-holder-target")
        view._inventory_policy = load_inventory_policy(target.pk)
        row = {
            "can_install": True,
            "serial": "DELETED_HOLDER_SERIAL",
            "selected_device_id": target.pk,
            "_serial_context": view._row_serial_context(),
            "_holder_other": False,
        }

        def delete_first(pks):
            Module.objects.filter(pk=conflict.pk).delete()
            return module_subtrees(pks)

        with patch("netbox_librenms_plugin.views.base.modules_view.module_subtrees", side_effect=delete_first):
            view._detect_serial_conflicts([row])

        assert row.get("serial_conflict_module") == conflict
        assert not row.get("can_move_from")

    @pytest.mark.usefixtures("netbox_moves_modules")
    def test_move_offers_for_top_level_bays_cost_no_query_per_row(self):
        """A device-level bay has no owner module, so no holder can own it; the Move check walks no subtree per row."""
        from dcim.models import ModuleBay
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays, make_superuser
        from netbox_librenms_plugin.tests.view_test_helpers import make_request

        page = make_device_with_module_bays("move-query-page", ["Bay 1", "Bay 2", "Bay 3"])
        for number in (1, 2, 3):
            self._make_module(f"move-query-{number}", f"MOVE-QUERY-{number}")

        def count(numbers):
            from netbox_librenms_plugin.inventory_policy import load_inventory_policy

            view = self._view()
            view.request = make_request("get", user=make_superuser("move-query-user"))
            # The table build loads the policy that its Move tokens sign.
            view._inventory_policy = load_inventory_policy(page.pk)
            rows = [
                {
                    "can_install": True,
                    "serial": f"MOVE-QUERY-{number}",
                    "selected_device_id": page.pk,
                    "module_bay_id": ModuleBay.objects.get(device=page, name=f"Bay {number}").pk,
                    "_serial_context": view._row_serial_context(),
                    "_holder_other": False,
                }
                for number in numbers
            ]
            with CaptureQueriesContext(connection) as queries:
                view._detect_serial_conflicts(rows)
            assert all(row.get("can_move_from") is True for row in rows)
            return len(queries.captured_queries)

        assert count([1, 2, 3]) == count([1])

    @pytest.mark.usefixtures("netbox_moves_modules")
    def test_a_move_refused_on_one_member_keeps_the_same_holders_move_to_another(self):
        """The destination check refuses per target Device, so a refusal on one member must not hide another."""
        from dcim.models import ModuleBay

        from netbox_librenms_plugin.inventory_policy import load_inventory_policy
        from netbox_librenms_plugin.tests.conftest import install_module, make_device_with_module_bays, make_superuser
        from netbox_librenms_plugin.tests.view_test_helpers import make_request

        source = make_device_with_module_bays("per-target-holder", ["Slot 1"])
        holder = install_module(source, "Slot 1", "PER-TARGET-CARD", serial="PER-TARGET-1", child_bays=["Child"])
        install_module(source, "Child", "PER-TARGET-CHILD", serial="PER-TARGET-CHILD", parent_module=holder)
        refusing = make_device_with_module_bays("per-target-refusing", ["Bay", "Held"])
        # This member already holds the identity of the holder's child, so a Move onto it refuses.
        install_module(refusing, "Held", "PER-TARGET-SIBLING", serial="PER-TARGET-CHILD")
        accepting = make_device_with_module_bays("per-target-accepting", ["Bay"])
        view = self._view()
        view.request = make_request("get", user=make_superuser("per-target-user"))
        # The table build loads the policy that its Move tokens sign.
        view._inventory_policy = load_inventory_policy(accepting.pk)
        rows = [
            {
                "can_install": True,
                "serial": "PER-TARGET-1",
                "selected_device_id": member.pk,
                "module_bay_id": ModuleBay.objects.get(device=member, name="Bay").pk,
                "_serial_context": view._row_serial_context(),
                "_holder_other": False,
            }
            for member in (refusing, accepting)
        ]

        view._detect_serial_conflicts(rows)

        assert [row.get("can_move_from") for row in rows] == [None, True]

    def test_ambiguous_when_multiple_conflicts_for_same_serial(self):
        """When multiple modules share the same serial, mark the row ambiguous instead of picking one."""
        view = self._view()
        conflict1 = self._make_module("ambiguous-a", "DUP_SERIAL")
        conflict2 = self._make_module("ambiguous-b", "DUP_SERIAL")

        row = {
            "can_replace": True,
            "serial": "DUP_SERIAL",
            "installed_module_id": max(conflict1.pk, conflict2.pk) + 1,
        }

        view._detect_serial_conflicts([row])

        assert row.get("serial_conflict_module") is None
        assert not row.get("can_move_from")
        assert row.get("serial_conflict_ambiguous") is True

    def test_three_holders_stay_ambiguous_after_the_installed_one_is_left_out(self):
        """The bay's own module is the first of three holders: two others remain, so nothing is named."""
        view = self._view()
        installed = self._make_module("triple-a", "TRIPLE-SN1")
        self._make_module("triple-b", "TRIPLE-SN1")
        self._make_module("triple-c", "TRIPLE-SN1")

        row = {"can_replace": True, "serial": "TRIPLE-SN1", "installed_module_id": installed.pk}

        view._detect_serial_conflicts([row])

        assert row.get("serial_conflict_module") is None
        assert not row.get("can_move_from")
        assert row.get("serial_conflict_ambiguous") is True

    def test_a_holder_on_the_page_device_blocks_the_install_behind_three_holders_elsewhere(self):
        """The global read stops after three holders; the holder on this device still withdraws the install."""
        from netbox_librenms_plugin.tests.conftest import install_module, make_device_with_module_bays

        view = self._view()
        for tag in "abc":
            self._make_module(f"scope-{tag}", "SCOPE-SN1")
        page = make_device_with_module_bays("serial-conflict-scope-page", ["Slot 1", "Slot 2"])
        install_module(page, "Slot 1", "SERIAL-CONFLICT-scope-page", serial="SCOPE-SN1")
        context = view._row_serial_context()
        row, unassigned = (
            {
                "can_install": True,
                "serial": serial,
                "selected_device_id": page.pk,
                "_serial_context": context,
                "_install": {"never_installable": "", "unlinked_optic": False, "fit_refusal": "", "serial": serial},
            }
            for serial in ("SCOPE-SN1", "SCOPE-SN2")
        )

        # Each row gets its own call: a second open serial would keep the global read going past three holders.
        view._detect_serial_conflicts([row])
        view._detect_serial_conflicts([unassigned])

        assert row.get("serial_conflict_ambiguous") is True
        assert (row["install_held"], unassigned["install_held"]) == (True, False)

    def test_can_install_no_serial_not_flagged(self, django_assert_num_queries):
        """A can_install row with no serial is not checked for conflicts."""
        view = self._view()
        row = {"can_install": True, "serial": "-"}
        with django_assert_num_queries(0):
            view._detect_serial_conflicts([row])
        assert "serial_conflict_module" not in row


class TestInventoryIgnoreRuleMatchesName:
    """Tests for InventoryIgnoreRule.matches_name() — all four match types."""

    def _rule(self, match_type, pattern, require_serial=True):
        from netbox_librenms_plugin.models import InventoryIgnoreRule

        return InventoryIgnoreRule(match_type=match_type, pattern=pattern, require_serial_match_parent=require_serial)

    # --- ends_with ---

    def test_ends_with_optics_idprom(self):
        assert self._rule("ends_with", "IDPROM").matches_name("Optics0/0/0/0-IDPROM") is True

    def test_ends_with_fan_idprom(self):
        assert self._rule("ends_with", "IDPROM").matches_name("0/FT0-FT IDPROM") is True

    def test_ends_with_chassis_idprom(self):
        assert self._rule("ends_with", "IDPROM").matches_name("Rack 0-Chassis IDPROM") is True

    def test_ends_with_case_insensitive(self):
        assert self._rule("ends_with", "IDPROM").matches_name("Optics0/0/0/0-idprom") is True

    def test_ends_with_no_match(self):
        assert self._rule("ends_with", "IDPROM").matches_name("Optics0/0/0/0") is False

    def test_ends_with_idprom_in_middle(self):
        assert self._rule("ends_with", "IDPROM").matches_name("IDPROM-Optics0/0/0/0") is False

    # --- starts_with ---

    def test_starts_with_match(self):
        assert self._rule("starts_with", "Optics").matches_name("Optics0/0/0/0") is True

    def test_starts_with_no_match(self):
        assert self._rule("starts_with", "Optics").matches_name("0/FT0") is False

    def test_starts_with_case_insensitive(self):
        assert self._rule("starts_with", "OPTICS").matches_name("optics0/0/0/0") is True

    # --- contains ---

    def test_contains_match(self):
        assert self._rule("contains", "IDPROM").matches_name("Rack 0-Chassis IDPROM") is True

    def test_contains_middle_match(self):
        assert self._rule("contains", "IDPROM").matches_name("IDPROM-Optics0/0/0/0") is True

    def test_contains_case_insensitive(self):
        assert self._rule("contains", "IDPROM").matches_name("chassis-idprom") is True

    def test_contains_no_match(self):
        assert self._rule("contains", "IDPROM").matches_name("Optics0/0/0/0") is False

    # --- regex ---

    def test_regex_match(self):
        assert self._rule("regex", r"-IDPROM$").matches_name("Optics0/0/0/0-IDPROM") is True

    def test_regex_no_match(self):
        assert self._rule("regex", r"-IDPROM$").matches_name("Optics0/0/0/0") is False

    def test_regex_complex_pattern(self):
        assert self._rule("regex", r"^0/FT\d+-FT IDPROM$").matches_name("0/FT0-FT IDPROM") is True

    # --- edge cases ---

    def test_empty_name(self):
        assert self._rule("ends_with", "IDPROM").matches_name("") is False

    def test_none_name(self):
        assert self._rule("ends_with", "IDPROM").matches_name(None) is False


@pytest.mark.django_db
class TestModelMatchesDeviceTypeRule:
    """A model_matches_device_type rule reads no pattern, the same as serial_matches_device."""

    @staticmethod
    def _rule(**fields):
        from netbox_librenms_plugin.models import InventoryIgnoreRule

        InventoryIgnoreRule.objects.all().delete()
        return InventoryIgnoreRule.objects.create(
            name="Fixed-platform built-in units",
            match_type="model_matches_device_type",
            action="transparent",
            **fields,
        )

    def test_clean_needs_no_pattern(self):
        rule = self._rule(pattern="  ")
        assert rule.pattern == ""

    def test_clean_rejects_the_include_action(self):
        from django.core.exceptions import ValidationError

        from netbox_librenms_plugin.models import InventoryIgnoreRule

        rule = InventoryIgnoreRule(name="Include by model", match_type="model_matches_device_type", action="include")
        with pytest.raises(ValidationError) as excinfo:
            rule.full_clean()
        assert set(excinfo.value.message_dict) == {"action"}

    def test_list_view_shows_a_dash_for_pattern_and_serial_match(self, client):
        from django.urls import reverse

        from netbox_librenms_plugin.tests.conftest import make_superuser

        self._rule(pattern="", require_serial_match_parent=True)
        client.force_login(make_superuser("model-rule-list-user"))

        response = client.get(reverse("plugins:netbox_librenms_plugin:inventoryignorerule_list"))

        assert response.status_code == 200
        (row,) = response.context["table"].rows
        dash = '<span class="text-muted">\u2014</span>'
        assert str(row.get_cell("pattern")) == dash
        assert str(row.get_cell("require_serial_match_parent")) == dash

    def test_detail_view_shows_a_dash_for_pattern_and_serial_match(self, client):
        from netbox_librenms_plugin.tests.conftest import make_superuser

        rule = self._rule(pattern="", require_serial_match_parent=True)
        client.force_login(make_superuser("model-rule-detail-user"))

        response = client.get(rule.get_absolute_url())

        assert response.status_code == 200
        # The pattern, the serial match flag and the three blank filters.
        assert response.content.decode().count('<td><span class="text-muted">\u2014</span></td>') == 5


@pytest.mark.django_db
def test_the_ancestor_serial_guard_compares_under_the_target_module_rules():
    """A master rule that strips "TAG " must not make a member's card and its child one part."""
    from dcim.models import Device, DeviceType, Manufacturer, VirtualChassis

    from netbox_librenms_plugin.inventory_policy import load_inventory_policy
    from netbox_librenms_plugin.models import InventoryIgnoreRule, NormalizationRule
    from netbox_librenms_plugin.tests.conftest import make_virtual_chassis_members
    from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView, _check_ignore_rules

    chassis, (master, member) = make_virtual_chassis_members("ancestor-guard-context")
    vendor = Manufacturer.objects.create(name="Ancestor guard vendor", slug="ancestor-guard-vendor")
    master_type = DeviceType.objects.create(manufacturer=vendor, model="Ancestor Master", slug="ancestor-master")
    Device.objects.filter(pk=master.pk).update(device_type=master_type)
    VirtualChassis.objects.filter(pk=chassis.pk).update(master=master)
    NormalizationRule.objects.create(
        scope="serial", manufacturer=vendor, match_pattern=r"^TAG (.+)$", replacement=r"\1"
    )
    InventoryIgnoreRule.objects.create(
        name="Card IDPROM", match_type="ends_with", pattern="IDPROM", action="skip", require_serial_match_parent=True
    )
    card = {
        "entPhysicalIndex": 1,
        "entPhysicalName": "Card",
        "entPhysicalSerialNum": "ABC123",
        "entPhysicalContainedIn": 0,
    }
    child = {
        "entPhysicalIndex": 2,
        "entPhysicalName": "Card IDPROM",
        "entPhysicalSerialNum": "TAG ABC123",
        "entPhysicalContainedIn": 1,
    }
    # Only the member's own maker strips "MEM ", so this pair is one part only under the member's rules.
    NormalizationRule.objects.create(
        scope="serial", manufacturer=member.device_type.manufacturer, match_pattern=r"^MEM (.+)$", replacement=r"\1"
    )
    member_card = {**card, "entPhysicalIndex": 3, "entPhysicalSerialNum": "XYZ789"}
    member_child = {**child, "entPhysicalIndex": 4, "entPhysicalSerialNum": "MEM XYZ789", "entPhysicalContainedIn": 3}
    items = [card, child, member_card, member_child]
    index_map = {item["entPhysicalIndex"]: item for item in items}
    policy = load_inventory_policy(member.pk)

    context, _ = BaseModuleTableView._build_inventory_ignore_contexts(policy.page_device, items, [], policy)
    actions = [
        _check_ignore_rules(item, parent, context["ignore_rules"], index_map, context["device_identity"])
        for item, parent in ((child, card), (member_child, member_card))
    ]

    assert policy.chassis_serial_context().manufacturer_id == vendor.pk
    assert member.device_type.manufacturer_id != vendor.pk
    assert actions == [None, "skip"]


class TestCheckIgnoreRules:
    """Tests for the _check_ignore_rules() module-level function."""

    def _rule(self, match_type="ends_with", pattern="IDPROM", require_serial=True, action="skip"):
        from netbox_librenms_plugin.models import InventoryIgnoreRule

        return InventoryIgnoreRule(
            match_type=match_type, pattern=pattern, require_serial_match_parent=require_serial, action=action
        )

    def _check(self, item, parent_item, rules, index_map=None, device_serial="", type_models=()):
        from netbox_librenms_plugin.views.base.modules_view import DeviceIdentity, _check_ignore_rules
        from netbox_librenms_plugin.serial_identity import plain_context

        return _check_ignore_rules(
            item,
            parent_item,
            rules,
            index_map,
            DeviceIdentity(
                device_serial,
                frozenset(type_models),
                serial_context=plain_context(),
                module_serial_context=plain_context(),
            ),
        )

    def test_match_with_serial_match_skips(self):
        """Item matches rule name AND serial matches parent → should be skipped."""
        item = {"entPhysicalName": "Optics0/0/0/0-IDPROM", "entPhysicalSerialNum": "ABC123"}
        parent = {"entPhysicalName": "Optics0/0/0/0", "entPhysicalSerialNum": "ABC123"}
        assert self._check(item, parent, [self._rule()]) == "skip"

    def test_match_with_serial_mismatch_not_skipped(self):
        """Name matches but serial differs from parent → NOT skipped (could be real module)."""
        item = {"entPhysicalName": "Optics0/0/0/0-IDPROM", "entPhysicalSerialNum": "XYZ999"}
        parent = {"entPhysicalName": "Optics0/0/0/0", "entPhysicalSerialNum": "ABC123"}
        assert self._check(item, parent, [self._rule()]) is None

    @pytest.mark.parametrize("placeholder", ["BUILTIN", "none", "Not Available"])
    def test_a_shared_placeholder_serial_is_no_parent_match(self, placeholder):
        """Two rows that both report no serial are not one part, so the serial check fails."""
        item = {"entPhysicalName": "Optics0/0/0/0-IDPROM", "entPhysicalSerialNum": placeholder}
        parent = {"entPhysicalName": "Optics0/0/0/0", "entPhysicalSerialNum": placeholder}
        assert self._check(item, parent, [self._rule()]) is None

    @pytest.mark.parametrize("placeholder", ["BUILTIN", "none", "Not Available"])
    def test_a_placeholder_device_serial_matches_no_row(self, placeholder):
        """A device without a real serial must not claim a row that also reports none."""
        rule = self._rule(match_type="serial_matches_device", pattern="", action="transparent")
        item = {"entPhysicalName": "0/RP0/CPU0", "entPhysicalSerialNum": placeholder}
        assert self._check(item, None, [rule], device_serial=placeholder) is None

    def test_match_with_no_parent_not_skipped(self):
        """Name matches, require_serial=True, but no parent → conservative: NOT skipped."""
        item = {"entPhysicalName": "Optics0/0/0/0-IDPROM", "entPhysicalSerialNum": "ABC123"}
        assert self._check(item, None, [self._rule()]) is None

    def test_match_no_serial_require_false_skips(self):
        """require_serial_match_parent=False → skipped on name match alone."""
        item = {"entPhysicalName": "Optics0/0/0/0-IDPROM", "entPhysicalSerialNum": ""}
        parent = {"entPhysicalName": "Optics0/0/0/0", "entPhysicalSerialNum": "ABC123"}
        assert self._check(item, parent, [self._rule(require_serial=False)]) == "skip"

    def test_no_matching_rule_not_skipped(self):
        """Name does not match any rule → NOT skipped."""
        item = {"entPhysicalName": "Optics0/0/0/0", "entPhysicalSerialNum": "ABC123"}
        parent = {"entPhysicalName": "Rack 0", "entPhysicalSerialNum": "ABC123"}
        assert self._check(item, parent, [self._rule()]) is None

    def test_empty_rules_not_skipped(self):
        """Empty rules list → nothing skipped."""
        item = {"entPhysicalName": "Optics0/0/0/0-IDPROM", "entPhysicalSerialNum": "ABC123"}
        parent = {"entPhysicalName": "Optics0/0/0/0", "entPhysicalSerialNum": "ABC123"}
        assert self._check(item, parent, []) is None

    def test_item_serial_empty_not_skipped_when_serial_required(self):
        """Item has empty serial → can't confirm match → NOT skipped."""
        item = {"entPhysicalName": "Optics0/0/0/0-IDPROM", "entPhysicalSerialNum": ""}
        parent = {"entPhysicalName": "Optics0/0/0/0", "entPhysicalSerialNum": "ABC123"}
        assert self._check(item, parent, [self._rule()]) is None

    def test_first_matching_rule_wins(self):
        """First rule that matches and satisfies serial check is used; later rules ignored."""
        rule_skip = self._rule(require_serial=False)
        rule_serial = self._rule(require_serial=True)
        item = {"entPhysicalName": "Optics0/0/0/0-IDPROM", "entPhysicalSerialNum": ""}
        parent = {"entPhysicalName": "Optics0/0/0/0", "entPhysicalSerialNum": "ABC123"}
        # rule_skip (require_serial=False) matches first → should skip
        assert self._check(item, parent, [rule_skip, rule_serial]) == "skip"

    def test_ancestor_walk_skips_when_grandparent_serial_matches(self):
        """IOS-XR case: IDPROM is child of empty-serial Mother Board, but grandparent serial matches."""
        # Mirrors actual 8201-SYS data: 0/RP0/CPU0-Base Board IDPROM (idx=7)
        # parent=Mother Board (idx=30, serial=''), grandparent=0/RP0/CPU0 (idx=1, serial='FOC0000A0AA')
        grandparent = {
            "entPhysicalIndex": 1,
            "entPhysicalName": "0/RP0/CPU0",
            "entPhysicalSerialNum": "FOC0000A0AA",
            "entPhysicalContainedIn": 0,
        }
        parent = {
            "entPhysicalIndex": 30,
            "entPhysicalName": "0/RP0/CPU0-Mother Board",
            "entPhysicalSerialNum": "",
            "entPhysicalContainedIn": 1,
        }
        item = {
            "entPhysicalIndex": 7,
            "entPhysicalName": "0/RP0/CPU0-Base Board IDPROM",
            "entPhysicalSerialNum": "FOC0000A0AA",
            "entPhysicalContainedIn": 30,
        }
        index_map = {1: grandparent, 30: parent, 7: item}
        assert self._check(item, parent, [self._rule()], index_map=index_map) == "skip"

    @pytest.mark.parametrize(("parent_serial", "action"), [("AB-12", None), ("", "skip"), ("BUILTIN", "skip")])
    def test_ancestor_walk_stops_at_the_first_reported_serial(self, parent_serial, action):
        """A parent that reports a serial without an identity stops the walk; a blank or placeholder one does not."""
        grandparent = {"entPhysicalIndex": 1, "entPhysicalSerialNum": "ABC123", "entPhysicalContainedIn": 0}
        parent = {"entPhysicalIndex": 30, "entPhysicalSerialNum": parent_serial, "entPhysicalContainedIn": 1}
        item = {
            "entPhysicalIndex": 7,
            "entPhysicalName": "Board-IDPROM",
            "entPhysicalSerialNum": "ABC123",
            "entPhysicalContainedIn": 30,
        }
        index_map = {1: grandparent, 30: parent, 7: item}
        assert self._check(item, parent, [self._rule()], index_map=index_map) == action

    def test_a_child_that_reports_the_short_serial_text_of_its_parent_is_not_skipped(self):
        """Serials fail closed: equal serial text without an identity does not satisfy the serial guard."""
        from netbox_librenms_plugin.serial_identity import is_identity, plain_context

        item = {"entPhysicalName": "Optics0/0/0/0-IDPROM", "entPhysicalSerialNum": "AB-12"}
        parent = {"entPhysicalName": "Optics0/0/0/0", "entPhysicalSerialNum": "AB-12"}
        assert is_identity("AB-12", plain_context()) is False
        assert self._check(item, parent, [self._rule()]) is None

    @pytest.mark.parametrize("parent_serial", ["AB-12", ""])
    def test_the_ancestor_walk_stops_at_the_same_parent_after_anonymization(self, parent_serial):
        from netbox_librenms_plugin.data_shapes.anonymize import anonymize_recording
        from netbox_librenms_plugin.serial_identity import display, is_identity
        from netbox_librenms_plugin.views.base.modules_view import _serial_matches_an_ancestor

        rows = [
            {"entPhysicalIndex": 1, "entPhysicalSerialNum": "ABC123", "entPhysicalContainedIn": 0},
            {"entPhysicalIndex": 30, "entPhysicalSerialNum": parent_serial, "entPhysicalContainedIn": 1},
            {
                "entPhysicalIndex": 7,
                "entPhysicalName": "Board-IDPROM",
                "entPhysicalSerialNum": "ABC123",
                "entPhysicalContainedIn": 30,
            },
        ]
        live = {"device_id": 1, "responses": {"GET /api/v0/inventory/1/all": {"inventory": rows}}}
        anonymized = anonymize_recording(live, salt="walk")

        def matches(recording):
            items = next(iter(recording["responses"].values()))["inventory"]
            index_map = {item["entPhysicalIndex"]: item for item in items}
            return _serial_matches_an_ancestor(index_map[7], index_map[30], index_map, plain_context())

        assert matches(live) is (parent_serial == "")
        assert matches(anonymized) is matches(live)
        if parent_serial:
            parent = next(iter(anonymized["responses"].values()))["inventory"][1]["entPhysicalSerialNum"]
            assert display(parent) and not is_identity(parent, plain_context())

    def test_ancestor_walk_stops_at_non_matching_serial(self):
        """Ancestor walk stops at first non-empty serial; if it doesn't match → NOT skipped."""
        grandparent = {
            "entPhysicalIndex": 1,
            "entPhysicalName": "Chassis",
            "entPhysicalSerialNum": "DIFFERENT_SN",
            "entPhysicalContainedIn": 0,
        }
        parent = {
            "entPhysicalIndex": 30,
            "entPhysicalName": "Board",
            "entPhysicalSerialNum": "",
            "entPhysicalContainedIn": 1,
        }
        item = {
            "entPhysicalIndex": 7,
            "entPhysicalName": "Board-IDPROM",
            "entPhysicalSerialNum": "FOC0000A0AA",
            "entPhysicalContainedIn": 30,
        }
        index_map = {1: grandparent, 30: parent, 7: item}
        assert self._check(item, parent, [self._rule()], index_map=index_map) is None

    def test_serial_matches_device_transparent(self):
        """serial_matches_device rule with action=transparent returns 'transparent'."""
        rule = self._rule(match_type="serial_matches_device", pattern="", action="transparent")
        item = {"entPhysicalName": "0/RP0/CPU0", "entPhysicalSerialNum": "FOC0000A0AA", "entPhysicalIndex": 5}
        assert self._check(item, None, [rule], device_serial="FOC0000A0AA") == "transparent"

    def test_serial_matches_device_skip(self):
        """serial_matches_device rule with action=skip returns 'skip'."""
        rule = self._rule(match_type="serial_matches_device", pattern="", action="skip")
        item = {"entPhysicalName": "0/RP0/CPU0", "entPhysicalSerialNum": "FOC0000A0AA"}
        assert self._check(item, None, [rule], device_serial="FOC0000A0AA") == "skip"

    def test_numeric_serial_matches_device_after_normalization(self):
        """Numeric ENTITY serials use the same text normalization as the device serial."""
        rule = self._rule(match_type="serial_matches_device", pattern="", action="transparent")
        item = {"entPhysicalName": "0/RP0/CPU0", "entPhysicalSerialNum": 123456}

        assert self._check(item, None, [rule], device_serial="123456") == "transparent"

    def test_serial_matches_device_no_match(self):
        """serial_matches_device: item serial differs from device serial → no match."""
        rule = self._rule(match_type="serial_matches_device", pattern="", action="transparent")
        item = {"entPhysicalName": "Optics0/0/0/0", "entPhysicalSerialNum": "XCVR001"}
        assert self._check(item, None, [rule], device_serial="FOC0000A0AA") is None

    def test_serial_matches_device_empty_device_serial(self):
        """serial_matches_device: device serial empty → no match (defensive)."""
        rule = self._rule(match_type="serial_matches_device", pattern="", action="transparent")
        item = {"entPhysicalName": "0/RP0/CPU0", "entPhysicalSerialNum": "FOC0000A0AA"}
        assert self._check(item, None, [rule], device_serial="") is None

    def test_serial_matches_device_empty_item_serial(self):
        """serial_matches_device: item serial empty → no match (defensive)."""
        rule = self._rule(match_type="serial_matches_device", pattern="", action="transparent")
        item = {"entPhysicalName": "0/RP0/CPU0", "entPhysicalSerialNum": ""}
        assert self._check(item, None, [rule], device_serial="FOC0000A0AA") is None

    def test_serial_matches_device_fires_when_parent_is_chassis(self):
        """serial_matches_device: matches when direct parent has class='chassis'."""
        rule = self._rule(match_type="serial_matches_device", pattern="", action="transparent")
        item = {"entPhysicalName": "0/RP0/CPU0", "entPhysicalSerialNum": "FOC0000A0AA"}
        chassis = {"entPhysicalName": "Rack 0", "entPhysicalClass": "chassis"}
        assert self._check(item, chassis, [rule], device_serial="FOC0000A0AA") == "transparent"

    def test_serial_matches_device_skipped_when_parent_is_container(self):
        """Verify serial_matches_device does not promote an item below a container to chassis-level matching."""
        rule = self._rule(match_type="serial_matches_device", pattern="", action="transparent")
        item = {"entPhysicalName": "0/0", "entPhysicalSerialNum": "FOC2349N4UN"}
        slot_container = {"entPhysicalName": "Rack 0-Line Card Slot 0", "entPhysicalClass": "container"}
        assert self._check(item, slot_container, [rule], device_serial="FOC2349N4UN") is None

    def test_serial_matches_device_skipped_when_parent_is_module(self):
        """serial_matches_device: does NOT match when parent is a module."""
        rule = self._rule(match_type="serial_matches_device", pattern="", action="transparent")
        item = {"entPhysicalName": "Submodule", "entPhysicalSerialNum": "ABC123"}
        parent_module = {"entPhysicalName": "Parent", "entPhysicalClass": "module"}
        assert self._check(item, parent_module, [rule], device_serial="ABC123") is None

    def test_model_matches_device_type_fires_at_chassis_level(self):
        """A built-in unit that carries the chassis PID matches when it is top-level or a direct chassis child."""
        rule = self._rule(match_type="model_matches_device_type", pattern="", action="transparent")
        item = {"entPhysicalClass": "module", "entPhysicalName": "module R0", "entPhysicalModelName": " C8500L-8S4X "}
        chassis = {"entPhysicalName": "Chassis", "entPhysicalClass": "chassis"}
        assert self._check(item, None, [rule], type_models={"c8500l-8s4x"}) == "transparent"
        assert self._check(item, chassis, [rule], type_models={"c8500l-8s4x"}) == "transparent"

    def test_model_matches_device_type_skipped_when_parent_is_module(self):
        """A module that carries the chassis PID below another module is a real FRU."""
        rule = self._rule(match_type="model_matches_device_type", pattern="", action="skip")
        item = {"entPhysicalClass": "module", "entPhysicalName": "0/0", "entPhysicalModelName": "C8500L-8S4X"}
        parent_module = {"entPhysicalName": "module 0", "entPhysicalClass": "module"}
        assert self._check(item, parent_module, [rule], type_models={"c8500l-8s4x"}) is None

    def test_model_matches_device_type_never_matches_the_chassis(self):
        """The chassis entity carries the PID too, but it is the device and not a built-in unit."""
        rule = self._rule(match_type="model_matches_device_type", pattern="", action="transparent")
        item = {"entPhysicalClass": "chassis", "entPhysicalName": "Chassis", "entPhysicalModelName": "C8500L-8S4X"}
        assert self._check(item, None, [rule], type_models={"c8500l-8s4x"}) is None

    def test_model_matches_device_type_ignores_a_placeholder_model(self):
        """A placeholder model is no model, so it cannot equal the device type."""
        rule = self._rule(match_type="model_matches_device_type", pattern="", action="transparent")
        item = {"entPhysicalClass": "module", "entPhysicalName": "module F0", "entPhysicalModelName": "N/A"}
        assert self._check(item, None, [rule], type_models={"n/a"}) is None

    def test_model_matches_device_type_ignores_the_name_and_serial(self):
        """The rule reads no pattern, so neither the name nor require_serial_match_parent applies."""
        rule = self._rule(match_type="model_matches_device_type", pattern="module", action="transparent")
        item = {"entPhysicalClass": "module", "entPhysicalName": "module F0", "entPhysicalModelName": "OTHER-PID"}
        assert self._check(item, None, [rule], device_serial="SN1", type_models={"c8500l-8s4x"}) is None

    def test_transparent_action_returned_for_name_rule(self):
        """A name-based rule with action=transparent returns 'transparent'."""
        rule = self._rule(match_type="ends_with", pattern="IDPROM", require_serial=False, action="transparent")
        item = {"entPhysicalName": "Optics0/0/0/0-IDPROM", "entPhysicalSerialNum": "ABC123"}
        assert self._check(item, None, [rule]) == "transparent"


@pytest.mark.django_db
class TestModelMatchesDeviceTypeOnFixedIosXe:
    """A fixed IOS XE router reports its built-in units as chassis-level modules that carry the chassis PID."""

    BUILT_IN_UNITS = (1000, 7000, 9000)
    PROMOTED = (1040, 1280, 7058)

    @pytest.fixture
    def server_keys(self, settings, librenms_server):
        return _two_server_keys(settings, librenms_server, "iosxe-fixed")

    @staticmethod
    def _recording():
        from netbox_librenms_plugin.data_shapes.recordings_store import load_recording

        recording = load_recording("iosxe-subinterfaces")
        inventory = recording["responses"][f"GET /api/v0/inventory/{recording['device_id']}/all"]["inventory"]
        return recording, {entity["entPhysicalIndex"]: entity for entity in inventory}

    @staticmethod
    def _device(name, *, model=None, part_number=""):
        from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays

        device = make_device_with_module_bays(name, [])
        device_type = device.device_type
        device_type.model = model or device_type.model
        device_type.part_number = part_number
        device_type.save()
        return device

    @staticmethod
    def _transparent_rule():
        from netbox_librenms_plugin.models import InventoryIgnoreRule

        InventoryIgnoreRule.objects.create(
            name="Fixed-platform built-in units",
            match_type="model_matches_device_type",
            pattern="",
            action="transparent",
        )

    @staticmethod
    def _refresh_depths(device, server_key):
        """POST a Modules refresh through the real view and return each rendered row's depth by index."""
        return {row["ent_physical_index"]: row["depth"] for row in _refresh_module_rows(device, server_key)}

    def _build_depths(self, device, inventory):
        rows = _run_build_context_real(_make_view(), inventory, device)
        return {row["ent_physical_index"]: row["depth"] for row in rows}

    def test_refresh_hides_the_built_in_units_and_promotes_their_children(self, librenms_server, server_keys):
        from netbox_librenms_plugin.tests.conftest import map_device_to_librenms

        recording, entities = self._recording()
        librenms_server.load_recording(recording)
        server_key, _ = server_keys
        chassis_model = entities[1]["entPhysicalModelName"]
        assert {entities[idx]["entPhysicalModelName"] for idx in self.BUILT_IN_UNITS} == {chassis_model}
        device = self._device("iosxe-fixed-refresh", model=chassis_model)
        map_device_to_librenms(device, recording["device_id"], server_key=server_key)

        without_rule = self._refresh_depths(device, server_key)
        self._transparent_rule()
        with_rule = self._refresh_depths(device, server_key)

        assert {idx: without_rule[idx] for idx in self.BUILT_IN_UNITS} == dict.fromkeys(self.BUILT_IN_UNITS, 0)
        assert {idx: without_rule[idx] for idx in self.PROMOTED} == dict.fromkeys(self.PROMOTED, 1)
        assert not set(self.BUILT_IN_UNITS) & set(with_rule)
        assert {idx: with_rule[idx] for idx in self.PROMOTED} == dict.fromkeys(self.PROMOTED, 0)
        assert set(with_rule) == set(without_rule) - set(self.BUILT_IN_UNITS)

    def test_the_part_number_matches_without_regard_to_case(self):
        _recording, entities = self._recording()
        device = self._device("iosxe-fixed-part-number", part_number=entities[1]["entPhysicalModelName"].lower())
        self._transparent_rule()

        depths = self._build_depths(device, list(entities.values()))

        assert not set(self.BUILT_IN_UNITS) & set(depths)
        assert {idx: depths[idx] for idx in self.PROMOTED} == dict.fromkeys(self.PROMOTED, 0)

    def test_another_device_type_keeps_the_built_in_units(self):
        _recording, entities = self._recording()
        device = self._device("iosxe-fixed-other-type", model="ISR4451-X/K9", part_number="ISR4451-X")
        self._transparent_rule()

        depths = self._build_depths(device, list(entities.values()))

        assert {idx: depths[idx] for idx in self.BUILT_IN_UNITS} == dict.fromkeys(self.BUILT_IN_UNITS, 0)

    def test_a_module_below_another_module_is_not_matched(self):
        from copy import deepcopy

        _recording, entities = self._recording()
        chassis_model = entities[1]["entPhysicalModelName"]
        inventory = deepcopy(list(entities.values()))
        # A subslot module that reports the chassis PID: on a modular router this is a real FRU.
        inventory.append(
            {
                **deepcopy(entities[1040]),
                "entPhysicalIndex": 1041,
                "entPhysicalContainedIn": 1040,
                "entPhysicalName": "nested unit",
                "entPhysicalModelName": chassis_model,
            }
        )
        device = self._device("iosxe-fixed-nested", model=chassis_model)
        self._transparent_rule()

        depths = self._build_depths(device, inventory)

        assert depths[1040] == 0
        assert depths[1041] == 1

    @staticmethod
    def _nxos_inventory(slot_parent=1):
        """A Nexus 93180YC-FX shape: the built-in line card sits in a slot container under the chassis."""
        pid = "N9K-C93180YC-FX"
        rows = [
            (1, 0, "chassis", "Nexus9000 C93180YC-FX Chassis", pid),
            (5, 1, "module", "Supervisor Module-1", "N9K-SUP-FIXED"),
            (10, slot_parent, "container", "LinecardSlot-1", "ModuleSlot"),
            (22, 10, "module", "Module-1 48x10/25G/32G + 6x40/100G Ethernet/FC Module", pid),
            (30, 22, "port", "Linecard-1 Port-1", "Linecard-Port"),
            (40, 30, "module", "Transceiver(slot:1-port:1)", "SFP-10G-SR"),
        ]
        return [
            {
                "entPhysicalIndex": index,
                "entPhysicalContainedIn": parent,
                "entPhysicalClass": phys_class,
                "entPhysicalName": name,
                "entPhysicalDescr": name,
                "entPhysicalModelName": model,
                "entPhysicalSerialNum": "FDO25080APL" if model == pid else "",
                "entPhysicalParentRelPos": 0,
            }
            for index, parent, phys_class, name, model in rows
        ]

    def test_a_built_in_unit_behind_a_slot_container_is_matched(self):
        device = self._device("nxos-fixed-slot", model="N9K-C93180YC-FX")
        inventory = self._nxos_inventory()

        without_rule = self._build_depths(device, inventory)
        self._transparent_rule()
        with_rule = self._build_depths(device, inventory)

        # The serial-less port cage only holds the transceiver, so it is never a row.
        assert 30 not in without_rule
        assert 30 not in with_rule
        assert (without_rule[22], without_rule[40]) == (0, 1)
        assert 22 not in with_rule
        assert with_rule[40] == 0

    def test_the_serial_rule_does_not_look_through_a_slot_container(self):
        """On a modular chassis a line card in a slot can share the device serial and still be a real FRU."""
        from netbox_librenms_plugin.models import InventoryIgnoreRule

        device = self._device("nxos-fixed-slot-serial", model="N9K-C93180YC-FX")
        device.serial = "FDO25080APL"
        device.save()
        InventoryIgnoreRule.objects.create(
            name="Embedded RP", match_type="serial_matches_device", pattern="", action="transparent"
        )

        depths = self._build_depths(device, self._nxos_inventory())

        assert 22 in depths

    def test_a_slot_container_under_a_module_does_not_reach_the_chassis(self):
        device = self._device("nxos-fixed-slot-under-module", model="N9K-C93180YC-FX")
        self._transparent_rule()

        depths = self._build_depths(device, self._nxos_inventory(slot_parent=5))

        assert 22 in depths

    @pytest.mark.parametrize("match_type", ["model_matches_device_type", "serial_matches_device"])
    def test_an_item_whose_parent_is_missing_is_not_chassis_level(self, match_type):
        """A parent index that the inventory does not hold is unknown topology, not the top level."""
        from netbox_librenms_plugin.models import InventoryIgnoreRule

        device = self._device(f"nxos-fixed-missing-parent-{match_type}", model="N9K-C93180YC-FX")
        device.serial = "FDO25080APL"
        device.save()
        InventoryIgnoreRule.objects.create(name="Built-in", match_type=match_type, pattern="", action="transparent")
        inventory = [row for row in self._nxos_inventory() if row["entPhysicalIndex"] != 10]

        depths = self._build_depths(device, inventory)

        assert 22 in depths

    @pytest.mark.parametrize("slot_parent", [0, 999], ids=["root-container", "missing-ancestor"])
    def test_a_slot_container_that_never_reaches_the_chassis_does_not_match(self, slot_parent):
        device = self._device(f"nxos-fixed-slot-orphan-{slot_parent}", model="N9K-C93180YC-FX")
        self._transparent_rule()

        depths = self._build_depths(device, self._nxos_inventory(slot_parent=slot_parent))

        assert 22 in depths


@pytest.mark.django_db
class TestHolderEntitiesAreNotRows:
    """A fixed NX-OS switch labels its slot, bay and port cage holders with models; none of them is a row."""

    @pytest.fixture
    def server_key(self, settings, librenms_server):
        return _two_server_keys(settings, librenms_server, "nxos-fixed")[0]

    @staticmethod
    def _shape():
        """Group the recorded entities by class, parent and serial: names and models are pseudonymized."""
        from netbox_librenms_plugin.data_shapes.recordings_store import load_recording

        recording = load_recording("nxos-fixed-linecard")
        inventory = recording["responses"][f"GET /api/v0/inventory/{recording['device_id']}/all"]["inventory"]

        def of_class(phys_class):
            return [entity for entity in inventory if entity["entPhysicalClass"] == phys_class]

        (chassis,) = of_class("chassis")
        pid = chassis["entPhysicalModelName"]
        (line_card,) = [entity for entity in of_class("module") if entity["entPhysicalModelName"] == pid]
        cages = {
            e["entPhysicalIndex"]
            for e in of_class("port")
            if e["entPhysicalContainedIn"] == line_card["entPhysicalIndex"]
        }
        shape = SimpleNamespace(
            recording=recording,
            entities={entity["entPhysicalIndex"]: entity for entity in inventory},
            pid=pid,
            line_card=line_card["entPhysicalIndex"],
            cages=cages,
            transceivers={e["entPhysicalIndex"] for e in of_class("module") if e["entPhysicalContainedIn"] in cages},
            power_supplies=of_class("powerSupply"),
            fans={e["entPhysicalIndex"] for e in of_class("fan") if e["entPhysicalModelName"]},
            containers={e["entPhysicalIndex"] for e in of_class("container")},
        )
        # The recording keeps the switch's real counts: 54 serial-less cages, 31 optics, 2 supplies, 4 fans.
        assert (len(shape.cages), len(shape.transceivers), len(shape.power_supplies), len(shape.fans)) == (54, 31, 2, 4)
        assert all(not e["entPhysicalSerialNum"] for e in of_class("port") + of_class("container"))
        return shape

    @staticmethod
    def _mapped_device(name, shape, server_key, bay_names=()):
        from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays, map_device_to_librenms

        device = make_device_with_module_bays(name, list(bay_names))
        device.device_type.model = shape.pid
        device.device_type.save()
        map_device_to_librenms(device, shape.recording["device_id"], server_key=server_key)
        return device

    def test_only_hardware_renders(self, librenms_server, server_key):
        shape = self._shape()
        librenms_server.load_recording(shape.recording)
        device = self._mapped_device("nxos-holders-rows", shape, server_key)

        depths = {row["ent_physical_index"]: row["depth"] for row in _refresh_module_rows(device, server_key)}

        assert not shape.containers & set(depths)
        assert not shape.cages & set(depths)
        psus = {e["entPhysicalIndex"] for e in shape.power_supplies}
        assert set(depths) == {shape.line_card} | shape.transceivers | psus | shape.fans
        assert {depths[idx] for idx in {shape.line_card} | psus | shape.fans} == {0}
        assert {depths[idx] for idx in shape.transceivers} == {1}

    def test_the_built_in_line_card_rule_lifts_the_transceivers_to_top_level(self, librenms_server, server_key):
        from netbox_librenms_plugin.models import InventoryIgnoreRule

        shape = self._shape()
        librenms_server.load_recording(shape.recording)
        device = self._mapped_device("nxos-holders-transparent", shape, server_key)
        InventoryIgnoreRule.objects.create(
            name="Fixed-platform line card", match_type="model_matches_device_type", pattern="", action="transparent"
        )

        depths = {row["ent_physical_index"]: row["depth"] for row in _refresh_module_rows(device, server_key)}

        assert shape.line_card not in depths
        psus = {e["entPhysicalIndex"] for e in shape.power_supplies}
        assert set(depths) == shape.transceivers | psus | shape.fans
        assert set(depths.values()) == {0}

    def test_a_regex_mapping_on_the_supply_bay_names_places_each_supply_in_its_own_bay(
        self, librenms_server, server_key
    ):
        """The bay containers carry the names the mapping reads, but only the supplies inside them claim the bays."""
        from netbox_librenms_plugin.models import ModuleBayMapping
        from netbox_librenms_plugin.tests.conftest import make_module_bay, make_module_type_with_bays

        shape = self._shape()
        librenms_server.load_recording(shape.recording)
        device = self._mapped_device("nxos-holders-psu-bays", shape, server_key)
        holder_names = {
            supply["entPhysicalIndex"]: shape.entities[supply["entPhysicalContainedIn"]]["entPhysicalName"]
            for supply in shape.power_supplies
        }
        bay_by_supply = {idx: make_module_bay(device, f"PSU {name}").name for idx, name in holder_names.items()}
        for supply in shape.power_supplies:
            make_module_type_with_bays(supply["entPhysicalModelName"])
        holder_names = "|".join(re.escape(name) for name in holder_names.values())
        ModuleBayMapping.objects.create(
            librenms_name=f"({holder_names})", librenms_class="", netbox_bay_name=r"PSU \1", is_regex=True
        )

        rows = _refresh_module_rows(device, server_key)

        bays = {row["ent_physical_index"]: row["module_bay"] for row in rows}
        assert {idx: bays[idx] for idx in bay_by_supply} == bay_by_supply
        claimed = [row["module_bay"] for row in rows if row["module_bay"] in bay_by_supply.values()]
        assert sorted(claimed) == sorted(bay_by_supply.values())

    @staticmethod
    def _responses(recording):
        device_id = recording["device_id"]
        responses = recording["responses"]
        return (
            responses[f"GET /api/v0/inventory/{device_id}/all"]["inventory"],
            responses[f"GET /api/v0/devices/{device_id}/transceivers"]["transceivers"],
            responses[f"GET /api/v0/devices/{device_id}/ports"]["ports"],
        )

    def test_a_cage_the_transceivers_api_confirms_is_an_optic(self, librenms_server, server_key):
        """The API supplies the cage's model but no serial; its evidence must still make the cage a row."""
        shape = self._shape()
        recording = deepcopy(shape.recording)
        inventory, transceivers, _ports = self._responses(recording)
        transceiver = transceivers[0]
        optic = next(e for e in inventory if e["entPhysicalIndex"] == transceiver["entity_physical_index"])
        cage = next(e for e in inventory if e["entPhysicalIndex"] == optic["entPhysicalContainedIn"])
        # This switch reports the optic only through the API, which names the cage and gives no serial.
        inventory.remove(optic)
        cage["entPhysicalModelName"] = ""
        transceiver["entity_physical_index"] = cage["entPhysicalIndex"]
        transceiver["serial"] = None
        librenms_server.load_recording(recording)
        # The line card's bay places the card, and the cage's bay comes with the card.
        (line_card,) = [e["entPhysicalName"] for e in inventory if e["entPhysicalIndex"] == shape.line_card]
        device = self._mapped_device("nxos-holders-api-optic", shape, server_key, [line_card])

        rows = {row["ent_physical_index"]: row for row in _refresh_module_rows(device, server_key)}

        assert rows[cage["entPhysicalIndex"]]["model"] == transceiver["model"]
        # The line card's branch list is what Install Branch runs.
        assert cage["entPhysicalIndex"] in {index for index, *_columns in rows[shape.line_card]["branch_rows"]}

    @pytest.mark.parametrize("cage_model", ["label", "placeholder"])
    def test_a_skipped_chassis_level_cage_hides_its_optic(self, librenms_server, server_key, cage_model):
        """A skip rule on a holder drops the holder's subtree, so the optic below it is no top-level row."""
        from netbox_librenms_plugin.models import InventoryIgnoreRule

        shape = self._shape()
        recording = deepcopy(shape.recording)
        inventory, _transceivers, _ports = self._responses(recording)
        by_index = {entity["entPhysicalIndex"]: entity for entity in inventory}
        optic_index = min(shape.transceivers)
        cage = by_index[by_index[optic_index]["entPhysicalContainedIn"]]
        (chassis,) = [entity for entity in inventory if entity["entPhysicalClass"] == "chassis"]
        cage["entPhysicalContainedIn"] = chassis["entPhysicalIndex"]
        if cage_model == "placeholder":
            cage["entPhysicalModelName"] = ""
        InventoryIgnoreRule.objects.create(
            name="Skip one cage",
            match_type=InventoryIgnoreRule.MATCH_ENDS_WITH,
            pattern=cage["entPhysicalName"],
            action=InventoryIgnoreRule.ACTION_SKIP,
            require_serial_match_parent=False,
        )
        librenms_server.load_recording(recording)
        device = self._mapped_device(f"nxos-holders-skip-{cage_model}", shape, server_key)

        indexes = {row["ent_physical_index"] for row in _refresh_module_rows(device, server_key)}

        assert optic_index not in indexes
        assert cage["entPhysicalIndex"] not in indexes
        assert shape.transceivers - {optic_index} <= indexes

    def test_a_synthetic_optic_below_a_hidden_root_cage_renders_at_top_level(self, librenms_server, server_key):
        """A transceivers API row with no entity nests under the cage its name points at; the cage is a holder."""
        shape = self._shape()
        recording = deepcopy(shape.recording)
        inventory, transceivers, ports = self._responses(recording)
        cage = {
            **deepcopy(next(e for e in inventory if e["entPhysicalIndex"] in shape.cages)),
            "entPhysicalIndex": 900000,
            "entPhysicalContainedIn": 0,
            "entPhysicalName": "Port 1/1",
            "entPhysicalDescr": "Port 1/1",
            "ifIndex": None,
        }
        inventory.append(cage)
        with_optic = {t["port_id"] for t in transceivers}
        port = next(p for p in ports if p["port_id"] not in with_optic)
        port["ifName"] = "1/1/1"
        # No entity carries this ifIndex, so the API row becomes a synthetic optic.
        port["ifIndex"] = 999999999
        transceivers.append(
            {
                **deepcopy(transceivers[0]),
                "entity_physical_index": 900001,
                "port_id": port["port_id"],
                "serial": "SN-SYN-1",
            }
        )
        librenms_server.load_recording(recording)
        device = self._mapped_device("nxos-holders-synthetic-optic", shape, server_key)

        depths = {row["ent_physical_index"]: row["depth"] for row in _refresh_module_rows(device, server_key)}

        assert cage["entPhysicalIndex"] not in depths
        assert depths[900001] == 0

    @pytest.mark.parametrize("skipped", [False, True], ids=["fan-row", "skipped-fan"])
    def test_a_synthetic_optic_never_nests_below_a_fan_named_like_its_path(self, librenms_server, server_key, skipped):
        """A fan holds no optic: "Fan 1/1" is no parent of optic 1/1/1, so a skip rule on the fan keeps the optic."""
        from netbox_librenms_plugin.models import InventoryIgnoreRule

        shape = self._shape()
        recording = deepcopy(shape.recording)
        inventory, transceivers, ports = self._responses(recording)
        fan = {
            **deepcopy(next(e for e in inventory if e["entPhysicalIndex"] in shape.fans)),
            "entPhysicalIndex": 900000,
            "entPhysicalContainedIn": 0,
            "entPhysicalName": "Fan 1/1",
            "entPhysicalSerialNum": "SN-FAN-1",
        }
        inventory.append(fan)
        with_optic = {t["port_id"] for t in transceivers}
        port = next(p for p in ports if p["port_id"] not in with_optic)
        port["ifName"] = "1/1/1"
        # No entity carries this ifIndex, so the API row becomes a synthetic optic.
        port["ifIndex"] = 999999999
        transceivers.append(
            {
                **deepcopy(transceivers[0]),
                "entity_physical_index": 900001,
                "port_id": port["port_id"],
                "serial": "SN-SYN-1",
            }
        )
        if skipped:
            InventoryIgnoreRule.objects.create(
                name="Skip one fan",
                match_type=InventoryIgnoreRule.MATCH_ENDS_WITH,
                pattern=fan["entPhysicalName"],
                action=InventoryIgnoreRule.ACTION_SKIP,
                require_serial_match_parent=False,
            )
        librenms_server.load_recording(recording)
        device = self._mapped_device(f"nxos-optic-beside-fan-{skipped}", shape, server_key)

        depths = {row["ent_physical_index"]: row["depth"] for row in _refresh_module_rows(device, server_key)}

        assert (fan["entPhysicalIndex"] in depths) is (not skipped)
        assert depths[900001] == 0

    def test_a_juniper_line_card_container_with_a_serial_keeps_its_row_and_bay(self):
        from netbox_librenms_plugin.data_shapes.recordings_store import load_recording
        from netbox_librenms_plugin.tests.conftest import make_device, make_module_bay

        recording = load_recording("junos-subinterfaces")
        inventory = recording["responses"][f"GET /api/v0/inventory/{recording['device_id']}/all"]["inventory"]
        (line_card,) = [e for e in inventory if e["entPhysicalClass"] == "container" and e["entPhysicalSerialNum"]]
        device = make_device("junos-container-line-card")
        make_module_bay(device, line_card["entPhysicalName"])

        rows = _run_build_context_real(_make_view(), inventory, device)

        row = next(row for row in rows if row["ent_physical_index"] == line_card["entPhysicalIndex"])
        assert (row["depth"], row["module_bay"]) == (0, line_card["entPhysicalName"])


class TestCollectDescendantsIgnoreRules:
    """_collect_descendants must skip items matched by ignore rules."""

    def _view(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        return _bare_view(BaseModuleTableView)

    def _rule(self, match_type="ends_with", pattern="IDPROM", require_serial=True, action="skip"):
        from netbox_librenms_plugin.models import InventoryIgnoreRule

        return InventoryIgnoreRule(
            match_type=match_type, pattern=pattern, require_serial_match_parent=require_serial, action=action
        )

    def _build_maps(self, inventory):
        children_by_parent = {}
        index_map = {}
        for item in inventory:
            p = item.get("entPhysicalContainedIn")
            if p is not None:
                children_by_parent.setdefault(p, []).append(item)
            idx = item.get("entPhysicalIndex")
            if idx is not None:
                index_map[idx] = item
        return children_by_parent, index_map

    def test_idprom_child_is_excluded(self):
        """IDPROM child of a real module must not appear in results."""
        inventory = [
            {
                "entPhysicalIndex": 1,
                "entPhysicalName": "Optics0/0/0/0",
                "entPhysicalModelName": "DP04QSDD-HE0",
                "entPhysicalSerialNum": "SER001",
                "entPhysicalContainedIn": 0,
            },
            {
                "entPhysicalIndex": 2,
                "entPhysicalName": "Optics0/0/0/0-IDPROM",
                "entPhysicalModelName": "DP04QSDD-HE0",
                "entPhysicalSerialNum": "SER001",
                "entPhysicalContainedIn": 1,
            },
        ]
        children_by_parent, index_map = self._build_maps(inventory)
        view = self._view()
        results = []
        view._collect_descendants(0, children_by_parent, index_map, [self._rule()], depth=1, results=results)
        assert len(results) == 1
        _, item = results[0]
        assert item["entPhysicalName"] == "Optics0/0/0/0"

    def test_idprom_child_descendants_also_excluded(self):
        """Nothing nested below a skipped entry should appear either."""
        inventory = [
            {
                "entPhysicalIndex": 1,
                "entPhysicalName": "Optics0/0/0/0",
                "entPhysicalModelName": "DP04QSDD-HE0",
                "entPhysicalSerialNum": "SER001",
                "entPhysicalContainedIn": 0,
            },
            {
                "entPhysicalIndex": 2,
                "entPhysicalName": "Optics0/0/0/0-IDPROM",
                "entPhysicalModelName": "DP04QSDD-HE0",
                "entPhysicalSerialNum": "SER001",
                "entPhysicalContainedIn": 1,
            },
            {
                "entPhysicalIndex": 3,
                "entPhysicalName": "Optics0/0/0/0-IDPROM-SubItem",
                "entPhysicalModelName": "DP04QSDD-HE0",
                "entPhysicalSerialNum": "SER001",
                "entPhysicalContainedIn": 2,
            },
        ]
        children_by_parent, index_map = self._build_maps(inventory)
        view = self._view()
        results = []
        view._collect_descendants(0, children_by_parent, index_map, [self._rule()], depth=1, results=results)
        names = [item["entPhysicalName"] for _, item in results]
        assert "Optics0/0/0/0" in names
        assert "Optics0/0/0/0-IDPROM" not in names
        assert "Optics0/0/0/0-IDPROM-SubItem" not in names

    def test_real_submodule_still_included(self):
        """A legitimate non-matching child remains in results."""
        inventory = [
            {
                "entPhysicalIndex": 1,
                "entPhysicalName": "0/FT0",
                "entPhysicalModelName": "FAN-1RU-PI",
                "entPhysicalSerialNum": "SER002",
                "entPhysicalContainedIn": 0,
            },
            {
                "entPhysicalIndex": 2,
                "entPhysicalName": "0/FT0-FT IDPROM",
                "entPhysicalModelName": "FAN-1RU-PI",
                "entPhysicalSerialNum": "SER002",
                "entPhysicalContainedIn": 1,
            },
            {
                "entPhysicalIndex": 3,
                "entPhysicalName": "FanBlade-0",
                "entPhysicalModelName": "BLADE-A",
                "entPhysicalSerialNum": "SER003",
                "entPhysicalContainedIn": 1,
            },
        ]
        children_by_parent, index_map = self._build_maps(inventory)
        view = self._view()
        results = []
        view._collect_descendants(0, children_by_parent, index_map, [self._rule()], depth=1, results=results)
        names = [item["entPhysicalName"] for _, item in results]
        assert "0/FT0" in names
        assert "0/FT0-FT IDPROM" not in names
        assert "FanBlade-0" in names

    def test_no_rules_includes_all(self):
        """With empty rules list, no items are filtered (regression guard)."""
        inventory = [
            {
                "entPhysicalIndex": 1,
                "entPhysicalName": "Optics0/0/0/0",
                "entPhysicalModelName": "DP04QSDD-HE0",
                "entPhysicalSerialNum": "SER001",
                "entPhysicalContainedIn": 0,
            },
            {
                "entPhysicalIndex": 2,
                "entPhysicalName": "Optics0/0/0/0-IDPROM",
                "entPhysicalModelName": "DP04QSDD-HE0",
                "entPhysicalSerialNum": "SER001",
                "entPhysicalContainedIn": 1,
            },
        ]
        children_by_parent, index_map = self._build_maps(inventory)
        view = self._view()
        results = []
        view._collect_descendants(0, children_by_parent, index_map, [], depth=1, results=results)
        names = [item["entPhysicalName"] for _, item in results]
        assert "Optics0/0/0/0" in names
        assert "Optics0/0/0/0-IDPROM" in names

    def test_transparent_item_children_promoted_to_same_depth(self):
        """Children of a transparent-matched item are promoted to the transparent item's depth."""
        inventory = [
            {
                "entPhysicalIndex": 1,
                "entPhysicalName": "Module-Chassis-IDPROM",
                "entPhysicalModelName": "CHASSIS-TYPE",
                "entPhysicalSerialNum": "SER_CHASSIS",
                "entPhysicalContainedIn": 0,
            },
            {
                "entPhysicalIndex": 2,
                "entPhysicalName": "Child-Module",
                "entPhysicalModelName": "SFP-X2",
                "entPhysicalSerialNum": "SER_SFP",
                "entPhysicalContainedIn": 1,
            },
        ]
        rule = self._rule(match_type="ends_with", pattern="IDPROM", require_serial=False, action="transparent")
        children_by_parent, index_map = self._build_maps(inventory)
        view = self._view()
        results = []
        view._collect_descendants(0, children_by_parent, index_map, [rule], depth=1, results=results)

        names = [item["entPhysicalName"] for _, item in results]
        depths = [d for d, _ in results]
        # Transparent item itself must not appear
        assert "Module-Chassis-IDPROM" not in names
        # Its child must be promoted to the same depth (1) as the transparent item would occupy
        assert "Child-Module" in names
        assert depths[names.index("Child-Module")] == 1

    def test_transparent_item_without_children_produces_no_rows(self):
        """A transparent item with no children yields nothing."""
        inventory = [
            {
                "entPhysicalIndex": 1,
                "entPhysicalName": "Leaf-IDPROM",
                "entPhysicalModelName": "LEAF-MODEL",
                "entPhysicalSerialNum": "LEAF_SER",
                "entPhysicalContainedIn": 0,
            },
        ]
        rule = self._rule(match_type="ends_with", pattern="IDPROM", require_serial=False, action="transparent")
        children_by_parent, index_map = self._build_maps(inventory)
        view = self._view()
        results = []
        view._collect_descendants(0, children_by_parent, index_map, [rule], depth=1, results=results)
        assert results == []


class TestPositionalMatchClassAware:
    """Verify positional fallback only matches bay names that suit the hardware class."""

    @staticmethod
    def _walk(item_class, slot_num, bays):
        """Drive _match_bay_by_position via a minimal inventory: chassis -> container -> item."""
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        inventory = [
            {
                "entPhysicalIndex": 1,
                "entPhysicalModelName": "REAL-CHASSIS",
                "entPhysicalClass": "chassis",
                "entPhysicalContainedIn": 0,
                "entPhysicalParentRelPos": 0,
            },
        ]
        # Add slot_num sibling containers under chassis so positional finds slot=slot_num
        for n in range(1, slot_num + 1):
            inventory.append(
                {
                    "entPhysicalIndex": 100 + n,
                    "entPhysicalModelName": "",
                    "entPhysicalClass": "container",
                    "entPhysicalContainedIn": 1,
                    "entPhysicalParentRelPos": n,
                }
            )
        item = {
            "entPhysicalIndex": 999,
            "entPhysicalModelName": "X",
            "entPhysicalClass": item_class,
            "entPhysicalContainedIn": 100 + slot_num,
            "entPhysicalParentRelPos": 0,
        }
        inventory.append(item)
        from netbox_librenms_plugin.import_utils.virtual_chassis import inventory_parents

        return BaseModuleTableView._decide_bay_by_position(item, inventory_parents(inventory), bays, frozenset()).bay

    @staticmethod
    def _bay(name, position=None):
        return SimpleNamespace(name=name, position=position)

    @staticmethod
    def _walk_port_label_fallback(item_name, slot_num, bays, ifname=None, ifdescr=None):
        """Build a topology where positional slot differs from interface label index."""
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        inventory = [
            {
                "entPhysicalIndex": 1,
                "entPhysicalModelName": "REAL-CHASSIS",
                "entPhysicalClass": "chassis",
                "entPhysicalContainedIn": 0,
                "entPhysicalParentRelPos": 0,
            },
        ]
        for n in range(1, slot_num + 1):
            inventory.append(
                {
                    "entPhysicalIndex": 100 + n,
                    "entPhysicalModelName": "",
                    "entPhysicalClass": "container",
                    "entPhysicalContainedIn": 1,
                    "entPhysicalParentRelPos": n,
                }
            )

        item = {
            "entPhysicalIndex": 999,
            "entPhysicalModelName": "SFP-10G-SR",
            "entPhysicalClass": "port",
            "entPhysicalName": item_name,
            "entPhysicalDescr": "",
            "entPhysicalContainedIn": 100 + slot_num,
            "entPhysicalParentRelPos": 0,
            "_librenms_ifname": ifname,
            "_librenms_ifdescr": ifdescr,
        }
        inventory.append(item)
        from netbox_librenms_plugin.import_utils.virtual_chassis import inventory_parents

        return BaseModuleTableView._decide_bay_by_position(item, inventory_parents(inventory), bays, frozenset()).bay

    def test_fan_does_not_match_slot_bay(self):
        """A fan (class=fan) must not land in a 'Slot 1' bay even when positional says slot 1."""
        bays = {"Slot 1": self._bay("Slot 1"), "Slot 2": self._bay("Slot 2")}
        result = self._walk("fan", 1, bays)
        assert result is None, (
            "Fan was matched to a chassis 'Slot N' bay.  Positional patterns must be "
            "class-aware: fans only match Fan / Fan Tray / FT N bays."
        )

    def test_fan_matches_fan_tray_bay(self):
        """A fan matches a 'Fan Tray N' or 'Fan N' bay."""
        bays = {"Fan Tray 1": self._bay("Fan Tray 1"), "Slot 1": self._bay("Slot 1")}
        result = self._walk("fan", 1, bays)
        assert result is bays["Fan Tray 1"]

    def test_powersupply_does_not_match_slot_bay(self):
        """A power supply must not match a 'Slot N' bay."""
        bays = {"Slot 2": self._bay("Slot 2"), "Slot 3": self._bay("Slot 3")}
        result = self._walk("powerSupply", 2, bays)
        assert result is None

    def test_powersupply_matches_psu_bay(self):
        """A PSU matches Power Supply / PSU / PEM patterns."""
        bays = {"PSU 1": self._bay("PSU 1"), "Slot 1": self._bay("Slot 1")}
        result = self._walk("powerSupply", 1, bays)
        assert result is bays["PSU 1"]

    def test_module_still_matches_slot_bay(self):
        """A module continues to match Slot/SFP/Bay/Port patterns."""
        bays = {"Slot 1": self._bay("Slot 1")}
        result = self._walk("module", 1, bays)
        assert result is bays["Slot 1"]

    def test_port_label_infers_slot_from_ifname_suffix(self):
        """Port rows should infer bay index from ifName when positional slot does not match."""
        bays = {"SFP 1": self._bay("SFP 1")}
        result = self._walk_port_label_fallback("Te1/1/1", 5, bays)
        assert result is bays["SFP 1"]

    def test_port_label_infers_slot_from_ifdescr_suffix(self):
        """Long-form labels (ifDescr) should infer the same slot index as short ifName labels."""
        bays = {"SFP 1": self._bay("SFP 1")}
        result = self._walk_port_label_fallback(
            "Port-Unknown",
            4,
            bays,
            ifname="",
            ifdescr="TenGigabitEthernet1/1/1",
        )
        assert result is bays["SFP 1"]

    def test_extract_interface_numeric_coordinates_preserves_existing_suffix_behavior(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        result = BaseModuleTableView._extract_interface_numeric_coordinates("xe-2/1/0   ")
        assert result == [2, 1, 0]

    def test_extract_port_index_from_label_preserves_existing_suffix_behavior(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        assert BaseModuleTableView._extract_port_index_from_label("Eth42   ") == 42

    def test_port_matches_typoed_bay_name_via_numeric_position(self):
        """Numeric bay positions should rescue matching when the bay name is misspelled."""
        bays = {
            "SFP 1": self._bay("SFP 1", position="1"),
            "SFP2": self._bay("SFP2", position="2"),
        }
        result = self._walk("port", 2, bays)
        assert result is bays["SFP2"]

    def test_port_matches_typoed_bay_name_via_alpha_position(self):
        """Alphabetic bay positions should map sibling order 1->A, 2->B, etc."""
        bays = {
            "SFP 1": self._bay("SFP 1", position="A"),
            "SFP2": self._bay("SFP2", position="B"),
        }
        result = self._walk("port", 2, bays)
        assert result is bays["SFP2"]

    def test_unknown_class_returns_none(self):
        """An item with an unknown / empty class doesn't get a positional guess."""
        bays = {"Slot 1": self._bay("Slot 1")}
        result = self._walk("sensor", 1, bays)
        assert result is None


class TestNoBayWarningHints:
    """`_build_no_bay_warning` distinguishes the common 'No Bay' causes."""

    def test_empty_scope_mentions_missing_templates(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        item = {"entPhysicalClass": "module", "entPhysicalModelName": "X"}
        msg = BaseModuleTableView._build_no_bay_warning(item, {})
        assert "no bay templates defined" in msg.lower()

    def test_scope_uninstalled_recommends_install_parent(self):
        """Empty scope due to an uninstalled ancestor -> hint to install parent first."""
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        item = {"entPhysicalClass": "module", "entPhysicalModelName": "X"}
        msg = BaseModuleTableView._build_no_bay_warning(item, {}, scope_uninstalled=True)
        assert "install the parent module first" in msg.lower()

    def test_suggestion_appended_when_provided(self):
        """`_build_no_bay_warning` includes the suggested mapping when one is provided."""
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        item = {"entPhysicalClass": "module"}
        suggestion = {
            "librenms_name": r"^0/(\d+)$",
            "librenms_class": "module",
            "netbox_bay_name": r"Slot \1",
            "is_regex": True,
            "example_item": "0/0",
            "example_bay": "Slot 0",
        }
        msg = BaseModuleTableView._build_no_bay_warning(item, {"Slot 0": object()}, suggestion)
        assert "0/(\\d+)" in msg
        assert "Slot \\1" in msg
        assert "0/0" in msg and "Slot 0" in msg

    def test_fan_class_hint_names_fan_bays(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        item = {"entPhysicalClass": "fan"}
        msg = BaseModuleTableView._build_no_bay_warning(item, {"Slot 1": object()})
        assert "Fan" in msg

    def test_powersupply_class_hint_names_psu_bays(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        item = {"entPhysicalClass": "powerSupply"}
        msg = BaseModuleTableView._build_no_bay_warning(item, {"Slot 1": object()})
        assert "PSU" in msg or "Power Supply" in msg or "PEM" in msg

    def test_module_class_hint_names_slot_bays(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        item = {"entPhysicalClass": "module"}
        msg = BaseModuleTableView._build_no_bay_warning(item, {"Slot 1": object()})
        assert "Slot" in msg or "SFP" in msg

    def test_port_class_hint_uses_plain_language(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        item = {"entPhysicalClass": "port"}
        msg = BaseModuleTableView._build_no_bay_warning(item, {"Slot 1": object()})
        assert "no matching bay in netbox" in msg.lower()
        assert msg.lower().count("modulebaymapping") == 1
        assert "if the names differ" in msg.lower()


class TestSuggestBayMapping:
    """`_suggest_bay_mapping` produces a regex mapping when a trailing-number bay is in scope."""

    def test_suggests_regex_when_trailing_number_matches_bay(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        item = {"entPhysicalName": "0/0", "entPhysicalClass": "module"}
        bay = SimpleNamespace(name="Slot 0")
        sug = BaseModuleTableView._suggest_bay_mapping(item, {"Slot 0": bay}, bay_shown=_shown_to_all)
        assert sug is not None
        assert sug["is_regex"] is True
        assert sug["librenms_name"] == r"^0/(\d+)$"
        assert sug["netbox_bay_name"] == r"Slot \1"
        assert sug["librenms_class"] == "module"
        assert sug["example_item"] == "0/0"
        assert sug["example_bay"] == "Slot 0"

    def test_a_hidden_bay_is_never_named_and_still_counts_for_uniqueness(self):
        from collections import ChainMap

        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        item = {"entPhysicalName": "0/0", "entPhysicalClass": "module"}
        hidden, shown = SimpleNamespace(name="Slot 0"), SimpleNamespace(name="Slot 0")

        def bay_shown(bay):
            return bay is shown

        assert BaseModuleTableView._suggest_bay_mapping(item, {"Slot 0": hidden}, bay_shown=bay_shown) is None
        # The hidden bay shares the name, so a mapping to "Slot 0" would leave the row ambiguous.
        # The shown bay comes first, so a lookup of the first bay alone would suggest it.
        scope = ChainMap({"Slot 0": shown}, {"Slot 0": hidden})
        assert BaseModuleTableView._suggest_bay_mapping(item, scope, bay_shown=bay_shown) is None
        assert BaseModuleTableView._suggest_bay_mapping(item, {"Slot 0": shown}, bay_shown=bay_shown) is not None

    def test_no_suggestion_when_no_bay_with_matching_trailing_number(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        item = {"entPhysicalName": "0/0", "entPhysicalClass": "module"}
        bay = SimpleNamespace(name="Slot 7")  # trailing 7, not 0
        sug = BaseModuleTableView._suggest_bay_mapping(item, {"Slot 7": bay}, bay_shown=_shown_to_all)
        assert sug is None

    def test_no_suggestion_when_item_has_no_trailing_number(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        item = {"entPhysicalName": "Mainboard", "entPhysicalClass": "module"}
        bay = SimpleNamespace(name="Slot 0")
        sug = BaseModuleTableView._suggest_bay_mapping(item, {"Slot 0": bay}, bay_shown=_shown_to_all)
        assert sug is None

    def test_no_suggestion_when_module_bays_empty(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        item = {"entPhysicalName": "0/0", "entPhysicalClass": "module"}
        sug = BaseModuleTableView._suggest_bay_mapping(item, {}, bay_shown=_shown_to_all)
        assert sug is None

    def test_no_suggestion_when_scope_preserved(self):
        """Verify inherited bays at the wrong hierarchy level do not produce mapping suggestions."""
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        item = {"entPhysicalName": "TenGigE0/0/0/0", "entPhysicalClass": "module"}
        bay = SimpleNamespace(name="Slot 0")
        sug = BaseModuleTableView._suggest_bay_mapping(
            item, {"Slot 0": bay}, scope_preserved=True, bay_shown=_shown_to_all
        )
        assert sug is None

    def test_no_suggestion_for_fan_when_only_slot_bays_exist(self):
        """A fan must not be suggested into a chassis line-card slot bay."""
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        item = {"entPhysicalName": "0/FT0", "entPhysicalClass": "fan"}
        bay = SimpleNamespace(name="Slot 0")
        sug = BaseModuleTableView._suggest_bay_mapping(item, {"Slot 0": bay}, bay_shown=_shown_to_all)
        assert sug is None

    def test_suggestion_for_fan_when_fan_named_bay_exists(self):
        """A fan with a fan-named bay in scope yields a fan-targeted suggestion."""
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        item = {"entPhysicalName": "0/FT0", "entPhysicalClass": "fan"}
        bay = SimpleNamespace(name="Fan Tray 0")
        sug = BaseModuleTableView._suggest_bay_mapping(item, {"Fan Tray 0": bay}, bay_shown=_shown_to_all)
        assert sug is not None
        assert "Fan Tray" in sug["netbox_bay_name"]

    def test_no_suggestion_for_powersupply_when_only_slot_bays_exist(self):
        """A power supply must not be suggested into a chassis line-card slot bay."""
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        item = {"entPhysicalName": "0/PT0-PM0", "entPhysicalClass": "powerSupply"}
        bay = SimpleNamespace(name="Slot 0")
        sug = BaseModuleTableView._suggest_bay_mapping(item, {"Slot 0": bay}, bay_shown=_shown_to_all)
        assert sug is None

    def test_suggests_letter_trail_for_carrier_child_bays(self):
        """Verify a letter trail maps Slot A to CPM A even when the prefixes differ."""
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        item = {"entPhysicalName": "Slot A", "entPhysicalClass": "cpmModule"}
        bay = SimpleNamespace(name="CPM A")
        sug = BaseModuleTableView._suggest_bay_mapping(item, {"CPM A": bay}, bay_shown=_shown_to_all)
        assert sug is not None
        assert sug["is_regex"] is True
        assert sug["librenms_name"] == r"^Slot\ ([A-Za-z]+)$"
        assert sug["netbox_bay_name"] == r"CPM \1"
        assert sug["librenms_class"] == "cpmModule"
        assert sug["example_item"] == "Slot A"
        assert sug["example_bay"] == "CPM A"

    def test_no_letter_trail_suggestion_when_no_letter_bay(self):
        """`Slot A` should NOT match `Slot 0` — bay trail must be of same kind."""
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        item = {"entPhysicalName": "Slot A", "entPhysicalClass": "cpmModule"}
        bay = SimpleNamespace(name="Slot 0")
        sug = BaseModuleTableView._suggest_bay_mapping(item, {"Slot 0": bay}, bay_shown=_shown_to_all)
        assert sug is None


class TestSuggestBayMappingFromDescr:
    """Verify description-based regex suggestions target existing bays when item names lack position data."""

    def test_juniper_mic_descr_yields_mapping(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        item = {
            "entPhysicalName": "JNP304-LMIC16-BASE",
            "entPhysicalDescr": "MIC: MRATE LMIC 16x100G/4x400G @ 0/0/*",
            "entPhysicalClass": "container",
        }
        bays = {"MIC 0": object(), "RE 0": object(), "RE 1": object()}
        sug = BaseModuleTableView._suggest_bay_mapping(item, bays, bay_shown=_shown_to_all)
        assert sug is not None
        assert sug["is_regex"] is True
        assert sug["netbox_bay_name"] == "MIC \\1"
        assert sug["example_bay"] == "MIC 0"
        # The pattern must fullmatch the original description (so the saved
        # mapping actually resolves at lookup time).
        import re as _re

        m = _re.fullmatch(sug["librenms_name"], item["entPhysicalDescr"])
        assert m is not None
        assert m.expand(sug["netbox_bay_name"]) == "MIC 0"

    def test_no_descr_match_returns_none_for_container(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        item = {
            "entPhysicalName": "X",
            "entPhysicalDescr": "no class hint here",
            "entPhysicalClass": "container",
        }
        sug = BaseModuleTableView._suggest_bay_mapping(item, {"MIC 0": object()}, bay_shown=_shown_to_all)
        assert sug is None

    def test_descr_class_with_no_matching_bay_returns_none(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        item = {
            "entPhysicalName": "X",
            "entPhysicalDescr": "FPC: line card @ 5/0/*",
            "entPhysicalClass": "container",
        }
        # Device only has MIC 0 — no FPC 5 bay → no suggestion
        sug = BaseModuleTableView._suggest_bay_mapping(item, {"MIC 0": object()}, bay_shown=_shown_to_all)
        assert sug is None

    def test_descr_fallback_preferred_over_none_for_module_class(self):
        """Verify description fallback works for module items whose names contain only model data."""
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        item = {
            "entPhysicalName": "JNP304-LMIC16-BASE",
            "entPhysicalDescr": "MIC: MRATE LMIC 16x100G/4x400G @ 1/0/*",
            "entPhysicalClass": "module",
        }
        bays = {"MIC 0": object(), "MIC 1": object()}
        sug = BaseModuleTableView._suggest_bay_mapping(item, bays, bay_shown=_shown_to_all)
        assert sug is not None
        assert sug["example_bay"] == "MIC 1"

    def test_descr_trail_fallback_for_juniper_fan_tray_controller(self):
        """Verify a fan description's trailing number suggests the matching fan tray bay."""
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        item = {
            "entPhysicalName": "JNP10008-FTC2",
            "entPhysicalDescr": "Fan Tray Controller 0",
            "entPhysicalClass": "fan",
            "entPhysicalModelName": "JNP10008-FTC2",
        }
        bays = {"Fan Tray 0": object(), "Fan Tray 1": object(), "FPC 0": object()}
        sug = BaseModuleTableView._suggest_bay_mapping(item, bays, bay_shown=_shown_to_all)
        assert sug is not None
        assert sug["is_regex"] is True
        assert sug["librenms_class"] == "fan"
        assert sug["netbox_bay_name"] == "Fan Tray \\1"
        assert sug["example_bay"] == "Fan Tray 0"
        assert sug["example_item"] == "Fan Tray Controller 0"
        # The pattern must fullmatch the descr so the saved mapping resolves at lookup time.
        import re as _re

        m = _re.fullmatch(sug["librenms_name"], item["entPhysicalDescr"])
        assert m is not None
        assert m.expand(sug["netbox_bay_name"]) == "Fan Tray 0"

    def test_descr_trail_fallback_skipped_when_descr_equals_name(self):
        """Verify description-trail fallback stays off when the description equals the authoritative name."""
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        item = {
            "entPhysicalName": "Fan Tray 9",
            "entPhysicalDescr": "Fan Tray 9",
            "entPhysicalClass": "fan",
        }
        bays = {"Fan Tray 0": object(), "Fan Tray 1": object()}
        sug = BaseModuleTableView._suggest_bay_mapping(item, bays, bay_shown=_shown_to_all)
        assert sug is None

    def test_descr_trail_fallback_respects_class_filter(self):
        """Verify description-trail fallback does not map a fan to a line-card bay."""
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        item = {
            "entPhysicalName": "JNP10008-FTC2",
            "entPhysicalDescr": "Fan Tray Controller 0",
            "entPhysicalClass": "fan",
        }
        bays = {"Slot 0": object(), "Slot 1": object()}  # no fan-named bays
        sug = BaseModuleTableView._suggest_bay_mapping(item, bays, bay_shown=_shown_to_all)
        assert sug is None


class TestSuggestTypeMapping:
    """`_suggest_type_mapping` produces a prefill dict for the ModuleTypeMapping form."""

    def test_returns_none_when_model_blank(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        assert BaseModuleTableView._suggest_type_mapping({"entPhysicalModelName": ""}, None) is None
        assert BaseModuleTableView._suggest_type_mapping({}, None) is None

    def test_returns_dict_with_librenms_model(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        item = {"entPhysicalModelName": "SFP-10G-SR", "entPhysicalDescr": "10GBASE-SR"}
        sug = BaseModuleTableView._suggest_type_mapping(item, None)
        assert sug is not None
        assert sug["librenms_model"] == "SFP-10G-SR"

    def test_description_includes_physical_descr(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        item = {"entPhysicalModelName": "SFP-10G-SR", "entPhysicalDescr": "10GBASE-SR SFP+"}
        sug = BaseModuleTableView._suggest_type_mapping(item, None)
        assert "10GBASE-SR SFP+" in sug["description"]

    def test_description_includes_bay_name_when_bay_available(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        bay = SimpleNamespace(name="SFP 1")
        item = {"entPhysicalModelName": "SFP-10G-SR", "entPhysicalDescr": "10GBASE-SR"}
        sug = BaseModuleTableView._suggest_type_mapping(item, bay)
        assert "SFP 1" in sug["description"]

    def test_description_omits_bay_name_when_no_bay(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        item = {"entPhysicalModelName": "GLC-TE", "entPhysicalDescr": "1000BaseT"}
        sug = BaseModuleTableView._suggest_type_mapping(item, None)
        assert sug is not None
        assert "bay" not in sug["description"].lower() or "fitted" not in sug["description"]

    def test_unspecified_model_produces_suggestion(self):
        """'Unspecified' is a valid librenms_model — a mapping can still be created."""
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        bay = SimpleNamespace(name="SFP 2")
        item = {"entPhysicalModelName": "Unspecified", "entPhysicalDescr": "1000BaseT"}
        sug = BaseModuleTableView._suggest_type_mapping(item, bay)
        assert sug is not None
        assert sug["librenms_model"] == "Unspecified"
        assert "SFP 2" in sug["description"]


class TestSuggestModuleTypeCreate:
    """`_suggest_module_type_create` produces a prefill dict for NetBox's native ModuleType create form."""

    def test_returns_none_when_model_blank(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        assert BaseModuleTableView._suggest_module_type_create({"entPhysicalModelName": ""}, None) is None
        assert BaseModuleTableView._suggest_module_type_create({}, None) is None

    def test_prefills_model_and_part_number(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        item = {"entPhysicalModelName": "X2-10GB-LR", "entPhysicalDescr": "10Gbase-LR"}
        sug = BaseModuleTableView._suggest_module_type_create(item, None)
        assert sug["model"] == "X2-10GB-LR"
        assert sug["part_number"] == "X2-10GB-LR"
        assert sug["description"] == "10Gbase-LR"
        assert "manufacturer" not in sug
        assert "comments" not in sug

    def test_prefills_manufacturer_pk(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        manufacturer = SimpleNamespace(pk=42)
        item = {"entPhysicalModelName": "X2-10GB-LR"}
        sug = BaseModuleTableView._suggest_module_type_create(item, manufacturer)
        assert sug["manufacturer"] == 42

    def test_truncates_long_model_to_100_and_part_number_to_50(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        long_model = "M" * 150
        item = {"entPhysicalModelName": long_model}
        sug = BaseModuleTableView._suggest_module_type_create(item, None)
        assert len(sug["model"]) == 100
        assert len(sug["part_number"]) == 50

    def test_truncates_description_to_200_and_overflow_into_comments(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        long_desc = "D" * 250
        item = {"entPhysicalModelName": "M", "entPhysicalDescr": long_desc}
        sug = BaseModuleTableView._suggest_module_type_create(item, None)
        assert len(sug["description"]) == 200
        assert sug["comments"] == long_desc

    def test_short_description_does_not_set_comments(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        item = {"entPhysicalModelName": "M", "entPhysicalDescr": "short"}
        sug = BaseModuleTableView._suggest_module_type_create(item, None)
        assert sug["description"] == "short"
        assert "comments" not in sug


class TestNoTypeWarningHints:
    """`_build_no_type_warning` mentions the missing model name."""

    def test_includes_model_name(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        msg = BaseModuleTableView._build_no_type_warning(
            {"entPhysicalModelName": "ASR-9904-FAN"}, type_shown=_shown_to_all, maker_shown=_shown_to_all
        )
        assert "ASR-9904-FAN" in msg
        assert "ModuleType" in msg

    def test_handles_missing_model_name(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        msg = BaseModuleTableView._build_no_type_warning(
            {"entPhysicalModelName": ""}, type_shown=_shown_to_all, maker_shown=_shown_to_all
        )
        assert msg  # non-empty string


@pytest.mark.django_db
class TestBuildRowModelWarning:
    """`_build_row` populates `model_warning` for No Bay / No Type rows."""

    def _view(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        v = _as_superuser(_bare_view(BaseModuleTableView))
        v._device_manufacturer = None
        return v

    def _make_rows(self, *, bay_names=(), model_names=()):
        """Create real device-level bays and module types for one row-building test."""
        from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays, make_module_type

        device = make_device_with_module_bays("build-row-model-warning", bay_names)
        module_bays = {bay.name: bay for bay in device.modulebays.filter(module__isnull=True)}
        module_types = {
            model: make_module_type(model, manufacturer=device.device_type.manufacturer) for model in model_names
        }
        return device, module_bays, module_types

    def test_no_bay_row_gets_model_warning(self):
        view = self._view()
        _device, module_bays, module_types = self._make_rows(
            bay_names=("Slot 1",),
            model_names=("ASR-FAN",),
        )
        item = {"entPhysicalName": "0/FT0", "entPhysicalClass": "fan", "entPhysicalModelName": "ASR-FAN"}
        row = view._build_row(item, {}, module_bays, module_types)
        assert row["status"] == "No Bay"
        assert "model_warning" in row
        assert row["model_warning"], "expected non-empty hint"

    def test_no_type_row_gets_model_warning(self):
        view = self._view()
        _device, module_bays, _module_types = self._make_rows(bay_names=("Slot 1",))
        item = {
            "entPhysicalName": "Slot 1",
            "entPhysicalClass": "module",
            "entPhysicalModelName": "UNKNOWN-MODEL",
        }
        row = view._build_row(item, {}, module_bays, {})
        assert row["status"] == "No Type"
        assert "UNKNOWN-MODEL" in row.get("model_warning", "")

    def test_no_type_row_carries_module_type_create_prefill(self):
        """Verify a "No Type" row includes data for the NetBox module-type creation form."""
        view = self._view()
        device, module_bays, _module_types = self._make_rows(bay_names=("Slot 1",))
        manufacturer = device.device_type.manufacturer
        item = {
            "entPhysicalName": "Slot 1",
            "entPhysicalClass": "module",
            "entPhysicalModelName": "X2-10GB-LR",
            "entPhysicalDescr": "10Gbase-LR",
        }
        row = view._build_row(item, {}, module_bays, {}, manufacturer=manufacturer)
        assert row["status"] == "No Type"
        create = row.get("module_type_create")
        assert create is not None
        assert create["model"] == "X2-10GB-LR"
        assert create["part_number"] == "X2-10GB-LR"
        assert create["manufacturer"] == manufacturer.pk
        assert create["description"] == "10Gbase-LR"

    def test_matched_row_has_no_model_warning(self):
        view = self._view()
        _device, module_bays, module_types = self._make_rows(
            bay_names=("Slot 1",),
            model_names=("M",),
        )
        item = {"entPhysicalName": "Slot 1", "entPhysicalClass": "module", "entPhysicalModelName": "M"}
        row = view._build_row(item, {}, module_bays, module_types)
        assert row["status"] == "Matched"
        assert "model_warning" not in row

    def test_no_bay_row_carries_model_suggestion_when_trailing_number_matches(self):
        """Verify a "No Bay" row includes a mapping suggestion when its number matches a bay."""
        view = self._view()
        _device, module_bays, module_types = self._make_rows(
            bay_names=("Slot 0",),
            model_names=("X",),
        )
        item = {"entPhysicalName": "0/0", "entPhysicalClass": "module", "entPhysicalModelName": "X"}
        row = view._build_row(item, {}, module_bays, module_types)
        assert row["status"] == "No Bay"
        sug = row.get("model_suggestion")
        assert sug is not None
        assert sug["librenms_name"] == r"^0/(\d+)$"
        assert sug["netbox_bay_name"] == r"Slot \1"

    def test_scope_uninstalled_no_bay_row_recommends_install_parent(self):
        """Verify an empty scope from an uninstalled ancestor recommends installing the parent module."""
        view = self._view()
        _device, module_bays, module_types = self._make_rows(model_names=("SFP-X",))
        item = {
            "entPhysicalName": "TenGigE0/0/0/0",
            "entPhysicalClass": "module",
            "entPhysicalModelName": "SFP-X",
        }
        row = view._build_row(item, {}, module_bays, module_types, scope_uninstalled=True)
        assert row["status"] == "No Bay"
        assert "install the parent module first" in row.get("model_warning", "").lower()

    def test_no_bay_empty_parent_bays_sets_no_bay_reason(self):
        """Verify an installed parent without bay templates sets no_bay_reason to empty_parent_bays."""
        view = self._view()
        _device, module_bays, module_types = self._make_rows(model_names=("SFP-10G-SR",))
        item = {
            "entPhysicalName": "TenGigE0/0/0/0",
            "entPhysicalClass": "module",
            "entPhysicalModelName": "SFP-10G-SR",
        }
        # scope_empty_installed_bays=True: installed parent has no bay templates
        row = view._build_row(
            item,
            {},
            module_bays,
            module_types,
            scope_empty_installed_bays=True,
        )
        assert row["status"] == "No Bay"
        assert row.get("no_bay_reason") == "empty_parent_bays"

    def test_no_bay_empty_parent_bays_through_intermediate_container(self):
        """Verify preserved scope still records an installed parent's missing bay templates."""
        view = self._view()
        _device, module_bays, module_types = self._make_rows(model_names=("SFP-10G-SR",))
        item = {
            "entPhysicalName": "TenGigE0/0/0/0",
            "entPhysicalClass": "module",
            "entPhysicalModelName": "SFP-10G-SR",
        }
        row = view._build_row(
            item,
            {},
            module_bays,
            module_types,
            scope_preserved=True,
            scope_empty_installed_bays=True,
        )
        assert row["status"] == "No Bay"
        assert row.get("no_bay_reason") == "empty_parent_bays"

    def test_no_bay_port_child_uses_interface_child_reason(self):
        """Port-class child rows under empty installed-parent scope should not be tagged as missing bay templates."""
        view = self._view()
        _device, module_bays, module_types = self._make_rows(model_names=("SFP-10G-SR",))
        item = {
            "entPhysicalName": "Ethernet1/1",
            "entPhysicalClass": "port",
            "entPhysicalModelName": "SFP-10G-SR",
        }
        row = view._build_row(
            item,
            {},
            module_bays,
            module_types,
            scope_empty_installed_bays=True,
        )
        assert row["status"] == "No Bay"
        assert row.get("no_bay_reason") == "interface_child"
        assert "matching child bay is missing in netbox" in row.get("model_warning", "").lower()

    def test_port_row_sets_can_install_and_interface_hint_when_bay_matches(self):
        """Matched port rows expose install action and preserve best interface label hint."""
        view = self._view()
        _device, module_bays, module_types = self._make_rows(
            bay_names=("SFP 1",),
            model_names=("SFP-10G-SR",),
        )

        item = {
            "entPhysicalName": "SFP 1",
            "entPhysicalClass": "port",
            "entPhysicalModelName": "SFP-10G-SR",
            "_librenms_ifname": "Te1/1/1",
            "_librenms_ifdescr": "TenGigabitEthernet1/1/1",
            "_librenms_port_id": 1234,
        }

        row = view._build_row(item, {}, module_bays, module_types)

        assert row["can_install"] is True
        assert row["interface_name_hint"] == "Te1/1/1"
        assert row["librenms_port_id"] == 1234
        assert row["librenms_ifname"] == "Te1/1/1"
        assert row["librenms_ifdescr"] == "TenGigabitEthernet1/1/1"

    def test_no_bay_default_scope_empty_flag_does_not_set_reason(self):
        """Without scope_empty_installed_bays, plain empty scope gives no reason tag."""
        view = self._view()
        _device, module_bays, module_types = self._make_rows(model_names=("SFP-10G-SR",))
        item = {
            "entPhysicalName": "TenGigE0/0/0/0",
            "entPhysicalClass": "module",
            "entPhysicalModelName": "SFP-10G-SR",
        }
        # Default scope_empty_installed_bays=False could be an unmatched ancestor.
        row = view._build_row(item, {}, module_bays, module_types)
        assert row["status"] == "No Bay"
        assert "no_bay_reason" not in row

    def test_no_bay_with_bays_in_scope_does_not_set_no_bay_reason(self):
        """When module_bays is non-empty (just no match), no_bay_reason is absent."""
        view = self._view()
        _device, module_bays, module_types = self._make_rows(
            bay_names=("Slot 1",),
            model_names=("X",),
        )
        item = {
            "entPhysicalName": "0/5",
            "entPhysicalClass": "module",
            "entPhysicalModelName": "X",
        }
        row = view._build_row(item, {}, module_bays, module_types)
        assert row["status"] == "No Bay"
        assert "no_bay_reason" not in row

    def test_no_bay_scope_uninstalled_does_not_set_no_bay_reason(self):
        """scope_uninstalled=True is a different root cause; no_bay_reason absent."""
        view = self._view()
        _device, module_bays, module_types = self._make_rows(model_names=("SFP-X",))
        item = {
            "entPhysicalName": "TenGigE0/0/0/0",
            "entPhysicalClass": "module",
            "entPhysicalModelName": "SFP-X",
        }
        row = view._build_row(item, {}, module_bays, module_types, scope_uninstalled=True)
        assert row["status"] == "No Bay"
        assert "no_bay_reason" not in row


@pytest.mark.django_db
class TestModelIncompleteFlag:
    """Verify the real inventory path flags incomplete installed module types."""

    @staticmethod
    def _row(rows, name):
        return next(row for row in rows if row["name"] == name)

    def test_first_missing_child_bay_flags_the_installed_module_type(self, settings, librenms_server):
        """The first qualifying child supplies all incomplete-model metadata."""
        from netbox_librenms_plugin.tests.conftest import (
            install_module,
            make_device_with_module_bays,
            make_module_type,
        )

        device = make_device_with_module_bays("model-incomplete", ["Slot 1"])
        installed_module = install_module(device, "Slot 1", "PARENT-MODULE", serial="PARENT-SERIAL")
        make_module_type("CHILD-MODULE-A")
        make_module_type("CHILD-MODULE-B")
        inventory = [
            {
                "entPhysicalIndex": 1,
                "entPhysicalName": "Slot 1",
                "entPhysicalModelName": "PARENT-MODULE",
                "entPhysicalClass": "module",
                "entPhysicalDescr": "Installed parent module",
                "entPhysicalContainedIn": 0,
                "entPhysicalSerialNum": "PARENT-SERIAL",
                "entPhysicalParentRelPos": 1,
            },
            {
                "entPhysicalIndex": 2,
                "entPhysicalName": "Daughter Bay 1",
                "entPhysicalModelName": "CHILD-MODULE-A",
                "entPhysicalClass": "module",
                "entPhysicalDescr": "First daughter module",
                "entPhysicalContainedIn": 1,
                "entPhysicalSerialNum": "CHILD-SERIAL-A",
                "entPhysicalParentRelPos": 1,
            },
            {
                "entPhysicalIndex": 3,
                "entPhysicalName": "Backup Socket B",
                "entPhysicalModelName": "CHILD-MODULE-B",
                "entPhysicalClass": "module",
                "entPhysicalDescr": "Second daughter module",
                "entPhysicalContainedIn": 1,
                "entPhysicalSerialNum": "CHILD-SERIAL-B",
                "entPhysicalParentRelPos": 2,
            },
        ]

        view = _real_api_view(settings, librenms_server, librenms_id=101)
        rows = _run_build_context_real(view, inventory, device)
        parent_row = self._row(rows, "Slot 1")
        first_child_row = self._row(rows, "Daughter Bay 1")
        second_child_row = self._row(rows, "Backup Socket B")
        module_type = installed_module.module_type

        assert first_child_row["no_bay_reason"] == "empty_parent_bays"
        assert second_child_row["no_bay_reason"] == "empty_parent_bays"
        assert parent_row["model_incomplete"] is True
        assert parent_row["model_incomplete_url"] == module_type.get_absolute_url()
        assert parent_row["model_incomplete_name"] == str(module_type)
        assert parent_row["model_incomplete_target_pk"] == module_type.pk
        assert parent_row["model_incomplete_suggestion"] == {
            "name": "Daughter Bay 1",
            "position": "1",
            "label": "First daughter module",
            "librenms_name": "Daughter Bay 1",
            "librenms_class": "module",
        }

    def test_nonqualifying_child_does_not_flag_the_installed_module_type(self, settings, librenms_server):
        """A child without the missing-parent-bays reason leaves the model unflagged."""
        from netbox_librenms_plugin.tests.conftest import (
            install_module,
            make_device_with_module_bays,
            make_module_type,
        )

        device = make_device_with_module_bays("model-complete-reason", ["Slot 1"])
        install_module(device, "Slot 1", "PARENT-MODULE", serial="PARENT-SERIAL")
        make_module_type("CHILD-OPTIC")
        inventory = [
            {
                "entPhysicalIndex": 1,
                "entPhysicalName": "Slot 1",
                "entPhysicalModelName": "PARENT-MODULE",
                "entPhysicalClass": "module",
                "entPhysicalContainedIn": 0,
                "entPhysicalSerialNum": "PARENT-SERIAL",
            },
            {
                "entPhysicalIndex": 2,
                "entPhysicalName": "Ethernet1/1",
                "entPhysicalModelName": "CHILD-OPTIC",
                "entPhysicalClass": "port",
                "entPhysicalContainedIn": 1,
                "entPhysicalSerialNum": "CHILD-SERIAL",
            },
        ]

        view = _real_api_view(settings, librenms_server, librenms_id=102)
        rows = _run_build_context_real(view, inventory, device)
        parent_row = self._row(rows, "Slot 1")
        child_row = self._row(rows, "Ethernet1/1")

        # Port children use a separate reason because they need interface bay handling.
        assert child_row["no_bay_reason"] == "interface_child"
        assert not any(key.startswith("model_incomplete") for key in parent_row)

    def test_child_bay_templates_leave_the_installed_module_type_unflagged(self, settings, librenms_server):
        """An installed module type with child bay templates stays unflagged."""
        from netbox_librenms_plugin.tests.conftest import (
            install_module,
            make_device_with_module_bays,
            make_module_type,
        )

        device = make_device_with_module_bays("model-with-child-bays", ["Slot 1"])
        install_module(
            device,
            "Slot 1",
            "PARENT-MODULE",
            serial="PARENT-SERIAL",
            child_bays=["Child Bay 1"],
        )
        make_module_type("CHILD-MODULE")
        inventory = [
            {
                "entPhysicalIndex": 1,
                "entPhysicalName": "Slot 1",
                "entPhysicalModelName": "PARENT-MODULE",
                "entPhysicalClass": "module",
                "entPhysicalContainedIn": 0,
                "entPhysicalSerialNum": "PARENT-SERIAL",
            },
            {
                "entPhysicalIndex": 2,
                "entPhysicalName": "Missing Bay 2",
                "entPhysicalModelName": "CHILD-MODULE",
                "entPhysicalClass": "module",
                "entPhysicalContainedIn": 1,
                "entPhysicalSerialNum": "CHILD-SERIAL",
            },
        ]

        view = _real_api_view(settings, librenms_server, librenms_id=103)
        rows = _run_build_context_real(view, inventory, device)
        parent_row = self._row(rows, "Slot 1")
        child_row = self._row(rows, "Missing Bay 2")

        assert child_row["status"] == "No Bay"
        assert "no_bay_reason" not in child_row
        assert not any(key.startswith("model_incomplete") for key in parent_row)


class TestStatusIconNotesHaveAnAccessibleName:
    """An icon-only note in the status cell carries its text as an image name, not only as a title."""

    @pytest.mark.parametrize(
        ("status", "record"),
        [
            ("Matched", {"reported_parent": 7}),
            ("Name Conflict", {"name_conflict_reason": "<b>reason</b>"}),
            ("Matched", {"model_warning": "<b>warning</b>"}),
        ],
        ids=["repaired-parent", "name-conflict", "model-warning"],
    )
    def test_each_titled_icon_is_an_image_named_by_its_title(self, status, record):
        from netbox_librenms_plugin.tables.modules import LibreNMSModuleTable
        from netbox_librenms_plugin.tests.view_test_helpers import assert_titled_icons_are_named

        assert_titled_icons_are_named(LibreNMSModuleTable([]).render_status(status, record))


class TestRenderStatusNoBayOnParent:
    """render_status correctly labels child rows and parent 'Fix Model' badge."""

    def _table(self):
        from netbox_librenms_plugin.tables.modules import LibreNMSModuleTable

        return object.__new__(LibreNMSModuleTable)

    def test_no_bay_on_parent_label_for_empty_parent_bays(self):
        """Status cell shows 'No Bay on Parent' when no_bay_reason == 'empty_parent_bays'."""
        table = self._table()
        record = {"status": "No Bay", "no_bay_reason": "empty_parent_bays"}
        html = table.render_status("No Bay", record)
        assert "No Bay on Parent" in str(html)
        assert "No Bay" in str(html)  # badge text changed but still present as substring

    def test_interface_child_label_for_interface_descendants(self):
        """Status cell shows 'Missing Child Bay' for interface-like no-bay descendants."""
        table = self._table()
        record = {"status": "No Bay", "no_bay_reason": "interface_child"}
        html = table.render_status("No Bay", record)
        assert "Missing Child Bay" in str(html)

    def test_plain_no_bay_label_without_reason(self):
        """Without no_bay_reason, status cell shows plain 'No Bay'."""
        table = self._table()
        record = {"status": "No Bay"}
        html = table.render_status("No Bay", record)
        assert "No Bay on Parent" not in str(html)
        assert "No Bay" in str(html)

    def test_fix_model_badge_with_url(self):
        """Parent row with model_incomplete + model_incomplete_url renders a link badge."""
        table = self._table()
        record = {
            "status": "Installed",
            "model_incomplete": True,
            "model_incomplete_url": "/dcim/module-types/5/",
            "model_incomplete_name": "A9K-24X10GE-1G-TR",
        }
        html = str(table.render_status("Installed", record))
        assert "Fix Model" in html
        assert "/dcim/module-types/5/" in html
        assert "A9K-24X10GE-1G-TR" in html

    def test_fix_model_badge_without_url_is_span(self):
        """When model_incomplete_url is absent, badge is rendered as <span>."""
        table = self._table()
        record = {
            "status": "Installed",
            "model_incomplete": True,
            "model_incomplete_name": "SomeType",
        }
        html = str(table.render_status("Installed", record))
        assert "Fix Model" in html
        assert "<span" in html
        assert "<a " not in html

    def test_no_fix_badge_without_model_incomplete(self):
        """Normal row without model_incomplete has no Fix Model badge."""
        table = self._table()
        record = {"status": "Installed"}
        html = str(table.render_status("Installed", record))
        assert "Fix Model" not in html


@pytest.mark.django_db
class TestMatchedInterfaceLinking:
    """Rows should expose matched NetBox interface metadata and render as links."""

    def _view(self):
        from netbox_librenms_plugin.librenms_api import LibreNMSAPI
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        view = _bare_view(BaseModuleTableView)
        view._device_manufacturer = None
        view._librenms_api = object.__new__(LibreNMSAPI)
        view._librenms_api.server_key = "test-server"
        return view

    def _make_interface(self, device, name, *, port_id=None, module=None):
        from netbox_librenms_plugin.tests.conftest import make_interface
        from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping

        interface = make_interface(device, name)
        if module is not None:
            interface.module = module
            interface.save(update_fields=["module"])
        if port_id is not None:
            seed_mapping(interface, "test-server", own=port_id)
        return interface

    def test_netbox_forbids_two_interfaces_sharing_a_name_on_one_device(self):
        """
        Pin the constraint that makes the duplicate-name dedupe in _build_interface_indexes unreachable.

        _build_interface_indexes only ever receives a Device, and dcim_interface_unique_device_name
        forbids two interfaces of one device sharing a name, so its duplicate_names branch cannot
        run. If NetBox ever drops the constraint this fails, and the branch needs real coverage.
        """
        from django.db import IntegrityError, transaction

        from netbox_librenms_plugin.tests.conftest import make_device

        member = make_device("interface-index-duplicate-name")
        self._make_interface(member, "Te1/1/1", port_id=41)

        with pytest.raises(IntegrityError), transaction.atomic():
            self._make_interface(member, "Te1/1/1", port_id=42)

    def test_build_member_contexts_builds_interface_indexes_once_per_member(self):
        from netbox_librenms_plugin.tests.conftest import install_module, make_device_with_module_bays

        from netbox_librenms_plugin.tests.conftest import make_superuser
        from netbox_librenms_plugin.tests.view_test_helpers import make_request

        view = self._view()
        view.request = make_request("get", user=make_superuser())
        member = make_device_with_module_bays("interface-member-context", ["Slot 1"])
        installed = install_module(member, "Slot 1", "INTERFACE-MEMBER-CONTEXT")
        interface = self._make_interface(member, "Te1/1/1", port_id=42)
        module_interface = self._make_interface(member, "Te1/1/2", module=installed)
        context = view._build_member_contexts(member, vc_members=[], items=[{"_librenms_port_id": 42}])

        assert context[member.pk]["port_holders"] == {42: ("dcim.interface", interface.pk)}
        assert context[member.pk]["interfaces_by_pk"] == {
            interface.pk: interface,
            module_interface.pk: module_interface,
        }
        assert context[member.pk]["interfaces_by_name"] == {"Te1/1/1": interface, "Te1/1/2": module_interface}
        assert context[member.pk]["interfaces_by_module"] == {None: [interface], installed.pk: [module_interface]}
        assert context[member.pk]["viewable_interface_ids"] == {interface.pk, module_interface.pk}

    def test_attach_interface_match_sets_name_and_url(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView
        from netbox_librenms_plugin.tests.conftest import make_device

        row = {"name": "Te1/1/1", "librenms_port_id": 42}
        item = {"entPhysicalName": "Te1/1/1", "_librenms_port_id": 42}
        device = make_device("interface-attach-port-id")
        iface = self._make_interface(device, "TenGigabitEthernet1/1/1")
        context = {
            "interfaces_by_pk": {iface.pk: iface},
            "port_holders": {42: ("dcim.interface", iface.pk)},
            "viewable_interface_ids": {iface.pk},
        }

        BaseModuleTableView._attach_interface_match(row, item, context)

        assert row["matched_interface_name"] == "TenGigabitEthernet1/1/1"
        assert row["matched_interface_url"] == iface.get_absolute_url()
        assert row["matched_interface_source"] == "port_id"
        assert row["matched_interface_confidence"] == "high"

    def test_attach_interface_match_skips_oob_rows(self):
        """OOB-sourced rows must not name-match the main device's interfaces — only the main device's interfaces are indexed in the context."""
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView
        from netbox_librenms_plugin.tests.conftest import make_device

        device = make_device("interface-attach-oob")
        iface = self._make_interface(device, "TenGigabitEthernet1/1/1")
        row = {"_source": "oob", "name": "TenGigabitEthernet1/1/1", "librenms_port_id": None}
        item = {"_source": "oob", "entPhysicalName": "TenGigabitEthernet1/1/1"}
        context = {"interfaces_by_pk": {}, "interfaces_by_name": {"TenGigabitEthernet1/1/1": iface}}

        BaseModuleTableView._attach_interface_match(row, item, context)

        # No matched_interface_* key may survive for an OOB row — assert the whole payload
        # stays empty so a regression leaving matched_interface_url/source/confidence behind
        # (which would still render the row as matched) is caught.
        assert not any(key.startswith("matched_interface_") for key in row)

    def test_attach_interface_match_falls_back_to_name_lookup(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView
        from netbox_librenms_plugin.tests.conftest import make_device

        row = {
            "name": "Te1/1/1",
            "description": "desc",
            "librenms_port_id": None,
            "librenms_ifname": "TenGigabitEthernet1/1/1",
        }
        item = {"entPhysicalName": "Te1/1/1", "entPhysicalDescr": "desc", "_librenms_ifname": "TenGigabitEthernet1/1/1"}
        device = make_device("interface-attach-name")
        iface = self._make_interface(device, "TenGigabitEthernet1/1/1")
        context = {
            "interfaces_by_pk": {iface.pk: iface},
            "interfaces_by_name": {"TenGigabitEthernet1/1/1": iface},
            "port_holders": {},
            "viewable_interface_ids": {iface.pk},
        }

        BaseModuleTableView._attach_interface_match(row, item, context)

        assert row["matched_interface_name"] == "TenGigabitEthernet1/1/1"
        assert row["matched_interface_url"] == iface.get_absolute_url()
        assert row["matched_interface_source"] == "name"
        assert row["matched_interface_confidence"] == "medium"

    def test_attach_interface_match_marks_installed_row_for_interface_update(self):
        """An unbound same-name interface outside the installed module needs a binding update."""
        from netbox_librenms_plugin.tests.conftest import install_module, make_device_with_module_bays, make_superuser
        from netbox_librenms_plugin.tests.view_test_helpers import make_request
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        device = make_device_with_module_bays("interface-attach-installed", ["Slot 1"])
        installed = install_module(device, "Slot 1", "INTERFACE-ATTACH-INSTALLED")
        row = {
            "name": "Te1/1/1",
            "librenms_port_id": 42,
            "installed_module_id": installed.pk,
            # The row build found the installed module to be the row's own module.
            "_own_module": True,
        }
        item = {"entPhysicalName": "Te1/1/1", "_librenms_port_id": 42, "_librenms_ifname": "TenGigabitEthernet1/1/1"}
        iface = self._make_interface(device, "TenGigabitEthernet1/1/1")
        view = self._view()
        view.request = make_request("get", user=make_superuser())
        context = view._build_member_contexts(device, vc_members=[], items=[item])[device.pk]
        assert context["port_holders"] == {}

        BaseModuleTableView._attach_interface_match(row, item, context)

        assert row["matched_interface_id"] == iface.pk
        assert row["matched_interface_source"] == "name"
        assert row["matched_interface_module_id"] is None
        assert row["can_update_interface_binding"] is True

    def test_attach_interface_match_ignores_missing_port(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        row = {"name": "Te1/1/1", "librenms_port_id": None}
        context = {"interfaces_by_pk": {}, "port_holders": {}}

        BaseModuleTableView._attach_interface_match(row, {"entPhysicalName": "Te1/1/1"}, context)

        assert "matched_interface_name" not in row
        assert "matched_interface_url" not in row

    def test_render_name_links_to_matched_interface(self):
        from netbox_librenms_plugin.tables.modules import LibreNMSModuleTable

        table = object.__new__(LibreNMSModuleTable)
        html = str(
            table.render_name(
                "Te1/1/1",
                {
                    "depth": 1,
                    "matched_interface_name": "TenGigabitEthernet1/1/1",
                    "matched_interface_url": "/dcim/interfaces/100/",
                    "matched_interface_source": "port_id",
                    "matched_interface_confidence": "high",
                },
            )
        )

        assert "TenGigabitEthernet1/1/1" in html
        assert "/dcim/interfaces/100/" in html
        assert "<a href=" in html
        assert "Matched by port id, confidence high" in html

    def test_render_module_bay_indents_child_module_rows(self):
        from netbox_librenms_plugin.tables.modules import LibreNMSModuleTable

        table = object.__new__(LibreNMSModuleTable)
        html = str(
            table.render_module_bay(
                "SFP 1",
                {
                    "depth": 1,
                    "item_class": "module",
                    "module_bay_url": "/dcim/module-bays/10/",
                },
            )
        )

        assert "└─" in html
        assert "padding-left:20px" in html
        assert "/dcim/module-bays/10/" in html

    def test_render_module_bay_indents_child_port_rows(self):
        from netbox_librenms_plugin.tables.modules import LibreNMSModuleTable

        table = object.__new__(LibreNMSModuleTable)
        html = str(
            table.render_module_bay(
                "SFP 1",
                {
                    "depth": 1,
                    "item_class": "port",
                    "module_bay_url": "/dcim/module-bays/10/",
                },
            )
        )

        assert "└─" in html
        assert "padding-left:20px" in html


@pytest.mark.django_db
class TestDeviceTypeIncompleteFlag:
    """Verify the real inventory path flags incomplete device types."""

    @staticmethod
    def _row(rows, name):
        return next(row for row in rows if row["name"] == name)

    def test_fan_without_a_candidate_bay_flags_the_device_type(self, settings, librenms_server):
        """A fan that cannot map to a slot bay supplies all device-type metadata."""
        from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays, make_module_type

        device = make_device_with_module_bays("device-type-incomplete", ["Slot 0"])
        make_module_type("FAN-MODULE")
        inventory = [
            {
                "entPhysicalIndex": 1,
                "entPhysicalName": "0/FT0",
                "entPhysicalModelName": "FAN-MODULE",
                "entPhysicalClass": "fan",
                "entPhysicalDescr": "Primary fan tray",
                "entPhysicalContainedIn": 0,
                "entPhysicalSerialNum": "FAN-SERIAL",
            }
        ]

        view = _real_api_view(settings, librenms_server, librenms_id=201)
        rows = _run_build_context_real(view, inventory, device)
        row = self._row(rows, "0/FT0")
        device_type = device.device_type

        assert row["status"] == "No Bay"
        assert "model_suggestion" not in row
        assert row["device_type_incomplete"] is True
        assert row["device_type_incomplete_url"] == device_type.get_absolute_url()
        assert row["device_type_incomplete_name"] == str(device_type)
        assert row["device_type_incomplete_target_pk"] == device_type.pk
        assert row["device_type_incomplete_suggestion"] == {
            "name": "0/FT0",
            "position": "0",
            "label": "Primary fan tray",
            "librenms_name": "0/FT0",
            "librenms_class": "fan",
        }

    def test_fan_bay_suggestion_leaves_the_device_type_unflagged(self, settings, librenms_server):
        """A fan-named bay yields a mapping suggestion instead of an incomplete flag."""
        from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays, make_module_type

        device = make_device_with_module_bays("device-type-suggestion", ["Fan Tray 0"])
        make_module_type("FAN-MODULE")
        inventory = [
            {
                "entPhysicalIndex": 1,
                "entPhysicalName": "0/FT0",
                "entPhysicalModelName": "FAN-MODULE",
                "entPhysicalClass": "fan",
                "entPhysicalDescr": "Primary fan tray",
                "entPhysicalContainedIn": 0,
                "entPhysicalSerialNum": "FAN-SERIAL",
            }
        ]

        view = _real_api_view(settings, librenms_server, librenms_id=202)
        rows = _run_build_context_real(view, inventory, device)
        row = self._row(rows, "0/FT0")

        assert row["status"] == "No Bay"
        assert row["model_suggestion"]["netbox_bay_name"] == r"Fan Tray \1"
        assert not any(key.startswith("device_type_incomplete") for key in row)

    def test_installed_fan_leaves_the_device_type_unflagged(self, settings, librenms_server):
        """An installed inventory row does not mark its device type incomplete."""
        from netbox_librenms_plugin.tests.conftest import install_module, make_device_with_module_bays

        device = make_device_with_module_bays("device-type-installed", ["Fan Tray 0"])
        install_module(device, "Fan Tray 0", "FAN-MODULE", serial="FAN-SERIAL")
        inventory = [
            {
                "entPhysicalIndex": 1,
                "entPhysicalName": "Fan Tray 0",
                "entPhysicalModelName": "FAN-MODULE",
                "entPhysicalClass": "fan",
                "entPhysicalDescr": "Primary fan tray",
                "entPhysicalContainedIn": 0,
                "entPhysicalSerialNum": "FAN-SERIAL",
            }
        ]

        view = _real_api_view(settings, librenms_server, librenms_id=203)
        rows = _run_build_context_real(view, inventory, device)
        row = self._row(rows, "Fan Tray 0")

        assert row["status"] == "Installed"
        assert not any(key.startswith("device_type_incomplete") for key in row)


class TestRenderStatusDeviceTypeIncomplete:
    """render_status renders a 'Fix Device Type' badge when device_type_incomplete is set."""

    def _table(self):
        from netbox_librenms_plugin.tables.modules import LibreNMSModuleTable

        return object.__new__(LibreNMSModuleTable)

    def test_fix_device_type_badge_with_url(self):
        table = self._table()
        record = {
            "status": "No Bay",
            "device_type_incomplete": True,
            "device_type_incomplete_url": "/dcim/device-types/7/",
            "device_type_incomplete_name": "ASR-9904",
        }
        html = str(table.render_status("No Bay", record))
        assert "Fix Device Type" in html
        assert "/dcim/device-types/7/" in html
        assert "ASR-9904" in html

    def test_fix_device_type_badge_without_url_is_span(self):
        table = self._table()
        record = {
            "status": "No Bay",
            "device_type_incomplete": True,
            "device_type_incomplete_name": "ASR-9904",
        }
        html = str(table.render_status("No Bay", record))
        assert "Fix Device Type" in html
        assert "<span" in html
        assert "<a " not in html

    def test_model_incomplete_takes_precedence_over_device_type_incomplete(self):
        """model_incomplete badge is returned before device_type_incomplete (early return)."""
        table = self._table()
        record = {
            "status": "Installed",
            "model_incomplete": True,
            "model_incomplete_url": "/dcim/module-types/5/",
            "model_incomplete_name": "A9K-24X10GE-1G-TR",
            "device_type_incomplete": True,
            "device_type_incomplete_url": "/dcim/device-types/7/",
        }
        html = str(table.render_status("Installed", record))
        assert "Fix Model" in html
        # model_incomplete returns early, so Fix Device Type not rendered
        assert "Fix Device Type" not in html

    def test_no_badge_without_either_flag(self):
        table = self._table()
        record = {"status": "No Bay"}
        html = str(table.render_status("No Bay", record))
        assert "Fix Device Type" not in html
        assert "Fix Model" not in html


# ---------------------------------------------------------------------------
# Integrated-in-parent dedupe (Nokia XIOM + integrated MDA pattern)
# ---------------------------------------------------------------------------


class TestFindIntegratingAncestor:
    """Same-serial-and-model child detection for fixed/integrated cards."""

    def _index(self, items):
        return {i["entPhysicalIndex"]: i for i in items}

    def test_finds_xiom_when_mda_shares_serial_and_model(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        xiom = {
            "entPhysicalIndex": 100,
            "entPhysicalName": "XIOM 2/x1",
            "entPhysicalClass": "xioModule",
            "entPhysicalSerialNum": "NS241462069",
            "entPhysicalModelName": "3HE18883AARB01",
            "entPhysicalContainedIn": 50,
        }
        mda = {
            "entPhysicalIndex": 200,
            "entPhysicalName": "MDA 2/x1/1",
            "entPhysicalClass": "mdaModule",
            "entPhysicalSerialNum": "NS241462069",
            "entPhysicalModelName": "3HE18883AARB01",
            "entPhysicalContainedIn": 100,
        }
        idx = self._index([xiom, mda])
        ancestor = BaseModuleTableView._find_integrating_ancestor(mda, idx, plain_context())
        assert ancestor is xiom

    def test_numeric_serial_finds_integrating_ancestor(self):
        """Numeric ENTITY serials are normalized before integrated parent/child comparison."""
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        xiom = {
            "entPhysicalIndex": 100,
            "entPhysicalClass": "xioModule",
            "entPhysicalSerialNum": 123456,
            "entPhysicalModelName": "3HE18883AARB01",
            "entPhysicalContainedIn": 0,
        }
        mda = {
            "entPhysicalIndex": 200,
            "entPhysicalClass": "mdaModule",
            "entPhysicalSerialNum": 123456,
            "entPhysicalModelName": "3HE18883AARB01",
            "entPhysicalContainedIn": 100,
        }

        assert BaseModuleTableView._find_integrating_ancestor(mda, self._index([xiom, mda]), plain_context()) is xiom

    @pytest.mark.parametrize("model", [123456, 0])
    def test_numeric_model_finds_integrating_ancestor(self, model):
        """Numeric ENTITY models are normalized on both sides of the integrated-card comparison."""
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        xiom = {
            "entPhysicalIndex": 100,
            "entPhysicalClass": "xioModule",
            "entPhysicalSerialNum": "NS241462069",
            "entPhysicalModelName": model,
            "entPhysicalContainedIn": 0,
        }
        mda = {
            "entPhysicalIndex": 200,
            "entPhysicalClass": "mdaModule",
            "entPhysicalSerialNum": "NS241462069",
            "entPhysicalModelName": model,
            "entPhysicalContainedIn": 100,
        }

        assert BaseModuleTableView._find_integrating_ancestor(mda, self._index([xiom, mda]), plain_context()) is xiom

    def test_returns_none_when_serial_differs(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        xiom = {
            "entPhysicalIndex": 100,
            "entPhysicalClass": "xioModule",
            "entPhysicalSerialNum": "AAA",
            "entPhysicalModelName": "M",
            "entPhysicalContainedIn": 0,
        }
        mda = {
            "entPhysicalIndex": 200,
            "entPhysicalClass": "mdaModule",
            "entPhysicalSerialNum": "BBB",
            "entPhysicalModelName": "M",
            "entPhysicalContainedIn": 100,
        }
        assert BaseModuleTableView._find_integrating_ancestor(mda, self._index([xiom, mda]), plain_context()) is None

    def test_returns_none_when_model_differs(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        xiom = {
            "entPhysicalIndex": 100,
            "entPhysicalClass": "xioModule",
            "entPhysicalSerialNum": "SN-XIOM",
            "entPhysicalModelName": "X",
            "entPhysicalContainedIn": 0,
        }
        mda = {
            "entPhysicalIndex": 200,
            "entPhysicalClass": "mdaModule",
            "entPhysicalSerialNum": "SN-XIOM",
            "entPhysicalModelName": "Y",
            "entPhysicalContainedIn": 100,
        }
        assert BaseModuleTableView._find_integrating_ancestor(mda, self._index([xiom, mda]), plain_context()) is None

    def test_returns_none_for_placeholder_serial(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        for placeholder in ("", "N/A", "Unknown", "-", "BUILTIN", "none", "Not Available"):
            xiom = {
                "entPhysicalIndex": 100,
                "entPhysicalClass": "xioModule",
                "entPhysicalSerialNum": placeholder,
                "entPhysicalModelName": "M",
                "entPhysicalContainedIn": 0,
            }
            mda = {
                "entPhysicalIndex": 200,
                "entPhysicalClass": "mdaModule",
                "entPhysicalSerialNum": placeholder,
                "entPhysicalModelName": "M",
                "entPhysicalContainedIn": 100,
            }
            assert (
                BaseModuleTableView._find_integrating_ancestor(mda, self._index([xiom, mda]), plain_context()) is None
            ), placeholder

    @pytest.mark.parametrize("placeholder", ["BUILTIN", "unspecified", "none", "null"])
    def test_returns_none_for_placeholder_model(self, placeholder):
        """A shared serial with a model that names nothing is no proof of one card."""
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        xiom = {
            "entPhysicalIndex": 100,
            "entPhysicalClass": "xioModule",
            "entPhysicalSerialNum": "SN-XIOM",
            "entPhysicalModelName": placeholder,
            "entPhysicalContainedIn": 0,
        }
        mda = {
            "entPhysicalIndex": 200,
            "entPhysicalClass": "mdaModule",
            "entPhysicalSerialNum": "SN-XIOM",
            "entPhysicalModelName": placeholder,
            "entPhysicalContainedIn": 100,
        }
        assert BaseModuleTableView._find_integrating_ancestor(mda, self._index([xiom, mda]), plain_context()) is None

    def test_skips_chassis_ancestor(self):
        """A chassis ancestor sharing serial (the device serial!) must NEVER be matched."""
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        chassis = {
            "entPhysicalIndex": 1,
            "entPhysicalClass": "chassis",
            "entPhysicalSerialNum": "CHASSIS-SERIAL",
            "entPhysicalModelName": "M",
            "entPhysicalContainedIn": 0,
        }
        # Module sharing chassis serial (broken vendor data) — must not be deduped.
        mod = {
            "entPhysicalIndex": 100,
            "entPhysicalClass": "module",
            "entPhysicalSerialNum": "CHASSIS-SERIAL",
            "entPhysicalModelName": "M",
            "entPhysicalContainedIn": 1,
        }
        assert BaseModuleTableView._find_integrating_ancestor(mod, self._index([chassis, mod]), plain_context()) is None

    def test_walks_through_container(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        xiom = {
            "entPhysicalIndex": 100,
            "entPhysicalClass": "xioModule",
            "entPhysicalSerialNum": "SN-XIOM",
            "entPhysicalModelName": "M",
            "entPhysicalContainedIn": 0,
        }
        container = {
            "entPhysicalIndex": 150,
            "entPhysicalClass": "container",
            "entPhysicalSerialNum": "",
            "entPhysicalModelName": "",
            "entPhysicalContainedIn": 100,
        }
        mda = {
            "entPhysicalIndex": 200,
            "entPhysicalClass": "mdaModule",
            "entPhysicalSerialNum": "SN-XIOM",
            "entPhysicalModelName": "M",
            "entPhysicalContainedIn": 150,
        }
        ancestor = BaseModuleTableView._find_integrating_ancestor(
            mda, self._index([xiom, container, mda]), plain_context()
        )
        assert ancestor is xiom

    def test_skips_non_module_classes(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        parent = {
            "entPhysicalIndex": 1,
            "entPhysicalClass": "module",
            "entPhysicalSerialNum": "FAN123",
            "entPhysicalModelName": "M",
            "entPhysicalContainedIn": 0,
        }
        fan = {
            "entPhysicalIndex": 10,
            "entPhysicalClass": "fan",
            "entPhysicalSerialNum": "FAN123",
            "entPhysicalModelName": "M",
            "entPhysicalContainedIn": 1,
        }
        assert BaseModuleTableView._find_integrating_ancestor(fan, self._index([parent, fan]), plain_context()) is None

        module = {**fan, "entPhysicalClass": "module"}
        assert (
            BaseModuleTableView._find_integrating_ancestor(module, self._index([parent, module]), plain_context())
            is parent
        )


class TestBuildRowIntegratedDedupe:
    """_build_row short-circuits to status='Integrated' when an integrating ancestor exists."""

    def test_numeric_model_reaches_the_integrated_row_path(self):
        """The production row builder normalizes numeric models before ancestor matching."""
        view = _make_view()
        xiom = {
            "entPhysicalIndex": 100,
            "entPhysicalName": "XIOM 2/x1",
            "entPhysicalClass": "xioModule",
            "entPhysicalSerialNum": "NS241462069",
            "entPhysicalModelName": 123456,
            "entPhysicalContainedIn": 0,
        }
        mda = {
            "entPhysicalIndex": 200,
            "entPhysicalName": "MDA 2/x1/1",
            "entPhysicalClass": "mdaModule",
            "entPhysicalSerialNum": "NS241462069",
            "entPhysicalModelName": 123456,
            "entPhysicalContainedIn": 100,
        }

        row = view._build_row(mda, {100: xiom, 200: mda}, {}, {})

        assert row["status"] == "Integrated"
        assert row["model"] == "123456"

    def test_mda_under_xiom_becomes_integrated(self):
        view = _make_view()
        xiom = {
            "entPhysicalIndex": 100,
            "entPhysicalName": "XIOM 2/x1",
            "entPhysicalClass": "xioModule",
            "entPhysicalSerialNum": "NS241462069",
            "entPhysicalModelName": "3HE18883AARB01",
            "entPhysicalContainedIn": 0,
        }
        mda = {
            "entPhysicalIndex": 200,
            "entPhysicalName": "MDA 2/x1/1",
            "entPhysicalClass": "mdaModule",
            "entPhysicalSerialNum": "NS241462069",
            "entPhysicalModelName": "3HE18883AARB01",
            "entPhysicalContainedIn": 100,
        }
        index_map = {100: xiom, 200: mda}
        row = view._build_row(mda, index_map, {}, {})
        assert row["status"] == "Integrated"
        assert row["integrated_in_name"] == "XIOM 2/x1"
        assert row["integrated_in_index"] == 100
        # Ensure it does not carry warnings or actionable suggestions
        assert "model_warning" not in row
        assert "module_type_create" not in row
        assert "type_suggestion" not in row
        assert row["can_install"] is False

    @pytest.mark.django_db
    def test_independent_module_still_evaluated_normally(self):
        """A module with its own serial (not matching any ancestor) takes the normal path."""
        view = _make_view()
        item = {
            "entPhysicalIndex": 200,
            "entPhysicalName": "X",
            "entPhysicalClass": "module",
            "entPhysicalSerialNum": "UNIQUE",
            "entPhysicalModelName": "MOD",
            "entPhysicalContainedIn": 100,
        }
        parent = {
            "entPhysicalIndex": 100,
            "entPhysicalClass": "module",
            "entPhysicalSerialNum": "PARENT-SERIAL",
            "entPhysicalModelName": "PARENT-MOD",
            "entPhysicalContainedIn": 0,
        }
        row = view._build_row(item, {100: parent, 200: item}, {}, {})
        assert row["status"] != "Integrated"


@pytest.mark.django_db
class TestIntegratedChildWithAShortSerial:
    """Serials fail closed: a serial without an identity never marks a child as Integrated, whatever text it repeats."""

    CHILD = 200

    def _render(self, name, child_serial):
        """Render the Modules tab of an installed card "AB-12" with one child card; return the child row and installs."""
        from django.core.cache import cache
        from django.test.signals import template_rendered

        from netbox_librenms_plugin.tests.conftest import install_module, make_device_with_module_bays
        from netbox_librenms_plugin.tests.view_test_helpers import (
            module_tab_forms,
            render_module_tab,
            trusted_module_inventory_payload,
        )
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView
        from netbox_librenms_plugin.views.mixins import CacheMixin

        # The installed parent card has the empty bay "Slot 2" that the child row matches.
        device = make_device_with_module_bays(name, ["Slot 1"])
        install_module(device, "Slot 1", "CARD-X", serial="AB-12", child_bays=["Slot 2"])
        card = {"entPhysicalClass": "module", "entPhysicalModelName": "CARD-X"}
        inventory = [
            {"entPhysicalIndex": 1, "entPhysicalClass": "chassis", "entPhysicalName": "Chassis", "entPhysicalContainedIn": 0},
            {**card, "entPhysicalIndex": 100, "entPhysicalName": "Slot 1", "entPhysicalSerialNum": "AB-12", "entPhysicalContainedIn": 1},
            {**card, "entPhysicalIndex": self.CHILD, "entPhysicalName": "Slot 2", "entPhysicalSerialNum": child_serial, "entPhysicalContainedIn": 100},
        ]  # fmt: skip
        cache_key = CacheMixin().get_cache_key(device, "inventory", "default")
        cache.set(cache_key, trusted_module_inventory_payload(device, inventory))
        tables = []

        def capture(sender, template, context, **kwargs):
            if template.name == BaseModuleTableView.partial_template_name:
                tables.append(context["module_sync"]["table"])

        template_rendered.connect(capture)
        try:
            html = render_module_tab(device)
        finally:
            template_rendered.disconnect(capture)
            cache.delete(cache_key)
        (table,) = tables
        (row,) = [row for row in table.data if row["ent_physical_index"] == self.CHILD]
        installs = [
            form
            for form in module_tab_forms(html).forms
            if "install-module" in form["action"] and form["fields"].get("ent_index") == str(self.CHILD)
        ]
        return row, installs

    @pytest.mark.parametrize("child_serial", ["AB-12", "CD-34"], ids=["same-text", "other-text"])
    def test_a_child_with_a_short_serial_stays_its_own_row(self, child_serial):
        row, installs = self._render(f"short-serial-{child_serial}", child_serial)

        assert row["status"] != "Integrated"
        assert "integrated_in_index" not in row
        # The card's serial "AB-12" has no identity, so the card is not proven and its bay takes no new module.
        assert row["_install"]["holder_other"]
        assert not installs


@pytest.mark.django_db
class TestScopePreservedAcrossIntegratedContainer:
    """Verify an integrated container passes its bay scope to children without marking the scope as preserved."""

    def test_port_under_integrated_mda_gets_scope_preserved_false(self, monkeypatch):
        """Regression: ports under integrated MDA used to lose mapping suggestions."""
        from netbox_librenms_plugin.models import ModuleBayMapping
        from netbox_librenms_plugin.tests.conftest import install_module, make_device_with_module_bays
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView, DeviceIdentity
        from netbox_librenms_plugin.serial_identity import plain_context

        view = _as_superuser(_bare_view(BaseModuleTableView))
        view._device_manufacturer = None
        view._current_device_bays = {}
        # Exact mapping so XIOM matches its bay → parent_module_id is set →
        # MDA at depth=1 sees scope_preserved=False legitimately.
        selected_device = make_device_with_module_bays("integrated-container", ["2/x1"])
        xiom_mapping = ModuleBayMapping.objects.create(
            librenms_name="XIOM 2/x1",
            librenms_class="xioModule",
            netbox_bay_name="2/x1",
            is_regex=False,
            manufacturer=selected_device.device_type.manufacturer,
        )
        view._exact_bay_mappings = [xiom_mapping]
        view._regex_bay_mappings = []
        view._norm_rules_bay = None
        view._norm_rules_type = None

        # Top-level XIOM matches a device-level bay whose installed module exposes
        # port-level child bays (x1/c1...). MDA sharing XIOM's serial+model becomes
        # integrated. Port under MDA should see scope_preserved=False so its
        # _build_row call generates a mapping suggestion.
        install_module(
            selected_device,
            "2/x1",
            "3HE18883AARB01",
            serial="NS241462069",
            child_bays=[f"x1/c{n}" for n in range(1, 5)],
        )
        device_bays, module_scoped_bays = view._get_module_bays(selected_device)
        view._module_type_ambiguities = view._get_module_type_ambiguities()
        view._carrier_install_rules = view._get_carrier_install_rules(selected_device.device_type.manufacturer)

        target_context = {
            "device_bays": device_bays,
            "all_bays": view._all_bays_scope(device_bays, module_scoped_bays),
            "module_scoped_bays": module_scoped_bays,
            "sibling_counts": {module_id: len(bays) for module_id, bays in module_scoped_bays.items()},
            "interfaces_by_pk": {},
            "interfaces_by_name": {},
            "interfaces_by_module": {},
            "port_holders": {},
            "server_key": "test-server",
            "withheld": False,
            "hidden_bay_ids": frozenset(),
        }

        xiom_item = {
            "entPhysicalIndex": 100,
            "entPhysicalName": "XIOM 2/x1",
            "entPhysicalClass": "xioModule",
            "entPhysicalSerialNum": "NS241462069",
            "entPhysicalModelName": "3HE18883AARB01",
            "entPhysicalContainedIn": 0,
        }
        mda_item = {
            "entPhysicalIndex": 200,
            "entPhysicalName": "MDA 2/x1/1",
            "entPhysicalClass": "mdaModule",
            "entPhysicalSerialNum": "NS241462069",
            "entPhysicalModelName": "3HE18883AARB01",
            "entPhysicalContainedIn": 100,
        }
        port_item = {
            "entPhysicalIndex": 300,
            "entPhysicalName": "2/x1/1/c2",
            "entPhysicalClass": "port",
            "entPhysicalSerialNum": "PR21",
            "entPhysicalModelName": "QSFP-DD",
            "entPhysicalContainedIn": 200,
        }

        index_map = {100: xiom_item, 200: mda_item, 300: port_item}

        # Capture scope_preserved arg passed to _build_row for each call
        scope_preserved_seen = []
        original_build_row = BaseModuleTableView._build_row

        def spy_build_row(self, item, idx_map, mod_bays, mod_types, **kw):
            scope_preserved_seen.append((item.get("entPhysicalIndex"), kw.get("scope_preserved")))
            return original_build_row(self, item, idx_map, mod_bays, mod_types, **kw)

        monkeypatch.setattr(BaseModuleTableView, "_build_row", spy_build_row)
        view._append_rows_for_item_context(
            table_data=[],
            item=xiom_item,
            target_context=target_context,
            index_map=index_map,
            children_by_parent={100: [mda_item], 200: [port_item]},
            ignore_rules=[],
            device_identity=DeviceIdentity(serial_context=plain_context(), module_serial_context=plain_context()),
            module_types=view._get_module_types(),
            manufacturer=selected_device.device_type.manufacturer,
            selected_device=selected_device,
            resolution_source="direct",
        )

        # Port (idx 300) under integrated MDA must NOT have scope_preserved=True
        port_calls = [sp for idx, sp in scope_preserved_seen if idx == 300]
        assert port_calls, f"Expected port to be processed, saw: {scope_preserved_seen}"
        assert port_calls[0] is False, (
            f"Port under integrated MDA should inherit parent scope_preserved=False, "
            f"got {port_calls[0]}. All calls: {scope_preserved_seen}"
        )


# ---------------------------------------------------------------------------
# Ambiguous part_number / model surfacing in the No Type warning
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestModuleTypeAmbiguityWarning:
    def _candidate(self, model, mfg_name, pk=1, url="/dcim/module-types/1/"):
        return SimpleNamespace(
            pk=pk,
            model=model,
            manufacturer=SimpleNamespace(name=mfg_name),
            get_absolute_url=lambda: url,
        )

    def test_warning_lists_candidates_when_ambiguous(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        a = self._candidate("XIOM-x2-s36-800g-qsfpdd", "Nokia", pk=1)
        b = self._candidate("XMA2-s", "Nokia", pk=2)
        msg = BaseModuleTableView._build_no_type_warning(
            {"entPhysicalModelName": "3HE18883AARB01"},
            ambiguity_candidates=[a, b],
            type_shown=_shown_to_all,
            maker_shown=_shown_to_all,
        )
        assert "3HE18883AARB01" in msg
        assert "2 ModuleTypes" in msg
        assert "Nokia / XIOM-x2-s36-800g-qsfpdd" in msg
        assert "Nokia / XMA2-s" in msg

    def test_warning_unchanged_when_no_ambiguity(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        msg = BaseModuleTableView._build_no_type_warning(
            {"entPhysicalModelName": "X"}, ambiguity_candidates=[], type_shown=_shown_to_all, maker_shown=_shown_to_all
        )
        assert "ModuleTypes sharing" not in msg
        assert "No NetBox ModuleType matches 'X'" in msg

    def test_find_ambiguity_candidates_matches_normalized_key(self):
        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.utils import preload_normalization_rules
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        a = self._candidate("XIOM-x2-s36-800g-qsfpdd", "Nokia", pk=1)
        b = self._candidate("XMA2-s", "Nokia", pk=2)
        ambiguities = {"3HE18883AA": [a, b]}
        NormalizationRule.objects.create(
            scope="module_type",
            match_pattern=r"^(3HE18883AA).+$",
            replacement=r"\1",
        )
        rules = preload_normalization_rules("module_type")

        cands = BaseModuleTableView._find_ambiguity_candidates(
            "3HE18883AARB01", ambiguities, manufacturer=None, norm_rules=rules
        )
        assert cands == [a, b]

    def test_find_ambiguity_candidates_returns_empty_when_no_collision(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        cands = BaseModuleTableView._find_ambiguity_candidates("X", {"OTHER": []}, None, {})
        assert cands == []


@pytest.mark.django_db
class TestBuildRowAmbiguityWiring:
    """_build_row names the ambiguous candidates and suppresses module_type_create when ambiguous."""

    def _view(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        view = _as_superuser(_bare_view(BaseModuleTableView))
        view._device_manufacturer = None
        view._norm_rules_type = None
        return view

    def test_no_type_with_ambiguity_carries_candidates_and_omits_create_button(self):
        from dcim.models import Manufacturer

        from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays, make_module_type

        view = self._view()
        device = make_device_with_module_bays("build-row-ambiguity", ["Slot 2"])
        other_manufacturer = Manufacturer.objects.create(
            name="Ambiguity Vendor B",
            slug="ambiguity-vendor-b",
        )
        candidate_a = make_module_type(
            "3HE18883AARB01",
            manufacturer=device.device_type.manufacturer,
        )
        candidate_b = make_module_type("3HE18883AARB01", manufacturer=other_manufacturer)
        # Ambiguity preloaded on the view
        view._module_type_ambiguities = view._get_module_type_ambiguities()
        module_bays = {bay.name: bay for bay in device.modulebays.filter(module__isnull=True)}
        item = {
            "entPhysicalName": "Slot 2",
            "entPhysicalClass": "xioModule",
            "entPhysicalModelName": "3HE18883AARB01",
            "entPhysicalSerialNum": "S1",
            "entPhysicalContainedIn": 0,
        }
        row = view._build_row(
            item,
            {},
            module_bays,
            view._get_module_types(),
            manufacturer=device.device_type.manufacturer,
        )
        assert row["status"] == "No Type"
        for candidate in (candidate_a, candidate_b):
            assert candidate.manufacturer.name in row["model_warning"]
        # When ambiguous we must NOT offer to create yet another duplicate.
        assert "module_type_create" not in row
        assert "type_suggestion" not in row

    def test_no_type_without_ambiguity_keeps_existing_buttons(self):
        from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays

        view = self._view()
        device = make_device_with_module_bays("build-row-no-ambiguity", ["Slot 2"])
        manufacturer = device.device_type.manufacturer
        view._module_type_ambiguities = view._get_module_type_ambiguities()
        module_bays = {bay.name: bay for bay in device.modulebays.filter(module__isnull=True)}
        item = {
            "entPhysicalName": "Slot 2",
            "entPhysicalClass": "module",
            "entPhysicalModelName": "BRAND-NEW",
            "entPhysicalSerialNum": "S1",
            "entPhysicalContainedIn": 0,
        }
        row = view._build_row(
            item,
            {},
            module_bays,
            view._get_module_types(),
            manufacturer=manufacturer,
        )
        assert row["status"] == "No Type"
        assert row["module_type_create"]["model"] == "BRAND-NEW"


# ---------------------------------------------------------------------------
# get_module_type_ambiguities helper
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestGetModuleTypeAmbiguities:
    def test_collects_keys_shared_by_two_or_more_module_types(self):
        from dcim.models import Manufacturer

        from netbox_librenms_plugin.tests.conftest import make_module_type
        from netbox_librenms_plugin.utils import get_module_type_ambiguities

        manufacturer_a = Manufacturer.objects.create(name="Ambiguity Index A", slug="ambiguity-index-a")
        manufacturer_b = Manufacturer.objects.create(name="Ambiguity Index B", slug="ambiguity-index-b")
        a = make_module_type("SHARED-MODEL", manufacturer=manufacturer_a)
        b = make_module_type("SHARED-MODEL", manufacturer=manufacturer_b)
        make_module_type("OTHER", manufacturer=manufacturer_a)

        amb = get_module_type_ambiguities()

        assert "SHARED-MODEL" in amb
        assert set(amb["SHARED-MODEL"]) == {a, b}
        assert "OTHER" not in amb


# ---------------------------------------------------------------------------
# Holder-install hint + tightened SFM mapping suggestion
# ---------------------------------------------------------------------------


class TestBuildHolderInstallHint:
    """`_build_holder_install_hint` surfaces empty device bays as candidate carriers."""

    def _bay(self, name, installed=None):
        return SimpleNamespace(name=name, installed_module=installed)

    def test_returns_none_for_non_module_class(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        bays = {"Slot A": self._bay("Slot A")}
        assert BaseModuleTableView._build_holder_install_hint({}, "fan", bays) is None
        assert BaseModuleTableView._build_holder_install_hint({}, "powersupply", bays) is None

    def test_returns_none_when_no_device_bays(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        assert BaseModuleTableView._build_holder_install_hint({}, "module", {}) is None
        assert BaseModuleTableView._build_holder_install_hint({}, "module", None) is None

    def test_returns_none_when_no_empty_bays(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        bays = {"Slot A": self._bay("Slot A", installed=object())}
        assert BaseModuleTableView._build_holder_install_hint({}, "module", bays) is None

    def test_returns_none_when_more_specific_hint_in_play(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        bays = {"Slot A": self._bay("Slot A")}
        assert BaseModuleTableView._build_holder_install_hint({}, "module", bays, scope_uninstalled=True) is None
        assert (
            BaseModuleTableView._build_holder_install_hint({}, "module", bays, scope_empty_installed_bays=True) is None
        )

    def test_lists_empty_bay_names_for_module_class_item(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        bays = {
            "Slot A": self._bay("Slot A"),
            "Slot B": self._bay("Slot B"),
            "Slot C": self._bay("Slot C", installed=object()),
        }
        msg = BaseModuleTableView._build_holder_install_hint({"entPhysicalName": "CPM A"}, "cpmmodule", bays)
        assert msg is not None
        assert "'Slot A'" in msg
        assert "'Slot B'" in msg
        assert "'Slot C'" not in msg
        assert "holder/carrier" in msg.lower() or "carrier" in msg.lower()

    def test_caps_long_bay_lists(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        bays = {f"Slot {i}": self._bay(f"Slot {i}") for i in range(8)}
        msg = BaseModuleTableView._build_holder_install_hint({}, "module", bays)
        assert msg is not None
        assert "+3 more" in msg


class TestSuggestBayMappingTokenOverlap:
    """`_suggest_bay_mapping` rejects mismatched-prefix bays for module-class items."""

    def test_sfm_does_not_collapse_onto_card(self):
        """The original bug: 'Sfm 1' was being suggested into 'Card 1' just because both end in 1."""
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        item = {"entPhysicalName": "Sfm 1", "entPhysicalClass": "fabricModule"}
        bay = SimpleNamespace(name="Card 1")
        sug = BaseModuleTableView._suggest_bay_mapping(item, {"Card 1": bay}, bay_shown=_shown_to_all)
        assert sug is None

    def test_sfm_matches_sfm_named_bay(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        item = {"entPhysicalName": "Sfm 1", "entPhysicalClass": "fabricModule"}
        bay = SimpleNamespace(name="SFM 1")
        sug = BaseModuleTableView._suggest_bay_mapping(item, {"SFM 1": bay}, bay_shown=_shown_to_all)
        assert sug is not None
        assert sug["example_bay"] == "SFM 1"

    def test_sfm_picks_sfm_bay_over_card_when_both_present(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        item = {"entPhysicalName": "Sfm 1", "entPhysicalClass": "fabricModule"}
        sfm_bay = SimpleNamespace(name="SFM 1")
        card_bay = SimpleNamespace(name="Card 1")
        # Card listed first in dict insertion order — ensures token overlap, not
        # iteration order, drives the choice.
        sug = BaseModuleTableView._suggest_bay_mapping(
            item, {"Card 1": card_bay, "SFM 1": sfm_bay}, bay_shown=_shown_to_all
        )
        assert sug is not None
        assert sug["example_bay"] == "SFM 1"

    def test_numeric_only_item_still_matches_slot_bay(self):
        """Items with no alphabetic prefix (e.g. '0/0') keep the previous numeric-only behaviour."""
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        item = {"entPhysicalName": "0/0", "entPhysicalClass": "module"}
        bay = SimpleNamespace(name="Slot 0")
        sug = BaseModuleTableView._suggest_bay_mapping(item, {"Slot 0": bay}, bay_shown=_shown_to_all)
        assert sug is not None
        assert sug["example_bay"] == "Slot 0"


class TestBuildNoBayWarningHolderHint:
    def test_warning_appends_holder_hint_when_provided(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        msg = BaseModuleTableView._build_no_bay_warning({}, {"Slot 1": object()}, holder_hint="Tip: empty bays exist.")
        assert "Tip: empty bays exist." in msg


@pytest.mark.django_db
def test_the_carrier_rule_prefill_names_only_the_empty_bays_that_the_user_may_see():
    """The Add Carrier Rule link pre-fills the empty bay names, so a hidden empty bay stays out of the list."""
    from dcim.models import ModuleBay
    from django.test import RequestFactory

    from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays
    from netbox_librenms_plugin.tests.view_test_helpers import make_user_with_perms
    from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

    device = make_device_with_module_bays("carrier-prefill-scope", ["Open Bay", "Zebra Bay"])
    shown = ModuleBay.objects.get(device=device, name="Open Bay")
    view = _bare_view(BaseModuleTableView)
    view.request = RequestFactory().get("/")
    view.request.user = make_user_with_perms("carrier-prefill", [("view", ModuleBay)], constraints={"pk": shown.pk})
    view._current_device_bays = {bay.name: bay for bay in device.modulebays.all()}
    view._carrier_install_rules = []
    row = {"status": "No Bay"}

    view._apply_carrier_install_rules(row, {"entPhysicalName": "CPM A", "entPhysicalClass": "cpmModule"}, device)

    assert row["device_empty_bay_names"] == ["Open Bay"]


class TestBuildHolderInstallHintNarrowing:
    """Tightened holder hint: skip plain 'port' class and path-style names."""

    def _bay(self, name):
        return SimpleNamespace(name=name, installed_module=None)

    def test_returns_none_for_plain_port_class(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        bays = {"Slot A": self._bay("Slot A")}
        msg = BaseModuleTableView._build_holder_install_hint({"entPhysicalName": "1/1/c1"}, "port", bays)
        assert msg is None

    def test_returns_none_when_item_name_contains_slash(self):
        """LibreNMS hierarchical names like '1/1/c1' indicate the user already knows the parent path."""
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        bays = {"Slot A": self._bay("Slot A")}
        msg = BaseModuleTableView._build_holder_install_hint({"entPhysicalName": "1/1/c1"}, "module", bays)
        assert msg is None

    def test_still_emits_for_simple_named_module_class_item(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        bays = {"CMA": self._bay("CMA")}
        msg = BaseModuleTableView._build_holder_install_hint({"entPhysicalName": "Slot A"}, "cpmmodule", bays)
        assert msg is not None
        assert "'CMA'" in msg


class TestNestSyntheticTransceivers:
    @pytest.mark.parametrize("number", [2, 0])
    def test_a_numeric_row_name_makes_a_shared_name(self, number):
        """LibreNMS returns the name "2" as a JSON number, so it names the parent of 2/1 as "Slot 2" does."""
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        inv = [
            {"entPhysicalIndex": 50, "entPhysicalName": f"Slot {number}", "entPhysicalContainedIn": 1},
            {"entPhysicalIndex": 60, "entPhysicalName": number, "entPhysicalContainedIn": 1},
            {
                "entPhysicalIndex": 1001,
                "entPhysicalName": f"{number}/1",
                "entPhysicalContainedIn": 0,
                "_from_transceiver_api": True,
            },
        ]
        BaseModuleTableView._nest_synthetic_transceivers(inv)
        assert inv[2]["entPhysicalContainedIn"] == 0

    def test_nests_under_parent_with_path_suffix(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        inv = [
            {"entPhysicalIndex": 100, "entPhysicalName": "MDA 1/1", "entPhysicalContainedIn": 50},
            {"entPhysicalIndex": 200, "entPhysicalName": "MDA 2/x1/1", "entPhysicalContainedIn": 60},
            {
                "entPhysicalIndex": 1001,
                "entPhysicalName": "1/1/c1",
                "entPhysicalContainedIn": 0,
                "_from_transceiver_api": True,
            },
            {
                "entPhysicalIndex": 1002,
                "entPhysicalName": "2/x1/1/c2",
                "entPhysicalContainedIn": 0,
                "_from_transceiver_api": True,
            },
        ]
        BaseModuleTableView._nest_synthetic_transceivers(inv)
        assert inv[2]["entPhysicalContainedIn"] == 100
        assert inv[3]["entPhysicalContainedIn"] == 200

    def test_leaves_top_level_when_no_parent_match(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        inv = [
            {
                "entPhysicalIndex": 1001,
                "entPhysicalName": "9/9/c1",
                "entPhysicalContainedIn": 0,
                "_from_transceiver_api": True,
            },
        ]
        BaseModuleTableView._nest_synthetic_transceivers(inv)
        assert inv[0]["entPhysicalContainedIn"] == 0

    def test_skips_non_synthetic_items(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        inv = [
            {"entPhysicalIndex": 100, "entPhysicalName": "MDA 1/1", "entPhysicalContainedIn": 0},
            {"entPhysicalIndex": 1001, "entPhysicalName": "1/1/c1", "entPhysicalContainedIn": 0},
        ]
        BaseModuleTableView._nest_synthetic_transceivers(inv)
        assert inv[1]["entPhysicalContainedIn"] == 0

    def test_skips_already_nested_synthetic(self):
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        inv = [
            {"entPhysicalIndex": 100, "entPhysicalName": "MDA 1/1", "entPhysicalContainedIn": 50},
            {
                "entPhysicalIndex": 1001,
                "entPhysicalName": "1/1/c1",
                "entPhysicalContainedIn": 999,
                "_from_transceiver_api": True,
            },
        ]
        BaseModuleTableView._nest_synthetic_transceivers(inv)
        assert inv[1]["entPhysicalContainedIn"] == 999

    def test_falls_back_to_shorter_prefix(self):
        """If MDA 1/1 doesn't exist, a 1/1/c1 transceiver should match Slot 1."""
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        inv = [
            {"entPhysicalIndex": 50, "entPhysicalName": "Slot 1", "entPhysicalContainedIn": 1},
            {
                "entPhysicalIndex": 1001,
                "entPhysicalName": "1/1/c1",
                "entPhysicalContainedIn": 0,
                "_from_transceiver_api": True,
            },
        ]
        BaseModuleTableView._nest_synthetic_transceivers(inv)
        # No parent name ends with '/1/1' or ' 1/1', but 'Slot 1' ends with ' 1'
        assert inv[1]["entPhysicalContainedIn"] == 50


@pytest.mark.django_db
class TestRenderActionsPortIdentityFields:
    """Install action form should preserve distinct ifName/ifDescr hidden values."""

    def test_install_form_includes_distinct_ifname_and_ifdescr(self):
        from netbox_librenms_plugin.tables.modules import LibreNMSModuleTable
        from netbox_librenms_plugin.tests.conftest import make_device

        table = object.__new__(LibreNMSModuleTable)
        table.device = make_device("render-module-install-action")
        table.csrf_token = "csrf123"
        table.server_key = "default"
        table.inventory_snapshot_digest = "render-actions-snapshot-digest"
        table.policy_fingerprint = "render-actions-policy-fingerprint"
        table.render_mode = "attributed"
        table.has_write_permission = True
        table.can_install_module = True
        table.can_open_comparison = False
        table.can_replace_module = False
        table.can_move_module = False
        table.can_update_module_serial = False

        record = {
            "can_install": True,
            "selected_device_id": 24,
            "ent_physical_index": 77,
            "librenms_port_id": 56284,
            "librenms_ifname": "TenGigabitEthernet1/1/1",
            "librenms_ifdescr": "Te1/1/1",
            "name": "Te1/1/1",
            "description": "10G transceiver",
            "module_bay_id": 10,
            "module_type_id": 5,
            "serial": "SN-1",
        }

        html = str(table.render_actions("", record))

        # The view reads the serial and the port identity from the cached row for this index.
        # Posted identity fields carry no _source marker, so they must not reach the view at all.
        assert 'name="ent_index" value="77"' in html
        assert 'name="inventory_binding"' in html
        assert 'name="inventory_binding" value=""' not in html
        assert "librenms_ifname" not in html
        assert "librenms_ifdescr" not in html

    def test_interface_child_row_does_not_render_install_action(self):
        from netbox_librenms_plugin.tables.modules import LibreNMSModuleTable
        from netbox_librenms_plugin.tests.conftest import make_device

        table = object.__new__(LibreNMSModuleTable)
        table.device = make_device("render-module-no-install-action")
        table.csrf_token = "csrf123"
        table.server_key = "default"
        table.has_write_permission = True
        table.can_install_module = True
        table.can_open_comparison = False
        table.can_replace_module = False
        table.can_move_module = False
        table.can_update_module_serial = False

        record = {
            "can_install": False,
            "no_bay_reason": "interface_child",
            "selected_device_id": 24,
            "ent_physical_index": 77,
            "librenms_port_id": 56284,
            "librenms_ifname": "TenGigabitEthernet1/1/1",
            "librenms_ifdescr": "Te1/1/1",
            "name": "Te1/1/1",
            "description": "10G transceiver",
            "module_bay_id": "",
            "module_type_id": 5,
            "serial": "SN-1",
        }

        html = str(table.render_actions("", record))

        assert '<i class="mdi mdi-download"></i> Install' not in html


@pytest.mark.django_db
class TestGetContextDataOOBCacheFingerprint:
    """get_context_data must reject cached inventory when the linked OOB controller changes (re-link / unlink), not only when the main id changes."""

    @pytest.fixture
    def server_keys(self, settings, librenms_server):
        return _two_server_keys(settings, librenms_server, "fingerprint")

    def test_invalidates_when_oob_relinked(self, server_keys):

        from netbox_librenms_plugin.tests.view_test_helpers import bind_and_call, make_request
        from netbox_librenms_plugin.tests.mapping_fixtures import oob_change
        from netbox_librenms_plugin.tests.mapping_fixtures import apply_mapping_change
        from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

        server_key, _ = server_keys
        device = _mapped_device("module-cache-oob-relinked", server_key)
        apply_mapping_change(device, oob_change(device, server_key, 999, oob_type="idrac9"))
        device.save(update_fields=["custom_field_data"])
        view = DeviceModuleTableView()
        cache_key, _ = _seed_snapshot(view, device, server_key, oob_librenms_id=998)
        request = make_request("get", {"server_key": server_key})

        context = bind_and_call(view, request, "get_context_data", obj=device)

        assert context["table"] is None
        assert context["server_key"] == server_key

    def test_invalidates_when_oob_unlinked(self, server_keys):

        from netbox_librenms_plugin.tests.view_test_helpers import bind_and_call, make_request
        from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

        server_key, _ = server_keys
        device = _mapped_device("module-cache-oob-unlinked", server_key)
        view = DeviceModuleTableView()
        cache_key, _ = _seed_snapshot(view, device, server_key, oob_librenms_id=999)
        request = make_request("get", {"server_key": server_key})

        context = bind_and_call(view, request, "get_context_data", obj=device)

        assert context["table"] is None
        assert context["server_key"] == server_key

    def test_invalidates_when_main_id_poisoned_bool(self, server_keys):
        """Verify a Boolean main device ID invalidates the cache instead of matching integer 1."""
        from django.core.cache import cache

        from netbox_librenms_plugin.librenms_api import LibreNMSAPI
        from netbox_librenms_plugin.serial_identity import SerialRules
        from netbox_librenms_plugin.sync_cache import module_inventory_cache_payload
        from netbox_librenms_plugin.tests.conftest import make_device
        from netbox_librenms_plugin.tests.view_test_helpers import bind_and_call, make_request
        from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

        server_key, _ = server_keys
        device = make_device("module-cache-poisoned-bool")
        api = LibreNMSAPI(server_key=server_key)
        # The device-id cache path returns its value verbatim, which is why the Boolean guard exists.
        cache.set(api._get_cache_key(device, server_key=server_key), True)
        view = DeviceModuleTableView()
        cache_key = view.get_cache_key(device, "inventory", server_key=server_key)
        cache.set(
            cache_key, module_inventory_cache_payload([], 1, None, serial_context=SerialRules.load().for_device(device))
        )
        request = make_request("get", {"server_key": server_key})

        context = bind_and_call(view, request, "get_context_data", obj=device)

        assert context["table"] is None
        assert context["server_key"] == server_key

    def test_keeps_cache_when_main_id_stored_as_string(self, server_keys):
        """Verify a string main device ID matches the equivalent cached integer ID."""
        from django.core.cache import cache

        from netbox_librenms_plugin.tests.mapping_fixtures import seed_stored_mapping, stored_mapping_for_test
        from netbox_librenms_plugin.tests.view_test_helpers import bind_and_call, make_request
        from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

        server_key, _ = server_keys
        device = _mapped_device("module-cache-string-main-id", server_key)
        view = DeviceModuleTableView()
        cache_key, payload = _seed_snapshot(view, device, server_key)
        seed_stored_mapping(device, {**stored_mapping_for_test(device), server_key: "777"}, save=True)
        cache.set(cache_key, payload)
        request = make_request("get", {"server_key": server_key})

        context = bind_and_call(view, request, "get_context_data", obj=device)

        assert context["table"] is not None
        assert context["server_key"] == server_key
        assert cache.get(cache_key) == payload

    def test_invalidates_when_oob_link_corrupt(self, server_keys):
        """Verify a corrupt linked OOB ID invalidates the cache instead of matching a missing OOB link."""
        from django.core.cache import cache

        from netbox_librenms_plugin.tests.mapping_fixtures import seed_stored_mapping, stored_mapping_for_test
        from netbox_librenms_plugin.tests.view_test_helpers import bind_and_call, make_request
        from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

        server_key, _ = server_keys
        device = _mapped_device("module-cache-corrupt-oob", server_key)
        view = DeviceModuleTableView()
        cache_key, stale_payload = _seed_snapshot(view, device, server_key)
        # The custom field is user-editable through the NetBox UI and API, so a corrupt value is real state.
        seed_stored_mapping(
            device,
            {**stored_mapping_for_test(device), server_key: {"id": 777, "oob": {"id": "garbage", "type": "oob"}}},
            save=True,
        )
        cache.set(cache_key, stale_payload)
        request = make_request("get", {"server_key": server_key})

        context = bind_and_call(view, request, "get_context_data", obj=device)

        assert context["table"] is None
        assert context["server_key"] == server_key

    def test_keeps_cache_when_oob_unchanged(self, server_keys):
        from django.core.cache import cache

        from netbox_librenms_plugin.tests.view_test_helpers import bind_and_call, make_request
        from netbox_librenms_plugin.tests.mapping_fixtures import oob_change
        from netbox_librenms_plugin.tests.mapping_fixtures import apply_mapping_change
        from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

        server_key, _ = server_keys
        device = _mapped_device("module-cache-oob-unchanged", server_key)
        apply_mapping_change(device, oob_change(device, server_key, 999, oob_type="idrac9"))
        device.save(update_fields=["custom_field_data"])
        view = DeviceModuleTableView()
        cache_key, payload = _seed_snapshot(view, device, server_key, oob_librenms_id=999)
        request = make_request("get", {"server_key": server_key})

        context = bind_and_call(view, request, "get_context_data", obj=device)

        # The unchanged fingerprint path must rebuild from the cached inventory snapshot. It
        # forwards the resolved sync device and server key, matching post()'s call shape.
        assert context["table"] is not None
        assert context["object"].pk == device.pk
        assert context["server_key"] == server_key
        # Preserve the cache when the OOB linkage is unchanged.
        assert cache.get(cache_key) == payload

    def test_get_context_data_rebinds_to_request_server_key(self, server_keys):
        """The GET render must rebind to the active server from the request query so the cache read keys on the same server post() wrote under. Otherwise a non-default-server tab cache-misses and the OOB guard does nothing."""
        from django.core.cache import cache

        from netbox_librenms_plugin.librenms_api import LibreNMSAPI
        from netbox_librenms_plugin.tests.view_test_helpers import bind_and_call, make_request
        from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

        bound_key, requested_key = server_keys
        device = _mapped_device("module-cache-get-rebind", requested_key)
        view = DeviceModuleTableView()
        view._librenms_api = LibreNMSAPI(server_key=bound_key)
        request = make_request("get", {"server_key": requested_key})
        requested_cache_key = view.get_cache_key(device, "inventory", server_key=requested_key)
        assert cache.get(requested_cache_key) is None

        context = bind_and_call(view, request, "get_context_data", obj=device)

        assert view.librenms_api.server_key == requested_key
        assert context["table"] is None
        assert context["server_key"] == requested_key


@pytest.mark.django_db
class TestInterfacePortIdActiveServerScope:
    """Verify interface port IDs use the active server key during module verification."""

    def _real_configured_api(self):
        from netbox_librenms_plugin.librenms_api import LibreNMSAPI

        from netbox_librenms_plugin.tests.conftest import configured_server_key

        # Bind the client to the real configured server. The explicit key keeps the client scope
        # distinct from the alternate key under test without assuming a key named "default".
        return LibreNMSAPI(server_key=configured_server_key())

    def test_reads_port_id_under_active_server_not_default_client(self):
        """With _active_server_key set, the port holders are read for THAT server."""
        from netbox_librenms_plugin.tests.conftest import make_device, make_interface, make_superuser
        from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
        from netbox_librenms_plugin.tests.view_test_helpers import make_request
        from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

        device = make_device("mod-verify-scope")
        iface = make_interface(device, "Gi0/1")
        bound_key = self._real_configured_api().server_key
        assert bound_key != "server2", "the alternate key must differ from the bound client key"
        seed_mapping(iface, bound_key, own=111, save=False)
        seed_mapping(iface, "server2", own=222)

        view = _bare_view(BaseModuleTableView)
        view._librenms_api = self._real_configured_api()
        view._active_server_key = "server2"
        view.request = make_request("get", user=make_superuser())

        contexts = view._build_member_contexts(device, [], [{"_librenms_port_id": 111}, {"_librenms_port_id": 222}])

        # Must resolve under the active server (222), not the default-bound client (111).
        assert contexts[device.pk]["port_holders"] == {222: ("dcim.interface", iface.pk)}

    def test_get_stored_librenms_id_honors_explicit_server_key(self):
        """LibreNMSAPI.get_stored_librenms_id(obj, server_key=...) reads that server's dict entry."""
        from netbox_librenms_plugin.tests.conftest import make_device, make_interface
        from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping

        device = make_device("mod-verify-scope-api")
        iface = make_interface(device, "Gi0/2")
        seed_mapping(iface, self._real_configured_api().server_key, own=111, save=False)
        seed_mapping(iface, "server2", own=222)

        api = self._real_configured_api()
        assert api.get_stored_librenms_id(iface) == 111  # bound client key
        assert api.get_stored_librenms_id(iface, server_key="server2") == 222  # explicit override


@pytest.mark.django_db
@pytest.mark.parametrize("inventory_name", ["Slot 1", "Unmatched Card"])
@pytest.mark.parametrize("description", ["", 123])
def test_included_numeric_inventory_class_renders_on_the_sync_page(client, settings, inventory_name, description):
    """An include rule must admit a numeric class through matching and rendering."""
    from django.core.cache import cache
    from django.urls import reverse

    from netbox_librenms_plugin.models import InventoryIgnoreRule
    from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays, make_module_type, make_superuser
    from netbox_librenms_plugin.tests.view_test_helpers import trusted_module_inventory_payload
    from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

    configure_servers(
        settings, {"default": {"librenms_url": "https://librenms.example.com", "api_token": "test-token"}}
    )
    device = make_device_with_module_bays("numeric-inventory-class", ["Slot 1"])
    module_type = make_module_type("NUMERIC-CARD", manufacturer=device.device_type.manufacturer)
    InventoryIgnoreRule.objects.create(
        name="Numeric inventory modules", match_type="class_is", pattern="7", action="include"
    )
    payload = trusted_module_inventory_payload(
        device,
        [
            {
                "entPhysicalIndex": 81,
                "entPhysicalClass": 7,
                "entPhysicalName": inventory_name,
                "entPhysicalContainedIn": 0,
                "entPhysicalModelName": module_type.model,
                "entPhysicalSerialNum": "NUMERIC-1",
                "entPhysicalDescr": description,
            }
        ],
        librenms_id=9301,
    )
    cache.set(DeviceModuleTableView().get_cache_key(device, "inventory", server_key="default"), payload, 300)
    cache.set("librenms_device_info_default_9301", (True, {"device_id": 9301, "hostname": device.name}), 300)
    client.force_login(make_superuser("numeric-inventory-class-user"))
    response = client.get(
        reverse("plugins:netbox_librenms_plugin:device_librenms_sync", args=[device.pk]),
        {"tab": "modules", "server_key": "default"},
    )
    assert response.status_code == 200
    assert b"NUMERIC-1" in response.content
    rows = list(response.context["module_sync"]["table"].data)
    assert len(rows) == 1
    if inventory_name == "Slot 1":
        assert rows[0]["module_bay_id"] == device.modulebays.get(name="Slot 1").pk
    else:
        assert rows[0]["status"] == "No Bay"


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("ifname_binding", "ifdescr_binding", "expected"),
    [
        (None, None, "Ethernet1/1"),
        ({"default": 8999}, None, "Uplink1"),
        ({"default": 8999}, {"default": 8998}, None),
        ({"secondary": 8999}, None, "Ethernet1/1"),
    ],
)
def test_a_name_match_bound_to_another_port_is_not_shown(client, settings, ifname_binding, ifdescr_binding, expected):
    """The row's port 8001 has no bound interface, so the name candidates decide the match."""
    from django.core.cache import cache
    from django.urls import reverse

    from netbox_librenms_plugin.tests.conftest import make_device, make_interface, make_superuser
    from netbox_librenms_plugin.tests.mapping_fixtures import seed_stored_mapping
    from netbox_librenms_plugin.tests.view_test_helpers import trusted_module_inventory_payload
    from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

    configure_servers(
        settings, {"default": {"librenms_url": "https://librenms.example.com", "api_token": "test-token"}}
    )
    device = make_device("module-name-match-binding")
    interfaces = {}
    for name, binding in (("Ethernet1/1", ifname_binding), ("Uplink1", ifdescr_binding)):
        interfaces[name] = make_interface(device, name)
        if binding is not None:
            seed_stored_mapping(interfaces[name], binding, save=True)
    item = {
        "entPhysicalIndex": 82,
        "entPhysicalClass": "module",
        "entPhysicalName": "Line card",
        "entPhysicalContainedIn": 0,
        "entPhysicalModelName": "NAME-MATCH-CARD",
        "_librenms_port_id": 8001,
        "_librenms_ifname": "Ethernet1/1",
        "_librenms_ifdescr": "Uplink1",
    }
    payload = trusted_module_inventory_payload(device, [item], librenms_id=9303)
    cache.set(DeviceModuleTableView().get_cache_key(device, "inventory", server_key="default"), payload, 300)
    cache.set("librenms_device_info_default_9303", (True, {"device_id": 9303, "hostname": device.name}), 300)
    client.force_login(make_superuser("module-name-match-binding-user"))

    response = client.get(
        reverse("plugins:netbox_librenms_plugin:device_librenms_sync", args=[device.pk]),
        {"tab": "modules", "server_key": "default"},
    )

    assert response.status_code == 200
    table = response.context["module_sync"]["table"]
    (row,) = list(table.data)
    table_html = table.as_html(response.wsgi_request)
    assert row.get("matched_interface_name") == expected
    for name, interface in interfaces.items():
        assert (interface.get_absolute_url() in table_html) is (name == expected)


@pytest.mark.django_db
def test_the_stored_form_badge_does_not_show_the_stored_serial(client, settings):
    """The bay loader is not scoped to the viewer's Module access, so the badge names no NetBox serial."""
    from dcim.models import Device, ModuleBay
    from django.core.cache import cache
    from django.urls import reverse

    from netbox_librenms_plugin.models import NormalizationRule
    from netbox_librenms_plugin.tests.conftest import install_module, make_device_with_module_bays
    from netbox_librenms_plugin.tests.view_test_helpers import make_user_with_perms, trusted_module_inventory_payload
    from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

    configure_servers(
        settings, {"default": {"librenms_url": "https://librenms.example.com", "api_token": "test-token"}}
    )
    device = make_device_with_module_bays("stored-form-hidden-module", ["Slot 1"])
    maker = device.device_type.manufacturer
    NormalizationRule.objects.create(
        scope="serial", match_pattern=r"^S/N\s+(.+)$", replacement=r"\1", manufacturer=maker
    )
    module = install_module(device, "Slot 1", "STORED-FORM-CARD", serial="S/N STORED-123", manufacturer=maker)
    item = {
        "entPhysicalIndex": 83,
        "entPhysicalClass": "module",
        "entPhysicalName": "Slot 1",
        "entPhysicalContainedIn": 0,
        "entPhysicalModelName": module.module_type.model,
        "entPhysicalSerialNum": "STORED-123",
    }
    payload = trusted_module_inventory_payload(device, [item], librenms_id=9304)
    cache.set(DeviceModuleTableView().get_cache_key(device, "inventory", server_key="default"), payload, 300)
    cache.set("librenms_device_info_default_9304", (True, {"device_id": 9304, "hostname": device.name}), 300)
    # The viewer may see the Device but not its Modules.
    client.force_login(make_user_with_perms("stored-form-device-viewer", [("view", Device), ("view", ModuleBay)]))

    response = client.get(
        reverse("plugins:netbox_librenms_plugin:device_librenms_sync", args=[device.pk]),
        {"tab": "modules", "server_key": "default"},
    )

    assert response.status_code == 200
    table = response.context["module_sync"]["table"]
    (row,) = list(table.data)
    assert row.get("serial_stored_form_differs") is True
    table_html = table.as_html(response.wsgi_request)
    assert "S/N STORED-123" not in table_html
    assert re.search(r"STORED-123 <span [^>]*>stored form differs</span>", table_html)


@pytest.mark.django_db
@pytest.mark.parametrize(("stored", "fits"), [("M" * 46, True), ("M" * 47, False)])
def test_update_serial_is_offered_for_a_stored_form_only_when_the_serial_fits(client, settings, stored, fits):
    """The rule matches "S/N " and the stored serial, but the field holds 50 characters, so 51 cannot be stored."""
    from django.core.cache import cache
    from django.urls import reverse
    from django.utils.html import escape

    from netbox_librenms_plugin.models import NormalizationRule
    from netbox_librenms_plugin.tests.conftest import install_module, make_device_with_module_bays, make_superuser
    from netbox_librenms_plugin.tests.view_test_helpers import module_tab_forms, trusted_module_inventory_payload
    from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

    configure_servers(
        settings, {"default": {"librenms_url": "https://librenms.example.com", "api_token": "test-token"}}
    )
    device = make_device_with_module_bays(f"stored-form-fit-{len(stored)}", ["Slot 1"])
    NormalizationRule.objects.get_or_create(
        scope="serial", match_pattern=r"^S/N\s+(.+)$", manufacturer=None, defaults={"replacement": r"\1"}
    )
    module = install_module(device, "Slot 1", f"STORED-FIT-CARD-{len(stored)}", serial=stored)
    item = {
        "entPhysicalIndex": 85,
        "entPhysicalClass": "module",
        "entPhysicalName": "Slot 1",
        "entPhysicalContainedIn": 0,
        "entPhysicalModelName": module.module_type.model,
        "entPhysicalSerialNum": f"S/N {stored}",
    }
    payload = trusted_module_inventory_payload(device, [item], librenms_id=9305)
    cache.set(DeviceModuleTableView().get_cache_key(device, "inventory", server_key="default"), payload, 300)
    cache.set("librenms_device_info_default_9305", (True, {"device_id": 9305, "hostname": device.name}), 300)
    client.force_login(make_superuser(f"stored-form-fit-user-{len(stored)}"))

    response = client.get(
        reverse("plugins:netbox_librenms_plugin:device_librenms_sync", args=[device.pk]),
        {"tab": "modules", "server_key": "default"},
    )

    assert response.status_code == 200
    table = response.context["module_sync"]["table"]
    (row,) = list(table.data)
    assert row["status"] == "Installed"
    assert row.get("serial_stored_form_differs") is True
    table_html = table.as_html(response.wsgi_request)
    assert f"S/N {stored}" in table_html
    update_forms = [form for form in module_tab_forms(table_html).forms if "update-module-serial" in form["action"]]
    assert len(update_forms) == (1 if fits else 0)
    reason = "The LibreNMS serial has 51 characters; the field holds at most 50."
    assert (escape(reason) in table_html) is (not fits)


@pytest.mark.django_db
def test_the_modules_tab_renders_a_serial_with_an_unpaired_surrogate(client, settings):
    """UTF-8 cannot encode an unpaired surrogate from a JSON escape, so the table shows a replacement character."""
    from django.core.cache import cache
    from django.urls import reverse

    from netbox_librenms_plugin.tests.conftest import install_module, make_device_with_module_bays, make_superuser
    from netbox_librenms_plugin.tests.view_test_helpers import trusted_module_inventory_payload
    from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

    configure_servers(
        settings, {"default": {"librenms_url": "https://librenms.example.com", "api_token": "test-token"}}
    )
    device = make_device_with_module_bays("surrogate-serial-modules", ["Slot 1"])
    module = install_module(device, "Slot 1", "SURROGATE-SERIAL-CARD", serial="STORED-CARD")
    item = {
        "entPhysicalIndex": 86,
        "entPhysicalClass": "module",
        "entPhysicalName": "Slot 1",
        "entPhysicalContainedIn": 0,
        "entPhysicalModelName": module.module_type.model,
        "entPhysicalSerialNum": "ABC\ud800DEF",
    }
    payload = trusted_module_inventory_payload(device, [item], librenms_id=9306)
    cache.set(DeviceModuleTableView().get_cache_key(device, "inventory", server_key="default"), payload, 300)
    cache.set("librenms_device_info_default_9306", (True, {"device_id": 9306, "hostname": device.name}), 300)
    client.force_login(make_superuser("surrogate-serial-modules-user"))

    response = client.get(
        reverse("plugins:netbox_librenms_plugin:device_librenms_sync", args=[device.pk]),
        {"tab": "modules", "server_key": "default"},
    )

    assert response.status_code == 200
    table_html = response.context["module_sync"]["table"].as_html(response.wsgi_request)
    assert "ABC\ufffdDEF" in table_html
    assert "ABC\ufffdDEF" in response.content.decode()


@pytest.mark.django_db
@pytest.mark.parametrize("master_link_broken", [True, False])
def test_a_chassis_page_without_member_serials_offers_no_module_action(client, settings, master_link_broken):
    """Without member serials a row has no owner, so it must not fall back to the page device's bays."""
    from dcim.models import Device, VirtualChassis
    from django.core.cache import cache
    from django.urls import reverse

    from netbox_librenms_plugin.tests.conftest import (
        make_device,
        make_module_bay,
        make_module_type,
        make_superuser,
        make_virtual_chassis_members,
    )
    from netbox_librenms_plugin.tests.view_test_helpers import trusted_module_inventory_payload
    from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

    configure_servers(
        settings, {"default": {"librenms_url": "https://librenms.example.com", "api_token": "test-token"}}
    )
    chassis, (owner, page) = make_virtual_chassis_members(f"chassis-unavailable-{master_link_broken}")
    make_module_bay(page, "Slot 1")
    module_type = make_module_type("CHASSIS-UNAVAILABLE-CARD", manufacturer=page.device_type.manufacturer)
    if master_link_broken:
        # The master link names a device of another chassis, so no member serial can be compared.
        master = make_device(f"chassis-unavailable-elsewhere-{master_link_broken}")
        other = VirtualChassis.objects.create(name=f"chassis-unavailable-other-{master_link_broken}")
        Device.objects.filter(pk=master.pk).update(virtual_chassis=other, vc_position=1)
        VirtualChassis.objects.filter(pk=chassis.pk).update(master=master)
        owner.refresh_from_db()
    item = {
        "entPhysicalIndex": 84,
        "entPhysicalClass": "module",
        "entPhysicalName": "Slot 1",
        "entPhysicalContainedIn": 0,
        "entPhysicalModelName": module_type.model,
        "entPhysicalSerialNum": "CHASSIS-ROW-1",
    }
    # The control needs a stack that names both members, so the row sits under the page's member row.
    inventory = stack_inventory([item], [owner, page], on_member={84: page.vc_position})
    payload = trusted_module_inventory_payload(owner, inventory, librenms_id=9305)
    cache.set(DeviceModuleTableView().get_cache_key(owner, "inventory", server_key="default"), payload, 300)
    cache.set("librenms_device_info_default_9305", (True, {"device_id": 9305, "hostname": owner.name}), 300)
    client.force_login(make_superuser(f"chassis-unavailable-user-{master_link_broken}"))

    response = client.get(
        reverse("plugins:netbox_librenms_plugin:device_librenms_sync", args=[page.pk]),
        {"tab": "modules", "server_key": "default"},
    )

    assert response.status_code == 200
    table = response.context["module_sync"]["table"]
    if master_link_broken:
        assert table is None
        assert 'name="inventory_binding"' not in response.content.decode()
    else:
        # The control: with a usable master link the same row offers its install.
        (row,) = list(table.data)
        assert row["can_install"] is True


@pytest.mark.django_db
@pytest.mark.usefixtures("netbox_moves_modules")
@pytest.mark.parametrize("with_holders", [False, True], ids=["missing", "unique"])
def test_the_modules_tab_checks_complete_serials_once_across_members(client, settings, librenms_server, with_holders):
    from django.core.cache import cache
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from django.urls import reverse

    from netbox_librenms_plugin.tests.conftest import (
        bind_librenms_server,
        install_module,
        make_module_bay,
        make_module_type,
        make_superuser,
        make_virtual_chassis_members,
    )
    from netbox_librenms_plugin.tests.view_test_helpers import trusted_module_inventory_payload
    from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

    bind_librenms_server(settings, librenms_server, server_key="default")
    _, members = make_virtual_chassis_members("module-serial-lookup", count=3)
    for member in members:
        # Only a member row serial names a member, so each stack row carries its member's serial.
        member.serial = f"SERIAL-LOOKUP-MEMBER-{member.vc_position}"
        member.save(update_fields=["serial"])
    owner = members[0]
    module_type = make_module_type("SERIAL-LOOKUP-CARD", manufacturer=owner.device_type.manufacturer)
    inventory = []
    holders = {}
    for member in members:
        position = member.vc_position
        slot = f"Slot {position}"
        serial = f"INVENTORY-CARD-{position}"
        make_module_bay(member, slot)
        if with_holders:
            holder_slot = f"Stored Slot {position}"
            make_module_bay(owner, holder_slot)
            holders[serial] = install_module(owner, holder_slot, module_type.model, serial=serial)
        inventory.append(
            {
                "entPhysicalIndex": position,
                "entPhysicalClass": "module",
                "entPhysicalName": slot,
                "entPhysicalContainedIn": 0,
                "entPhysicalParentRelPos": position,
                "entPhysicalModelName": module_type.model,
                "entPhysicalSerialNum": serial,
            }
        )
    inventory = stack_inventory(
        inventory, members, on_member={member.vc_position: member.vc_position for member in members}
    )
    librenms_id = 9358
    librenms_server.inventory_response(librenms_id, inventory)
    payload = trusted_module_inventory_payload(owner, inventory, librenms_id=librenms_id)
    cache.set(DeviceModuleTableView().get_cache_key(owner, "inventory", server_key="default"), payload, 300)
    cache.set(f"librenms_device_info_default_{librenms_id}", (True, {"device_id": librenms_id}), 300)
    client.force_login(make_superuser("module-serial-lookup-user"))

    with CaptureQueriesContext(connection) as queries:
        response = client.get(
            reverse("plugins:netbox_librenms_plugin:device_librenms_sync", args=[owner.pk]),
            {"tab": "modules", "server_key": "default"},
        )

    assert response.status_code == 200
    rows = list(response.context["module_sync"]["table"].data)
    assert {row["selected_device_id"] for row in rows} == {member.pk for member in members}
    installable_members = members[1:] if with_holders else members
    assert {row["selected_device_id"] for row in rows if row["can_install"]} == {
        member.pk for member in installable_members
    }
    assert {row["serial"]: row["serial_conflict_module"] for row in rows if row.get("can_move_from")} == holders
    serial_reads = [query for query in queries if 'BTRIM("dcim_module"."serial"' in query["sql"]]
    # One read for the conflicts, one for the holders on the members, and one destination check per member that a
    # cross-device Move offer targets.
    assert len(serial_reads) == 2 + (len(members) - 1 if with_holders else 0)


@pytest.mark.django_db
def test_a_refresh_shows_one_optic_when_two_records_report_the_serial_of_a_matched_port(
    client, settings, librenms_server
):
    """The first record matches a serial-holding port by index; a second record of that serial adds no row."""
    from django.urls import reverse

    from netbox_librenms_plugin.tests.conftest import bind_librenms_server, make_device, make_superuser

    bind_librenms_server(settings, librenms_server, server_key="default")
    device = make_device("optic-serial-matched-port", librenms_cf={"default": 9360})
    librenms_server.inventory_response(
        9360,
        [
            {
                "entPhysicalIndex": 20,
                "entPhysicalName": "Eth9",
                "entPhysicalClass": "port",
                "entPhysicalContainedIn": 0,
                # A BUILTIN port is a holder until the transceiver record gives it a model.
                "entPhysicalModelName": "BUILTIN",
                "entPhysicalSerialNum": "MATCHED-SERIAL-01",
            }
        ],
    )
    librenms_server.register(
        "/api/v0/devices/9360/transceivers",
        {
            "status": "ok",
            "transceivers": [
                {"entity_physical_index": 20, "model": "SFP-10G-SR", "serial": "MATCHED-SERIAL-01", "port_id": 9},
                {"entity_physical_index": 30, "model": "SFP-10G-SR", "serial": "MATCHED-SERIAL-01", "port_id": 10},
            ],
        },
    )
    librenms_server.register(
        "/api/v0/devices/9360/ports",
        {"status": "ok", "ports": [{"port_id": 9, "ifName": "Eth9"}, {"port_id": 10, "ifName": "Eth10"}]},
    )
    client.force_login(make_superuser("optic-serial-matched-port-user"))

    response = client.post(
        reverse("plugins:netbox_librenms_plugin:device_module_sync", args=[device.pk]),
        {"server_key": "default"},
        HTTP_HX_REQUEST="true",
    )

    assert response.status_code == 200
    rows = list(response.context["module_sync"]["table"].data)
    # The optic is the matched port at index 20, not a synthetic row of the second record.
    assert [row["ent_physical_index"] for row in rows if row.get("model") == "SFP-10G-SR"] == [20]


@pytest.mark.django_db
def test_vc_inventory_ignore_rules_follow_each_attributed_member(client, settings):
    """VC rows must use the attributed member's manufacturer rules and device serial."""
    from dcim.models import Manufacturer, VirtualChassis
    from django.core.cache import cache
    from django.urls import reverse

    from netbox_librenms_plugin.models import InventoryIgnoreRule
    from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays, make_superuser
    from netbox_librenms_plugin.tests.view_test_helpers import trusted_module_inventory_payload
    from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

    configure_servers(
        settings, {"default": {"librenms_url": "https://librenms.example.com", "api_token": "test-token"}}
    )
    page_manufacturer = Manufacturer.objects.create(name="VC Page Vendor", slug="vc-page-vendor")
    member_manufacturer = Manufacturer.objects.create(name="VC Member Vendor", slug="vc-member-vendor")
    page = make_device_with_module_bays(
        "vc-ignore-page",
        ["Slot 1"],
        manufacturer=page_manufacturer,
        serial="PAGE-SERIAL",
    )
    member = make_device_with_module_bays(
        "vc-ignore-member",
        ["Slot 1"],
        manufacturer=member_manufacturer,
        serial="MEMBER-SERIAL",
    )
    virtual_chassis = VirtualChassis.objects.create(name="vc-ignore-rules", master=page)
    for position, device in ((1, page), (2, member)):
        device.virtual_chassis = virtual_chassis
        device.vc_position = position
        device.save(update_fields=["virtual_chassis", "vc_position"])

    InventoryIgnoreRule.objects.filter(match_type=InventoryIgnoreRule.MATCH_SERIAL_DEVICE).delete()
    InventoryIgnoreRule.objects.create(
        name="Page-only rule",
        match_type=InventoryIgnoreRule.MATCH_ENDS_WITH,
        pattern="Page policy item",
        action=InventoryIgnoreRule.ACTION_SKIP,
        require_serial_match_parent=False,
        manufacturer=page_manufacturer,
    )
    InventoryIgnoreRule.objects.create(
        name="Member-only rule",
        match_type=InventoryIgnoreRule.MATCH_ENDS_WITH,
        pattern="Member policy item",
        action=InventoryIgnoreRule.ACTION_SKIP,
        require_serial_match_parent=False,
        manufacturer=member_manufacturer,
    )
    InventoryIgnoreRule.objects.create(
        name="Member serial rule",
        match_type=InventoryIgnoreRule.MATCH_SERIAL_DEVICE,
        pattern="",
        action=InventoryIgnoreRule.ACTION_SKIP,
        require_serial_match_parent=False,
        manufacturer=member_manufacturer,
    )
    inventory = [
        {
            "entPhysicalIndex": 91,
            "entPhysicalClass": "module",
            "entPhysicalName": "Member policy item",
            "entPhysicalModelName": "MEMBER-POLICY-MODEL",
            "entPhysicalParentRelPos": 2,
            "entPhysicalContainedIn": 0,
        },
        {
            "entPhysicalIndex": 92,
            "entPhysicalClass": "module",
            "entPhysicalName": "Page policy item",
            "entPhysicalModelName": "PAGE-POLICY-MODEL",
            "entPhysicalParentRelPos": 2,
            "entPhysicalContainedIn": 0,
        },
        {
            "entPhysicalIndex": 93,
            "entPhysicalClass": "module",
            "entPhysicalName": "Member serial item",
            "entPhysicalModelName": "MEMBER-SERIAL-MODEL",
            "entPhysicalSerialNum": member.serial,
            "entPhysicalContainedIn": 0,
        },
        {
            "entPhysicalIndex": 94,
            "entPhysicalClass": "module",
            "entPhysicalName": "OOB Member policy item",
            "entPhysicalModelName": "OOB-MODEL",
            "entPhysicalParentRelPos": 2,
            "entPhysicalContainedIn": 0,
            "_source": "oob",
        },
    ]
    inventory = stack_inventory(inventory, [page, member], on_member={91: 2, 92: 2})
    payload = trusted_module_inventory_payload(page, inventory, librenms_id=9302)
    cache.set(DeviceModuleTableView().get_cache_key(page, "inventory", server_key="default"), payload, 300)
    cache.set("librenms_device_info_default_9302", (True, {"device_id": 9302, "hostname": page.name}), 300)
    client.force_login(make_superuser("vc-ignore-rules-user"))

    response = client.get(
        reverse("plugins:netbox_librenms_plugin:device_librenms_sync", args=[page.pk]),
        {"tab": "modules", "server_key": "default"},
    )

    assert response.status_code == 200
    rows = list(response.context["module_sync"]["table"].data)
    assert {row["name"] for row in rows} == {"OOB Member policy item", "Page policy item"}
    assert next(row for row in rows if row["name"] == "OOB Member policy item")["status"] == "OOB"
    assert next(row for row in rows if row["name"] == "Page policy item")["selected_device_id"] == member.pk


@pytest.mark.django_db
def test_vc_model_matches_device_type_follows_the_attributed_member(client, settings):
    """A VC row must compare its model with the device type of the member it targets."""
    from django.core.cache import cache
    from django.urls import reverse

    from netbox_librenms_plugin.models import InventoryIgnoreRule
    from netbox_librenms_plugin.tests.conftest import make_superuser
    from netbox_librenms_plugin.tests.view_test_helpers import trusted_module_inventory_payload
    from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

    configure_servers(
        settings, {"default": {"librenms_url": "https://librenms.example.com", "api_token": "test-token"}}
    )
    page, member, _member_manufacturer = _make_mixed_manufacturer_chassis("vc-model-rule")
    InventoryIgnoreRule.objects.create(
        name="Fixed-platform built-in units",
        match_type="model_matches_device_type",
        pattern="",
        action=InventoryIgnoreRule.ACTION_SKIP,
    )
    inventory = [
        {
            "entPhysicalIndex": 161,
            "entPhysicalClass": "module",
            "entPhysicalName": "Member built-in unit",
            "entPhysicalModelName": member.device_type.model,
            "entPhysicalParentRelPos": 2,
            "entPhysicalContainedIn": 0,
        },
        {
            "entPhysicalIndex": 162,
            "entPhysicalClass": "module",
            "entPhysicalName": "Page PID on the member",
            "entPhysicalModelName": page.device_type.model,
            "entPhysicalParentRelPos": 2,
            "entPhysicalContainedIn": 0,
        },
        {
            "entPhysicalIndex": 163,
            "entPhysicalClass": "module",
            "entPhysicalName": "Member PID on the page",
            "entPhysicalModelName": member.device_type.model,
            "entPhysicalContainedIn": 0,
        },
    ]
    inventory = stack_inventory(inventory, [page, member], on_member={161: 2, 162: 2})
    payload = trusted_module_inventory_payload(page, inventory, librenms_id=9303)
    cache.set(DeviceModuleTableView().get_cache_key(page, "inventory", server_key="default"), payload, 300)
    cache.set("librenms_device_info_default_9303", (True, {"device_id": 9303, "hostname": page.name}), 300)
    client.force_login(make_superuser("vc-model-rule-user"))

    response = client.get(
        reverse("plugins:netbox_librenms_plugin:device_librenms_sync", args=[page.pk]),
        {"tab": "modules", "server_key": "default"},
    )

    assert response.status_code == 200
    rows = list(response.context["module_sync"]["table"].data)
    assert {row["ent_physical_index"]: row["selected_device_id"] for row in rows} == {
        162: member.pk,
        163: page.pk,
    }


def _make_mixed_manufacturer_chassis(tag):
    """Return a two-member chassis whose members use different manufacturers."""
    from dcim.models import Manufacturer, VirtualChassis

    from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays

    page_manufacturer = Manufacturer.objects.create(name=f"{tag} Page Vendor", slug=f"{tag}-page-vendor")
    member_manufacturer = Manufacturer.objects.create(name=f"{tag} Member Vendor", slug=f"{tag}-member-vendor")
    page = make_device_with_module_bays(
        f"{tag}-page",
        ["Page Bay"],
        manufacturer=page_manufacturer,
        serial=f"{tag.upper()}-PAGE",
    )
    member = make_device_with_module_bays(
        f"{tag}-member",
        ["Carrier Bay"],
        manufacturer=member_manufacturer,
        serial=f"{tag.upper()}-MEMBER",
    )
    virtual_chassis = VirtualChassis.objects.create(name=f"{tag}-chassis", master=page)
    for position, device in ((1, page), (2, member)):
        device.virtual_chassis = virtual_chassis
        device.vc_position = position
        device.save(update_fields=["virtual_chassis", "vc_position"])
    return page, member, member_manufacturer


@pytest.mark.django_db
@pytest.mark.parametrize("target_has_holder", [False, True])
def test_vc_install_checks_conflicts_on_the_row_target(client, live_librenms, target_has_holder):
    from dcim.models import Module
    from django.urls import reverse

    from netbox_librenms_plugin.models import NormalizationRule
    from netbox_librenms_plugin.tests.cache_test_helpers import seed_inventory
    from netbox_librenms_plugin.tests.conftest import install_module, make_module_bay, make_module_type, make_superuser
    from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
    from netbox_librenms_plugin.tests.view_test_helpers import module_tab_forms
    from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

    target, other, other_maker = _make_mixed_manufacturer_chassis("install-conflict")
    seed_mapping(target, "default", own=9312)
    live_librenms.server.device_info_response(device_id=9312, hostname=target.name)
    NormalizationRule.objects.create(
        scope="serial", match_pattern=r"^TAG (.+)$", replacement=r"\1", manufacturer=other_maker
    )
    off_target = install_module(other, "Carrier Bay", "OTHER-HOLDER", serial="TAG ABC123")
    if target_has_holder:
        for index in range(2):
            bay = make_module_bay(other, f"Other Bay {index}")
            install_module(other, bay.name, "OTHER-HOLDER", serial="TAG ABC123")
        bay = make_module_bay(target, "Holder Bay")
        install_module(target, bay.name, "TARGET-HOLDER", serial="ABC123")
    module_type = make_module_type("TARGET-CARD", manufacturer=target.device_type.manufacturer)
    inventory = [
        {
            "entPhysicalIndex": 81,
            "entPhysicalClass": "module",
            "entPhysicalName": "Page Bay",
            "entPhysicalContainedIn": 0,
            "entPhysicalParentRelPos": 1,
            "entPhysicalModelName": module_type.model,
            "entPhysicalSerialNum": "ABC123",
        }
    ]
    inventory = stack_inventory(inventory, [target, other], on_member={81: target.vc_position})
    seed_inventory(DeviceModuleTableView(), target, inventory, librenms_id=9312)
    client.force_login(make_superuser("install-conflict-user"))

    # The page is the other member, so a check on the page device looks on the wrong device.
    response = client.get(
        reverse(
            "plugins:netbox_librenms_plugin:sync_cache_fragment",
            kwargs={"object_type": "device", "pk": other.pk, "tab": "modules"},
        ),
        {"server_key": "default"},
    )

    assert response.status_code == 200
    (row,) = response.context["module_sync"]["table"].data
    assert row["selected_device_id"] == target.pk
    forms = [form for form in module_tab_forms(response.content.decode()).forms if "/install-module/" in form["action"]]
    if target_has_holder:
        assert row["serial_conflict_ambiguous"] is True
        assert not forms
    else:
        assert row["serial_conflict_module"] == off_target
        assert row["serial_conflict_visible"] is True
        (form,) = forms
        assert client.post(form["action"], form["fields"]).status_code == 302
        assert Module.objects.filter(device=target, module_bay__name="Page Bay", serial="ABC123").exists()


@pytest.mark.django_db
def test_vc_carrier_rules_follow_the_attributed_members_manufacturer():
    """A member row must use carrier rules selected for that member's manufacturer."""
    from dcim.models import ModuleType

    from netbox_librenms_plugin.models import CarrierAutoInstallRule

    page, member, member_manufacturer = _make_mixed_manufacturer_chassis("carrier-context")
    carrier_type = ModuleType.objects.create(manufacturer=member_manufacturer, model="Member Carrier")
    CarrierAutoInstallRule.objects.create(
        manufacturer=member_manufacturer,
        device_type_pattern=member.device_type.model,
        librenms_child_class="powerSupply",
        librenms_child_name_pattern="Member Orphan",
        netbox_bay_name_pattern="Carrier Bay",
        carrier_module_type=carrier_type,
    )
    inventory = [
        {
            "entPhysicalIndex": 101,
            "entPhysicalClass": "powerSupply",
            "entPhysicalName": "Member Orphan",
            "entPhysicalModelName": "UNMAPPED-CHILD",
            "entPhysicalParentRelPos": 2,
            "entPhysicalContainedIn": 0,
        }
    ]

    rows = _run_build_context_real(_make_view(), stack_inventory(inventory, [page, member], on_member={101: 2}), page)

    assert rows[0]["selected_device_id"] == member.pk
    assert rows[0]["carrier_install_options"][0]["module_type_id"] == carrier_type.pk


@pytest.mark.django_db
@pytest.mark.parametrize("twin", [False, True], ids=["one-bay", "two-bays-of-one-name"])
def test_a_device_bay_name_of_two_bays_gets_no_carrier_offer(twin):
    """NetBox keeps two device bays named "Carrier Bay"; the button would name one name for two bays."""
    from dcim.models import ModuleBay, ModuleType

    from netbox_librenms_plugin.models import CarrierAutoInstallRule
    from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays

    device = make_device_with_module_bays(f"twin-carrier-{twin}", ["Carrier Bay"])
    if twin:
        ModuleBay.objects.create(device=device, name="Carrier Bay", position="2")
    manufacturer = device.device_type.manufacturer
    carrier_type = ModuleType.objects.create(manufacturer=manufacturer, model=f"Twin Carrier {twin}")
    CarrierAutoInstallRule.objects.create(
        manufacturer=manufacturer,
        device_type_pattern=device.device_type.model,
        librenms_child_class="powerSupply",
        librenms_child_name_pattern="Orphan PSU",
        netbox_bay_name_pattern="Carrier Bay",
        carrier_module_type=carrier_type,
    )
    inventory = [
        {
            "entPhysicalIndex": 101,
            "entPhysicalClass": "powerSupply",
            "entPhysicalName": "Orphan PSU",
            "entPhysicalModelName": "UNMAPPED-CHILD",
            "entPhysicalContainedIn": 0,
        }
    ]

    (row,) = _run_build_context_real(_make_view(), inventory, device)

    assert [option["bay_name"] for option in row.get("carrier_install_options", [])] == (
        [] if twin else ["Carrier Bay"]
    )


@pytest.mark.django_db
@pytest.mark.parametrize("twin", [False, True], ids=["one-bay", "two-bays-of-one-name"])
def test_a_device_bay_name_of_two_bays_is_no_empty_bay_hint(twin):
    """A holder hint names an empty device bay; a name that two device bays carry places nothing, so it is left out."""
    from dcim.models import ModuleBay

    from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays

    device = make_device_with_module_bays(f"twin-hint-{twin}", ["Holder A"])
    if twin:
        ModuleBay.objects.create(device=device, name="Holder A", position="2")
    inventory = [
        {
            "entPhysicalIndex": 101,
            "entPhysicalClass": "module",
            "entPhysicalName": "Orphan Card",
            "entPhysicalModelName": "UNMAPPED-CARD",
            "entPhysicalContainedIn": 0,
        }
    ]

    (row,) = _run_build_context_real(_make_view(), inventory, device)

    assert ("'Holder A'" in (row.get("model_warning") or "")) is (not twin)


@pytest.mark.django_db
def test_rule_admission_does_not_change_the_cached_inventory():
    """Presentation markers must not change the snapshot whose digest binds every module action."""
    from copy import deepcopy

    from netbox_librenms_plugin.tests.conftest import make_device

    device = make_device("module-digest-admission")
    inventory = [
        {
            "entPhysicalIndex": 102,
            "entPhysicalClass": "other",
            "entPhysicalName": "Rule admitted module",
            "entPhysicalModelName": "RULE-MODEL",
            "entPhysicalContainedIn": 0,
        }
    ]
    cached = deepcopy(inventory)

    rows = _run_build_context_real(_make_view(), inventory, device)

    assert rows[0]["ent_physical_index"] == 102
    assert inventory == cached


@pytest.mark.django_db
def test_a_rule_admitted_row_keeps_its_attributed_member_context():
    """A presentation copy must not drop the member the item's parent attributed it to."""
    from netbox_librenms_plugin.models import InventoryIgnoreRule

    page, member, _member_manufacturer = _make_mixed_manufacturer_chassis("admitted-context")
    InventoryIgnoreRule.objects.create(
        name="Admit sensors reported as other",
        match_type=InventoryIgnoreRule.MATCH_CLASS_IS,
        pattern="other",
        action=InventoryIgnoreRule.ACTION_INCLUDE,
        require_serial_match_parent=False,
    )
    inventory = [
        {
            "entPhysicalIndex": 140,
            "entPhysicalClass": "stack",
            "entPhysicalName": "Switch stack",
            "entPhysicalContainedIn": 0,
        },
        {
            "entPhysicalIndex": 143,
            "entPhysicalClass": "chassis",
            "entPhysicalName": "Chassis 1",
            "entPhysicalParentRelPos": 1,
            "entPhysicalContainedIn": 140,
            "entPhysicalSerialNum": page.serial,
        },
        {
            "entPhysicalIndex": 141,
            "entPhysicalClass": "chassis",
            "entPhysicalName": "Chassis 2",
            "entPhysicalParentRelPos": 2,
            "entPhysicalContainedIn": 140,
            "entPhysicalSerialNum": member.serial,
        },
        # No serial and no position of its own: only the parent chassis serial ties it to the member.
        {
            "entPhysicalIndex": 142,
            "entPhysicalClass": "other",
            "entPhysicalName": "Member sensor",
            "entPhysicalModelName": "MEMBER-SENSOR",
            "entPhysicalDescr": "Member sensor 0",
            "entPhysicalContainedIn": 141,
        },
    ]

    rows = _run_build_context_real(_make_view(), inventory, page)

    admitted = next(row for row in rows if row["ent_physical_index"] == 142)
    assert admitted["selected_device_id"] == member.pk
    assert admitted["member_resolution_source"] == "ancestor-serial"


@pytest.mark.django_db
def test_vc_descendants_use_their_own_member_context():
    """A descendant attributed by serial must use that member's rule and device context."""
    from netbox_librenms_plugin.models import InventoryIgnoreRule

    page, member, member_manufacturer = _make_mixed_manufacturer_chassis("descendant-context")
    InventoryIgnoreRule.objects.filter(match_type=InventoryIgnoreRule.MATCH_SERIAL_DEVICE).delete()
    InventoryIgnoreRule.objects.create(
        name="Skip member descendant",
        match_type=InventoryIgnoreRule.MATCH_ENDS_WITH,
        pattern="Hidden member child",
        action=InventoryIgnoreRule.ACTION_SKIP,
        require_serial_match_parent=False,
        manufacturer=member_manufacturer,
    )
    inventory = [
        {
            "entPhysicalIndex": 110,
            "entPhysicalClass": "module",
            "entPhysicalName": "Page parent",
            "entPhysicalModelName": "PAGE-PARENT",
            "entPhysicalSerialNum": page.serial,
            "entPhysicalContainedIn": 0,
        },
        {
            "entPhysicalIndex": 111,
            "entPhysicalClass": "module",
            "entPhysicalName": "Hidden member child",
            "entPhysicalModelName": "HIDDEN-CHILD",
            "entPhysicalSerialNum": member.serial,
            "entPhysicalContainedIn": 110,
        },
        {
            "entPhysicalIndex": 112,
            "entPhysicalClass": "module",
            "entPhysicalName": "Visible member child",
            "entPhysicalModelName": "VISIBLE-CHILD",
            "entPhysicalSerialNum": member.serial,
            "entPhysicalContainedIn": 110,
        },
    ]

    rows = _run_build_context_real(_make_view(), stack_inventory(inventory, [page, member]), page)

    assert {row["name"] for row in rows} == {"Page parent", "Visible member child"}
    visible_child = next(row for row in rows if row["name"] == "Visible member child")
    assert visible_child["selected_device_id"] == member.pk


@pytest.mark.django_db
@pytest.mark.parametrize("parent_class", ["module", "fan", "chassis", "container"])
def test_vc_hardware_parent_outside_the_stack_gives_its_child_no_member(client, settings, parent_class):
    """A hardware parent outside the stack proves no member, and its child's slot number names none either."""
    from django.core.cache import cache
    from django.urls import reverse

    from netbox_librenms_plugin.tests.conftest import make_superuser
    from netbox_librenms_plugin.tests.view_test_helpers import trusted_module_inventory_payload
    from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

    configure_servers(
        settings, {"default": {"librenms_url": "https://librenms.example.com", "api_token": "test-token"}}
    )
    page, _member, _manufacturer = _make_mixed_manufacturer_chassis("default-parent")
    inventory = [
        {
            "entPhysicalIndex": 120,
            "entPhysicalClass": parent_class,
            "entPhysicalName": "Fan tray",
            "entPhysicalModelName": "FAN-TRAY",
            "entPhysicalContainedIn": 0,
        },
        {
            "entPhysicalIndex": 121,
            "entPhysicalClass": "fan",
            "entPhysicalName": "Fan 2",
            "entPhysicalModelName": "FAN",
            "entPhysicalParentRelPos": 2,
            "entPhysicalContainedIn": 120,
        },
    ]
    # The stack is a second root, so the hardware parent and its child sit outside the stack.
    inventory = [*stack_inventory([], [page, _member]), *inventory]
    payload = trusted_module_inventory_payload(page, inventory, librenms_id=9302)
    cache.set(DeviceModuleTableView().get_cache_key(page, "inventory", server_key="default"), payload, 300)
    cache.set("librenms_device_info_default_9302", (True, {"device_id": 9302, "hostname": page.name}), 300)
    client.force_login(make_superuser("default-parent-user"))

    response = client.get(
        reverse("plugins:netbox_librenms_plugin:device_librenms_sync", args=[page.pk]),
        {"tab": "modules", "server_key": "default"},
    )

    assert response.status_code == 200
    rows = list(response.context["module_sync"]["table"].data)
    child = next(row for row in rows if row["ent_physical_index"] == 121)
    assert (child["member_unattributed"], child["member_resolution_source"]) == (True, "unattributed")


@pytest.mark.django_db
def test_junos_vc_rows_on_the_page_belong_to_the_member_they_name(client, settings, librenms_server):
    """Junos rows under the one VC root belong to the member their FPC names, not to the root's master."""
    from django.core.cache import cache
    from django.urls import reverse

    from netbox_librenms_plugin.tests.conftest import make_superuser
    from netbox_librenms_plugin.tests.view_test_helpers import trusted_module_inventory_payload
    from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

    from netbox_librenms_plugin.tests.conftest import bind_librenms_server

    bind_librenms_server(settings, librenms_server, server_key="default")
    master, member = make_junos_vc_members("junos-modules")
    inventory = junos_vc_inventory()
    librenms_server.inventory_response(9355, inventory)
    payload = trusted_module_inventory_payload(master, inventory, librenms_id=9355)
    cache.set(DeviceModuleTableView().get_cache_key(master, "inventory", server_key="default"), payload, 300)
    cache.set("librenms_device_info_default_9355", (True, {"device_id": 9355, "hostname": master.name}), 300)
    client.force_login(make_superuser("junos-modules-user"))

    response = client.get(
        reverse("plugins:netbox_librenms_plugin:device_librenms_sync", args=[master.pk]),
        {"tab": "modules", "server_key": "default"},
    )

    assert any("/inventory/" in request["path"] for request in librenms_server.requests)
    assert response.status_code == 200
    owners = {
        row["ent_physical_index"]: row["selected_device_id"] for row in response.context["module_sync"]["table"].data
    }
    assert owners[2] == master.pk
    assert owners[4] == member.pk
    # The FPC 1 container carries the member serial, so it is transparent and its PIC is a row.
    assert owners[1210] == member.pk


@pytest.mark.django_db
@pytest.mark.parametrize("grant_on_member", ["view", "change", None], ids=["view", "change", "hidden"])
def test_the_missing_inventory_class_alert_names_a_member_only_to_its_viewer(
    client, settings, librenms_server, grant_on_member
):
    """The alert names and counts each refused member; it names one only for a viewer with a view or change grant."""
    from dcim.models import Device
    from django.core.cache import cache
    from django.urls import reverse

    from netbox_librenms_plugin.models import InventoryIgnoreRule
    from netbox_librenms_plugin.tests.conftest import bind_librenms_server
    from netbox_librenms_plugin.tests.view_test_helpers import (
        grant,
        make_user_with_perms,
        trusted_module_inventory_payload,
    )
    from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

    bind_librenms_server(settings, librenms_server, server_key="default")
    InventoryIgnoreRule.objects.filter(action=InventoryIgnoreRule.ACTION_INCLUDE).update(enabled=False)
    master, member = make_junos_vc_members(f"class-scope-{grant_on_member}")
    inventory = junos_vc_inventory()
    librenms_server.inventory_response(9358, inventory)
    payload = trusted_module_inventory_payload(master, inventory, librenms_id=9358)
    cache.set(DeviceModuleTableView().get_cache_key(master, "inventory", server_key="default"), payload, 300)
    cache.set("librenms_device_info_default_9358", (True, {"device_id": 9358, "hostname": "class-scope"}), 300)
    user = make_user_with_perms(f"class-scope-{grant_on_member}", [("view", Device)], constraints={"pk": master.pk})
    if grant_on_member:
        user = grant(user, grant_on_member, Device, constraints={"pk": member.pk})
    client.force_login(user)

    response = client.get(
        reverse("plugins:netbox_librenms_plugin:device_librenms_sync", args=[master.pk]),
        {"tab": "modules", "server_key": "default"},
    )

    module_sync = response.context["module_sync"]
    shown = grant_on_member is not None
    assert response.status_code == 200
    alert = re.search(
        r'<div[^>]*id="module-no-inventory-class">(.*?)</div>\s*</div>', response.content.decode(), flags=re.S
    ).group(1)
    assert master.name in alert
    assert (member.name in alert) is shown
    assert member.get_absolute_url() not in alert
    assert module_sync["devices_without_inventory_class"] == ([master, member] if shown else [master])
    assert module_sync["hidden_devices_without_inventory_class"] == (0 if shown else 1)
    # The alert counts a hidden member, so the viewer learns that one more member has no admitted class.
    hidden_count = re.search(r'data-hidden-member-count="(\d+)">(\d+)\b', alert)
    assert (hidden_count.groups() if hidden_count else None) == (None if shown else ("1", "1"))


@pytest.mark.django_db
def test_a_standalone_device_with_a_junos_vc_inventory_keeps_every_row(client, settings, librenms_server):
    """A Junos stack that imported standalone has no members, so every row stays on the page."""
    from django.core.cache import cache
    from django.urls import reverse

    from netbox_librenms_plugin.tests.conftest import make_device, make_superuser
    from netbox_librenms_plugin.tests.view_test_helpers import trusted_module_inventory_payload
    from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

    from netbox_librenms_plugin.tests.conftest import bind_librenms_server

    bind_librenms_server(settings, librenms_server, server_key="default")
    device = make_device("junos-standalone-modules")
    inventory = junos_vc_inventory()
    librenms_server.inventory_response(9357, inventory)
    payload = trusted_module_inventory_payload(device, inventory, librenms_id=9357)
    cache.set(DeviceModuleTableView().get_cache_key(device, "inventory", server_key="default"), payload, 300)
    cache.set("librenms_device_info_default_9357", (True, {"device_id": 9357, "hostname": device.name}), 300)
    client.force_login(make_superuser("junos-standalone-modules-user"))

    response = client.get(
        reverse("plugins:netbox_librenms_plugin:device_librenms_sync", args=[device.pk]),
        {"tab": "modules", "server_key": "default"},
    )

    assert response.status_code == 200
    rows = response.context["module_sync"]["table"].data
    assert rows
    assert {row["selected_device_id"] for row in rows} == {device.pk}


@pytest.mark.django_db
def test_a_decorated_junos_fpc_serial_that_names_another_member_refuses_the_table(client, settings, librenms_server):
    """Juniper reports "S/N 12350"; after the serial rules it names the member at the other position, so no row shows."""
    from django.core.cache import cache
    from django.urls import reverse

    from netbox_librenms_plugin.models import NormalizationRule
    from netbox_librenms_plugin.tests.conftest import make_superuser
    from netbox_librenms_plugin.tests.view_test_helpers import trusted_module_inventory_payload
    from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

    from netbox_librenms_plugin.tests.conftest import bind_librenms_server

    bind_librenms_server(settings, librenms_server, server_key="default")
    NormalizationRule.objects.get_or_create(
        scope="serial", match_pattern=r"^S/N\s+(.+)$", manufacturer=None, defaults={"replacement": r"\1"}
    )
    master, member = make_junos_vc_members("junos-decorated")
    # NetBox numbers the members the other way round, so only the serial can name FPC 1's member.
    master.serial, member.serial = "12350", "12345"
    for device in (master, member):
        device.save(update_fields=["serial"])
    inventory = [
        {**row, "entPhysicalSerialNum": f"S/N {row['entPhysicalSerialNum']}"} if row["entPhysicalSerialNum"] else row
        for row in junos_vc_inventory()
    ]
    librenms_server.inventory_response(9356, inventory)
    payload = trusted_module_inventory_payload(master, inventory, librenms_id=9356)
    cache.set(DeviceModuleTableView().get_cache_key(master, "inventory", server_key="default"), payload, 300)
    cache.set("librenms_device_info_default_9356", (True, {"device_id": 9356, "hostname": master.name}), 300)
    client.force_login(make_superuser("junos-decorated-user"))

    response = client.get(
        reverse("plugins:netbox_librenms_plugin:device_librenms_sync", args=[master.pk]),
        {"tab": "modules", "server_key": "default"},
    )

    assert any("/inventory/" in request["path"] for request in librenms_server.requests)
    assert response.status_code == 200
    assert response.context["module_sync"]["table"] is None
    assert response.context["module_sync"]["vc_numbering_error"]


@pytest.mark.django_db
def test_member_contexts_batch_interface_permissions_and_keep_action_scopes():
    """Two permission reads cover every member without mixing view and change grants."""
    from dcim.models import Interface
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from netbox_librenms_plugin.librenms_api import LibreNMSAPI
    from netbox_librenms_plugin.tests.conftest import configured_server_key, make_device, make_interface
    from netbox_librenms_plugin.tests.view_test_helpers import grant, make_request, make_user_with_perms
    from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

    members = [make_device(f"permission-member-{index}") for index in range(3)]
    interfaces = [make_interface(member, "Gi0/1") for member in members]
    user = make_user_with_perms("member-permission-reader", [], plugin_write=False)
    user = grant(user, "view", Interface, constraints={"pk__in": [interfaces[0].pk, interfaces[1].pk]})
    user = grant(user, "change", Interface, constraints={"pk__in": [interfaces[1].pk, interfaces[2].pk]})
    # Warm the real user permission cache before measuring the interface reads.
    user.get_all_permissions()
    view = _bare_view(BaseModuleTableView)
    view._librenms_api = LibreNMSAPI(server_key=configured_server_key())
    view.request = make_request("get", user=user)

    with CaptureQueriesContext(connection) as queries:
        contexts = view._build_member_contexts(members[0], members, [])

    permission_queries = [
        query["sql"]
        for query in queries
        if 'FROM "dcim_interface"' in query["sql"] and '"custom_field_data"' not in query["sql"]
    ]
    for index, interface in enumerate(interfaces):
        assert contexts[members[index].pk]["viewable_interface_ids"] == ({interface.pk} if index < 2 else set())
        assert contexts[members[index].pk]["changeable_interface_ids"] == ({interface.pk} if index > 0 else set())
    assert len(permission_queries) == 2
