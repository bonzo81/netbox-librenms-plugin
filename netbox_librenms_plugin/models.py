import functools
import re

import yaml
from dcim.choices import InterfaceTypeChoices
from dcim.models import DeviceType, Manufacturer, ModuleType, Platform
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower
from django.urls import reverse
from ipam.fields import IPNetworkField
from ipam.models import VRF
from netbox.models import NetBoxModel
from utilities.fields import ColorField
from utilities.querysets import RestrictedQuerySet

from netbox_librenms_plugin.utils import (
    REGEX_COMPILE_ERRORS,
    get_object_site_id,
    librenms_text,
    validate_regex_field,
)

# Characters removed by Python's no-argument str.strip(). PostgreSQL BTRIM removes only ASCII
# spaces when its second argument is absent, so pass this set explicitly wherever the database
# must enforce the same normalization as PortStackLagPattern.clean().
_PYTHON_STRIP_WHITESPACE = (
    "\t\n\v\f\r\x1c\x1d\x1e\x1f \x85\xa0"
    "\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000"
)


HIDDEN_RULE_ERROR_MESSAGE = "A stored rule does not work, and you may not view it. Ask an administrator to fix it."


class _HiddenRuleConfigurationError:
    """A broken stored rule as a viewer without view permission on the rule sees it: without the rule details."""

    visible = False
    public_message = HIDDEN_RULE_ERROR_MESSAGE


class RuleConfigurationError(Exception):
    """A stored rule holds a regex or a replacement that does not work, so no decision from its rule set is safe."""

    visible = True

    def __init__(self, rule, field):
        self.rule_model = type(rule)
        self.rule_pk = rule.pk
        self.rule_name = getattr(rule, "name", "") or str(rule)
        self.rule_kind = str(rule._meta.verbose_name)
        self.rule_url = rule.get_absolute_url()
        self.field = field
        self.value = getattr(rule, field)
        super().__init__(self.public_message)

    def shown_to(self, user):
        """Return this error as *user* may see it: the rule details need view permission on the rule."""
        # LibreNMSSettings is a plain Django model, so its manager has no restrict().
        if RestrictedQuerySet(model=self.rule_model).restrict(user, "view").filter(pk=self.rule_pk).exists():
            return self
        return _HiddenRuleConfigurationError()

    @property
    def public_message(self):
        """Return stored rule details without exception diagnostics."""
        return (
            f'{self.rule_kind[:1].upper()}{self.rule_kind[1:]} "{self.rule_name}" (ID {self.rule_pk}) stores an '
            f"invalid {self.field}: {self.value}. Fix the rule, then try again."
        )


def compile_rule_regex(rule, field):
    """
    Return the compiled regex that *rule* stores in *field*.

    Raises:
        RuleConfigurationError: When the stored regex does not compile.

    """
    try:
        return re.compile(getattr(rule, field))
    except REGEX_COMPILE_ERRORS as exc:
        raise RuleConfigurationError(rule, field) from exc


def check_rule_replacement(rule, compiled, field):
    """
    Raise when the replacement that *rule* stores in *field* is not a valid template for *compiled*.

    Raises:
        RuleConfigurationError: When the stored replacement refers to a group that *compiled* lacks.

    """
    try:
        _validate_replacement_template(compiled, getattr(rule, field))
    except (*REGEX_COMPILE_ERRORS, IndexError) as exc:
        raise RuleConfigurationError(rule, field) from exc


# A serial rule extracts one capture group, so its replacement names exactly one group.
_SERIAL_GROUP_REFERENCE = re.compile(r"\\(?P<number>[1-9][0-9]?)|\\g<(?P<group>[^>]+)>")


def serial_group_reference(compiled: re.Pattern, replacement: str):
    r"""
    Return the group that a serial rule's *replacement* names, or None when it names no defined group.

    The replacement must be exactly ``\N`` (1-99), ``\g<N>`` or ``\g<name>``. The evaluator reads
    ``match.group()`` of this reference and never expands a template, so ``\100`` cannot mean an octal escape.

    Args:
        compiled (re.Pattern): The rule's compiled match_pattern.
        replacement (str): The rule's replacement.

    Returns:
        int | str | None: The group number or name, or None.

    """
    reference = _SERIAL_GROUP_REFERENCE.fullmatch(replacement or "")
    if reference is None:
        return None
    number = reference["number"] or reference["group"]
    # A name is checked against the pattern's own groups, so every name that Python accepts works.
    if number.isascii() and number.isdigit():
        return int(number) if 1 <= int(number) <= compiled.groups else None
    return number if number in compiled.groupindex else None


def _trim_python_whitespace(expression):
    """Return a PostgreSQL expression with Python ``str.strip()`` semantics."""
    return models.Func(expression, models.Value(_PYTHON_STRIP_WHITESPACE), function="BTRIM")


def _validate_replacement_template(compiled: re.Pattern, replacement: str) -> None:
    r"""
    Verify that *replacement* is a valid back-reference template for *compiled*.

    ``re.sub(pattern, replacement, test_string)`` only evaluates group references
    when the pattern actually matches the test string.  Using the pattern text
    itself as the test string may silently accept an invalid replacement when the
    pattern does not match its own source (e.g. ``^(\\d+)$`` never matches the
    string ``^(\\d+)$``).

    This function constructs a synthetic test pattern with one trivial capture
    group per group in *compiled* (named groups are preserved so ``\\g<name>``
    references are validated correctly), guaranteeing a match and ensuring all
    back-references are exercised.

    Args:
        compiled (re.Pattern): The compiled pattern whose capture groups the template can reference.
        replacement (str): The replacement template to validate.

    Raises:
        re.error: If the replacement is invalid.
        IndexError: If the replacement is invalid.

    """
    n = compiled.groups
    if n == 0:
        test_pat = re.compile("a")
        test_str = "a"
    else:
        name_by_pos = {v: k for k, v in compiled.groupindex.items()}
        parts = [f"(?P<{name_by_pos[i]}>a)" if i in name_by_pos else "(a)" for i in range(1, n + 1)]
        test_pat = re.compile("".join(parts))
        test_str = "a" * n
    test_pat.sub(replacement, test_str)


class FullCleanOnSaveMixin:
    """Mixin that calls full_clean() on every save() so custom clean() logic runs even on programmatic saves."""

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)


class LibreNMSSettings(models.Model):
    """Store the selected LibreNMS server and plugin settings."""

    selected_server = models.CharField(
        max_length=100,
        default="default",
        help_text="The key of the selected LibreNMS server from configuration",
    )

    vc_member_name_pattern = models.CharField(
        max_length=100,
        default="-M{position}",
        help_text="Pattern for naming virtual chassis member devices. "
        "Available placeholders: {position}, {serial}. "
        "Example: '-M{position}' results in 'switch01-M2'",
    )

    location_parse_pattern = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Pattern describing the structure of the LibreNMS location string. "
        "Available placeholders: {region}, {site}, {location}, {rack}, {tenant}. "
        "Literal text between placeholders is treated as a separator. "
        "Example: '{site} - {rack}' parses 'NYC - R1' into site='NYC', rack='R1'. "
        "Leave blank to match the whole location string against site and location.",
    )

    location_parse_is_regex = models.BooleanField(
        default=False,
        help_text="Treat the location parse pattern as a raw regular expression with "
        "named groups (e.g. '(?P<site>[^-]+)-(?P<rack>.+)') instead of placeholders",
    )

    use_sysname_default = models.BooleanField(
        default=True,
        help_text="Use SNMP sysName instead of LibreNMS hostname when importing devices",
    )

    strip_domain_default = models.BooleanField(
        default=False,
        help_text="Remove domain suffix from device names during import",
    )

    remember_interface_name_per_platform = models.BooleanField(
        default=False,
        help_text="Remember each user's ifName or ifDescr choice separately for each device platform",
    )

    platform_version_tracking = models.BooleanField(
        default=False,
        help_text="Give each device and virtual machine the version platform of its LibreNMS OS version: "
        "a child of the OS platform, created when it is missing",
    )

    # Cable-sync provenance settings. DB/UI-managed (Settings page) rather than PLUGINS_CONFIG,
    # so changing them needs no NetBox restart. This uses the same split as the
    # SerialSensorTypePattern rows.
    cable_sync_tag = models.CharField(
        max_length=100,
        default="librenms",
        help_text="Provenance tag added to cables that cable sync creates or adopts",
    )

    cable_sync_tag_color = ColorField(
        default="009688",
        help_text="Color of the auto-created provenance tag and of the cables themselves",
    )

    cable_sync_description = models.CharField(
        max_length=200,
        default="Synced from LibreNMS",
        help_text="Cable description; the acting server key is appended, e.g. 'Synced from LibreNMS (production)'",
    )

    class Meta:
        """Meta options for LibreNMSSettings."""

        verbose_name = "LibreNMS Settings"
        verbose_name_plural = "LibreNMS Settings"

    def __str__(self):
        return f"LibreNMS Settings - Server: {self.selected_server}"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    def get_absolute_url(self):
        """Return the URL for the settings page."""
        return reverse("plugins:netbox_librenms_plugin:settings")


_INTERFACE_RULE_SET_TYPE = "set_type"
_INTERFACE_RULE_IGNORE = "ignore"
_INTERFACE_RULE_EXISTS = "A rule with the same platform, LibreNMS type, name pattern and speed already exists."


