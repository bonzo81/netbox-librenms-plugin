"""
The inputs that decide which inventory rows the Modules tab renders, loaded once per request.

The table, the grants it signs and every module writer read these inputs from one
:class:`InventoryPolicy`. The fingerprint is a hash of the same loaded rows, so a grant signed
for one policy cannot pass a writer that loads another.
"""

import hashlib
import json
from dataclasses import dataclass, field
from functools import cached_property


def _concrete_values(obj):
    """Return every stored column of *obj*, keyed by attribute name."""
    return {field.attname: field.value_from_object(obj) for field in obj._meta.concrete_fields}


def _device_identity(device):
    """Return the device fields that attribution and the pattern-less rules read."""
    device_type = device.device_type
    return {
        "pk": device.pk,
        "virtual_chassis_id": device.virtual_chassis_id,
        "vc_position": device.vc_position,
        "serial": device.serial,
        "device_type_id": device.device_type_id,
        "manufacturer_id": device_type.manufacturer_id,
        "model": device_type.model,
        "part_number": device_type.part_number,
    }


def _validate_rules(inventory_rules, serial_rules, module_rules, bay_mappings, carrier_rules, numbering_rules):
    """Raise RuleConfigurationError for the first rule whose regex or replacement does not work."""
    from netbox_librenms_plugin.serial_identity import SerialRules

    for rule in inventory_rules:
        if rule.enabled:
            _ = rule._compiled_pattern, rule.compiled_filters
    # Every chain is built, so every serial rule is checked.
    SerialRules(serial_rules).candidates()
    # The table and the writers apply these only for the names they meet, so a broken one is found here first.
    for rule in module_rules:
        _ = rule.compiled_match_pattern
    for mapping in bay_mappings:
        _ = mapping._compiled_pattern
    for rule in carrier_rules:
        _ = rule._compiled_device_type_pattern, rule._compiled_child_name_pattern, rule._compiled_bay_name_pattern
    for rule in numbering_rules:
        _ = rule._compiled_device_type_pattern


@dataclass(frozen=True)
class InventoryPolicy:
    """
    The loaded policy inputs of one Modules page and their fingerprint.

    Attributes:
        page_device_id (int): The device whose Modules page the policy belongs to.
        master_id (int | None): The master of the page device's Virtual Chassis.
        members (tuple): The Virtual Chassis members ordered by pk, or only the page device.
        inventory_rules (tuple): Every InventoryIgnoreRule, enabled or not, ordered by pk.
        serial_rules (tuple): Every serial-scope NormalizationRule, ordered by pk.
        numbering_rules (tuple): Every VCMemberNumberingRule, ordered by pk.
        fingerprint (str): The SHA-256 of the canonical JSON of all the inputs above, of the module type and module
            bay NormalizationRules, and of every ModuleBayMapping, ModuleTypeMapping and CarrierAutoInstallRule.
        rule_error (RuleConfigurationError | None): The error of the first rule that does not work, or None.

    """

    page_device_id: int
    master_id: int | None
    members: tuple
    inventory_rules: tuple
    serial_rules: tuple
    numbering_rules: tuple
    fingerprint: str
    rule_error: Exception | None = field(default=None, compare=False)

    def checked(self):
        """Return this policy, or raise the RuleConfigurationError of the first rule that does not work."""
        if self.rule_error is not None:
            raise self.rule_error
        return self

    def member(self, device_id):
        """Return the loaded device with pk *device_id* when it is the page device or one of its members."""
        return next((member for member in self.members if member.pk == device_id), None)

    @property
    def page_device(self):
        """Return the loaded page device."""
        return self.member(self.page_device_id)

    @property
    def vc_members(self) -> list:
        """Return the Virtual Chassis members for attribution, or [] for a device outside a Virtual Chassis."""
        return list(self.members) if self.page_device.virtual_chassis_id else []

    def rules_for(self, manufacturer) -> list:
        """Return the enabled rules that apply to *manufacturer*: its own and the unscoped ones, in pk order."""
        manufacturer_id = getattr(manufacturer, "pk", None)
        return [
            rule for rule in self.inventory_rules if rule.enabled and rule.manufacturer_id in {None, manufacturer_id}
        ]

    @cached_property
    def serial_identity_rules(self):
        """Return the loaded serial rules as the :class:`SerialRules` that every serial decision of the page reads."""
        from netbox_librenms_plugin.serial_identity import SerialRules

        return SerialRules(self.serial_rules)

    def device_serial_context(self, device):
        """Return the context of the Device serial of *device*: the master's, or its own type's without a master."""
        if self.master_id is None:
            return self.serial_identity_rules.for_module_target(device)
        return self.chassis_serial_context()

    def chassis_serial_context(self):
        """Return the serial context of the page device and its Virtual Chassis members: the master's manufacturer."""
        from netbox_librenms_plugin.serial_identity import UNAVAILABLE_MASTER_LINK, SerialContext

        if self.master_id is None:
            return self.serial_identity_rules.for_module_target(self.page_device)
        # The fingerprint signs this master id, so the context reads it, not a new chassis query.
        master = self.member(self.master_id)
        if master is None:
            return SerialContext(None, (), unavailable=UNAVAILABLE_MASTER_LINK)
        return self.serial_identity_rules.for_module_target(master)

    def chassis_numbering_mode(self) -> str:
        """
        Return the member numbering mode of the page device's Virtual Chassis: the rule of its master's DeviceType.

        Raises:
            VCNumberingError: The chassis has no master among its loaded members.
            RuleConfigurationError: A candidate numbering rule stores a pattern that does not compile.

        """
        from netbox_librenms_plugin.import_utils.virtual_chassis import (
            VC_NUMBERING_NO_MASTER,
            VCNumberingError,
            numbering_mode_for,
        )

        master = self.member(self.master_id) if self.master_id is not None else None
        if master is None:
            raise VCNumberingError(VC_NUMBERING_NO_MASTER)
        return numbering_mode_for(master.device_type, self.numbering_rules)


