"""Real-ORM tests for the bay matcher and for the bulk installer's writes where the table placed a row."""

import re

import pytest

from netbox_librenms_plugin.tests.conftest import (
    install_module,
    make_device,
    make_device_with_module_bays,
    make_module_bay,
    make_module_bay_type,
    make_module_type,
)
from netbox_librenms_plugin.utils import netbox_constrains_module_bay_types

pytestmark = pytest.mark.django_db

requires_module_bay_types = pytest.mark.skipif(
    not netbox_constrains_module_bay_types(), reason="NetBox constrains module bays by type from 4.7"
)


def test_contributed_mappings_load_under_an_ascii_default(monkeypatch):
    from pathlib import Path

    from netbox_librenms_plugin.tests.conftest import load_contrib_bay_mappings

    original_open = Path.open

    def ascii_default(path, *args, **kwargs):
        if "encoding" not in kwargs and (not args or "b" not in args[0]):
            kwargs["encoding"] = "ascii"
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", ascii_default)

    assert load_contrib_bay_mappings()


def _item(index, model, name, *, parent=0, descr=None, phys_class="module", serial="", **extra):
    row = {
        "entPhysicalIndex": index,
        "entPhysicalModelName": model,
        "entPhysicalName": name,
        "entPhysicalDescr": name if descr is None else descr,
        "entPhysicalClass": phys_class,
        "entPhysicalContainedIn": parent,
        "entPhysicalSerialNum": serial,
    }
    row.update(extra)
    return row


def _bays(device):
    from dcim.models import ModuleBay

    return list(ModuleBay.objects.filter(device=device).select_related("installed_module"))


def _match_bay(item, index_map, module_bays, *, exact=(), regex=(), module_type=None):
    """Return the bay that the table's matcher places *item* in; *module_type* gives the bay types it fits."""
    from netbox_librenms_plugin.utils import module_type_bay_type_ids
    from netbox_librenms_plugin.views.base.modules_view import BaseModuleTableView

    from netbox_librenms_plugin.import_utils.virtual_chassis import inventory_parents

    return BaseModuleTableView.decide_bay(
        item,
        # The table passes the parent map with the rows below each parent; build it from the same rows.
        inventory_parents(index_map.values()),
        module_bays,
        exact_mappings=list(exact),
        regex_mappings=list(regex),
        manufacturer=None,
        norm_rules_bay={},
        foreign_indices=frozenset(),
        accepted_bay_types=module_type_bay_type_ids(module_type),
    ).bay


def _placed_in(device, name):
    """Return the placement of a row that the table matched to the bay *name* of *device*."""
    from dcim.models import ModuleBay

    from netbox_librenms_plugin.module_grants import Placement

    return Placement(ModuleBay.objects.get(device=device, name=name).pk)


def _provided_by(index, parent=None):
    """Return the placement of a row whose bay comes with the module of the row *index*, through its *parent* row."""
    from netbox_librenms_plugin.module_grants import Placement

    return Placement(provider_index=index, parent_index=parent or index)


def _mapping(**kwargs):
    from netbox_librenms_plugin.models import ModuleBayMapping

    return ModuleBayMapping.objects.create(**kwargs)


class TestModuleIsWithin:
    """A parent row's module must sit in the provider's module, so the two renders cannot place it elsewhere."""

    @staticmethod
    def _holder_of(device):
        """Build the device-wide ancestry map the production code passes in."""
        from dcim.models import Module

        return dict(Module.objects.filter(device=device).values_list("pk", "module_bay__module_id"))

    def test_a_module_two_levels_down_is_within(self):
        from netbox_librenms_plugin.views.sync.modules import InstallBranchView

        device = make_device_with_module_bays("within-deep", ["Slot 2"])
        iom = install_module(device, "Slot 2", "WITHIN-DEEP-IOM", child_bays=("2/x1",))
        xiom = install_module(device, "2/x1", "WITHIN-DEEP-XIOM", child_bays=("x1/1",), parent_module=iom)
        mda = install_module(device, "x1/1", "WITHIN-DEEP-MDA", parent_module=xiom)

        assert InstallBranchView._module_is_within(mda.pk, iom.pk, self._holder_of(device))

    def test_a_sibling_and_a_holder_are_not_within(self):
        from netbox_librenms_plugin.views.sync.modules import InstallBranchView

        device = make_device_with_module_bays("within-sibling", ["Slot 1", "Slot 2"])
        first = install_module(device, "Slot 1", "WITHIN-SIB-A", child_bays=("Port A",))
        second = install_module(device, "Slot 2", "WITHIN-SIB-B")
        child = install_module(device, "Port A", "WITHIN-SIB-CHILD", parent_module=first)
        holder_of = self._holder_of(device)

        assert not InstallBranchView._module_is_within(second.pk, first.pk, holder_of)
        assert not InstallBranchView._module_is_within(first.pk, child.pk, holder_of)