class InterfaceTypeMapping(FullCleanOnSaveMixin, NetBoxModel):
    """
    One interface rule: set a NetBox interface type for matching LibreNMS ports, or ignore them.

    ``interface_rules.InterfaceRuleMatcher`` is the one reader that applies these rules.
    """

    ACTION_SET_TYPE = _INTERFACE_RULE_SET_TYPE
    ACTION_IGNORE = _INTERFACE_RULE_IGNORE
    ACTION_CHOICES = [
        (ACTION_SET_TYPE, "Set type"),
        (ACTION_IGNORE, "Ignore"),
    ]

    action = models.CharField(
        max_length=10,
        choices=ACTION_CHOICES,
        default=ACTION_SET_TYPE,
        help_text="Set type gives matching ports a NetBox type. Ignore keeps them out of interface sync.",
    )
    platform = models.ForeignKey(
        Platform,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="librenms_interface_type_mappings",
        help_text="Apply only to interfaces of objects on this platform. Leave blank for every platform.",
    )
    name_pattern = models.CharField(
        max_length=200,
        blank=True,
        default="",
        help_text=(
            "Python regular expression, searched in ifName and in ifDescr (either match counts). "
            "Case-sensitive; use (?i) to ignore case. Leave blank for any name."
        ),
    )
    librenms_type = models.CharField(
        max_length=100,
        blank=True,
        default="",
        help_text="LibreNMS ifType, matched exactly. Leave blank for any type.",
    )
    # NULL means "no output type": an Ignore rule sets none.
    netbox_type = models.CharField(  # noqa: DJ001
        max_length=50,
        choices=InterfaceTypeChoices,
        null=True,
        blank=True,
        help_text="The NetBox interface type a Set type rule writes. Leave blank on an Ignore rule.",
    )
    librenms_speed = models.BigIntegerField(
        null=True,
        blank=True,
        help_text="Minimum port speed in Kbps. Needs a LibreNMS type; not used on an Ignore rule.",
    )
    description = models.TextField(
        blank=True,
        help_text="Optional description or notes about this interface type mapping",
    )

    def clean(self):
        """Normalize the selectors and check the action, type and speed rules."""
        super().clean()
        self.librenms_type = (self.librenms_type or "").strip()
        # Whitespace can be part of a regex, so the pattern is kept verbatim.
        self.name_pattern = self.name_pattern or ""
        self.netbox_type = self.netbox_type or None
        errors = {}
        if self.name_pattern:
            try:
                validate_regex_field(self.name_pattern, "name_pattern")
            except ValidationError as exc:
                # The message is the plugin's own text about the rule's regex; it names no object.
                # nosemgrep: caught-error-text  # noqa: ERA001
                errors.update(exc.message_dict)
        if self.action == self.ACTION_SET_TYPE and self.netbox_type is None:
            errors["netbox_type"] = "A Set type rule needs a NetBox type."
        elif self.action == self.ACTION_IGNORE and self.netbox_type is not None:
            errors["netbox_type"] = "An Ignore rule sets no NetBox type. Leave this field blank."
        if self.librenms_speed is not None:
            if self.action == self.ACTION_IGNORE:
                errors["librenms_speed"] = "An Ignore rule takes no speed."
            elif not self.librenms_type:
                errors["librenms_speed"] = "A speed needs a LibreNMS type."
        if errors:
            # The errors hold only the plugin's own messages about this rule.
            # nosemgrep: caught-error-text  # noqa: ERA001
            raise ValidationError(errors)

    def get_absolute_url(self):
        """Return the URL for this mapping's detail page."""
        return reverse("plugins:netbox_librenms_plugin:interfacetypemapping_detail", args=[self.pk])

    class Meta:
        """Meta options for InterfaceTypeMapping."""

        # One rule per selector set, whatever its action: an Ignore always wins, so a Set rule with
        # the same selectors could never apply. NULL is never equal in SQL, so each partition names
        # only its non-NULL columns (nulls_distinct=False needs PostgreSQL 15).
        constraints = [
            models.UniqueConstraint(
                fields=["platform", "librenms_type", "name_pattern", "librenms_speed"],
                condition=Q(platform__isnull=False, librenms_speed__isnull=False),
                name="unique_interface_type_mapping_platform_speed",
                violation_error_message=_INTERFACE_RULE_EXISTS,
            ),
            models.UniqueConstraint(
                fields=["platform", "librenms_type", "name_pattern"],
                condition=Q(platform__isnull=False, librenms_speed__isnull=True),
                name="unique_interface_type_mapping_platform",
                violation_error_message=_INTERFACE_RULE_EXISTS,
            ),
            models.UniqueConstraint(
                fields=["librenms_type", "name_pattern", "librenms_speed"],
                condition=Q(platform__isnull=True, librenms_speed__isnull=False),
                name="unique_interface_type_mapping_speed",
                violation_error_message=_INTERFACE_RULE_EXISTS,
            ),
            models.UniqueConstraint(
                fields=["librenms_type", "name_pattern"],
                condition=Q(platform__isnull=True, librenms_speed__isnull=True),
                name="unique_interface_type_mapping_global",
                violation_error_message=_INTERFACE_RULE_EXISTS,
            ),
            models.CheckConstraint(
                condition=(Q(action=_INTERFACE_RULE_SET_TYPE, netbox_type__isnull=False) & ~Q(netbox_type=""))
                | Q(action=_INTERFACE_RULE_IGNORE, netbox_type__isnull=True),
                name="interface_type_mapping_action_output",
                violation_error_message="A Set type rule needs a NetBox type, and an Ignore rule has none.",
            ),
            models.CheckConstraint(
                condition=Q(platform__isnull=False) | ~Q(librenms_type="") | ~Q(name_pattern=""),
                name="interface_type_mapping_has_selector",
                violation_error_message="Give at least one of platform, LibreNMS type or name pattern.",
            ),
        ]
        ordering = ["librenms_type", "librenms_speed"]

    def __str__(self):
        selectors = []
        if self.platform_id:
            selectors.append(f"platform {self.platform.slug}")
        if self.name_pattern:
            selectors.append(f"name /{self.name_pattern}/")
        if self.librenms_type:
            selectors.append(self.librenms_type)
        if self.librenms_speed is not None:
            selectors.append(f">= {self.librenms_speed} Kbps")
        outcome = "ignore" if self.action == self.ACTION_IGNORE else self.netbox_type
        return f"{', '.join(selectors)} -> {outcome}"

    def to_yaml(self):
        data = {
            "action": self.action,
            "platform": self.platform.slug if self.platform_id else "",
            "name_pattern": self.name_pattern,
            "librenms_type": self.librenms_type,
            "librenms_speed": self.librenms_speed,
            "netbox_type": self.netbox_type,
            "description": self.description,
        }
        return yaml.dump(data, sort_keys=False)


_IP_MAPPING_EXISTS = "An IP mapping for this prefix and VRF already exists."


class IPAddressMapping(FullCleanOnSaveMixin, NetBoxModel):
    """
    One IP mapping: an action for the LibreNMS addresses in a prefix, optionally in one VRF.

    ``ip_rules.IPRuleMatcher`` is the one reader that applies these mappings.
    """

    ACTION_IGNORE = "ignore"
    ACTION_CHOICES = [
        (ACTION_IGNORE, "Ignore"),
    ]
    # What a mapping without a VRF applies to, wherever the UI shows it.
    ANY_VRF_LABEL = "All VRFs and Global"

    prefix = IPNetworkField(
        help_text="IPv4 or IPv6 prefix, for example fe80::/10. A host address is stored as its network.",
    )
    vrf = models.ForeignKey(
        VRF,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="librenms_ip_address_mappings",
        help_text="Apply only to addresses synced into this VRF. Leave blank for every VRF and the global table.",
    )
    action = models.CharField(
        max_length=10,
        choices=ACTION_CHOICES,
        default=ACTION_IGNORE,
        help_text="Ignore keeps matching addresses out of IP sync.",
    )
    description = models.TextField(
        blank=True,
        help_text="Optional description or notes about this IP mapping",
    )

    def clean_fields(self, exclude=None):
        """Store the network address of the prefix, so ``fe80::1/10`` is saved as ``fe80::/10``."""
        # NetBox's prefix validator refuses host bits and runs here, before clean(). 0.0.0.0/0 is falsy.
        if self.prefix not in (None, "") and "prefix" not in (exclude or ()):
            try:
                self.prefix = self._meta.get_field("prefix").to_python(self.prefix).cidr
            except ValidationError as exc:
                raise ValidationError({"prefix": "Enter a prefix in CIDR notation, for example fe80::/10."}) from exc
        super().clean_fields(exclude=exclude)

    def validate_constraints(self, exclude=None):
        """Report a duplicate mapping on the prefix field, so the forms and the API show it there."""
        try:
            super().validate_constraints(exclude=exclude)
        except ValidationError as exc:
            # The two unique constraints are this model's only constraints.
            raise ValidationError({"prefix": _IP_MAPPING_EXISTS}) from exc

    def get_absolute_url(self):
        """Return the URL for this mapping's detail page."""
        return reverse("plugins:netbox_librenms_plugin:ipaddressmapping_detail", args=[self.pk])

    class Meta:
        """Meta options for IPAddressMapping."""

        # NULL is never equal in SQL, so the global rows get their own partition.
        constraints = [
            models.UniqueConstraint(
                fields=["prefix", "vrf"],
                condition=Q(vrf__isnull=False),
                name="unique_ip_address_mapping_vrf",
                violation_error_message=_IP_MAPPING_EXISTS,
            ),
            models.UniqueConstraint(
                fields=["prefix"],
                condition=Q(vrf__isnull=True),
                name="unique_ip_address_mapping_global",
                violation_error_message=_IP_MAPPING_EXISTS,
            ),
        ]
        ordering = ["prefix", "pk"]
        verbose_name = "IP mapping"
        verbose_name_plural = "IP mappings"

    def __str__(self):
        return f"{self.prefix} (VRF {self.vrf})" if self.vrf_id else str(self.prefix)

    def to_yaml(self):
        data = {
            "prefix": str(self.prefix),
            "vrf": self.vrf.name if self.vrf_id else "",
            "action": self.action,
            "description": self.description,
        }
        return yaml.dump(data, sort_keys=False)


class DeviceTypeMapping(FullCleanOnSaveMixin, NetBoxModel):
    """Map LibreNMS hardware strings to NetBox DeviceType objects."""

    librenms_hardware = models.CharField(
        max_length=255,
        unique=True,
        help_text="Hardware string as reported by LibreNMS (e.g., 'Juniper MX480 Internet Backbone Router')",
    )
    netbox_device_type = models.ForeignKey(
        DeviceType,
        on_delete=models.CASCADE,
        related_name="librenms_device_type_mappings",
        help_text="The NetBox DeviceType this hardware string maps to",
    )
    description = models.TextField(
        blank=True,
        help_text="Optional description or notes about this mapping",
    )

    def clean(self):
        """Normalize librenms_hardware to lowercase so case-variant duplicates are prevented at save time."""
        super().clean()
        self.librenms_hardware = (self.librenms_hardware or "").strip().lower()
        if not self.librenms_hardware:
            raise ValidationError({"librenms_hardware": "This field may not be blank after normalization."})

    def get_absolute_url(self):
        """Return the URL for this mapping's detail page."""
        return reverse("plugins:netbox_librenms_plugin:devicetypemapping_detail", args=[self.pk])

    class Meta:
        """Meta options for DeviceTypeMapping."""

        ordering = ["librenms_hardware"]

    def __str__(self):
        return f"{self.librenms_hardware} -> {self.netbox_device_type}"

    def to_yaml(self):
        data = {
            "librenms_hardware": self.librenms_hardware,
            "netbox_device_type": str(self.netbox_device_type),
            "description": self.description,
        }
        return yaml.dump(data, sort_keys=False)


