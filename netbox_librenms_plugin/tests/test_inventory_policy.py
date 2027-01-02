"""The inventory policy fingerprint: which inputs change it, which do not, and which rules refuse to load."""

import pytest

pytestmark = pytest.mark.django_db


@pytest.fixture
def chassis():
    """Return a two-member Virtual Chassis of two vendors, its page device first."""
    from dcim.models import Manufacturer

    from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays, make_virtual_chassis

    vendor = Manufacturer.objects.create(name="Policy Member Vendor", slug="policy-member-vendor")
    page = make_device_with_module_bays("policy-page", ["Slot 1"], serial="POLICY-A")
    member = make_device_with_module_bays("policy-member", ["Slot 1"], manufacturer=vendor, serial="POLICY-B")
    virtual_chassis = make_virtual_chassis("policy-vc", page, member)
    return page, member, virtual_chassis


def fingerprint(device):
    from netbox_librenms_plugin.inventory_policy import load_inventory_policy

    return load_inventory_policy(device.pk).fingerprint


def _rule(**fields):
    from netbox_librenms_plugin.models import InventoryIgnoreRule

    return InventoryIgnoreRule.objects.create(
        **{"name": "Policy rule", "match_type": "contains", "pattern": "x", "action": "skip", **fields}
    )


def _update(model_class, pk, **fields):
    model_class.objects.filter(pk=pk).update(**fields)


def _rule_edit(field, value):
    def change(page, member, virtual_chassis):
        from netbox_librenms_plugin.models import InventoryIgnoreRule

        rule = _rule(enabled=False)
        before = fingerprint(page)
        _update(InventoryIgnoreRule, rule.pk, **{field: value})
        return before

    return change


def _member_edit(**fields):
    def change(page, member, virtual_chassis):
        from dcim.models import Device

        before = fingerprint(page)
        _update(Device, member.pk, **fields)
        return before

    return change


def _member_type_edit(**fields):
    def change(page, member, virtual_chassis):
        from dcim.models import DeviceType

        before = fingerprint(page)
        _update(DeviceType, member.device_type_id, **fields)
        return before

    return change


def _member_manufacturer(page, member, virtual_chassis):
    from dcim.models import DeviceType, Manufacturer

    before = fingerprint(page)
    other = Manufacturer.objects.create(name="Policy Other Vendor", slug="policy-other-vendor")
    _update(DeviceType, member.device_type_id, manufacturer=other)
    return before


def _member_leaves(page, member, virtual_chassis):
    from dcim.models import Device

    before = fingerprint(page)
    _update(Device, member.pk, virtual_chassis=None, vc_position=None)
    return before


def _master(page, member, virtual_chassis):
    from dcim.models import VirtualChassis

    before = fingerprint(page)
    _update(VirtualChassis, virtual_chassis.pk, master=member)
    return before


def _rule_added(page, member, virtual_chassis):
    before = fingerprint(page)
    _rule()
    return before


def _rule_deleted(page, member, virtual_chassis):
    rule = _rule()
    before = fingerprint(page)
    rule.delete()
    return before


def _serial_rule(field, value):
    def change(page, member, virtual_chassis):
        from netbox_librenms_plugin.models import NormalizationRule

        rule = NormalizationRule.objects.create(scope="serial", match_pattern="^S/N (.+)$", replacement=r"\1")
        before = fingerprint(page)
        _update(NormalizationRule, rule.pk, **{field: value})
        return before

    return change


def _module_rule_added(model_name, fields):
    """Return a change that adds a row of a module rule table, whose *fields* callable gives the column values."""

    def change(page, member, virtual_chassis):
        from netbox_librenms_plugin import models

        values = fields()
        before = fingerprint(page)
        getattr(models, model_name).objects.create(**values)
        return before

    return change


def _type_mapping():
    from netbox_librenms_plugin.tests.conftest import make_module_type

    return {"librenms_model": "POLICY-REPORTED", "netbox_module_type": make_module_type("POLICY-MAPPED")}


def _carrier_rule():
    from netbox_librenms_plugin.tests.conftest import make_module_type

    return {
        "librenms_child_class": "port",
        "librenms_child_name_pattern": "Transceiver",
        "netbox_bay_name_pattern": "Slot 1",
        "carrier_module_type": make_module_type("POLICY-CARRIER"),
    }