class TestMatchBay:
    """Bay matching falls through mappings, direct names, and finally position."""

    def test_a_regex_mapping_resolves_a_vendor_optics_label(self):
        device = make_device("match-bay-regex")
        bay = make_module_bay(device, "Optics0/0/0/5")
        mapping = _mapping(
            librenms_name=r"Optics (\d+/\d+/\d+/\d+)",
            librenms_class="",
            netbox_bay_name=r"Optics\1",
            is_regex=True,
        )
        item = _item(30, "SFP-X", "Optics 0/0/0/5", phys_class="")

        matched = _match_bay(item, {30: item}, {bay.name: bay}, regex=[mapping])

        assert matched == bay

    @pytest.mark.parametrize(
        ("container_index", "expected_bay"),
        [(10, "SFP 1"), (11, "SFP 2")],
    )
    def test_an_unnamed_container_slot_is_matched_by_its_position(self, container_index, expected_bay):
        """A transceiver in an unnamed cage resolves by which cage slot it sits in."""
        device = make_device(f"match-bay-position-{container_index}")
        bays = {name: make_module_bay(device, name) for name in ("SFP 1", "SFP 2")}
        rows = [
            _item(1, "LC-CARD", "Slot 1", phys_class="module"),
            _item(10, "", "Cage A", parent=1, phys_class="container", entPhysicalParentRelPos=1),
            _item(11, "", "Cage B", parent=1, phys_class="container", entPhysicalParentRelPos=2),
            _item(30, "SFP-X", "Transceiver", parent=container_index, phys_class="module"),
        ]
        index_map = {row["entPhysicalIndex"]: row for row in rows}

        matched = _match_bay(index_map[30], index_map, dict(bays))

        assert matched == bays[expected_bay]

    @staticmethod
    def _optic_in_first_cage(module_type):
        rows = [
            _item(1, "CARRIER-4X", "subslot 0/1"),
            _item(10, "", "", parent=1, phys_class="container", entPhysicalParentRelPos=0),
            _item(30, module_type.model, "transceiver 0", parent=10),
        ]
        return {row["entPhysicalIndex"]: row for row in rows}

    def test_the_position_fallback_never_places_an_optic_in_a_power_supply_bay(self):
        device = make_device("match-fit-psu-name")
        bay = make_module_bay(device, "Power Supply Module 1", position="1")
        module_type = make_module_type("MATCH-FIT-OPTIC")
        index_map = self._optic_in_first_cage(module_type)

        assert _match_bay(index_map[30], index_map, {bay.name: bay}, module_type=module_type) is None

    @requires_module_bay_types
    def test_the_matcher_picks_the_fitting_bay_among_bays_at_one_position(self):
        device = make_device("match-fit-type-picks")
        refused = make_module_bay(device, "Module 1", position="1", bay_types=("psu",))
        fitting = make_module_bay(device, "Optic 1", position="1", bay_types=("sfp-plus",))
        module_type = make_module_type("MATCH-FIT-PICKED-OPTIC")
        module_type.module_bay_types.set([make_module_bay_type("sfp-plus")])
        index_map = self._optic_in_first_cage(module_type)

        bays = {bay.name: bay for bay in (refused, fitting)}

        assert _match_bay(index_map[30], index_map, bays, module_type=module_type) == fitting

    @requires_module_bay_types
    def test_a_refused_interface_label_bay_does_not_hide_a_fitting_one(self):
        """Te1/1/2 names port 2: a refused "SFP 2" must leave "Port 2" to be tried."""
        device = make_device("match-fit-label")
        refused = make_module_bay(device, "SFP 2", bay_types=("psu",))
        fitting = make_module_bay(device, "Port 2", bay_types=("sfp-plus",))
        module_type = make_module_type("MATCH-FIT-LABEL-OPTIC")
        module_type.module_bay_types.set([make_module_bay_type("sfp-plus")])
        rows = [
            _item(1, "CARRIER-4X", "subslot 1/1"),
            _item(10, "", "", parent=1, phys_class="container", entPhysicalParentRelPos=0),
            # A port without a serial only holds hardware, so the optic carries one.
            _item(30, module_type.model, "Te1/1/2", parent=10, phys_class="port", serial="SN-TE-1-1-2"),
        ]
        index_map = {row["entPhysicalIndex"]: row for row in rows}

        bays = {bay.name: bay for bay in (refused, fitting)}

        assert _match_bay(index_map[30], index_map, bays, module_type=module_type) == fitting