class ModuleTypeMapping(FullCleanOnSaveMixin, NetBoxModel):
    """Map LibreNMS inventory model names to NetBox ModuleType objects."""

    librenms_model = models.CharField(
        max_length=255,
        help_text="Model name from LibreNMS inventory (entPhysicalModelName)",
    )
    netbox_module_type = models.ForeignKey(
        ModuleType,
        on_delete=models.CASCADE,
        related_name="librenms_module_type_mappings",
        help_text="The NetBox ModuleType this model name maps to",
    )
    manufacturer = models.ForeignKey(
        Manufacturer,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="librenms_module_type_mappings",
        help_text=(
            "Optional: scope this mapping to one manufacturer (matches the device's "
            "device_type.manufacturer). Leave blank to apply across vendors. When both a "
            "manufacturer-scoped and a global mapping exist for the same librenms_model, "
            "the manufacturer-scoped row wins for devices of that vendor."
        ),
    )
    description = models.TextField(
        blank=True,
        help_text="Optional description or notes about this mapping",
    )

    def clean(self):
        """Normalize librenms_model so whitespace-padded values don't create duplicate entries."""
        super().clean()
        self.librenms_model = (self.librenms_model or "").strip()
        if not self.librenms_model:
            raise ValidationError({"librenms_model": "This field may not be blank after normalization."})

    def get_absolute_url(self):
        """Return the URL for this mapping's detail page."""
        return reverse("plugins:netbox_librenms_plugin:moduletypemapping_detail", args=[self.pk])

    class Meta:
        """Meta options for ModuleTypeMapping."""

        ordering = ["librenms_model"]
        # UniqueConstraint over (librenms_model, manufacturer):
        # PostgreSQL <13 treats NULL values as distinct in unique indexes, so
        # the nullable manufacturer FK lets two "global" rows (manufacturer
        # IS NULL) with the same librenms_model coexist. Splitting into a
        # conditional pair (NOT NULL + NULL) makes the constraint enforce
        # uniqueness in both cases on every supported PG version.
        constraints = [
            models.UniqueConstraint(
                fields=["librenms_model", "manufacturer"],
                condition=models.Q(manufacturer__isnull=False),
                name="unique_module_type_mapping",
            ),
            models.UniqueConstraint(
                fields=["librenms_model"],
                condition=models.Q(manufacturer__isnull=True),
                name="unique_module_type_mapping_global",
            ),
        ]

    def __str__(self):
        mfr = f" ({self.manufacturer.name})" if self.manufacturer_id else ""
        return f"{self.librenms_model}{mfr} -> {self.netbox_module_type}"

    def to_yaml(self):
        data = {
            "librenms_model": self.librenms_model,
            "manufacturer": self.manufacturer.name if self.manufacturer_id else "",
            "netbox_module_type": str(self.netbox_module_type),
            "description": self.description,
        }
        return yaml.dump(data, sort_keys=False)


class ModuleBayMapping(FullCleanOnSaveMixin, NetBoxModel):
    r"""
    Map LibreNMS inventory names to NetBox module bay names.

    Used when LibreNMS inventory names don't match NetBox bay names exactly.
    For example: LibreNMS "Power Supply 1" → NetBox "PS1".
    When is_regex is True, librenms_name is treated as a regex pattern and
    netbox_bay_name can use backreferences (\\1, \\2, etc.).
    Mappings are global (not scoped to device type or manufacturer).
    """

    librenms_name = models.CharField(
        max_length=255,
        help_text="Name from LibreNMS inventory (entPhysicalName). "
        "When 'Use Regex' is enabled, this is a Python regex pattern.",
    )
    librenms_class = models.CharField(
        max_length=50,
        blank=True,
        help_text="Optional entPhysicalClass filter (e.g. 'powerSupply', 'fan', 'module')",
    )
    netbox_bay_name = models.CharField(
        max_length=255,
        help_text="NetBox module bay name to match. With regex, supports backreferences (\\1, \\2, etc.).",
    )
    is_regex = models.BooleanField(
        default=False,
        help_text="Treat LibreNMS Name as a regex pattern with backreferences in NetBox Bay Name",
    )
    manufacturer = models.ForeignKey(
        Manufacturer,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="librenms_module_bay_mappings",
        help_text="Optional: scope this mapping to one manufacturer (matches the device's "
        "device_type.manufacturer). Leave blank to apply across vendors. When both a "
        "vendor-scoped and a global mapping match, the vendor-scoped one wins.",
    )
    description = models.TextField(
        blank=True,
        help_text="Optional description or notes about this mapping",
    )

    @functools.cached_property
    def _compiled_pattern(self):
        """
        Return the compiled regex of an is_regex=True mapping, checked against its bay name template.

        Returns:
            re.Pattern | None: The compiled pattern, or None for an exact mapping.

        Raises:
            RuleConfigurationError: When the stored pattern or bay name template does not work.

        """
        if not self.is_regex or not self.librenms_name:
            return None
        compiled = compile_rule_regex(self, "librenms_name")
        check_rule_replacement(self, compiled, "netbox_bay_name")
        return compiled

    def clean(self):
        """Validate that regex patterns compile when is_regex is True."""
        super().clean()
        # Invalidate cached compiled pattern so it's recomputed from the new value
        self.__dict__.pop("_compiled_pattern", None)
        librenms_name_stripped = self.librenms_name.strip() if self.librenms_name else ""
        if not librenms_name_stripped:
            raise ValidationError({"librenms_name": "LibreNMS name pattern must not be empty or whitespace-only."})
        self.librenms_name = librenms_name_stripped
        # Strip class too — whitespace-padded values form spurious distinct rows under unique_together.
        self.librenms_class = self.librenms_class.strip() if self.librenms_class else ""
        # Strip netbox_bay_name — whitespace-padded values would fail regex substitution.
        netbox_bay_name_stripped = self.netbox_bay_name.strip() if self.netbox_bay_name else ""
        if not netbox_bay_name_stripped:
            raise ValidationError({"netbox_bay_name": "NetBox bay name must not be empty or whitespace-only."})
        self.netbox_bay_name = netbox_bay_name_stripped
        if self.is_regex:
            pattern = validate_regex_field(self.librenms_name, "librenms_name")
            try:
                _validate_replacement_template(pattern, self.netbox_bay_name)
            except (re.error, IndexError) as e:
                raise ValidationError({"netbox_bay_name": f"Invalid replacement: {e}"}) from e

    def get_absolute_url(self):
        """Return the URL for this mapping's detail page."""
        return reverse("plugins:netbox_librenms_plugin:modulebaymapping_detail", args=[self.pk])

    class Meta:
        """Meta options for ModuleBayMapping."""

        # Two conditional UniqueConstraints rather than a single
        # UniqueConstraint over (librenms_name, librenms_class, manufacturer):
        # PostgreSQL treats NULL ≠ NULL, so a single constraint that includes
        # the nullable manufacturer FK lets two "global" rows (manufacturer
        # IS NULL) with otherwise identical fields slip through. The
        # cleaner ``nulls_distinct=False`` option requires PostgreSQL 15+
        # (Django 5.2+), but NetBox 4.2 still supports PostgreSQL 12, so we
        # split into one constraint per branch instead. Issue #71.
        constraints = [
            models.UniqueConstraint(
                fields=["librenms_name", "librenms_class", "manufacturer"],
                condition=models.Q(manufacturer__isnull=False),
                name="unique_module_bay_mapping",
            ),
            models.UniqueConstraint(
                fields=["librenms_name", "librenms_class"],
                condition=models.Q(manufacturer__isnull=True),
                name="unique_module_bay_mapping_global",
            ),
        ]
        ordering = ["librenms_name"]

    def __str__(self):
        cls = f" [{self.librenms_class}]" if self.librenms_class else ""
        mfr = f" ({self.manufacturer.name})" if self.manufacturer_id else ""
        return f"{self.librenms_name}{cls}{mfr} -> {self.netbox_bay_name}"

    def to_yaml(self):
        data = {
            "librenms_name": self.librenms_name,
            "librenms_class": self.librenms_class,
            "netbox_bay_name": self.netbox_bay_name,
            "is_regex": self.is_regex,
            "manufacturer": self.manufacturer.name if self.manufacturer_id else "",
            "description": self.description,
        }
        return yaml.dump(data, sort_keys=False)