CHANGES = {
    "rule-added": _rule_added,
    "rule-deleted": _rule_deleted,
    "disabled-rule-enabled": _rule_edit("enabled", True),
    "rule-action": _rule_edit("action", "transparent"),
    "rule-match-type": _rule_edit("match_type", "regex"),
    "rule-pattern": _rule_edit("pattern", "y"),
    "rule-name-filter": _rule_edit("name_pattern", "^x"),
    "rule-description-filter": _rule_edit("description_pattern", "^x"),
    "rule-model-filter": _rule_edit("model_pattern", "^x"),
    "rule-serial-guard": _rule_edit("require_serial_match_parent", False),
    "rule-label": _rule_edit("name", "Renamed"),
    "member-serial": _member_edit(serial="POLICY-C"),
    "member-position": _member_edit(vc_position=7),
    "member-leaves": _member_leaves,
    "master": _master,
    "member-type-model": _member_type_edit(model="Policy Model 2"),
    "member-type-part-number": _member_type_edit(part_number="PN-2"),
    "member-manufacturer": _member_manufacturer,
    "serial-rule-pattern": _serial_rule("match_pattern", "^SN (.+)$"),
    "serial-rule-replacement": _serial_rule("replacement", r"\g<1>"),
    "serial-rule-priority": _serial_rule("priority", 5),
    "module-bay-rule": _module_rule_added(
        "NormalizationRule", lambda: {"scope": "module_bay", "match_pattern": "^Slot", "replacement": "Bay"}
    ),
    "module-type-rule": _module_rule_added(
        "NormalizationRule", lambda: {"scope": "module_type", "match_pattern": "^X-(.+)$", "replacement": r"\1"}
    ),
    "bay-mapping": _module_rule_added(
        "ModuleBayMapping", lambda: {"librenms_name": "Slot 1", "librenms_class": "", "netbox_bay_name": "Slot 1"}
    ),
    "type-mapping": _module_rule_added("ModuleTypeMapping", _type_mapping),
    "carrier-rule": _module_rule_added("CarrierAutoInstallRule", _carrier_rule),
}


@pytest.mark.parametrize("change", list(CHANGES))
def test_each_policy_input_changes_the_fingerprint(chassis, change):
    page, member, virtual_chassis = chassis
    before = CHANGES[change](page, member, virtual_chassis)

    assert fingerprint(page) != before


def test_inputs_outside_the_policy_keep_the_fingerprint(chassis):
    """Bays, names and the rule scopes that the Modules table does not apply leave the fingerprint as it is."""
    from dcim.models import Device, ModuleBay

    from netbox_librenms_plugin.models import NormalizationRule

    page, member, _virtual_chassis = chassis
    before = fingerprint(page)
    _update(ModuleBay, ModuleBay.objects.get(device=member, name="Slot 1").pk, name="Slot 9")
    _update(Device, member.pk, name="policy-member-renamed")
    NormalizationRule.objects.create(scope="device_type", match_pattern="^DT", replacement="Type")

    assert fingerprint(page) == before


def test_restoring_an_input_restores_the_fingerprint(chassis):
    from dcim.models import Device

    page, member, _virtual_chassis = chassis
    before = fingerprint(page)
    _update(Device, member.pk, serial="POLICY-TEMP")
    assert fingerprint(page) != before

    _update(Device, member.pk, serial="POLICY-B")

    assert fingerprint(page) == before


def test_every_member_page_shares_one_device_set(chassis):
    from netbox_librenms_plugin.inventory_policy import load_inventory_policy

    page, member, _virtual_chassis = chassis

    assert [device.pk for device in load_inventory_policy(member.pk).members] == sorted([page.pk, member.pk])


@pytest.mark.parametrize(
    ("model", "fields", "field"),
    [
        ("InventoryIgnoreRule", {"match_type": "regex", "pattern": "["}, "pattern"),
        ("InventoryIgnoreRule", {"name_pattern": "("}, "name_pattern"),
        ("InventoryIgnoreRule", {"description_pattern": "("}, "description_pattern"),
        ("InventoryIgnoreRule", {"model_pattern": "("}, "model_pattern"),
        ("NormalizationRule", {"match_pattern": "("}, "match_pattern"),
        ("NormalizationRule", {"replacement": r"\3"}, "replacement"),
    ],
)
def test_a_rule_that_does_not_work_refuses_the_load(chassis, model, fields, field):
    from netbox_librenms_plugin import models
    from netbox_librenms_plugin.inventory_policy import load_inventory_policy

    page, _member, _virtual_chassis = chassis
    if model == "InventoryIgnoreRule":
        rule = _rule()
    else:
        rule = models.NormalizationRule.objects.create(
            scope="serial", match_pattern=r"^(S/N) (\S+)$", replacement=r"\2"
        )
    _update(getattr(models, model), rule.pk, **fields)

    with pytest.raises(models.RuleConfigurationError) as excinfo:
        load_inventory_policy(page.pk)

    assert (excinfo.value.rule_pk, excinfo.value.field, excinfo.value.rule_url) == (
        rule.pk,
        field,
        rule.get_absolute_url(),
    )