class TestInstallSingleResolutionPaths:
    """The shared installer writes a row only where the table placed it: a matched bay or a provider's module."""

    @staticmethod
    def _install(device, item, index_map=None, *, placement, installed_for=None, **overrides):
        from dcim.models import Interface, Module, ModuleBay

        from netbox_librenms_plugin.module_writes import lock_module_write, observe_module_write
        from netbox_librenms_plugin.views.sync.modules import (
            InstallBranchView,
            _module_component_specs,
            _resolve_install_module_type,
        )

        module_types = {mt.model: mt for mt in overrides.pop("module_types", [])}
        kwargs = {
            "module_bays": ModuleBay.objects.all(),
            "changeable_components": {model: model.objects.all() for _, _, model in _module_component_specs()},
            "changeable_interfaces": Interface.objects.all(),
            "deletable_interfaces": Interface.objects.all(),
            "nameable": Module.objects.all(),
        }
        scope = lock_module_write(
            observe_module_write(device_ids=[device.pk]), incoming=[item.get("entPhysicalSerialNum")]
        ).lock_module_types(mt.pk for mt in module_types.values())
        kwargs["write_scope"] = scope
        kwargs.update(overrides)
        index_map = index_map if index_map is not None else {item["entPhysicalIndex"]: item}
        return InstallBranchView._install_single(
            device,
            item,
            _resolve_install_module_type(device, item, module_types, {mt.pk for mt in module_types.values()}),
            placement=placement,
            installed_for=installed_for or {},
            naming_map=index_map,
            ancestry_map=index_map,
            **kwargs,
        )

    def test_a_row_below_a_provider_never_takes_a_sibling_modules_bay(self):
        """The provider's module owns no bay of the row's name; a sibling's unique bay of that name stays out."""
        from dcim.models import Module, ModuleBay

        device = make_device_with_module_bays("provider-sibling-write", ["Slot 1", "Slot 2"])
        provider = install_module(device, "Slot 1", "PROVIDER-SIBLING-PARENT")
        sibling = install_module(device, "Slot 2", "PROVIDER-SIBLING-OTHER", child_bays=("Transceiver 2",))
        module_type = make_module_type("PROVIDER-SIBLING-SFP")
        index_map = {
            10: _item(10, provider.module_type.model, "Linecard 1"),
            20: _item(20, module_type.model, "Transceiver 2", parent=10),
        }

        result = self._install(
            device,
            index_map[20],
            index_map,
            placement=_provided_by(10),
            installed_for={10: provider.pk},
            module_types=[module_type],
        )

        assert not Module.objects.filter(module_type=module_type).exists(), f"wrong-bay write: {result}"
        assert not ModuleBay.objects.filter(module=sibling, installed_module__isnull=False).exists()
        assert result == {"status": "skipped", "name": "Transceiver 2", "reason": "no matching bay"}

    def test_a_row_whose_provider_got_no_module_in_this_request_is_not_placed(self):
        """The provider's bay is empty, so another card's bay of the row's name is no place for it."""
        from dcim.models import Module

        device = make_device_with_module_bays("provider-missing-write", ["Slot 1", "Slot 2"])
        install_module(device, "Slot 2", "PROVIDER-MISSING-OTHER", child_bays=("Transceiver 1",))
        module_type = make_module_type("PROVIDER-MISSING-SFP")
        index_map = {
            10: _item(10, "PROVIDER-MISSING-CARD", "Slot 1"),
            20: _item(20, module_type.model, "Transceiver 1", parent=10),
        }

        result = self._install(device, index_map[20], index_map, placement=_provided_by(10), module_types=[module_type])

        assert result == {"status": "skipped", "name": "Transceiver 1", "reason": "no matching bay"}
        assert not Module.objects.filter(module_type=module_type).exists()

    def test_a_row_for_an_already_installed_module_still_reports_its_own_bay(self):
        """The occupancy report is how an existing module's LibreNMS port gets bound.

        LibreNMS reports a container and the module inside it as two rows, so the table places the row in the
        very bay that the row's own module occupies. _install_single then returns "bay already occupied" with
        that module pk, which is the only signal _should_attempt_bind_for_result accepts to bind the port. The module
        is the row's own only with the row's type and the same serial identity.
        """
        from netbox_librenms_plugin.views.sync.modules import _should_attempt_bind_for_result

        device = make_device("existing-module-rebind")
        make_module_bay(device, "SFP 1")
        module = install_module(device, "SFP 1", "EXISTING-REBIND-SFP", serial="REBIND-1")
        index_map = {
            10: _item(10, "", "SFP 1", phys_class="container"),
            30: _item(30, module.module_type.model, "Optic", parent=10, serial="REBIND-1"),
        }

        result = self._install(
            device,
            index_map[30],
            index_map,
            placement=_placed_in(device, "SFP 1"),
            module_types=[module.module_type],
        )

        assert result == {
            "status": "skipped",
            "name": "Optic",
            "reason": "bay already occupied",
            "module_pk": module.pk,
        }
        assert _should_attempt_bind_for_result(result), "the bind path must still run for this row"

    def test_a_row_for_an_already_installed_nested_module_still_reports_its_own_bay(self):
        """The row's own module can sit in a bay nested under another module, as a converter in a line card."""
        from netbox_librenms_plugin.views.sync.modules import _should_attempt_bind_for_result

        device = make_device_with_module_bays("nested-module-rebind", ["Slot 1"])
        card = install_module(device, "Slot 1", "NESTED-REBIND-CARD", child_bays=("X2 Port 2",))
        converter = install_module(device, "X2 Port 2", "NESTED-REBIND-CONV", serial="REBIND-2", parent_module=card)
        index_map = {
            10: _item(10, "", "Port Container 3/2", phys_class="container"),
            30: _item(30, converter.module_type.model, "Converter 3/2", parent=10, serial="REBIND-2"),
        }

        result = self._install(
            device,
            index_map[30],
            index_map,
            placement=_placed_in(device, "X2 Port 2"),
            module_types=[converter.module_type],
        )

        assert result == {
            "status": "skipped",
            "name": "Converter 3/2",
            "reason": "bay already occupied",
            "module_pk": converter.pk,
        }
        assert _should_attempt_bind_for_result(result), "the bind path must still run for this row"

    def test_a_bay_below_the_parent_rows_module_is_not_searched(self):
        """The row goes only into a bay of its parent row's own module, never into one of a module below it."""
        from dcim.models import Module

        device = make_device_with_module_bays("below-parent-bay", ["Slot 2"])
        iom = install_module(device, "Slot 2", "BELOW-PARENT-IOM", child_bays=("2/x1",))
        xiom = install_module(device, "2/x1", "BELOW-PARENT-XIOM", child_bays=("x1/1",), parent_module=iom)
        install_module(device, "x1/1", "BELOW-PARENT-MDA", child_bays=("1/c2",), parent_module=xiom)
        module_type = make_module_type("BELOW-PARENT-OPTIC")
        _mapping(librenms_name="2/x1/1/c2", librenms_class="", netbox_bay_name="1/c2")
        index_map = {
            10: _item(10, xiom.module_type.model, "XIOM 2/x1"),
            30: _item(30, module_type.model, "2/x1/1/c2", parent=10),
        }

        result = self._install(
            device,
            index_map[30],
            index_map,
            placement=_provided_by(10),
            installed_for={10: xiom.pk},
            module_types=[module_type],
        )

        assert result == {"status": "skipped", "name": "2/x1/1/c2", "reason": "no matching bay"}
        assert not Module.objects.filter(module_type=module_type).exists()

    def test_a_parent_rows_module_outside_the_providers_is_not_used(self):
        """A parent row placed somewhere else than in the provider's module cannot bring the row's bay."""
        from dcim.models import Module

        device = make_device_with_module_bays("parent-outside-provider", ["Slot 1", "Slot 2"])
        provider = install_module(device, "Slot 1", "PARENT-OUTSIDE-OUTER")
        parent = install_module(device, "Slot 2", "PARENT-OUTSIDE-DAUGHTER", child_bays=("Cage 1",))
        module_type = make_module_type("PARENT-OUTSIDE-OPTIC")
        index_map = {
            10: _item(10, provider.module_type.model, "Slot 1"),
            20: _item(20, parent.module_type.model, "Slot 2", parent=10),
            30: _item(30, module_type.model, "Cage 1", parent=20),
        }

        result = self._install(
            device,
            index_map[30],
            index_map,
            placement=_provided_by(10, parent=20),
            installed_for={10: provider.pk, 20: parent.pk},
            module_types=[module_type],
        )

        assert result == {"status": "skipped", "name": "Cage 1", "reason": "no matching bay"}
        assert not Module.objects.filter(module_type=module_type).exists()

    @requires_module_bay_types
    def test_the_install_skips_a_placed_bay_whose_bay_types_refuse_the_module(self):
        """A type that resolves after the render can refuse the bay that the table matched for no type."""
        from dcim.models import Module

        device = make_device("install-fit-type-refused")
        make_module_bay(device, "Module 1", position="1", bay_types=("psu",))
        module_type = make_module_type("INSTALL-FIT-TYPED-OPTIC")
        module_type.module_bay_types.set([make_module_bay_type("sfp-plus")])
        item = _item(30, module_type.model, "transceiver 0")

        result = self._install(device, item, placement=_placed_in(device, "Module 1"), module_types=[module_type])

        assert result == {"status": "skipped", "name": "transceiver 0", "reason": "no matching bay"}
        assert not Module.objects.filter(device=device).exists()

    @requires_module_bay_types
    def test_a_preloaded_bay_type_map_adds_no_query_per_install(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from netbox_librenms_plugin.utils import load_module_type_bay_types

        device = make_device("install-fit-preloaded")
        make_module_bay(device, "Optic 1", position="1", bay_types=("sfp-plus",))
        module_type = make_module_type("INSTALL-FIT-PRELOADED-OPTIC")
        module_type.module_bay_types.set([make_module_bay_type("sfp-plus")])
        item = _item(30, module_type.model, "transceiver 0")
        type_bay_types = load_module_type_bay_types()

        with CaptureQueriesContext(connection) as queries:
            result = self._install(
                device,
                item,
                placement=_placed_in(device, "Optic 1"),
                module_types=[module_type],
                type_bay_types=type_bay_types,
            )

        assert result["status"] == "installed", result
        # NetBox's own install validation reads full bay type rows; only a per-type id read is the plugin's.
        per_type_read = re.compile(r'SELECT "dcim_modulebaytype"\."id"(?: AS "pk")? FROM')
        assert not [q for q in queries.captured_queries if per_type_read.match(q["sql"])]

    @staticmethod
    def _psu_below_a_provider(tag, bay_name, *, phys_class="powerSupply"):
        """Return ``(device, provider module, psu type, index map)``: the PSU's bay comes with the provider's module."""
        device = make_device_with_module_bays(f"{tag}-device", ["Slot 1"])
        provider = install_module(device, "Slot 1", f"{tag}-CARRIER", child_bays=(bay_name,))
        module_type = make_module_type(f"{tag}-PSU")
        index_map = {
            10: _item(10, provider.module_type.model, "Slot 1"),
            40: _item(40, module_type.model, "Power Supply 1", parent=10, phys_class=phys_class),
        }
        return device, provider, module_type, index_map

    def test_omitted_mappings_are_loaded_from_the_database(self):
        device, provider, module_type, index_map = self._psu_below_a_provider("install-loads-mappings", "PS1")
        _mapping(librenms_name="Power Supply 1", librenms_class="powerSupply", netbox_bay_name="PS1")

        result = self._install(
            device,
            index_map[40],
            index_map,
            placement=_provided_by(10),
            installed_for={10: provider.pk},
            module_types=[module_type],
        )

        assert result["status"] == "installed", result
        assert result["name"] == f"{module_type.model} → PS1"

    def test_a_class_with_surrounding_whitespace_still_takes_its_class_mapping(self):
        """The installer trims the class the same way the table does before a class-scoped mapping compares it."""
        device, provider, module_type, index_map = self._psu_below_a_provider(
            "install-class-whitespace", "PSU Bay A", phys_class=" powerSupply "
        )
        mapping = _mapping(librenms_name="Power Supply 1", librenms_class="powerSupply", netbox_bay_name="PSU Bay A")

        result = self._install(
            device,
            index_map[40],
            index_map,
            placement=_provided_by(10),
            installed_for={10: provider.pk},
            module_types=[module_type],
            exact_mappings=[mapping],
            regex_mappings=[],
            norm_rules_bay={},
        )

        assert result["status"] == "installed", result
        assert result["name"] == f"{module_type.model} → PSU Bay A"

    def test_bay_normalization_rules_apply_when_the_caller_preloads_none(self):
        """Normalized candidates are always part of the chain; without preloaded rules they are read from the database."""
        from netbox_librenms_plugin.models import NormalizationRule

        NormalizationRule.objects.create(
            scope="module_bay", match_pattern=r"^Power Supply (\d+)$", replacement=r"PSU\1"
        )
        device, provider, module_type, index_map = self._psu_below_a_provider("install-norm-not-preloaded", "PSU1")

        result = self._install(
            device,
            index_map[40],
            index_map,
            placement=_provided_by(10),
            installed_for={10: provider.pk},
            module_types=[module_type],
            exact_mappings=[],
            regex_mappings=[],
        )

        assert result["status"] == "installed", result
        assert result["name"] == f"{module_type.model} → PSU1"

    def test_a_row_without_a_placement_skips_without_installing(self):
        from dcim.models import Module

        from netbox_librenms_plugin.module_grants import Placement

        device = make_device_with_module_bays("install-no-bay", ["Slot 1"])
        module_type = make_module_type("INSTALL-NO-BAY-CARD")
        item = _item(41, module_type.model, "Slot 1", phys_class="module")

        result = self._install(device, item, placement=Placement(), module_types=[module_type])

        assert result == {"status": "skipped", "name": "Slot 1", "reason": "no matching bay"}
        assert not Module.objects.filter(device=device).exists()

    def test_the_installed_name_reports_adopted_components(self):
        from dcim.models import Interface, InterfaceTemplate, ModuleBayTemplate

        device = make_device_with_module_bays("install-adopts", ["Slot 1"])
        module_type = make_module_type("INSTALL-ADOPT-CARD")
        InterfaceTemplate.objects.create(module_type=module_type, name="Te1/1/1", type="10gbase-x-sfpp")
        InterfaceTemplate.objects.create(module_type=module_type, name="Te1/1/2", type="10gbase-x-sfpp")
        ModuleBayTemplate.objects.create(module_type=module_type, name="Nested Bay")
        adopted = Interface.objects.create(device=device, name="Te1/1/1", type="10gbase-x-sfpp")
        item = _item(42, module_type.model, "Slot 1", phys_class="module")

        result = self._install(device, item, placement=_placed_in(device, "Slot 1"), module_types=[module_type])

        adopted.refresh_from_db()
        assert result["status"] == "installed"
        assert result["adopted_components"] == 1
        assert result["name"].endswith("(adopted 1 existing component(s))")
        assert adopted.module_id == result["module_pk"]
        # The unmatched template still had to be created fresh, not adopted.
        assert Interface.objects.get(device=device, name="Te1/1/2").module_id == result["module_pk"]

    def test_a_component_outside_the_change_scope_blocks_the_install(self):
        from dcim.models import Interface, InterfaceTemplate, Module

        device = make_device_with_module_bays("install-adopt-denied", ["Slot 1"])
        module_type = make_module_type("INSTALL-ADOPT-DENIED-CARD")
        InterfaceTemplate.objects.create(module_type=module_type, name="Te1/1/1", type="10gbase-x-sfpp")
        Interface.objects.create(device=device, name="Te1/1/1", type="10gbase-x-sfpp")
        item = _item(43, module_type.model, "Slot 1", phys_class="module")

        result = self._install(
            device,
            item,
            placement=_placed_in(device, "Slot 1"),
            module_types=[module_type],
            changeable_components={Interface: Interface.objects.none()},
        )

        assert result["status"] == "skipped"
        assert result["reason"] == "a matching interface is not available for module adoption"
        assert not Module.objects.filter(device=device).exists()

    def test_a_serial_that_does_not_fit_is_refused_without_installing(self):
        """The table offers no install of such a row, and the writer refuses it with the same decision."""
        from dcim.models import Module

        from netbox_librenms_plugin.serial_identity import stored_form_refusal

        device = make_device_with_module_bays("install-bad-serial", ["Slot 1"])
        module_type = make_module_type("INSTALL-BAD-SERIAL-CARD")
        item = _item(44, module_type.model, "Slot 1", phys_class="module", serial="x" * 500)

        result = self._install(device, item, placement=_placed_in(device, "Slot 1"), module_types=[module_type])

        assert (result["status"], result["reason"]) == ("skipped", stored_form_refusal("x" * 500, Module))
        assert not Module.objects.filter(device=device).exists()