class NormalizationRule(FullCleanOnSaveMixin, NetBoxModel):
    r"""
    Regex-based string normalization applied before matching lookups.

    Generic building block: a single rule engine handles normalization
    for module types, device types, module bays, and future scopes.
    Rules are applied in priority order; each transforms the string
    for the next rule in the chain.

    Example – strip Nokia revision suffixes:
        scope:       module_type
        match_pattern:  ^(3HE\\w{5}[A-Z]{2})[A-Z]{2}\\d{2}$
        replacement:    \\1
        Result: 3HE16474AARA01 → 3HE16474AA
    """

    SCOPE_MODULE_TYPE = "module_type"
    SCOPE_DEVICE_TYPE = "device_type"
    SCOPE_MODULE_BAY = "module_bay"
    SCOPE_SERIAL = "serial"
    SCOPE_VLAN_NAME = "vlan_name"

    SCOPE_CHOICES = [
        (SCOPE_MODULE_TYPE, "Module Type"),
        (SCOPE_DEVICE_TYPE, "Device Type"),
        (SCOPE_MODULE_BAY, "Module Bay"),
        (SCOPE_SERIAL, "Serial"),
        (SCOPE_VLAN_NAME, "VLAN Name"),
    ]

    # In a VLAN name rule, this text in match_pattern stands for the row's VLAN ID.
    VID_PLACEHOLDER = "{vid}"

    scope = models.CharField(
        max_length=50,
        choices=SCOPE_CHOICES,
        db_index=True,
        help_text="Which lookup this rule applies to. A serial rule extracts the part of a serial that "
        "identifies the hardware. A VLAN name rule rewrites the proposed VLAN name.",
    )
    manufacturer = models.ForeignKey(
        Manufacturer,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="normalization_rules",
        help_text="Optional: only apply this rule to items from this manufacturer. "
        "Leave blank for vendor-agnostic rules.",
    )
    match_pattern = models.CharField(
        max_length=500,
        help_text="Regex pattern to match against input string (Python re syntax). In a VLAN name rule, "
        "{vid} stands for the VLAN ID of the row.",
    )
    replacement = models.CharField(
        max_length=500,
        help_text="Replacement string (supports regex back-references \\1, \\2, …). A serial rule "
        "takes exactly one group reference, such as \\1 or \\g<name>. The serial lookup keeps that group "
        "of a full match.",
    )
    priority = models.PositiveIntegerField(
        default=100,
        help_text="Lower values run first. Rules chain: each transforms the output of the previous.",
    )
    description = models.TextField(
        blank=True,
        help_text="Optional description or notes about this rule",
    )

    def clean(self):
        """Validate that match_pattern compiles as a regex and replacement is a valid template."""
        super().clean()
        self.__dict__.pop("compiled_match_pattern", None)
        self.__dict__.pop("serial_group", None)
        errors = {}
        if not self.match_pattern:
            errors["match_pattern"] = "This field is required."
        if self.replacement is None:
            errors["replacement"] = "This field is required."
        if errors:
            raise ValidationError(errors)
        if self.VID_PLACEHOLDER in self.match_pattern and self.scope != self.SCOPE_VLAN_NAME:
            raise ValidationError({"match_pattern": f"Only a VLAN name rule can use {self.VID_PLACEHOLDER}."})
        compiled = validate_regex_field(self._pattern_for_vid(1), "match_pattern")
        if self.scope == self.SCOPE_SERIAL and serial_group_reference(compiled, self.replacement) is None:
            raise ValidationError(
                {
                    "replacement": "A serial rule keeps one capture group of a full match: use \\1, \\g<1> or "
                    "\\g<name> for a group that the pattern defines, and nothing else."
                }
            )
        # Validate the replacement template by running a dummy substitution
        try:
            _validate_replacement_template(compiled, self.replacement)
        except (re.error, IndexError) as e:
            raise ValidationError({"replacement": f"Invalid replacement template: {e}"}) from e

    @functools.cached_property
    def compiled_match_pattern(self):
        """
        Return the compiled match_pattern, checked against the replacement template.

        Raises:
            RuleConfigurationError: When the stored pattern or replacement does not work.

        """
        compiled = compile_rule_regex(self, "match_pattern")
        check_rule_replacement(self, compiled, "replacement")
        return compiled

    @functools.cached_property
    def serial_group(self):
        """
        Return the capture group that this serial rule keeps; serial_identity reads ``match.group()`` of it.

        Raises:
            RuleConfigurationError: When the stored replacement is not one group reference that the pattern defines.

        """
        reference = serial_group_reference(self.compiled_match_pattern, self.replacement)
        if reference is None:
            raise RuleConfigurationError(self, "replacement")
        return reference

    def _pattern_for_vid(self, vid):
        """Return match_pattern with each VID placeholder replaced by *vid* as literal text."""
        return self.match_pattern.replace(self.VID_PLACEHOLDER, re.escape(str(vid)))

    def apply(self, value: str, *, vid=None) -> str:
        """
        Return *value* with this rule's substitution applied.

        A rule that uses the VID placeholder leaves *value* unchanged when *vid* is None.

        Raises:
            RuleConfigurationError: When the stored pattern or replacement does not work.
            TypeError: The rule is a serial rule; serial_identity evaluates those.

        """
        if self.scope == self.SCOPE_SERIAL:
            raise TypeError("A serial rule extracts a group; serial_identity evaluates it.")
        if self.VID_PLACEHOLDER not in self.match_pattern:
            return self.compiled_match_pattern.sub(self.replacement, value)
        if vid is None:
            return value
        try:
            compiled = re.compile(self._pattern_for_vid(vid))
        except REGEX_COMPILE_ERRORS as exc:
            raise RuleConfigurationError(self, "match_pattern") from exc
        check_rule_replacement(self, compiled, "replacement")
        return compiled.sub(self.replacement, value)

    def get_absolute_url(self):
        """Return the URL for this rule's detail page."""
        return reverse("plugins:netbox_librenms_plugin:normalizationrule_detail", args=[self.pk])

    class Meta:
        """Meta options for NormalizationRule."""

        ordering = ["scope", "priority", "pk"]

    def __str__(self):
        return f"[{self.get_scope_display()}] {self.match_pattern} → {self.replacement}"

    def to_yaml(self):
        data = {
            "scope": self.scope,
            "manufacturer": str(self.manufacturer) if self.manufacturer else None,
            "match_pattern": self.match_pattern,
            "replacement": self.replacement,
            "priority": self.priority,
            "description": self.description,
        }
        return yaml.dump(data, sort_keys=False)


def _raw_text(value):
    """Return a LibreNMS value as text: JSON sends a number as an int, and a missing value is ""."""
    return "" if value is None else str(value)


def _filter_help(source):
    return (
        f"Optional Python regex, searched in {source} and case-sensitive. The rule applies only when "
        "every non-blank filter matches. Leave blank to match any value."
    )


# The rule that "Mark built-in" creates. Migration 0026 keeps its own copy, because a migration must not import app code.
BUILT_IN_UNITS_RULE = {
    "name": "Fixed-platform built-in units",
    "match_type": "model_matches_device_type",
    "pattern": "",
    "action": "transparent",
    "require_serial_match_parent": False,
    "enabled": True,
    "description": "Fixed-form routers report built-in units as chassis-level modules whose model equals the device "
    "type's model or part number. Marking them transparent hides their rows and promotes their children to "
    "device-level bay matching.",
}