def test_a_disabled_rule_that_does_not_compile_does_not_refuse_the_load(chassis):
    from netbox_librenms_plugin.inventory_policy import load_inventory_policy
    from netbox_librenms_plugin.models import InventoryIgnoreRule

    page, _member, _virtual_chassis = chassis
    rule = _rule(enabled=False)
    _update(InventoryIgnoreRule, rule.pk, match_type="regex", pattern="[")

    assert load_inventory_policy(page.pk).fingerprint


def test_rules_for_a_manufacturer_are_its_own_and_the_unscoped_ones_in_pk_order(chassis):
    from netbox_librenms_plugin.inventory_policy import load_inventory_policy
    from netbox_librenms_plugin.models import InventoryIgnoreRule

    page, member, _virtual_chassis = chassis
    InventoryIgnoreRule.objects.all().delete()
    member_rule = _rule(manufacturer=member.device_type.manufacturer)
    global_rule = _rule()
    _rule(manufacturer=page.device_type.manufacturer)
    _rule(manufacturer=member.device_type.manufacturer, enabled=False)
    policy = load_inventory_policy(page.pk)

    assert policy.rules_for(member.device_type.manufacturer) == [member_rule, global_rule]
    assert policy.rules_for(None) == [global_rule]


def _page_leaves(page, other_chassis):
    from dcim.models import Device

    _update(Device, page.pk, virtual_chassis=None, vc_position=None)


def _page_joins(page, other_chassis):
    from dcim.models import Device

    _update(Device, page.pk, virtual_chassis=other_chassis, vc_position=9)


@pytest.mark.parametrize(
    ("in_chassis", "change"), [(True, _page_leaves), (False, _page_joins)], ids=["leaves", "joins"]
)
def test_a_chassis_change_between_the_two_device_reads_refuses_the_load(chassis, in_chassis, change):
    """The policy reads the page device, then its members; a chassis change between the reads refuses."""
    from dcim.models import Device, VirtualChassis
    from django.db import connection

    from netbox_librenms_plugin.inventory_policy import load_inventory_policy
    from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays

    member_page, _member, _virtual_chassis = chassis
    page = member_page if in_chassis else make_device_with_module_bays("policy-standalone", ["Slot 1"])
    other_chassis = VirtualChassis.objects.create(name="policy-other-vc")
    changed = []

    def change_after_the_page_read(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if not changed and 'FROM "dcim_device"' in sql:
            changed.append(sql)
            change(page, other_chassis)
        return result

    with connection.execute_wrapper(change_after_the_page_read), pytest.raises(Device.DoesNotExist):
        load_inventory_policy(page.pk)
    assert changed


@pytest.mark.django_db
class TestChassisSerialContext:
    """The serial context of a chassis policy reads the master that the fingerprint signs."""

    def test_the_chassis_serial_context_reads_the_master_that_the_fingerprint_signs(self, chassis):
        """A master change after the load does not change the context: the policy signed the loaded master."""
        from dcim.models import VirtualChassis

        from netbox_librenms_plugin.inventory_policy import load_inventory_policy
        from netbox_librenms_plugin.models import NormalizationRule

        page, member, virtual_chassis = chassis
        _update(VirtualChassis, virtual_chassis.pk, master=page)
        manufacturer_id = page.device_type.manufacturer_id
        NormalizationRule.objects.create(
            scope="serial", manufacturer_id=manufacturer_id, match_pattern="^PREFIX-(.+)$", replacement=r"\1"
        )
        policy = load_inventory_policy(page.pk)
        _update(VirtualChassis, virtual_chassis.pk, master=member)

        context = policy.chassis_serial_context()

        assert (context.manufacturer_id, context.unavailable) == (manufacturer_id, "")

    def test_a_master_outside_the_loaded_members_gives_an_unavailable_context(self, chassis):
        """A chassis master that is not one of the loaded members cannot decide the member serials."""
        from dcim.models import VirtualChassis

        from netbox_librenms_plugin.inventory_policy import load_inventory_policy
        from netbox_librenms_plugin.serial_identity import UNAVAILABLE_MASTER_LINK
        from netbox_librenms_plugin.tests.conftest import make_device_with_module_bays

        page, _member, virtual_chassis = chassis
        outsider = make_device_with_module_bays("policy-outsider", ["Slot 1"])
        _update(VirtualChassis, virtual_chassis.pk, master=outsider)

        assert load_inventory_policy(page.pk).chassis_serial_context().unavailable == UNAVAILABLE_MASTER_LINK