def load_inventory_policy(page_device_id) -> InventoryPolicy:
    """
    Load the inventory policy inputs of one Modules page and validate every rule that the table can apply.

    Args:
        page_device_id (int): The pk of the device whose Modules page is rendered or written.

    Returns:
        InventoryPolicy: The loaded inputs and their fingerprint.

    Raises:
        Device.DoesNotExist: When the page device no longer exists.
        RuleConfigurationError: When a rule that the table can apply does not work; see ``read_inventory_policy``.

    """
    return read_inventory_policy(page_device_id).checked()


def read_inventory_policy(page_device_id) -> InventoryPolicy:
    """
    Load the inventory policy inputs of one Modules page and record the error of a rule that does not work.

    The module snapshot holds LibreNMS facts, and only its serial context reads the rules. So the refresh and the
    snapshot status read the policy here, and a rule that does not work stops only the table and the writers.

    Args:
        page_device_id (int): The pk of the device whose Modules page is rendered or written.

    Returns:
        InventoryPolicy: The loaded inputs and their fingerprint. Its ``rule_error`` holds the error when an enabled
            InventoryIgnoreRule, a serial, module type or module bay NormalizationRule, a ModuleBayMapping, a
            CarrierAutoInstallRule or, for a page device in a Virtual Chassis, a VCMemberNumberingRule stores a pattern
            or replacement that does not work.

    Raises:
        Device.DoesNotExist: When the page device no longer exists.

    """
    from dcim.models import Device

    from netbox_librenms_plugin.models import (
        CarrierAutoInstallRule,
        InventoryIgnoreRule,
        ModuleBayMapping,
        ModuleTypeMapping,
        NormalizationRule,
        RuleConfigurationError,
        VCMemberNumberingRule,
    )

    page = Device.objects.select_related("virtual_chassis").get(pk=page_device_id)
    master_id = page.virtual_chassis.master_id if page.virtual_chassis_id else None
    devices = Device.objects.select_related("device_type__manufacturer").order_by("pk")
    if page.virtual_chassis_id:
        members = tuple(devices.filter(virtual_chassis_id=page.virtual_chassis_id))
    else:
        members = tuple(devices.filter(pk=page.pk))
    page_member = next((member for member in members if member.pk == page.pk), None)
    if page_member is None or page_member.virtual_chassis_id != page.virtual_chassis_id:
        # The page device left or joined a Virtual Chassis between the two reads.
        raise Device.DoesNotExist(f"Device {page_device_id} changed while its inventory policy was read")
    inventory_rules = tuple(InventoryIgnoreRule.objects.order_by("pk"))
    serial_rules = tuple(NormalizationRule.objects.filter(scope=NormalizationRule.SCOPE_SERIAL).order_by("pk"))
    numbering_rules = tuple(VCMemberNumberingRule.objects.order_by("pk"))
    # The other NormalizationRule scopes that the Modules table applies: the module type and module bay lookups.
    module_scopes = (NormalizationRule.SCOPE_MODULE_TYPE, NormalizationRule.SCOPE_MODULE_BAY)
    module_rules = tuple(NormalizationRule.objects.filter(scope__in=module_scopes).order_by("pk"))
    bay_mappings = tuple(ModuleBayMapping.objects.order_by("pk"))
    carrier_rules = tuple(CarrierAutoInstallRule.objects.order_by("pk"))
    # Only a Virtual Chassis page numbers members, so a numbering rule cannot break a device outside one.
    checked_numbering = numbering_rules if page.virtual_chassis_id else ()
    try:
        _validate_rules(inventory_rules, serial_rules, module_rules, bay_mappings, carrier_rules, checked_numbering)
    except RuleConfigurationError as exc:
        rule_error = exc
    else:
        rule_error = None
    canonical = {
        "page": {"id": page.pk, "virtual_chassis_id": page.virtual_chassis_id, "master_id": master_id},
        "devices": [_device_identity(member) for member in members],
        "inventory_rules": [_concrete_values(rule) for rule in inventory_rules],
        "serial_rules": [_concrete_values(rule) for rule in serial_rules],
        "numbering_rules": [_concrete_values(rule) for rule in numbering_rules],
        # The table and the writers load these rule tables on their own; an edit to one refuses the earlier forms.
        "module_rules": [_concrete_values(rule) for rule in module_rules],
        "bay_mappings": [_concrete_values(mapping) for mapping in bay_mappings],
        "type_mappings": [_concrete_values(mapping) for mapping in ModuleTypeMapping.objects.order_by("pk")],
        "carrier_rules": [_concrete_values(rule) for rule in carrier_rules],
    }
    serialized = json.dumps(canonical, sort_keys=True, separators=(",", ":"), default=str)
    return InventoryPolicy(
        page_device_id=page.pk,
        master_id=master_id,
        members=members,
        inventory_rules=inventory_rules,
        serial_rules=serial_rules,
        numbering_rules=numbering_rules,
        fingerprint=hashlib.sha256(serialized.encode()).hexdigest(),
        rule_error=rule_error,
    )