class InventoryIgnoreRule(FullCleanOnSaveMixin, NetBoxModel):
    """
    Rule-based filter for ENTITY-MIB inventory items during module sync.

    Three use-cases are supported, controlled by the ``action`` field:

    **Include** (``action='include'``)
        Admit the items of one ``entPhysicalClass`` to the sync table. Migration
        0025 seeds one rule per class the table admitted from a code constant before.

    **Skip** (``action='skip'``)
        The matched item is removed from the sync table entirely.  Used for
        phantom EEPROM/IDPROM child entities that Cisco IOS-XR reports with the
        same model and serial as the real parent module.

    **Transparent** (``action='transparent'``)
        The matched item's row is hidden, but its ENTITY-MIB children are
        *promoted* to device-level bay matching instead of being treated as
        sub-components.  Used for fixed-chassis devices whose RP or system board
        is the device itself: a board directly below the chassis that carries the
        device serial (``serial_matches_device``), or a built-in unit that reports
        the chassis PID, also below a slot container or another built-in unit
        (``model_matches_device_type``).
        Its children (transceivers, fans, PSUs) then match device-level bays.

    Optional regex filters on ``entPhysicalName``, ``entPhysicalDescr`` and
    ``entPhysicalModelName`` narrow a rule of every action and match type; every
    non-blank filter must match.

    Match types:
        ``ends_with / starts_with / contains / regex``
            Compare ``entPhysicalName``.  Use ``require_serial_match_parent``
            as a safety net to avoid false positives.
        ``serial_matches_device``
            Match when the item's ``entPhysicalSerialNum`` equals the NetBox
            device's own serial number.  No ``pattern`` is required.
            Pair with ``action='transparent'`` for embedded-RP detection.
        ``model_matches_device_type``
            Match when the item's ``entPhysicalModelName`` equals the model or
            part number of the NetBox device's type.  No ``pattern`` is required.
            Pair with ``action='transparent'`` for the built-in units of a fixed
            platform (e.g. Cisco C8500L-8S4X), which report the chassis PID.
        ``class_is``
            Compare ``entPhysicalClass``, ignoring case. The include action needs it. A skip or
            transparent ``class_is`` rule honours ``require_serial_match_parent``.
    """

    # --- action ---
    ACTION_SKIP = "skip"
    ACTION_TRANSPARENT = "transparent"
    ACTION_INCLUDE = "include"
    ACTION_CHOICES = [
        (ACTION_SKIP, "Skip (remove from table)"),
        (ACTION_TRANSPARENT, "Transparent (hide row, promote children to device level)"),
        (ACTION_INCLUDE, "Include (admit rows of an entPhysicalClass)"),
    ]
    # Each filter field and the inventory field it searches.
    FILTER_SOURCES = {
        "name_pattern": "entPhysicalName",
        "description_pattern": "entPhysicalDescr",
        "model_pattern": "entPhysicalModelName",
    }

    # --- match_type ---
    MATCH_ENDS_WITH = "ends_with"
    MATCH_STARTS_WITH = "starts_with"
    MATCH_CONTAINS = "contains"
    MATCH_REGEX = "regex"
    MATCH_SERIAL_DEVICE = "serial_matches_device"
    MATCH_MODEL_DEVICE_TYPE = "model_matches_device_type"
    MATCH_CLASS_IS = "class_is"

    MATCH_TYPE_CHOICES = [
        (MATCH_ENDS_WITH, "Ends with (entPhysicalName)"),
        (MATCH_STARTS_WITH, "Starts with (entPhysicalName)"),
        (MATCH_CONTAINS, "Contains (entPhysicalName)"),
        (MATCH_REGEX, "Regex (entPhysicalName)"),
        (MATCH_SERIAL_DEVICE, "Serial matches device (entPhysicalSerialNum = Device.serial)"),
        (
            MATCH_MODEL_DEVICE_TYPE,
            "Model matches device type (entPhysicalModelName = DeviceType model or part number)",
        ),
        (MATCH_CLASS_IS, "Class is (entPhysicalClass)"),
    ]
    # Match types that compare the item with the target device and read no pattern.
    PATTERNLESS_MATCH_TYPES = frozenset({MATCH_SERIAL_DEVICE, MATCH_MODEL_DEVICE_TYPE})

    name = models.CharField(
        max_length=100,
        help_text="Short descriptive label for this rule",
    )
    match_type = models.CharField(
        max_length=25,
        choices=MATCH_TYPE_CHOICES,
        default=MATCH_ENDS_WITH,
        help_text="How to match the inventory item. The optional filters narrow every match type.",
    )
    pattern = models.CharField(
        max_length=200,
        blank=True,
        help_text="Pattern to match against entPhysicalName. "
        "Case-insensitive for ends_with / starts_with / contains; "
        "Python re syntax for regex. "
        "For class_is, the entPhysicalClass to match. "
        "Not used for serial_matches_device or model_matches_device_type.",
    )
    action = models.CharField(
        max_length=15,
        choices=ACTION_CHOICES,
        default=ACTION_SKIP,
        help_text="What to do when this rule matches: skip the item entirely, "
        "hide its row and promote its children to device-level bay matching, "
        "or admit rows of an entPhysicalClass to the Modules tab (class_is only).",
    )
    require_serial_match_parent = models.BooleanField(
        default=True,
        help_text="(Name-based and class_is skip or transparent rules only) Only apply this rule if the "
        "item's serial number matches an ancestor entity's serial number. Recommended to prevent false "
        "positives. Clear it for a rule that must match rows without a serial. Ignored for include, "
        "serial_matches_device and model_matches_device_type rules.",
    )
    name_pattern = models.CharField(
        max_length=200,
        blank=True,
        default="",
        help_text=_filter_help("entPhysicalName"),
    )
    description_pattern = models.CharField(
        max_length=200,
        blank=True,
        default="",
        help_text=_filter_help("entPhysicalDescr"),
    )
    model_pattern = models.CharField(
        max_length=200,
        blank=True,
        default="",
        help_text=_filter_help("entPhysicalModelName"),
    )
    prefer_description = models.BooleanField(
        default=False,
        help_text="(Include rules only) Name the row by entPhysicalDescr. Use it when entPhysicalName "
        "repeats the model, as on Juniper Routing Engines.",
    )
    manufacturer = models.ForeignKey(
        Manufacturer,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="inventory_ignore_rules",
        help_text="Optional: only apply this rule to devices from this manufacturer. "
        "Leave blank for vendor-agnostic rules.",
    )
    enabled = models.BooleanField(
        default=True,
        db_index=True,
        help_text="Uncheck to temporarily disable this rule without deleting it",
    )
    description = models.TextField(
        blank=True,
        help_text="Optional notes about this rule (vendor, firmware version, etc.)",
    )

    def clean(self):
        """Validate pattern/match_type consistency, the filters and the include-only display flag."""
        super().clean()
        # Invalidate cached compiled pattern so it's recomputed from the new value
        self.__dict__.pop("_compiled_pattern", None)
        self.__dict__.pop("compiled_filters", None)
        pattern_stripped = self.pattern.strip() if self.pattern else ""
        if self.match_type == self.MATCH_REGEX and pattern_stripped:
            validate_regex_field(pattern_stripped, "pattern")
        if self.uses_pattern and not pattern_stripped:
            raise ValidationError({"pattern": "Pattern is required for name-based match types."})
        if self.action == self.ACTION_INCLUDE and self.match_type != self.MATCH_CLASS_IS:
            raise ValidationError(
                {
                    "action": "The include action admits an entPhysicalClass, so it pairs only with the class_is match type."
                }
            )
        if self.action != self.ACTION_INCLUDE and self.prefer_description:
            raise ValidationError({"prefer_description": "Only an include rule names the rows it admits."})
        # A filter is a regex as typed, so it is validated but never trimmed.
        for field in self.FILTER_SOURCES:
            if getattr(self, field):
                validate_regex_field(getattr(self, field), field)
        # Normalize stored pattern to the stripped form so matches_name() and
        # clean() always operate on the same string.
        self.pattern = pattern_stripped

    @property
    def uses_pattern(self) -> bool:
        """Return True when this rule's match type reads the pattern field."""
        return self.match_type not in self.PATTERNLESS_MATCH_TYPES

    @property
    def serial_guard_applies(self) -> bool:
        """Return True when ``require_serial_match_parent`` takes effect: a pattern-based skip or transparent rule."""
        return self.uses_pattern and self.action != self.ACTION_INCLUDE

    @property
    def hides_built_in_units(self) -> bool:
        """Return True when this enabled rule hides every unit that reports its device type's model or part number."""
        return (
            self.enabled
            and self.match_type == self.MATCH_MODEL_DEVICE_TYPE
            and self.action == self.ACTION_TRANSPARENT
            and not any(getattr(self, field) for field in self.FILTER_SOURCES)
        )

    @functools.cached_property
    def _compiled_pattern(self):
        """
        Return the compiled regex of a MATCH_REGEX rule, or None for other match types.

        Raises:
            RuleConfigurationError: When the stored pattern does not compile.

        """
        if self.match_type != self.MATCH_REGEX or not self.pattern:
            return None
        return compile_rule_regex(self, "pattern")

    def matches_class(self, phys_class: str) -> bool:
        """Return True when this rule's class is *phys_class* (class_is rules only)."""
        if self.match_type != self.MATCH_CLASS_IS or not self.pattern:
            return False
        return self.pattern.strip().casefold() == (phys_class or "").strip().casefold()

    @functools.cached_property
    def compiled_filters(self) -> tuple:
        """
        Return ``(inventory field, compiled regex)`` for each non-blank filter of this rule.

        Raises:
            RuleConfigurationError: When a stored filter does not compile.

        """
        return tuple(
            (source, compile_rule_regex(self, field))
            for field, source in self.FILTER_SOURCES.items()
            if getattr(self, field)
        )

    def matches_item_class(self, item: dict) -> bool:
        """Return True when this class_is rule's class is the class of *item*."""
        # LibreNMS sends JSON, so a numeric value arrives as an int; a missing one compares as "".
        return self.matches_class(librenms_text(item.get("entPhysicalClass")))

    def matches_filters(self, item: dict) -> bool:
        """Return True when every non-blank filter of this rule matches *item*, whatever the action."""
        # A filter searches the raw text: spaces are part of a regex, so the value is not stripped.
        return all(regex.search(_raw_text(item.get(source))) for source, regex in self.compiled_filters)

    def matches_inventory_item(self, item: dict) -> bool:
        """Return True when this include rule admits *item*: its class and every non-blank filter match."""
        return self.action == self.ACTION_INCLUDE and self.matches_item_class(item) and self.matches_filters(item)

    def matches_name(self, name: str) -> bool:
        """Return True if *name* matches this rule's pattern/match_type (name-based rules only)."""
        if not name or not self.uses_pattern:
            return False
        if not self.pattern or not self.pattern.strip():
            return False
        if self.match_type == self.MATCH_REGEX:
            return bool(self._compiled_pattern.search(name))
        name_up = name.upper()
        pat = self.pattern.upper()
        if self.match_type == self.MATCH_ENDS_WITH:
            return name_up.endswith(pat)
        if self.match_type == self.MATCH_STARTS_WITH:
            return name_up.startswith(pat)
        if self.match_type == self.MATCH_CONTAINS:
            return pat in name_up
        return False

    def get_absolute_url(self):
        """Return the URL for this rule's detail page."""
        return reverse("plugins:netbox_librenms_plugin:inventoryignorerule_detail", args=[self.pk])

    class Meta:
        """Meta options for InventoryIgnoreRule."""

        ordering = ["name", "pk"]
        verbose_name = "Inventory Rule"
        verbose_name_plural = "Inventory Rules"

    def __str__(self):
        if not self.uses_pattern:
            return f"{self.name}: {self.get_match_type_display()}"
        serial_note = " [serial match]" if self.serial_guard_applies and self.require_serial_match_parent else ""
        return f"{self.name}: {self.get_match_type_display()} '{self.pattern}'{serial_note}"

    def to_yaml(self):
        data = {
            "name": self.name,
            "match_type": self.match_type,
            "pattern": self.pattern,
            "action": self.action,
            "require_serial_match_parent": self.require_serial_match_parent,
            "name_pattern": self.name_pattern,
            "description_pattern": self.description_pattern,
            "model_pattern": self.model_pattern,
            "prefer_description": self.prefer_description,
            "manufacturer": self.manufacturer.name if self.manufacturer_id else "",
            "enabled": self.enabled,
            "description": self.description,
        }
        return yaml.dump(data, sort_keys=False)


class PlatformMapping(FullCleanOnSaveMixin, NetBoxModel):
    """Map LibreNMS OS strings to NetBox Platform objects."""

    librenms_os = models.CharField(
        max_length=255,
        unique=True,
        help_text="OS string as reported by LibreNMS (e.g., 'ios', 'eos', 'junos')",
    )
    netbox_platform = models.ForeignKey(
        Platform,
        on_delete=models.CASCADE,
        related_name="librenms_platform_mappings",
        help_text="The NetBox Platform this OS string maps to",
    )
    description = models.TextField(
        blank=True,
        help_text="Optional description or notes about this mapping",
    )

    def clean(self):
        """Normalize librenms_os to lowercase so case-variant duplicates are prevented at save time."""
        super().clean()
        self.librenms_os = (self.librenms_os or "").strip().lower()
        if not self.librenms_os:
            raise ValidationError({"librenms_os": "This field may not be blank after normalization."})

    def get_absolute_url(self):
        """Return the URL for this mapping's detail page."""
        return reverse("plugins:netbox_librenms_plugin:platformmapping_detail", args=[self.pk])

    class Meta:
        """Meta options for PlatformMapping."""

        ordering = ["librenms_os"]

    def __str__(self):
        return f"{self.librenms_os} -> {self.netbox_platform}"

    def to_yaml(self):
        data = {
            "librenms_os": self.librenms_os,
            "netbox_platform": str(self.netbox_platform),
            "description": self.description,
        }
        return yaml.dump(data, sort_keys=False)


# Maps LocationMapping.field_type -> (app_label, model_name) of the target NetBox object.
LOCATION_MAPPING_TARGETS = {
    "site": ("dcim", "site"),
    "location": ("dcim", "location"),
    "rack": ("dcim", "rack"),
    "tenant": ("tenancy", "tenant"),
}


class LocationMapping(FullCleanOnSaveMixin, NetBoxModel):
    """
    Map a parsed LibreNMS location value to a NetBox organisation object.

    The LibreNMS ``location`` field is a single free-text string. Users describe
    its structure with a parse pattern which yields tokens for
    region/site/location/rack/tenant. When a token does not match a NetBox
    object's name exactly, a LocationMapping provides an explicit alias from the
    LibreNMS value to a specific NetBox object (Site, Location, Rack, or Tenant)
    via a generic foreign key. Region is a parse token only and has no mapping
    target, because a device inherits its region from its site.

    Site/Tenant values are globally unique, so a single LibreNMS value maps to
    exactly one object of that type. Location/Rack are scoped to a parent
    site in NetBox, so the same value may map to different objects under different
    sites; resolution disambiguates by the parent site parsed from the same
    location string.
    """

    FIELD_TYPE_CHOICES = (
        ("site", "Site"),
        ("location", "Location"),
        ("rack", "Rack"),
        ("tenant", "Tenant"),
    )

    field_type = models.CharField(
        max_length=20,
        choices=FIELD_TYPE_CHOICES,
        help_text="Which type of NetBox object the LibreNMS value maps to",
    )
    librenms_value = models.CharField(
        max_length=255,
        help_text="Value parsed from the LibreNMS location string (e.g. 'NYC', 'East')",
    )
    content_type = models.ForeignKey(
        ContentType,
        on_delete=models.CASCADE,
        related_name="+",
    )
    object_id = models.PositiveBigIntegerField()
    netbox_object = GenericForeignKey("content_type", "object_id")
    description = models.TextField(
        blank=True,
        help_text="Optional description or notes about this mapping",
    )

    def clean(self):
        """Normalize the value, verify the target type, and enforce uniqueness for unscoped types."""
        super().clean()
        self.librenms_value = (self.librenms_value or "").strip()
        if not self.librenms_value:
            raise ValidationError({"librenms_value": "This field may not be blank after normalization."})

        expected = LOCATION_MAPPING_TARGETS.get(self.field_type)
        if expected is None:
            raise ValidationError({"field_type": f"Unknown field type '{self.field_type}'."})

        if self.content_type_id:
            ct = self.content_type
            if (ct.app_label, ct.model) != expected:
                raise ValidationError({"content_type": f"Target object must be a {self.get_field_type_display()}."})
            # A GenericForeignKey has no database constraint, so a stale or invented
            # object_id (e.g. via the REST API) would otherwise save a dangling mapping.
            if self.object_id is not None and self.netbox_object is None:
                raise ValidationError(
                    {"object_id": f"No {self.get_field_type_display()} with ID {self.object_id} exists."}
                )

        # site/tenant names are globally unique, so the same LibreNMS value
        # mapping to two different objects of the same type would be ambiguous.
        # location/rack are scoped to a parent site, so duplicates are allowed and
        # disambiguated at resolution time by the parent site.
        if self.field_type in ("site", "tenant"):
            qs = LocationMapping.objects.filter(
                field_type=self.field_type,
                librenms_value__iexact=self.librenms_value,
            )
            if self.pk:
                qs = qs.exclude(pk=self.pk)
            if qs.exists():
                raise ValidationError(
                    {
                        "librenms_value": (
                            f"A {self.get_field_type_display()} mapping for '{self.librenms_value}' already exists."
                        )
                    }
                )
        elif self.field_type in ("location", "rack"):
            self._validate_no_scoped_collision()

    def _validate_no_scoped_collision(self):
        """
        Reject a location/rack alias that already maps to another object in the same site.

        Parent-site scoping only disambiguates duplicates across *different* sites;
        two aliases resolving within one site leave resolution with no tiebreak.
        """
        target = self.netbox_object
        if target is None:
            return
        target_site_id = get_object_site_id(target)
        if target_site_id is None:
            return

        qs = LocationMapping.objects.filter(
            field_type=self.field_type,
            librenms_value__iexact=self.librenms_value,
        ).select_related("content_type")
        if self.pk:
            qs = qs.exclude(pk=self.pk)

        for other in qs:
            other_target = other.netbox_object
            if other_target is None or other_target == target:
                continue
            if get_object_site_id(other_target) == target_site_id:
                raise ValidationError(
                    {
                        "librenms_value": (
                            f"A {self.get_field_type_display()} mapping for '{self.librenms_value}' "
                            f"already exists in this site (maps to '{other_target}')."
                        )
                    }
                )

    def get_absolute_url(self):
        """Return the URL for this mapping's detail page."""
        return reverse("plugins:netbox_librenms_plugin:locationmapping_detail", args=[self.pk])

    class Meta:
        """Meta options for LocationMapping."""

        ordering = ["field_type", "librenms_value"]
        constraints = [
            # site/tenant values are globally unique, so a case-insensitive
            # (field_type, librenms_value) pair must be unique to keep resolution
            # deterministic. location/rack are scoped to a parent site, so they are
            # intentionally excluded and may legitimately repeat. The partial index
            # backing this constraint also serves the unscoped resolution lookups.
            models.UniqueConstraint(
                models.F("field_type"),
                Lower("librenms_value"),
                condition=Q(field_type__in=["site", "tenant"]),
                name="uniq_locationmapping_unscoped_ci",
            ),
        ]

    def __str__(self):
        return f"{self.get_field_type_display()}: {self.librenms_value} -> {self.netbox_object}"

    def to_yaml(self):
        data = {
            "field_type": self.field_type,
            "librenms_value": self.librenms_value,
            "netbox_object": str(self.netbox_object) if self.netbox_object else "",
        }
        # location/rack names are only unique within a site, so the export must carry
        # the parent site or re-import rejects the record as ambiguous.
        if self.field_type in ("location", "rack"):
            parent_site = getattr(self.netbox_object, "site", None)
            if parent_site is not None:
                data["parent_site"] = str(parent_site)
        data["description"] = self.description
        return yaml.dump(data, sort_keys=False)


class CarrierAutoInstallRule(FullCleanOnSaveMixin, NetBoxModel):
    """
    User-configurable suggestion rule for missing holder/carrier modules.

    Some chassis (e.g. Nokia 7750 SR-s with CMA controller carriers, mezzanine
    carriers, line-card cassettes) expose a holder bay at the chassis level
    whose nested child bays only become available once the carrier ModuleType
    is installed in NetBox. LibreNMS does not report the carrier itself, only
    its children (CPMs, MDAs, mezzanines), so they appear as orphan "No Bay"
    rows. A rule lets the user say: "for Nokia 7750 SR chassis, when LibreNMS
    reports a cpmModule named '^Slot [AB]$' and the chassis has an empty bay
    named '^CMA$', suggest installing carrier_module_type into that bay."

    Suggest-only — the user clicks an Install button to apply. No vendor data
    ships with the plugin; rules are loaded from the UI or contrib YAML.
    """

    manufacturer = models.ForeignKey(
        Manufacturer,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="librenms_carrier_install_rules",
        help_text="Optional: scope this rule to one manufacturer (matches the device's "
        "device_type.manufacturer). Leave blank to apply across vendors.",
    )
    device_type_pattern = models.CharField(
        max_length=255,
        blank=True,
        help_text="Optional regex (Python re.fullmatch) on the device_type model name. "
        "Leave blank to apply to all device types of the selected manufacturer.",
    )
    librenms_child_class = models.CharField(
        max_length=50,
        help_text="Exact entPhysicalClass match for the orphan child reported by LibreNMS "
        "(e.g. cpmModule, mdaModule, fabricModule).",
    )
    librenms_child_name_pattern = models.CharField(
        max_length=255,
        help_text="Regex (Python re.fullmatch) on the orphan child's entPhysicalName (e.g. '^Slot [AB]$').",
    )
    netbox_bay_name_pattern = models.CharField(
        max_length=255,
        help_text="Regex (Python re.fullmatch) on the chassis-level empty module bay name "
        "where the carrier should be installed (e.g. '^CMA$' or '^Carrier \\d+$'). "
        "All matching empty bays will be offered as install targets.",
    )
    carrier_module_type = models.ForeignKey(
        ModuleType,
        on_delete=models.PROTECT,
        related_name="librenms_carrier_install_rules",
        help_text="The NetBox ModuleType to suggest installing into the matching empty bay.",
    )
    description = models.TextField(
        blank=True,
        help_text="Optional notes about this rule.",
    )

    @functools.cached_property
    def _compiled_device_type_pattern(self):
        """Return the compiled device_type_pattern, or None when it is blank; raise RuleConfigurationError when it is invalid."""
        if not self.device_type_pattern:
            return None
        return compile_rule_regex(self, "device_type_pattern")

    @functools.cached_property
    def _compiled_child_name_pattern(self):
        """Return the compiled librenms_child_name_pattern, or None when it is blank; raise RuleConfigurationError when it is invalid."""
        if not self.librenms_child_name_pattern:
            return None
        return compile_rule_regex(self, "librenms_child_name_pattern")

    @functools.cached_property
    def _compiled_bay_name_pattern(self):
        """Return the compiled netbox_bay_name_pattern, or None when it is blank; raise RuleConfigurationError when it is invalid."""
        if not self.netbox_bay_name_pattern:
            return None
        return compile_rule_regex(self, "netbox_bay_name_pattern")

    def clean(self):
        super().clean()
        # Invalidate cached compiled patterns so they recompute from new values.
        self.__dict__.pop("_compiled_device_type_pattern", None)
        self.__dict__.pop("_compiled_child_name_pattern", None)
        self.__dict__.pop("_compiled_bay_name_pattern", None)

        self.device_type_pattern = (self.device_type_pattern or "").strip()
        self.librenms_child_class = (self.librenms_child_class or "").strip()
        self.librenms_child_name_pattern = (self.librenms_child_name_pattern or "").strip()
        self.netbox_bay_name_pattern = (self.netbox_bay_name_pattern or "").strip()

        if not self.librenms_child_class:
            raise ValidationError({"librenms_child_class": "This field is required."})
        if not self.librenms_child_name_pattern:
            raise ValidationError({"librenms_child_name_pattern": "This field is required."})
        if not self.netbox_bay_name_pattern:
            raise ValidationError({"netbox_bay_name_pattern": "This field is required."})

        for field, value in (
            ("device_type_pattern", self.device_type_pattern),
            ("librenms_child_name_pattern", self.librenms_child_name_pattern),
            ("netbox_bay_name_pattern", self.netbox_bay_name_pattern),
        ):
            if not value:
                continue
            validate_regex_field(value, field)

    def get_absolute_url(self):
        return reverse(
            "plugins:netbox_librenms_plugin:carrierautoinstallrule_detail",
            args=[self.pk],
        )

    class Meta:
        """Meta options for CarrierAutoInstallRule."""

        ordering = ["manufacturer__name", "librenms_child_class", "librenms_child_name_pattern"]
        # See ModuleBayMapping.Meta.constraints for the full rationale: the
        # nullable manufacturer FK forces a pair of conditional
        # UniqueConstraints because PostgreSQL 12-14 (still supported by
        # NetBox 4.2) does not honour ``nulls_distinct=False``. Issue #71.
        constraints = [
            models.UniqueConstraint(
                fields=[
                    "manufacturer",
                    "device_type_pattern",
                    "librenms_child_class",
                    "librenms_child_name_pattern",
                    "netbox_bay_name_pattern",
                ],
                condition=models.Q(manufacturer__isnull=False),
                name="unique_carrier_auto_install_rule",
            ),
            models.UniqueConstraint(
                fields=[
                    "device_type_pattern",
                    "librenms_child_class",
                    "librenms_child_name_pattern",
                    "netbox_bay_name_pattern",
                ],
                condition=models.Q(manufacturer__isnull=True),
                name="unique_carrier_auto_install_rule_global",
            ),
        ]

    def __str__(self):
        scope = self.manufacturer.name if self.manufacturer else "*"
        if self.device_type_pattern:
            scope = f"{scope}/{self.device_type_pattern}"
        return (
            f"{scope}: {self.librenms_child_class} '{self.librenms_child_name_pattern}'"
            f" -> install {self.carrier_module_type} into '{self.netbox_bay_name_pattern}'"
        )

    def to_yaml(self):
        data = {
            "manufacturer": self.manufacturer.name if self.manufacturer else "",
            "device_type_pattern": self.device_type_pattern,
            "librenms_child_class": self.librenms_child_class,
            "librenms_child_name_pattern": self.librenms_child_name_pattern,
            "netbox_bay_name_pattern": self.netbox_bay_name_pattern,
            "carrier_module_type": str(self.carrier_module_type),
            "description": self.description,
        }
        return yaml.dump(data, sort_keys=False)


VC_NUMBERING_RULE_EXISTS = "A numbering rule with this manufacturer and device type pattern already exists."


class VCMemberNumberingRule(FullCleanOnSaveMixin, NetBoxModel):
    """
    Decide the NetBox ``vc_position`` of the Virtual Chassis members that LibreNMS reports for a DeviceType.

    The rule of the imported DeviceType applies: a rule with a manufacturer and a pattern first,
    then a pattern only, then a manufacturer only, then an unscoped rule. The lowest id wins in a
    tier. Without a rule, members keep the numbers that LibreNMS reports.
    """

    MODE_REPORTED = "reported"
    MODE_ONE_BASED = "one_based"
    MODE_CHOICES = (
        (MODE_REPORTED, "Reported numbers"),
        (MODE_ONE_BASED, "Number from 1"),
    )

    manufacturer = models.ForeignKey(
        Manufacturer,
        # SET_NULL would make a manufacturer rule apply to every manufacturer.
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="librenms_vc_numbering_rules",
        help_text="Optional: the manufacturer of the imported device type. Leave blank to apply to every manufacturer.",
    )
    device_type_pattern = models.CharField(
        max_length=255,
        blank=True,
        help_text="Optional regex (Python re.fullmatch, case-sensitive) on the device type model. "
        "Leave blank to apply to every device type.",
    )
    numbering_mode = models.CharField(
        max_length=20,
        choices=MODE_CHOICES,
        default=MODE_REPORTED,
        help_text="Reported numbers: keep the numbers that LibreNMS reports. Number from 1: add 1 to every member "
        "number when the stack is numbered from 0.",
    )
    description = models.TextField(blank=True, help_text="Optional notes about this rule.")

    @functools.cached_property
    def _compiled_device_type_pattern(self):
        """Return the compiled device_type_pattern, or None when it is blank; raise RuleConfigurationError when it is invalid."""
        if not self.device_type_pattern:
            return None
        return compile_rule_regex(self, "device_type_pattern")

    @property
    def tier(self) -> int:
        """Return the precedence tier of this rule; a lower tier wins."""
        if self.device_type_pattern:
            return 0 if self.manufacturer_id is not None else 1
        return 2 if self.manufacturer_id is not None else 3

    def matches(self, device_type) -> bool:
        """Return whether this rule applies to *device_type*; raise RuleConfigurationError for an invalid pattern."""
        if self.manufacturer_id is not None and self.manufacturer_id != device_type.manufacturer_id:
            return False
        pattern = self._compiled_device_type_pattern
        return pattern is None or pattern.fullmatch(device_type.model) is not None

    def clean(self):
        super().clean()
        self.__dict__.pop("_compiled_device_type_pattern", None)
        # Spaces are part of a regex, so the pattern is kept as typed; a pattern of spaces alone is no pattern.
        pattern = self.device_type_pattern or ""
        self.device_type_pattern = pattern if pattern.strip() else ""
        if self.device_type_pattern:
            validate_regex_field(self.device_type_pattern, "device_type_pattern")

    def get_absolute_url(self):
        return reverse("plugins:netbox_librenms_plugin:vcmembernumberingrule_detail", args=[self.pk])

    class Meta:
        """Meta options for VCMemberNumberingRule."""

        ordering = ["pk"]
        verbose_name = "VC member numbering rule"
        # A nullable manufacturer needs two conditional constraints; see ModuleBayMapping.Meta.constraints.
        constraints = [
            models.UniqueConstraint(
                fields=["manufacturer", "device_type_pattern"],
                condition=models.Q(manufacturer__isnull=False),
                name="unique_vc_member_numbering_rule",
                violation_error_message=VC_NUMBERING_RULE_EXISTS,
            ),
            models.UniqueConstraint(
                fields=["device_type_pattern"],
                condition=models.Q(manufacturer__isnull=True),
                name="unique_vc_member_numbering_rule_global",
                violation_error_message=VC_NUMBERING_RULE_EXISTS,
            ),
        ]

    def __str__(self):
        scope = self.manufacturer.name if self.manufacturer else "*"
        if self.device_type_pattern:
            scope = f"{scope}/{self.device_type_pattern}"
        return f"{scope}: {self.get_numbering_mode_display()}"

    def to_yaml(self):
        data = {
            "manufacturer": self.manufacturer.name if self.manufacturer else "",
            "device_type_pattern": self.device_type_pattern,
            "numbering_mode": self.numbering_mode,
            "description": self.description,
        }
        return yaml.dump(data, sort_keys=False)


class PortStackLagPattern(FullCleanOnSaveMixin, NetBoxModel):
    r"""
    Map a LibreNMS OS name to regexes that classify port-stack interfaces.

    Used as fallback when a port's ifType is not 'ieee8023adLag'.
    Example: Cisco IOS port-channels have ifType='propVirtual' and need name-based
    identification via pattern '^Po\\d+$'.

    Also maps that OS to the regex identifying service-access-point names, whose port_stack
    rows describe a service rather than an interface relationship and must be skipped.
    Example: Nokia SR OS SAPs are written 'lag-1:10'. That is per-OS because other vendors
    spell real interfaces with a colon (a Junos breakout channel is 'xe-1/1/3:1').

    Universal rules (hardcoded, vendor-agnostic):
      - LAG aggregate is normally the 'low' entry in a port_stack pair, but the
        aggregate side is determined authoritatively by ifType or this pattern, so a
        pair whose aggregate is on the 'high' side is still mapped member->aggregate.
      - .N suffix is stripped for name resolution (handles Junos sub-unit pairing).
    """

    librenms_os = models.CharField(
        max_length=50,
        help_text="LibreNMS OS identifier (e.g. 'ios', 'timos', 'junos')",
    )
    lag_name_pattern = models.CharField(
        max_length=200,
        help_text=(
            "Regular expression matching LAG aggregate interface names. "
            "Used as fallback when ifType is not 'ieee8023adLag'. "
            r"Example: ^Po\d+$"
        ),
    )
    sap_name_pattern = models.CharField(
        max_length=200,
        blank=True,
        default="",
        help_text=(
            "Regular expression matching service-access-point names, whose port_stack rows are "
            "skipped. Leave blank when the OS has no SAP notation. "
            "Example: ':' for Nokia SR OS (lag-1:10)"
        ),
    )
    bridge_name_pattern = models.CharField(
        max_length=200,
        blank=True,
        default="",
        help_text=(
            "Regular expression matching bridge interface names. "
            "A matching side of a port-stack pair is the bridge for the other side. "
            r"Example: ^(vmbr|br|bridge)\d+$"
        ),
    )
    description = models.TextField(blank=True)

    @functools.cached_property
    def _compiled_pattern(self):
        """Return the compiled lag_name_pattern; raise RuleConfigurationError when it is invalid."""
        return compile_rule_regex(self, "lag_name_pattern")

    @functools.cached_property
    def _compiled_sap_pattern(self):
        """Return the compiled sap_name_pattern, or None when it is blank; raise RuleConfigurationError when invalid."""
        if not self.sap_name_pattern:
            return None
        return compile_rule_regex(self, "sap_name_pattern")

    @functools.cached_property
    def _compiled_bridge_pattern(self):
        """Return the compiled bridge_name_pattern, or None when it is blank; raise RuleConfigurationError when invalid."""
        if not self.bridge_name_pattern:
            return None
        return compile_rule_regex(self, "bridge_name_pattern")

    @classmethod
    def _patterns_for_os_queryset(cls, device_os):
        """
        Return the stored rows that apply to *device_os*, or None when none can.

        One home for the OS scoping both pattern readers use, so they cannot disagree on which
        rows apply. ``device_os=None`` loads every stored row (legacy unscoped behaviour); a
        present-but-blank or non-string OS returns None, because an unknown OS must not
        re-globalize every vendor's regex.

        Args:
            device_os (str | None): The LibreNMS OS to scope to, or None for every stored row.

        Returns:
            QuerySet | None: The rows to read, or None when the OS admits none.

        """
        if device_os is None:
            return cls.objects.all()
        os_filter = device_os.strip() if isinstance(device_os, str) else ""
        if not os_filter:
            return None
        return cls.objects.annotate(normalized_librenms_os=Lower(_trim_python_whitespace("librenms_os"))).filter(
            normalized_librenms_os=os_filter.lower()
        )

    @classmethod
    def compiled_patterns_for_os(cls, device_os):
        """
        Return the compiled lag_name_pattern regexes scoped to *device_os*.

        Single home for the OS-scoping + compile-with-skip used by both the relationship
        resolver and the lazy port_stack-fetch trigger, so the two can't
        disagree on which patterns apply. ``device_os=None`` loads every stored pattern (legacy
        unscoped behaviour); a present-but-blank/non-string OS returns none (an unknown OS must
        not re-globalize every vendor's regex); otherwise the patterns whose ``librenms_os``
        matches after the same trim/lower normalization as the database constraint.

        Args:
            device_os (str | None): The LibreNMS OS name, or None to load every stored pattern.

        Returns:
            list[re.Pattern]: The compiled patterns that apply to the specified OS.

        Raises:
            RuleConfigurationError: When an applicable stored pattern does not compile.

        """
        queryset = cls._patterns_for_os_queryset(device_os)
        if queryset is None:
            return []
        return [pattern._compiled_pattern for pattern in queryset]

    @classmethod
    def compiled_sap_patterns_for_os(cls, device_os):
        """
        Return the compiled sap_name_pattern regexes scoped to *device_os*.

        Same compile as :meth:`compiled_patterns_for_os`, over the other pattern this
        model stores. Rows with a blank sap_name_pattern contribute nothing, so an OS with no SAP
        notation simply has no rule. The scoping differs on one point: an OS this model cannot
        resolve falls back to every stored rule rather than none (see the body).

        Args:
            device_os (str | None): The LibreNMS OS to scope to. None, blank or unusable applies
                every stored rule.

        Returns:
            list: The compiled regexes that apply to this OS.

        Raises:
            RuleConfigurationError: When an applicable stored pattern does not compile.

        """
        queryset = cls._patterns_for_os_queryset(device_os)
        # "No row for this OS" is not the same answer as "this OS has a row saying it has no SAP
        # notation". Junos is seeded with a blank pattern, so its breakout names keep their
        # relationships; an OS nobody registered is simply unknown, and a Nokia device reporting
        # an unseeded OS string would otherwise write its service access points into NetBox as
        # LAG members.
        if queryset is None or not queryset.exists():
            # An unknown OS applies EVERY stored SAP rule rather than none, deliberately the
            # opposite of compiled_patterns_for_os. The two pattern kinds fail in opposite
            # directions: an unmatched LAG regex INVENTS a relationship, an unmatched SAP regex
            # SUPPRESSES one. Over-skipping loses relationships the user can see are missing;
            # under-skipping writes a service access point into NetBox as a LAG member. This also
            # keeps the unconditional colon skip this replaced, for a device whose OS is unknown.
            queryset = cls.objects.all()
        return [pattern._compiled_sap_pattern for pattern in queryset if pattern.sap_name_pattern]

    @classmethod
    def compiled_bridge_patterns_for_os(cls, device_os):
        """Return the compiled bridge-name regexes scoped to the LibreNMS OS; raise RuleConfigurationError when invalid."""
        queryset = cls._patterns_for_os_queryset(device_os)
        if queryset is None:
            return []
        return [pattern._compiled_bridge_pattern for pattern in queryset if pattern.bridge_name_pattern]

    def clean(self):
        """Normalize the OS name and validate each stored regex."""
        super().clean()
        # Invalidate the cached compiled pattern so it recompiles from the edited value.
        self.__dict__.pop("_compiled_pattern", None)
        os_name = (self.librenms_os or "").strip().lower()
        if not os_name:
            raise ValidationError({"librenms_os": "OS name must not be blank."})
        self.librenms_os = os_name
        lag_pattern = (self.lag_name_pattern or "").strip()
        if not lag_pattern:
            raise ValidationError({"lag_name_pattern": "Pattern must not be blank."})
        self.lag_name_pattern = lag_pattern
        # ReDoS note (low severity, accepted): see validate_regex_field, which documents
        # the admin-supplied-pattern risk and centralizes the compile/validation path.
        validate_regex_field(self.lag_name_pattern, "lag_name_pattern")
        self.__dict__.pop("_compiled_sap_pattern", None)
        # Blank is a valid answer here: most operating systems have no SAP notation.
        self.sap_name_pattern = (self.sap_name_pattern or "").strip()
        if self.sap_name_pattern:
            validate_regex_field(self.sap_name_pattern, "sap_name_pattern")
        self.__dict__.pop("_compiled_bridge_pattern", None)
        self.bridge_name_pattern = (self.bridge_name_pattern or "").strip()
        if self.bridge_name_pattern:
            validate_regex_field(self.bridge_name_pattern, "bridge_name_pattern")

    def get_absolute_url(self):
        """Return URL for this pattern's detail page."""
        return reverse("plugins:netbox_librenms_plugin:portstacklagpattern_detail", args=[self.pk])

    def to_yaml(self):
        data = {
            "librenms_os": self.librenms_os,
            "lag_name_pattern": self.lag_name_pattern,
            "sap_name_pattern": self.sap_name_pattern,
            "bridge_name_pattern": self.bridge_name_pattern,
            "description": self.description,
        }
        return yaml.dump(data, sort_keys=False)

    class Meta:
        """Meta options for PortStackLagPattern."""

        ordering = ["librenms_os"]
        verbose_name = "Port Stack Pattern"
        verbose_name_plural = "Port Stack Patterns"
        constraints = [
            # Enforce the same trimmed, case-insensitive key that the OS-scoped pattern lookup
            # reads. A plain unique=True is case-sensitive, so at the DB level "ios" and "IOS"
            # could coexist and both apply to one device, making the per-OS fallback ambiguous.
            # clean() already normalizes with .strip().lower() on every save. BTRIM with Python's
            # full whitespace set makes the database enforce the same canonical form for paths
            # that skip full_clean, such as bulk_create, raw SQL, or loaddata. Lower() alone would
            # let " ios " coexist with "ios".
            models.UniqueConstraint(
                Lower(_trim_python_whitespace("librenms_os")),
                name="unique_portstacklagpattern_librenms_os_ci",
            ),
        ]

    def __str__(self):
        return f"{self.librenms_os} -> {self.lag_name_pattern}"


class SerialSensorTypePattern(FullCleanOnSaveMixin, NetBoxModel):
    """
    Maps a LibreNMS ``sensor_type`` to the local ConsoleServerPort name pattern for serial rows.

    Console servers expose their serial lines as state sensors (not ifTable rows); a row here
    makes a vendor's ``sensor_type`` recognized by the Cables tab's serial mapper and names the
    matching local ports (``{N}`` = the sensor's port number). Ships seeded with Avocent ACS
    (``acsSerialPortTable`` -> ``ttyS{N}``) and Cisco IOS async lines (``OLD-CISCO-TS-MIB::ltsLineTable`` ->
    ``Line {N}``). Deleting a row disables that vendor — there is no code-level fallback map.
    """

    sensor_type = models.CharField(
        max_length=100,
        help_text=(
            "LibreNMS sensor_type identifying a vendor's serial-port state sensors "
            "(e.g. 'acsSerialPortTable', 'OLD-CISCO-TS-MIB::ltsLineTable'). Matching is exact, including case."
        ),
    )
    port_name_pattern = models.CharField(
        max_length=100,
        default="ttyS{N}",
        help_text=(
            "Local ConsoleServerPort name template; {N} is replaced by the sensor's port number. Example: ttyS{N}"
        ),
    )
    description = models.TextField(blank=True)

    def clean(self):
        """Validate sensor_type is non-blank (case preserved) and the pattern carries {N}."""
        super().clean()
        sensor_type = (self.sensor_type or "").strip()
        if not sensor_type:
            raise ValidationError({"sensor_type": "sensor_type must not be blank."})
        # Do NOT lowercase: recognition compares against LibreNMS payload values exactly
        # (map_sensors_to_serial_links keys its type map by the raw sensor_type string).
        self.sensor_type = sensor_type
        pattern = (self.port_name_pattern or "").strip()
        if "{N}" not in pattern:
            raise ValidationError(
                {
                    "port_name_pattern": (
                        "Pattern must contain the {N} port-number placeholder — without it "
                        "every port on the device would get the same name."
                    )
                }
            )
        self.port_name_pattern = pattern

    def get_absolute_url(self):
        """Return URL for this pattern's detail page."""
        return reverse("plugins:netbox_librenms_plugin:serialsensortypepattern_detail", args=[self.pk])

    def to_yaml(self):
        data = {
            "sensor_type": self.sensor_type,
            "port_name_pattern": self.port_name_pattern,
            "description": self.description,
        }
        return yaml.dump(data, sort_keys=False)

    class Meta:
        """Meta options for SerialSensorTypePattern."""

        ordering = ["sensor_type"]
        verbose_name = "Serial Sensor Type"
        verbose_name_plural = "Serial Sensor Types"
        constraints = [
            # Case-insensitive uniqueness even though matching is exact-case: a case-variant of
            # an existing type could never match real payloads alongside it, so the near-dupe is
            # almost certainly a typo — refuse it at the DB level instead of silently keeping a
            # row that can never fire. Use the same trim expression as PortStackLagPattern's
            # migration 0014 constraint. A write that skips clean(), such as bulk_create, could
            # otherwise park a padded near-duplicate next to the real row.
            models.UniqueConstraint(
                Lower(_trim_python_whitespace("sensor_type")),
                name="unique_serialsensortypepattern_sensor_type_ci",
            ),
        ]

    def __str__(self):
        return f"{self.sensor_type} -> {self.port_name_pattern}"
