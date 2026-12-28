# forms.py
import logging
import re

from dcim.choices import InterfaceTypeChoices
from dcim.models import (
    Device,
    DeviceRole,
    DeviceType,
    Location,
    Manufacturer,
    ModuleType,
    Platform,
    Rack,
    Site,
)
from django import forms
from django.core.exceptions import NON_FIELD_ERRORS, MultipleObjectsReturned, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Case, IntegerField, Q, Value, When
from django.http import QueryDict
from django.utils.translation import gettext_lazy as _
from ipam.models import VRF
from netbox.forms import (
    NetBoxModelFilterSetForm,
    NetBoxModelForm,
    NetBoxModelImportForm,
)
from netbox.plugins import get_plugin_config
from tenancy.models import Tenant
from utilities.forms.fields import (
    CSVChoiceField,
    CSVModelChoiceField,
    DynamicModelChoiceField,
    DynamicModelMultipleChoiceField,
)
from virtualization.models import Cluster, VirtualMachine

from .models import (
    CarrierAutoInstallRule,
    DeviceTypeMapping,
    InterfaceTypeMapping,
    InventoryIgnoreRule,
    IPAddressMapping,
    LibreNMSSettings,
    LocationMapping,
    ModuleBayMapping,
    ModuleTypeMapping,
    NormalizationRule,
    PlatformMapping,
    PortStackLagPattern,
    SerialSensorTypePattern,
    VCMemberNumberingRule,
)
from .transactions import saved_in_scope
from .utils import REGEX_COMPILE_ERRORS, _free_cable_tag_slug, normalize_cable_tag_slug

logger = logging.getLogger(__name__)


def _get_librenms_server_choices():
    """
    Return server choices from the plugin configuration.

    Shared between ServerConfigForm and other forms that need server selection.

    Returns:
        list[tuple[str, str]]: The configured server values and display labels.

    """
    choices = []

    # Try to get multi-server configuration
    servers_config = get_plugin_config("netbox_librenms_plugin", "servers")

    if servers_config and isinstance(servers_config, dict):
        # Multi-server configuration
        for key, config in servers_config.items():
            display_name = config.get("display_name", key)
            url = config.get("librenms_url", "Unknown URL")
            choices.append((key, f"{display_name} ({url})"))
    else:
        # Legacy single-server configuration
        legacy_url = get_plugin_config("netbox_librenms_plugin", "librenms_url")
        if legacy_url:
            choices.append(("default", f"Default Server ({legacy_url})"))
        else:
            choices.append(("default", "Default Server"))

    return choices


def _get_librenms_poller_group_choices(server_key=None):
    """
    Get poller group choices from the LibreNMS server the caller is acting on.

    Shared between AddToLibreSNMPV1V2 and AddToLibreSNMPV3 forms (via BaseSNMPForm).
    Results are cached per server key to avoid repeated API calls on every form
    instantiation.

    Args:
        server_key (str | None): The server to read poller groups from. None uses the
            installation default. A key that no longer resolves yields the default
            choice alone, so a stale selection contacts no server at all.

    Returns:
        list[tuple[str, str]]: The (value, label) choices for the poller group field.

    """
    from django.core.cache import cache

    from .librenms_api import build_librenms_api

    choices = [("0", "Default (0)")]

    # Build through the fail-closed factory: a stale or unconfigured key returns None here
    # instead of raising, and must not fall back to the installation default's groups. The
    # broad catch keeps the page renderable when the whole LibreNMS config is unusable.
    try:
        api = build_librenms_api(server_key)
    except Exception:
        logger.exception("Failed to initialize LibreNMSAPI; using default poller group choices")
        return choices
    if api is None:
        return choices

    cache_key = f"librenms_poller_group_choices_{api.server_key}"
    cached_choices = cache.get(cache_key)
    if cached_choices is not None:
        return cached_choices

    try:
        success, poller_groups = api.get_poller_groups()

        if success:
            for group in poller_groups or []:
                group_id = str(group.get("id", ""))
                group_name = group.get("group_name", "")
                group_descr = group.get("descr", "")

                if group_id:
                    if group_descr and group_descr != group_name:
                        label = f"{group_name} - {group_descr} ({group_id})"
                    else:
                        label = f"{group_name} ({group_id})"
                    choices.append((group_id, label))

            cache.set(cache_key, choices, timeout=api.cache_timeout)
    except Exception:
        logger.exception("Failed to fetch LibreNMS poller groups; using default choices")

    return choices


class ServerConfigForm(NetBoxModelForm):
    """
    Select the active LibreNMS server from the configured servers.

    Handles server configuration changes only.
    """

    selected_server = forms.ChoiceField(
        label="LibreNMS Server",
        help_text="Select which LibreNMS server to use for synchronization operations",
    )

    class Meta:
        model = LibreNMSSettings
        fields = ["selected_server"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["selected_server"].choices = _get_librenms_server_choices()


class ImportSettingsForm(NetBoxModelForm):
    """
    Configure device import settings.

    Set naming patterns and virtual chassis member names.
    """

    vc_member_name_pattern = forms.CharField(
        label="Virtual Chassis Member Naming Pattern",
        max_length=100,
        required=False,
        strip=False,  # Preserve leading/trailing whitespace
        widget=forms.TextInput(
            attrs={
                "placeholder": "-M{position}",
            }
        ),
    )

    use_sysname_default = forms.BooleanField(
        label="Use sysName",
        required=False,
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
        help_text="Use SNMP sysName instead of LibreNMS hostname when importing devices",
    )

    strip_domain_default = forms.BooleanField(
        label="Strip domain",
        required=False,
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
        help_text="Remove domain suffix from device names during import",
    )

    location_parse_pattern = forms.CharField(
        label="Location Parse Pattern",
        max_length=255,
        required=False,
        strip=False,  # Preserve separators that may include whitespace
        widget=forms.TextInput(
            attrs={
                "placeholder": "{site} - {rack}",
            }
        ),
        help_text="How to split the LibreNMS location string into NetBox fields. "
        "Leave blank to match the whole string against site and location.",
    )

    location_parse_is_regex = forms.BooleanField(
        label="Use regex",
        required=False,
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
        help_text="Treat the pattern as a raw regular expression with named groups",
    )

    remember_interface_name_per_platform = forms.BooleanField(
        label="Remember interface naming per platform",
        required=False,
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
        help_text="Store each user's ifName or ifDescr choice separately for each device platform",
    )

    platform_version_tracking = forms.BooleanField(
        label="Track OS versions as platforms",
        required=False,
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
        help_text="Give each device and virtual machine the version platform of its LibreNMS OS version: "
        "a child of the OS platform, created when it is missing",
    )

    class Meta:
        model = LibreNMSSettings
        fields = [
            "vc_member_name_pattern",
            "use_sysname_default",
            "strip_domain_default",
            "location_parse_pattern",
            "location_parse_is_regex",
            "remember_interface_name_per_platform",
            "platform_version_tracking",
        ]

    def clean_vc_member_name_pattern(self):
        """
        Validate VC member name pattern for valid placeholders and formatting.

        The pattern is used as a suffix appended to the master device name.
        Valid placeholders: {position}, {serial}
        At least one is required for uniqueness.

        Returns:
            str | None: The validated pattern, or the unchanged empty value.

        Raises:
            forms.ValidationError: If the pattern has an invalid placeholder or format.

        """
        pattern = self.cleaned_data.get("vc_member_name_pattern")

        if not pattern:
            return pattern

        # Check for valid placeholder names using regex
        valid_placeholders = {"position", "serial"}
        found_placeholders = set(re.findall(r"\{(\w+)\}", pattern))
        invalid_placeholders = found_placeholders - valid_placeholders

        if invalid_placeholders:
            invalid_list = ", ".join(f"{{{p}}}" for p in sorted(invalid_placeholders))
            error_msg = f"Invalid placeholder(s): {invalid_list}. Valid options are: {{position}}, {{serial}}"
            raise forms.ValidationError(error_msg)

        # Check required: must have at least one unique identifier
        if "{position}" not in pattern and "{serial}" not in pattern:
            raise forms.ValidationError(
                "The naming pattern must include either {{position}} or {{serial}} "
                "placeholder to ensure unique member names."
            )

        # Test the pattern can be formatted without errors
        test_vars = {
            "position": 1,
            "serial": "ABC123",
        }

        try:
            test_result = pattern.format(**test_vars)

            # Check result isn't empty or just whitespace
            if not test_result.strip():
                raise forms.ValidationError(
                    "The pattern results in an empty suffix. Please include some text content in the pattern."
                )

        except KeyError as e:
            # This should be caught by check above, but just in case
            raise forms.ValidationError(
                f"Invalid placeholder in pattern: {e}. Valid options are: {{position}}, {{serial}}"
            ) from e
        except (ValueError, IndexError) as e:
            raise forms.ValidationError(f"Invalid pattern syntax: {str(e)}") from e

        return pattern

    def clean(self):
        """Validate the location parse pattern against its placeholder/regex mode."""
        super().clean()
        cleaned_data = self.cleaned_data
        pattern = cleaned_data.get("location_parse_pattern")
        is_regex = cleaned_data.get("location_parse_is_regex")

        if not pattern:
            return cleaned_data

        valid_tokens = {"region", "site", "location", "rack", "tenant"}

        if is_regex:
            # The form validates the typed pattern and shows the error on the field.
            # nosemgrep: regex-error-must-raise
            try:
                compiled = re.compile(pattern)
            except REGEX_COMPILE_ERRORS as exc:
                self.add_error("location_parse_pattern", f"Invalid regular expression: {exc}")
                return cleaned_data
            group_names = set(compiled.groupindex.keys())
            if not group_names:
                self.add_error(
                    "location_parse_pattern",
                    "The regex must define at least one named group, e.g. (?P<site>...).",
                )
            invalid = group_names - valid_tokens
            if invalid:
                self.add_error(
                    "location_parse_pattern",
                    f"Invalid named group(s): {', '.join(sorted(invalid))}. "
                    f"Valid groups are: {', '.join(sorted(valid_tokens))}.",
                )
        else:
            found = set(re.findall(r"\{(\w+)\}", pattern))
            invalid = found - valid_tokens
            if invalid:
                invalid_list = ", ".join(f"{{{p}}}" for p in sorted(invalid))
                valid_list = ", ".join(f"{{{t}}}" for t in sorted(valid_tokens))
                self.add_error(
                    "location_parse_pattern",
                    f"Invalid placeholder(s): {invalid_list}. Valid options are: {valid_list}.",
                )
            elif not found:
                self.add_error(
                    "location_parse_pattern",
                    "The pattern must include at least one placeholder, e.g. {site}.",
                )
            else:
                # Permit repeated placeholders like "{site}, {location}, {location}".
                # The parser resolves them to the canonical token name while keeping the
                # regex valid. We only reject malformed braces, not repeated tokens.
                leftover = re.sub(r"\{(\w+)\}", "", pattern)
                if "{" in leftover or "}" in leftover:
                    valid_list = ", ".join(f"{{{t}}}" for t in sorted(valid_tokens))
                    self.add_error(
                        "location_parse_pattern",
                        "Malformed placeholder: check for an unbalanced or unclosed brace. "
                        f"Use complete placeholders like {valid_list}.",
                    )

        return cleaned_data


CABLE_SYNC_TAG_TAKEN = "A different tag already uses this name."


# caught-error-text lists this ValidationError subclass among its source classes.
# nosemgrep: caught-error-text-shadow  # noqa: ERA001
class CableSyncTagNameTaken(ValidationError):
    """The form's own refusal: another tag holds the provenance tag name. The message names only the user's input."""


class CableSyncSettingsForm(NetBoxModelForm):
    """
    Form for the cable-sync provenance settings (tag name, tag/cable color, description).

    DB/UI-managed rather than PLUGINS_CONFIG so changing them needs no NetBox restart; the
    color field renders NetBox's standard color picker via the model ColorField's widget.
    """

    class Meta:
        model = LibreNMSSettings
        fields = [
            "cable_sync_tag",
            "cable_sync_tag_color",
            "cable_sync_description",
        ]

    def __init__(self, *args, **kwargs):
        self.user = kwargs.pop("user", None)
        instance = kwargs.get("instance")
        self._original_tag_name = getattr(instance, "cable_sync_tag", None)
        super().__init__(*args, **kwargs)

    def clean_cable_sync_tag(self):
        from extras.models import Tag

        tag_name = self.cleaned_data["cable_sync_tag"]
        normalize_cable_tag_slug(tag_name)
        old_tag = Tag.objects.filter(name=self._original_tag_name).first()
        # Check the collision even when the provenance tag is gone: without the old row to exclude,
        # every tag carrying this name is an unrelated one this setting must not adopt.
        clash = Tag.objects.filter(name=tag_name)
        if old_tag is not None:
            clash = clash.exclude(pk=old_tag.pk)
        if clash.exists():
            raise forms.ValidationError(CABLE_SYNC_TAG_TAKEN)
        return tag_name

    @transaction.atomic
    def save(self, commit=True):
        """Persist settings and reserve or update the provenance Tag."""
        from django.core.exceptions import PermissionDenied
        from extras.models import Tag

        if not commit:
            return super().save(commit=False)

        model = self._meta.model
        locked_settings = model.objects.select_for_update().get(pk=self.instance.pk)
        old_tag_name = locked_settings.cable_sync_tag
        new_tag_name = self.cleaned_data["cable_sync_tag"]

        # Lock both names so a concurrent create of the target name cannot land between the clean
        # check and the rename, but only ever mutate the row this setting owns. Falling back to a
        # row matching the new name would rename an unrelated global tag when the old one is gone.
        locked_tags = list(Tag.objects.select_for_update().filter(name__in={old_tag_name, new_tag_name}))
        tag = next((candidate for candidate in locked_tags if candidate.name == old_tag_name), None)
        if tag is None and any(candidate.name == new_tag_name for candidate in locked_tags):
            # The old provenance tag is gone and an unrelated tag took the target name after
            # clean_cable_sync_tag ran, so the settings must not adopt it.
            raise CableSyncTagNameTaken({"cable_sync_tag": CABLE_SYNC_TAG_TAKEN})
        new_color = self.cleaned_data["cable_sync_tag_color"]
        if tag is None:
            if self.user is not None and not self.user.has_perm("extras.add_tag"):
                raise PermissionDenied("You do not have permission to create the cable provenance tag.")
            slug = _free_cable_tag_slug(normalize_cable_tag_slug(new_tag_name))
            try:
                # Keep the insert in a savepoint so an integrity error does not poison the outer
                # transaction before the form converts it into a field error.
                with transaction.atomic():
                    tag = Tag.objects.create(name=new_tag_name, slug=slug, color=new_color)
            except IntegrityError as exc:
                # A concurrent insert can take either the unique name or the selected free slug.
                # Do not adopt that row because this settings form did not create it.
                raise CableSyncTagNameTaken({"cable_sync_tag": CABLE_SYNC_TAG_TAKEN}) from exc
            if self.user is not None and not saved_in_scope(tag, self.user, "add"):
                raise PermissionDenied("You do not have permission to create the cable provenance tag.")
        elif tag.name != new_tag_name or tag.color != new_color:
            if self.user is not None and not Tag.objects.restrict(self.user, "change").filter(pk=tag.pk).exists():
                raise PermissionDenied("You do not have permission to change the cable provenance tag.")
            tag.snapshot()
            tag.name = new_tag_name
            tag.color = new_color
            try:
                # The tag row is locked, so the save of an unchanged column writes its current value.
                tag.save(update_fields=["name", "color", "last_updated"])
            except IntegrityError as exc:
                # select_for_update cannot lock a name that has no row yet, so a concurrent
                # create can take the target name between clean_cable_sync_tag and this save.
                raise CableSyncTagNameTaken({"cable_sync_tag": CABLE_SYNC_TAG_TAKEN}) from exc
            if self.user is not None and not saved_in_scope(tag, self.user, "change"):
                raise PermissionDenied("You do not have permission to change the cable provenance tag.")

        setting_fields = ("cable_sync_tag", "cable_sync_tag_color", "cable_sync_description")
        for field_name in setting_fields:
            setattr(locked_settings, field_name, self.cleaned_data[field_name])
        locked_settings.save(update_fields=setting_fields)
        self.instance = locked_settings
        return locked_settings


# Keep for backward compatibility if needed elsewhere
class LibreNMSSettingsForm(ServerConfigForm):
    """
    Provide the deprecated combined settings form.

    Use ServerConfigForm or ImportSettingsForm instead.
    Kept for backward compatibility.
    """

    pass


_INTERFACE_RULE_FIELDS = [
    "action",
    "platform",
    "name_pattern",
    "librenms_type",
    "librenms_speed",
    "netbox_type",
    "description",
]


class _VerbatimPatternMixin:
    """Keep each regex field in ``verbatim_fields`` as typed: whitespace is part of a regex."""

    verbatim_fields = ("name_pattern",)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.verbatim_fields:
            self.fields[field].strip = False


class InterfaceTypeMappingForm(_VerbatimPatternMixin, NetBoxModelForm):
    """Create and edit interface rules: set a NetBox type for matching LibreNMS ports, or ignore them."""

    platform = DynamicModelChoiceField(
        queryset=Platform.objects.all(),
        required=False,
        help_text="Leave blank to apply the rule to every platform.",
    )

    class Meta:
        model = InterfaceTypeMapping
        fields = _INTERFACE_RULE_FIELDS


class InterfaceTypeMappingImportForm(_VerbatimPatternMixin, NetBoxModelImportForm):
    """Import interface rules from CSV, JSON, or YAML."""

    action = CSVChoiceField(
        label=_("Action"),
        choices=InterfaceTypeMapping.ACTION_CHOICES,
        required=False,
        help_text=_("set_type (the default) or ignore"),
    )
    platform = CSVModelChoiceField(
        queryset=Platform.objects.all(),
        to_field_name="slug",
        required=False,
        help_text=_("Platform slug. Leave blank to apply the rule to every platform."),
    )
    netbox_type = CSVChoiceField(
        label=_("NetBox Type"),
        choices=InterfaceTypeChoices,
        required=False,
        help_text=_("NetBox interface type. Leave blank on an Ignore rule."),
    )

    class Meta:
        model = InterfaceTypeMapping
        fields = _INTERFACE_RULE_FIELDS

    def clean_action(self):
        """Read a blank action as the rule's current one (set_type for a new rule) on every NetBox version."""
        return self.cleaned_data["action"] or self.instance.action

    def add_error(self, field, error):
        """Report a model error on a field that an update row omits as a row error that names the field."""
        if field is None and hasattr(error, "error_dict"):
            remapped = {}
            for name, errors in error.error_dict.items():
                if name == NON_FIELD_ERRORS or name in self.fields:
                    remapped.setdefault(name, []).extend(errors)
                else:
                    remapped.setdefault(NON_FIELD_ERRORS, []).extend(
                        f"{name}: {message}" for item in errors for message in item.messages
                    )
            error = ValidationError(remapped)
        super().add_error(field, error)


class InterfaceTypeMappingFilterForm(NetBoxModelFilterSetForm):
    """Filter interface rules by action, platform, selectors and NetBox type."""

    action = forms.ChoiceField(
        required=False,
        label="Action",
        choices=[("", "---------"), *InterfaceTypeMapping.ACTION_CHOICES],
    )
    platform_id = DynamicModelChoiceField(
        queryset=Platform.objects.all(),
        required=False,
        label="Platform",
    )
    platform__isnull = forms.NullBooleanField(
        required=False,
        widget=forms.Select(choices=[("", "---------"), ("true", "Yes"), ("false", "No")]),
        label="All platforms",
        help_text="Yes lists only rules that apply to every platform",
    )
    name_pattern = forms.CharField(
        required=False,
        label="Name pattern",
        help_text="Filter by pattern text (partial match)",
    )
    librenms_type = forms.CharField(required=False, label="LibreNMS Type")
    librenms_speed = forms.IntegerField(
        required=False,
        label="LibreNMS Speed (Kbps)",
        help_text="Filter by interface speed in Kbps",
    )
    netbox_type = forms.ChoiceField(
        required=False,
        label="NetBox Type",
        choices=[("", "---------")] + list(InterfaceTypeChoices),
    )
    description = forms.CharField(
        required=False,
        label="Description",
        help_text="Filter by description (partial match)",
    )

    model = InterfaceTypeMapping


class IPAddressMappingForm(NetBoxModelForm):
    """Create and edit IP mappings: keep the LibreNMS addresses in a prefix out of IP sync."""

    vrf = DynamicModelChoiceField(
        queryset=VRF.objects.all(),
        required=False,
        label="VRF",
        help_text="Leave blank to apply the mapping in every VRF and in the global table.",
    )

    class Meta:
        model = IPAddressMapping
        fields = ["prefix", "vrf", "action", "description"]


class IPAddressMappingImportForm(NetBoxModelImportForm):
    """Import IP mappings from CSV, JSON, or YAML."""

    vrf = CSVModelChoiceField(
        queryset=VRF.objects.all(),
        to_field_name="name",
        required=False,
        help_text=_("VRF name. Leave blank to apply the mapping in every VRF and in the global table."),
    )
    action = CSVChoiceField(
        label=_("Action"),
        choices=IPAddressMapping.ACTION_CHOICES,
        required=False,
        help_text=_("ignore (the default)"),
    )

    class Meta:
        model = IPAddressMapping
        fields = ["prefix", "vrf", "action", "description"]

    def clean_action(self):
        """Read a blank action as the mapping's current one (ignore for a new mapping)."""
        return self.cleaned_data["action"] or self.instance.action


class IPAddressMappingFilterForm(NetBoxModelFilterSetForm):
    """Filter IP mappings by prefix, VRF, action and description."""

    prefix = forms.CharField(
        required=False,
        label="Prefix",
        help_text="Filter by prefix text (partial match)",
    )
    vrf_id = DynamicModelChoiceField(
        queryset=VRF.objects.all(),
        required=False,
        label="VRF",
    )
    vrf__isnull = forms.NullBooleanField(
        required=False,
        widget=forms.Select(choices=[("", "---------"), ("true", "Yes"), ("false", "No")]),
        label="All VRFs",
        help_text="Yes lists only mappings that apply in every VRF",
    )
    action = forms.ChoiceField(
        required=False,
        label="Action",
        choices=[("", "---------"), *IPAddressMapping.ACTION_CHOICES],
    )
    description = forms.CharField(
        required=False,
        label="Description",
        help_text="Filter by description (partial match)",
    )

    model = IPAddressMapping


class DeviceTypeMappingForm(NetBoxModelForm):
    """Form for creating and editing device type mappings between LibreNMS and NetBox."""

    netbox_device_type = DynamicModelChoiceField(
        queryset=DeviceType.objects.all(),
        label="NetBox Device Type",
    )

    class Meta:
        """Meta options for DeviceTypeMappingForm."""

        model = DeviceTypeMapping
        fields = ["librenms_hardware", "netbox_device_type", "description"]


class DeviceTypeMappingImportForm(NetBoxModelImportForm):
    """Form for bulk importing device type mappings."""

    manufacturer = CSVModelChoiceField(
        queryset=Manufacturer.objects.all(),
        to_field_name="name",
        required=False,
        help_text="Manufacturer name — required when the model name is not unique across manufacturers",
    )
    netbox_device_type = CSVModelChoiceField(
        queryset=DeviceType.objects.all(),
        to_field_name="model",
        help_text="NetBox device type model name",
    )

    class Meta:
        """Meta options for DeviceTypeMappingImportForm."""

        model = DeviceTypeMapping
        fields = ["librenms_hardware", "manufacturer", "netbox_device_type", "description"]

    def __init__(self, data=None, *args, **kwargs):
        super().__init__(data, *args, **kwargs)
        if data:
            mfr_val = (data.get("manufacturer") or "").strip()
            if mfr_val:
                mfr_field = self.fields["manufacturer"]
                params = {f"manufacturer__{mfr_field.to_field_name}": mfr_val}
                self.fields["netbox_device_type"].queryset = DeviceType.objects.filter(**params)


class DeviceTypeMappingFilterForm(NetBoxModelFilterSetForm):
    """Form for filtering device type mappings."""

    librenms_hardware = forms.CharField(required=False, label="LibreNMS Hardware")
    description = forms.CharField(
        required=False,
        label="Description",
        help_text="Filter by description (partial match)",
    )

    model = DeviceTypeMapping


class ModuleTypeMappingForm(NetBoxModelForm):
    """Form for creating and editing module type mappings between LibreNMS and NetBox."""

    manufacturer = DynamicModelChoiceField(
        queryset=Manufacturer.objects.all(),
        required=False,
        help_text="Optional: scope this mapping to a single manufacturer.",
    )
    netbox_module_type = DynamicModelChoiceField(
        queryset=ModuleType.objects.all(),
        label="NetBox Module Type",
        query_params={"manufacturer_id": "$manufacturer"},
    )

    class Meta:
        """Meta options for ModuleTypeMappingForm."""

        model = ModuleTypeMapping
        fields = ["librenms_model", "manufacturer", "netbox_module_type", "description"]


class ModuleTypeMappingImportForm(NetBoxModelImportForm):
    """Form for bulk importing module type mappings."""

    manufacturer = CSVModelChoiceField(
        queryset=Manufacturer.objects.all(),
        to_field_name="name",
        required=False,
        help_text="Manufacturer name — required when the model name is not unique across manufacturers",
    )
    netbox_module_type = CSVModelChoiceField(
        queryset=ModuleType.objects.all(),
        to_field_name="model",
        help_text="NetBox module type model name",
    )

    class Meta:
        """Meta options for ModuleTypeMappingImportForm."""

        model = ModuleTypeMapping
        fields = ["librenms_model", "manufacturer", "netbox_module_type", "description"]

    def __init__(self, data=None, *args, **kwargs):
        super().__init__(data, *args, **kwargs)
        if data:
            mfr_val = (data.get("manufacturer") or "").strip()
            if mfr_val:
                mfr_field = self.fields["manufacturer"]
                params = {f"manufacturer__{mfr_field.to_field_name}": mfr_val}
                self.fields["netbox_module_type"].queryset = ModuleType.objects.filter(**params)


class ModuleTypeMappingFilterForm(NetBoxModelFilterSetForm):
    """Form for filtering module type mappings."""

    librenms_model = forms.CharField(required=False, label="LibreNMS Model")
    manufacturer_id = DynamicModelChoiceField(
        queryset=Manufacturer.objects.all(),
        required=False,
        label="Manufacturer",
    )
    description = forms.CharField(
        required=False,
        label="Description",
        help_text="Filter by description (partial match)",
    )

    model = ModuleTypeMapping


class ModuleBayMappingForm(NetBoxModelForm):
    """Form for creating and editing module bay mappings between LibreNMS and NetBox."""

    manufacturer = DynamicModelChoiceField(
        queryset=Manufacturer.objects.all(),
        required=False,
        help_text="Optional: scope this mapping to a single manufacturer.",
    )

    class Meta:
        """Meta options for ModuleBayMappingForm."""

        model = ModuleBayMapping
        fields = ["librenms_name", "librenms_class", "netbox_bay_name", "is_regex", "manufacturer", "description"]


class ModuleBayMappingImportForm(NetBoxModelImportForm):
    """Form for bulk importing module bay mappings."""

    manufacturer = CSVModelChoiceField(
        queryset=Manufacturer.objects.all(),
        to_field_name="name",
        required=False,
        help_text="Optional manufacturer name (leave blank for vendor-agnostic mappings).",
    )

    class Meta:
        """Meta options for ModuleBayMappingImportForm."""

        model = ModuleBayMapping
        fields = ["librenms_name", "librenms_class", "netbox_bay_name", "is_regex", "manufacturer", "description"]


class ModuleBayMappingFilterForm(NetBoxModelFilterSetForm):
    """Form for filtering module bay mappings."""

    librenms_name = forms.CharField(required=False, label="LibreNMS Name")
    librenms_class = forms.CharField(required=False, label="LibreNMS Class")
    netbox_bay_name = forms.CharField(required=False, label="NetBox Bay Name")
    is_regex = forms.NullBooleanField(
        required=False,
        widget=forms.Select(choices=[("", "---------"), ("true", "Yes"), ("false", "No")]),
        label="Regex",
    )
    manufacturer_id = DynamicModelChoiceField(
        queryset=Manufacturer.objects.all(),
        required=False,
        label="Manufacturer",
    )

    model = ModuleBayMapping


class CarrierAutoInstallRuleForm(NetBoxModelForm):
    """Form for creating and editing carrier auto-install rules."""

    manufacturer = DynamicModelChoiceField(
        queryset=Manufacturer.objects.all(),
        required=False,
        help_text="Optional: scope this rule to a single manufacturer.",
    )
    carrier_module_type = DynamicModelChoiceField(
        queryset=ModuleType.objects.all(),
        label="Carrier Module Type",
        query_params={"manufacturer_id": "$manufacturer"},
    )

    class Meta:
        """Meta options for CarrierAutoInstallRuleForm."""

        model = CarrierAutoInstallRule
        fields = [
            "manufacturer",
            "device_type_pattern",
            "librenms_child_class",
            "librenms_child_name_pattern",
            "netbox_bay_name_pattern",
            "carrier_module_type",
            "description",
        ]


class CarrierAutoInstallRuleImportForm(NetBoxModelImportForm):
    """Form for bulk importing carrier auto-install rules."""

    manufacturer = CSVModelChoiceField(
        queryset=Manufacturer.objects.all(),
        to_field_name="name",
        required=False,
        help_text="Manufacturer name (optional — leave blank for vendor-agnostic rules).",
    )
    carrier_module_type = CSVModelChoiceField(
        queryset=ModuleType.objects.all(),
        to_field_name="model",
        help_text="NetBox ModuleType model name to install.",
    )

    class Meta:
        """Meta options for CarrierAutoInstallRuleImportForm."""

        model = CarrierAutoInstallRule
        fields = [
            "manufacturer",
            "device_type_pattern",
            "librenms_child_class",
            "librenms_child_name_pattern",
            "netbox_bay_name_pattern",
            "carrier_module_type",
            "description",
        ]

    def __init__(self, data=None, *args, **kwargs):
        super().__init__(data, *args, **kwargs)
        if data:
            mfr_val = (data.get("manufacturer") or "").strip()
            if mfr_val:
                mfr_field = self.fields["manufacturer"]
                params = {f"manufacturer__{mfr_field.to_field_name}": mfr_val}
                self.fields["carrier_module_type"].queryset = ModuleType.objects.filter(**params)


class CarrierAutoInstallRuleFilterForm(NetBoxModelFilterSetForm):
    """Form for filtering carrier auto-install rules."""

    manufacturer_id = DynamicModelChoiceField(
        queryset=Manufacturer.objects.all(),
        required=False,
        label="Manufacturer",
    )
    librenms_child_class = forms.CharField(required=False, label="LibreNMS Child Class")
    librenms_child_name_pattern = forms.CharField(required=False, label="LibreNMS Child Name Pattern")
    netbox_bay_name_pattern = forms.CharField(required=False, label="NetBox Bay Name Pattern")
    description = forms.CharField(required=False, label="Description")

    model = CarrierAutoInstallRule


class VCMemberNumberingRuleForm(_VerbatimPatternMixin, NetBoxModelForm):
    """Form for creating and editing VC member numbering rules."""

    verbatim_fields = ("device_type_pattern",)

    manufacturer = DynamicModelChoiceField(
        queryset=Manufacturer.objects.all(),
        required=False,
        help_text="Optional: the manufacturer of the imported device type.",
    )

    class Meta:
        """Meta options for VCMemberNumberingRuleForm."""

        model = VCMemberNumberingRule
        fields = ["manufacturer", "device_type_pattern", "numbering_mode", "description"]


class VCMemberNumberingRuleImportForm(_VerbatimPatternMixin, NetBoxModelImportForm):
    """Form for bulk importing VC member numbering rules."""

    verbatim_fields = ("device_type_pattern",)

    manufacturer = CSVModelChoiceField(
        queryset=Manufacturer.objects.all(),
        to_field_name="name",
        required=False,
        help_text="Manufacturer name (optional; leave blank for every manufacturer).",
    )
    numbering_mode = CSVChoiceField(choices=VCMemberNumberingRule.MODE_CHOICES, help_text="reported or one_based")

    class Meta:
        """Meta options for VCMemberNumberingRuleImportForm."""

        model = VCMemberNumberingRule
        fields = ["manufacturer", "device_type_pattern", "numbering_mode", "description"]


class VCMemberNumberingRuleFilterForm(NetBoxModelFilterSetForm):
    """Form for filtering VC member numbering rules."""

    manufacturer_id = DynamicModelChoiceField(
        queryset=Manufacturer.objects.all(),
        required=False,
        label="Manufacturer",
    )
    device_type_pattern = forms.CharField(required=False, label="Device Type Pattern")
    numbering_mode = forms.ChoiceField(
        choices=(("", "---------"), *VCMemberNumberingRule.MODE_CHOICES), required=False, label="Numbering Mode"
    )

    model = VCMemberNumberingRule


class NormalizationRuleForm(NetBoxModelForm):
    """Form for creating and editing normalization rules."""

    manufacturer = DynamicModelChoiceField(
        queryset=Manufacturer.objects.all(),
        required=False,
        help_text="Optional: scope this rule to a specific manufacturer",
    )

    class Meta:
        """Meta options for NormalizationRuleForm."""

        model = NormalizationRule
        fields = ["scope", "manufacturer", "match_pattern", "replacement", "priority", "description"]


class NormalizationRuleImportForm(NetBoxModelImportForm):
    """Form for bulk importing normalization rules."""

    scope = CSVChoiceField(
        choices=NormalizationRule.SCOPE_CHOICES,
        help_text="Scope: " + ", ".join(value for value, _label in NormalizationRule.SCOPE_CHOICES),
    )
    manufacturer = CSVModelChoiceField(
        queryset=Manufacturer.objects.all(),
        to_field_name="name",
        required=False,
        help_text="Optional manufacturer name (must already exist in NetBox)",
    )

    class Meta:
        """Meta options for NormalizationRuleImportForm."""

        model = NormalizationRule
        fields = ["scope", "manufacturer", "match_pattern", "replacement", "priority", "description"]


class NormalizationRuleFilterForm(NetBoxModelFilterSetForm):
    """Form for filtering normalization rules."""

    scope = forms.ChoiceField(
        required=False,
        choices=[("", "---------")] + NormalizationRule.SCOPE_CHOICES,
        label="Scope",
    )
    manufacturer_id = DynamicModelChoiceField(
        queryset=Manufacturer.objects.all(),
        required=False,
        label="Manufacturer",
    )

    model = NormalizationRule


_INVENTORY_RULE_FIELDS = [
    "name",
    "match_type",
    "pattern",
    "action",
    "require_serial_match_parent",
    *InventoryIgnoreRule.FILTER_SOURCES,
    "prefer_description",
    "manufacturer",
    "enabled",
    "description",
]


class InventoryIgnoreRuleForm(_VerbatimPatternMixin, NetBoxModelForm):
    """Form for creating and editing inventory ignore rules."""

    verbatim_fields = tuple(InventoryIgnoreRule.FILTER_SOURCES)

    class Meta:
        """Meta options for InventoryIgnoreRuleForm."""

        model = InventoryIgnoreRule
        fields = _INVENTORY_RULE_FIELDS


class InventoryIgnoreRuleImportForm(_VerbatimPatternMixin, NetBoxModelImportForm):
    """Form for bulk importing inventory ignore rules."""

    verbatim_fields = tuple(InventoryIgnoreRule.FILTER_SOURCES)

    match_type = CSVChoiceField(
        choices=InventoryIgnoreRule.MATCH_TYPE_CHOICES,
        help_text="Match type: " + ", ".join(value for value, _label in InventoryIgnoreRule.MATCH_TYPE_CHOICES),
    )
    action = CSVChoiceField(
        choices=InventoryIgnoreRule.ACTION_CHOICES,
        help_text="Action: skip (remove from table), transparent (hide row, promote children) "
        "or include (admit rows of a class)",
    )
    manufacturer = CSVModelChoiceField(
        queryset=Manufacturer.objects.all(),
        to_field_name="name",
        required=False,
        help_text="Optional manufacturer name (must already exist in NetBox)",
    )

    class Meta:
        """Meta options for InventoryIgnoreRuleImportForm."""

        model = InventoryIgnoreRule
        fields = _INVENTORY_RULE_FIELDS


class InventoryIgnoreRuleFilterForm(NetBoxModelFilterSetForm):
    """Form for filtering inventory ignore rules."""

    manufacturer_id = DynamicModelChoiceField(
        queryset=Manufacturer.objects.all(),
        required=False,
        label="Manufacturer",
    )
    match_type = forms.ChoiceField(
        required=False,
        choices=[("", "---------")] + InventoryIgnoreRule.MATCH_TYPE_CHOICES,
        label="Match Type",
    )
    action = forms.ChoiceField(
        required=False,
        choices=[("", "---------")] + InventoryIgnoreRule.ACTION_CHOICES,
        label="Action",
    )
    enabled = forms.NullBooleanField(
        required=False,
        widget=forms.Select(choices=[("", "---------"), ("true", "Yes"), ("false", "No")]),
        label="Enabled",
    )
    prefer_description = forms.NullBooleanField(
        required=False,
        widget=forms.Select(choices=[("", "---------"), ("true", "Yes"), ("false", "No")]),
        label="Prefer description",
    )
    name_pattern = forms.CharField(required=False, label="Name pattern", help_text="Partial match on the stored text")
    description_pattern = forms.CharField(
        required=False, label="Description pattern", help_text="Partial match on the stored text"
    )
    model_pattern = forms.CharField(required=False, label="Model pattern", help_text="Partial match on the stored text")

    model = InventoryIgnoreRule


class PlatformMappingForm(NetBoxModelForm):
    """Form for creating and editing platform mappings between LibreNMS and NetBox."""

    netbox_platform = DynamicModelChoiceField(
        queryset=Platform.objects.all(),
        label="NetBox Platform",
    )

    class Meta:
        """Meta options for PlatformMappingForm."""

        model = PlatformMapping
        fields = ["librenms_os", "netbox_platform", "description"]


class PlatformMappingImportForm(NetBoxModelImportForm):
    """Form for bulk importing platform mappings."""

    netbox_platform = CSVModelChoiceField(
        queryset=Platform.objects.all(),
        to_field_name="name",
        help_text="NetBox platform name",
    )

    class Meta:
        """Meta options for PlatformMappingImportForm."""

        model = PlatformMapping
        fields = ["librenms_os", "netbox_platform", "description"]


class PlatformMappingFilterForm(NetBoxModelFilterSetForm):
    """Form for filtering platform mappings."""

    librenms_os = forms.CharField(required=False, label="LibreNMS OS")
    description = forms.CharField(
        required=False,
        label="Description",
        help_text="Filter by description (partial match)",
    )

    model = PlatformMapping


class PortStackLagPatternForm(NetBoxModelForm):
    """Form for creating and editing PortStackLagPattern objects."""

    class Meta:
        """Meta options."""

        model = PortStackLagPattern
        fields = ["librenms_os", "lag_name_pattern", "bridge_name_pattern", "sap_name_pattern", "description"]


class PortStackLagPatternImportForm(NetBoxModelImportForm):
    """Form for bulk importing PortStackLagPattern objects from CSV/JSON/YAML."""

    class Meta:
        """Meta options."""

        model = PortStackLagPattern
        fields = ["librenms_os", "lag_name_pattern", "bridge_name_pattern", "sap_name_pattern", "description"]


class PortStackLagPatternFilterForm(NetBoxModelFilterSetForm):
    """Form for filtering PortStackLagPattern objects."""

    librenms_os = forms.CharField(required=False, label="LibreNMS OS")
    lag_name_pattern = forms.CharField(required=False, label="LAG Name Pattern")
    bridge_name_pattern = forms.CharField(required=False, label="Bridge Name Pattern")
    sap_name_pattern = forms.CharField(required=False, label="SAP Name Pattern")
    description = forms.CharField(required=False, label="Description")

    model = PortStackLagPattern


class LocationMappingForm(NetBoxModelForm):
    """
    Form for creating and editing LibreNMS location-value to NetBox-object mappings.

    The target object is stored as a generic foreign key. The form exposes one
    optional selector per supported NetBox type; the selector matching the chosen
    ``field_type`` is required and used to populate the generic foreign key.
    """

    site = DynamicModelChoiceField(queryset=Site.objects.all(), required=False, label="NetBox Site")
    location = DynamicModelChoiceField(queryset=Location.objects.all(), required=False, label="NetBox Location")
    rack = DynamicModelChoiceField(queryset=Rack.objects.all(), required=False, label="NetBox Rack")
    tenant = DynamicModelChoiceField(queryset=Tenant.objects.all(), required=False, label="NetBox Tenant")

    # Render the object selectors immediately after the field_type dropdown so the
    # (single) visible selector appears directly below it.
    field_order = [
        "field_type",
        "site",
        "location",
        "rack",
        "tenant",
        "librenms_value",
        "description",
    ]

    class Meta:
        """Meta options for LocationMappingForm."""

        model = LocationMapping
        fields = ["field_type", "librenms_value", "description"]

    def __init__(self, *args, **kwargs):
        """Pre-populate the relevant object selector when editing an existing mapping."""
        super().__init__(*args, **kwargs)
        obj = getattr(self.instance, "netbox_object", None)
        field_type = getattr(self.instance, "field_type", None)
        if obj is not None and field_type in self.fields:
            self.initial[field_type] = obj.pk

    def clean(self):
        """Resolve the selected object for the chosen field type and set the generic FK."""
        super().clean()
        cleaned_data = self.cleaned_data
        field_type = cleaned_data.get("field_type")
        if not field_type:
            return cleaned_data

        target = cleaned_data.get(field_type)
        if not target:
            self.add_error(field_type, f"Select the NetBox {field_type} this value maps to.")
            return cleaned_data

        self.instance.netbox_object = target
        return cleaned_data


# Target model per LocationMapping.field_type, used to bind the import field's queryset.
LOCATION_MAPPING_IMPORT_MODELS = {
    "site": Site,
    "location": Location,
    "rack": Rack,
    "tenant": Tenant,
}


class CaseInsensitiveCSVModelChoiceField(CSVModelChoiceField):
    """
    Resolve a CSV value against ``to_field_name`` without case sensitivity.

    Resolution stays on ``self.queryset`` so NetBox's ``restrict_form_fields()``
    still scopes the lookup to objects the importing user may view.
    """

    def to_python(self, value):
        if value in self.empty_values:
            return None
        value = str(value).strip()
        try:
            return self.queryset.get(**{f"{self.to_field_name}__iexact": value})
        except self.queryset.model.DoesNotExist:
            # A missing row is the expected outcome of this lookup, not an error worth chaining.
            raise forms.ValidationError(
                self.error_messages["invalid_choice"],
                code="invalid_choice",
                params={"value": value},
            ) from None
        except MultipleObjectsReturned:
            raise forms.ValidationError(
                f'"{value}" is not a unique value for this field; specify parent_site to disambiguate.'
            ) from None


class LocationMappingImportForm(NetBoxModelImportForm):
    """
    Form for bulk importing location mappings.

    ``netbox_object`` is the name of the target object. For ``location`` and
    ``rack`` field types, supply ``parent_site`` to disambiguate names that are
    not unique across sites.
    """

    field_type = CSVChoiceField(
        choices=LocationMapping.FIELD_TYPE_CHOICES,
        help_text="Type of NetBox object the value maps to (site, location, rack, tenant)",
    )
    netbox_object = CaseInsensitiveCSVModelChoiceField(
        queryset=Site.objects.none(),
        to_field_name="name",
        help_text="Name of the target NetBox object",
    )
    parent_site = CSVModelChoiceField(
        queryset=Site.objects.all(),
        to_field_name="name",
        required=False,
        help_text="Parent site name (required for location/rack when the name is not unique)",
    )

    class Meta:
        """Meta options for LocationMappingImportForm."""

        model = LocationMapping
        fields = ["field_type", "librenms_value", "description"]

    def __init__(self, data=None, *args, **kwargs):
        """Point netbox_object at the model named by field_type, scoped to parent_site."""
        super().__init__(data, *args, **kwargs)
        if not data:
            return

        model = LOCATION_MAPPING_IMPORT_MODELS.get(data.get("field_type"))
        if model is None:
            return

        queryset = model.objects.all()
        parent_site = data.get("parent_site")
        if parent_site and data.get("field_type") in ("location", "rack"):
            site_field = self.fields["parent_site"].to_field_name
            if data.get("field_type") == "rack":
                queryset = queryset.filter(
                    Q(**{f"site__{site_field}": parent_site}) | Q(**{f"location__site__{site_field}": parent_site})
                )
            else:
                queryset = queryset.filter(**{f"site__{site_field}": parent_site})
        self.fields["netbox_object"].queryset = queryset

    def clean(self):
        """Attach the resolved target object to the instance as a generic foreign key."""
        super().clean()
        cleaned_data = self.cleaned_data
        target = cleaned_data.get("netbox_object")
        if target is not None:
            self.instance.netbox_object = target
        return cleaned_data


class LocationMappingFilterForm(NetBoxModelFilterSetForm):
    """Form for filtering location mappings."""

    field_type = forms.ChoiceField(
        required=False,
        label="Field Type",
        choices=[("", "---------")] + list(LocationMapping.FIELD_TYPE_CHOICES),
    )
    librenms_value = forms.CharField(required=False, label="LibreNMS Value")
    description = forms.CharField(
        required=False,
        label="Description",
        help_text="Filter by description (partial match)",
    )

    model = LocationMapping


class SerialSensorTypePatternForm(NetBoxModelForm):
    """Form for creating and editing SerialSensorTypePattern objects."""

    class Meta:
        """Meta options."""

        model = SerialSensorTypePattern
        fields = ["sensor_type", "port_name_pattern", "description"]


class SerialSensorTypePatternImportForm(NetBoxModelImportForm):
    """Form for bulk importing SerialSensorTypePattern objects from CSV/JSON/YAML."""

    class Meta:
        """Meta options."""

        model = SerialSensorTypePattern
        fields = ["sensor_type", "port_name_pattern", "description"]


class SerialSensorTypePatternFilterForm(NetBoxModelFilterSetForm):
    """Form for filtering SerialSensorTypePattern objects."""

    sensor_type = forms.CharField(required=False, label="Sensor Type")
    port_name_pattern = forms.CharField(required=False, label="Port Name Pattern")
    description = forms.CharField(required=False, label="Description")

    model = SerialSensorTypePattern


class BaseSNMPForm(forms.Form):
    """Base form with fields shared by both SNMPv1/v2c and SNMPv3 LibreNMS device forms."""

    hostname = forms.CharField(
        label="Hostname/IP",
        max_length=255,
        required=True,
    )
    port = forms.IntegerField(
        label="SNMP Port",
        required=False,
        help_text="Leave blank to use default SNMP port (161)",
        widget=forms.NumberInput(attrs={"placeholder": "161"}),
    )
    transport = forms.ChoiceField(
        label="Transport",
        choices=[
            ("udp", "UDP"),
            ("tcp", "TCP"),
            ("udp6", "UDP6"),
            ("tcp6", "TCP6"),
        ],
        required=False,
        initial="udp",
    )
    port_association_mode = forms.ChoiceField(
        label="Port Association Mode",
        choices=[
            ("ifIndex", "ifIndex"),
            ("ifName", "ifName"),
            ("ifDescr", "ifDescr"),
            ("ifAlias", "ifAlias"),
        ],
        required=False,
        initial="ifIndex",
        help_text="Method to identify ports",
    )
    poller_group = forms.ChoiceField(
        label="Poller Group",
        required=False,
        help_text="Poller group for distributed poller setup",
    )
    force_add = forms.BooleanField(
        label="Force Add",
        required=False,
        initial=False,
        help_text="Skip duplicate device and SNMP reachability checks (hostname must still be unique)",
    )

    def __init__(self, *args, server_key=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["poller_group"].choices = _get_librenms_poller_group_choices(server_key)


class AddToLibreSNMPV1V2(BaseSNMPForm):
    """
    Add devices to LibreNMS with SNMPv1 or SNMPv2c authentication.

    Collects hostname/IP and SNMP community string information.
    The SNMP version (v1 or v2c) is selected via a toggle button in the template.
    """

    community = forms.CharField(
        label="SNMP Community",
        max_length=255,
        required=True,
        widget=forms.PasswordInput(),
    )


# Backwards-compatible alias — remove once all references are updated.
AddToLIbreSNMPV1V2 = AddToLibreSNMPV1V2


class AddToLibreSNMPV3(BaseSNMPForm):
    """
    Add devices to LibreNMS with SNMPv3 authentication.

    Provides comprehensive SNMPv3 configuration options including authentication and encryption settings.
    """

    snmp_version = forms.CharField(widget=forms.HiddenInput(), initial="v3")
    authlevel = forms.ChoiceField(
        label="Auth Level",
        choices=[
            ("noAuthNoPriv", "noAuthNoPriv"),
            ("authNoPriv", "authNoPriv"),
            ("authPriv", "authPriv"),
        ],
        required=True,
    )
    authname = forms.CharField(label="Auth Username", max_length=255, required=True)
    authpass = forms.CharField(
        label="Auth Password",
        max_length=255,
        required=False,
        widget=forms.PasswordInput(),
    )
    authalgo = forms.ChoiceField(
        label="Auth Algorithm",
        choices=[
            ("SHA", "SHA"),
            ("MD5", "MD5"),
            ("SHA-224", "SHA-224"),
            ("SHA-256", "SHA-256"),
            ("SHA-384", "SHA-384"),
            ("SHA-512", "SHA-512"),
        ],
        required=False,
    )
    cryptopass = forms.CharField(
        label="Crypto Password",
        max_length=255,
        required=False,
        widget=forms.PasswordInput(),
    )
    cryptoalgo = forms.ChoiceField(
        label="Crypto Algorithm",
        choices=[("AES", "AES"), ("DES", "DES")],
        required=False,
    )

    def clean(self):
        cleaned = super().clean()
        authlevel = cleaned.get("authlevel")

        if authlevel in ("authNoPriv", "authPriv"):
            if not cleaned.get("authpass"):
                self.add_error("authpass", "Auth password is required for this auth level.")
            if not cleaned.get("authalgo"):
                self.add_error("authalgo", "Auth algorithm is required for this auth level.")

        if authlevel == "authPriv":
            if not cleaned.get("cryptopass"):
                self.add_error("cryptopass", "Crypto password is required for authPriv.")
            if not cleaned.get("cryptoalgo"):
                self.add_error("cryptoalgo", "Crypto algorithm is required for authPriv.")

        return cleaned


# Backwards-compatible alias — remove once all references are updated.
AddToLIbreSNMPV3 = AddToLibreSNMPV3


class DeviceStatusFilterForm(NetBoxModelFilterSetForm):
    """Filter form for Device Status view - shows NetBox devices and their LibreNMS status."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Remove the saved filter field if it exists
        if "filter_id" in self.fields:
            del self.fields["filter_id"]

    site = DynamicModelMultipleChoiceField(queryset=Site.objects.all(), required=False)
    location = DynamicModelMultipleChoiceField(queryset=Location.objects.all(), required=False)
    rack = DynamicModelMultipleChoiceField(queryset=Rack.objects.all(), required=False)
    device_type = DynamicModelMultipleChoiceField(queryset=DeviceType.objects.all(), required=False)
    role = DynamicModelMultipleChoiceField(queryset=DeviceRole.objects.all(), required=False)

    model = Device


_USE_INSTALLATION_DEFAULT_SERVER = object()


class LibreNMSImportFilterForm(forms.Form):
    """
    Filter the LibreNMS devices available for import.

    Uses a simple Django form instead of NetBox model forms.
    """

    # LibreNMS filters
    librenms_location = forms.ChoiceField(
        required=False,
        label="LibreNMS Location",
        choices=[("", "All Locations")],  # Default, will be populated in __init__
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    librenms_type = forms.ChoiceField(
        required=False,
        label="LibreNMS Type",
        choices=[
            ("", "All Types"),
            ("network", "Network"),
            ("server", "Server"),
            ("storage", "Storage"),
            ("wireless", "Wireless"),
            ("firewall", "Firewall"),
            ("power", "Power"),
            ("appliance", "Appliance"),
            ("printer", "Printer"),
            ("loadbalancer", "Load Balancer"),
            ("other", "Other"),
        ],
    )
    librenms_os = forms.CharField(
        required=False,
        label="Operating System",
        widget=forms.TextInput(attrs={"placeholder": "e.g., ios, linux, junos"}),
    )
    librenms_hostname = forms.CharField(
        required=False,
        label="LibreNMS Hostname",
        widget=forms.TextInput(attrs={"placeholder": "Partial hostname match"}),
        help_text="IP address or FQDN used to add device to LibreNMS",
    )
    librenms_sysname = forms.CharField(
        required=False,
        label="LibreNMS System Name",
        widget=forms.TextInput(attrs={"placeholder": "Exact or partial sysName match"}),
        help_text="SNMP sysName. (exact match only; combine with another filter for partial matching)",
    )
    librenms_hardware = forms.CharField(
        required=False,
        label="Hardware",
        widget=forms.TextInput(attrs={"placeholder": "e.g., C9300-48P, ASR-920"}),
        help_text="LibreNMS hardware model (partial match)",
    )
    show_disabled = forms.BooleanField(
        required=False,
        initial=False,
        label="Include Disabled Devices",
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )
    enable_vc_detection = forms.BooleanField(
        required=False,
        initial=False,
        label="Include Virtual Chassis Detection",
        help_text="Run additional stack checks during the search. Will increase processing time.",
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )
    clear_cache = forms.BooleanField(
        required=False,
        initial=False,
        label="Clear cache before search",
        help_text="Discard the cache and pull fresh data from both LibreNMS and NetBox.",
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )
    exclude_existing = forms.BooleanField(
        required=False,
        initial=False,
        label="Exclude Existing Devices",
        help_text="Hide devices that already exist in NetBox",
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )
    use_background_job = forms.BooleanField(
        required=False,
        initial=True,
        label="Run as background job",
        help_text="Recommended: Jobs are logged and can be cancelled.",
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )

    def __init__(self, *args, librenms_api=_USE_INSTALLATION_DEFAULT_SERVER, **kwargs):
        """Initialize the form and populate dynamic choices."""
        self._librenms_api = librenms_api
        # For bound forms, ensure use_background_job defaults to 'on' if not present
        # This handles the case where checkbox is checked by default but not in GET params
        # Only apply this default when no filters are applied (initial page load)
        if args and isinstance(args[0], (dict, QueryDict)):
            # Form is being bound with data (GET/POST dict or QueryDict)
            data = args[0].copy() if hasattr(args[0], "copy") else dict(args[0])
            # If use_background_job is not in the data, add it with default 'on'
            # This makes the checkbox checked by default even on first submission
            # Only do this if no filter fields are set (initial page load scenario)
            filter_fields = [
                "librenms_location",
                "librenms_type",
                "librenms_os",
                "librenms_hostname",
                "librenms_sysname",
                "librenms_hardware",
            ]
            has_filters = any(data.get(field) for field in filter_fields)
            has_non_navigation_data = any(field != "server_key" for field in data)

            # Apply default only on initial load (no filters, no job_id, no real submission)
            if (
                "use_background_job" not in data
                and not data.get("job_id")
                and not has_filters
                and not has_non_navigation_data
            ):
                data["use_background_job"] = "on"
            args = (data,) + args[1:]

        super().__init__(*args, **kwargs)
        # Populate LibreNMS location choices dynamically
        self._populate_librenms_locations()

    def clean(self):
        cleaned_data = super().clean()

        # Only enforce filter requirement when the user explicitly submits the form
        if self.data.get("apply_filters"):
            filter_fields = (
                "librenms_location",
                "librenms_type",
                "librenms_os",
                "librenms_hostname",
                "librenms_sysname",
                "librenms_hardware",
            )

            if not any(cleaned_data.get(field) for field in filter_fields):
                raise forms.ValidationError("Please select at least one LibreNMS filter before applying the search.")

        return cleaned_data

    def _populate_librenms_locations(self):
        """Fetch and populate LibreNMS locations in the dropdown."""
        from django.core.cache import cache

        from netbox_librenms_plugin.import_utils.cache import get_location_choices_cache_key
        from netbox_librenms_plugin.librenms_api import LibreNMSAPI

        try:
            api = self._librenms_api
            if api is None:
                return
            if api is not _USE_INSTALLATION_DEFAULT_SERVER:
                _server_key = api.server_key
            else:
                # Determine server_key cheaply from settings to check cache before instantiating the API
                try:
                    from netbox_librenms_plugin.models import LibreNMSSettings

                    _settings = LibreNMSSettings.objects.first()
                    selected_server = (_settings.selected_server if _settings else None) or "default"
                    available_servers = LibreNMSAPI.get_available_servers()
                    _server_key = (
                        selected_server
                        if selected_server in available_servers
                        else next(iter(available_servers), "default")
                    )
                except Exception:
                    _server_key = "default"

            cache_key = get_location_choices_cache_key(_server_key)
            cached_choices = cache.get(cache_key)
            if cached_choices is not None:
                self.fields["librenms_location"].choices = cached_choices
                return

            # Cache miss — instantiate the API client and fetch
            api = LibreNMSAPI() if api is _USE_INSTALLATION_DEFAULT_SERVER else api
            # Recompute cache_key with the resolved server_key in case it differs from settings
            cache_key = get_location_choices_cache_key(api.server_key)
            # Second cache check: the resolved server_key may differ from the settings key
            cached_choices = cache.get(cache_key)
            if cached_choices is not None:
                self.fields["librenms_location"].choices = cached_choices
                return

            # Fetch locations from LibreNMS
            success, locations = api.get_locations()

            if success and locations:
                # Build choices list: (id, name)
                choices = [("", "All Locations")]
                for loc in locations:
                    loc_id = str(loc.get("id", ""))
                    loc_name = loc.get("location", f"Location {loc_id}")
                    choices.append((loc_id, loc_name))

                # Sort by name
                choices[1:] = sorted(choices[1:], key=lambda x: x[1])

                self.fields["librenms_location"].choices = choices

                # Cache using configured timeout (default 300s)
                cache.set(cache_key, choices, timeout=api.cache_timeout)
                logger.info(f"Loaded {len(choices) - 1} LibreNMS locations")
            else:
                logger.warning(f"Failed to load LibreNMS locations: {locations}")
        except Exception as e:
            logger.exception("Error loading LibreNMS locations: %s", e)
            # Keep default choices on error


class VirtualMachineStatusFilterForm(NetBoxModelFilterSetForm):
    """Form for filtering virtual machine status information in NetBox."""

    def __init__(self, *args, **kwargs):
        """Initialize the form and remove the filter_id field if it exists."""
        super().__init__(*args, **kwargs)
        # Remove the saved filter field if it exists
        if "filter_id" in self.fields:
            del self.fields["filter_id"]

    virtualmachine = DynamicModelMultipleChoiceField(queryset=VirtualMachine.objects.all(), required=False)
    site = DynamicModelMultipleChoiceField(queryset=Site.objects.all(), required=False)
    cluster = DynamicModelMultipleChoiceField(queryset=Cluster.objects.all(), required=False)

    model = VirtualMachine


class DeviceImportConfigForm(forms.Form):
    """
    Configure imports for LibreNMS devices with missing prerequisites.

    Allows user to manually map LibreNMS device data to NetBox objects.
    """

    device_id = forms.IntegerField(widget=forms.HiddenInput(), required=True)
    hostname = forms.CharField(disabled=True, required=False, label="Device Hostname")
    hardware = forms.CharField(disabled=True, required=False, label="Hardware")
    librenms_location = forms.CharField(disabled=True, required=False, label="LibreNMS Location")

    # Required mappings
    site = forms.ModelChoiceField(
        queryset=Site.objects.all(),
        required=True,
        label="NetBox Site",
        help_text="Select the NetBox site for this device",
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    device_type = forms.ModelChoiceField(
        queryset=DeviceType.objects.all(),
        required=True,
        label="Device Type",
        help_text="Select the NetBox device type",
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    device_role = forms.ModelChoiceField(
        queryset=DeviceRole.objects.all(),
        required=True,
        label="Device Role",
        help_text="Select the device role",
        widget=forms.Select(attrs={"class": "form-select"}),
    )

    # Optional mappings
    platform = forms.ModelChoiceField(
        queryset=None,
        required=False,
        label="Platform",
        help_text="Select platform (optional)",
        widget=forms.Select(attrs={"class": "form-select"}),
    )

    # Sync options
    sync_interfaces = forms.BooleanField(
        initial=True,
        required=False,
        label="Sync Interfaces",
        help_text="Automatically sync interfaces from LibreNMS after import",
    )
    sync_cables = forms.BooleanField(
        initial=True,
        required=False,
        label="Sync Cables",
        help_text="Automatically sync cable connections from LibreNMS after import",
    )

    def __init__(self, *args, **kwargs):
        """
        Initialize form with LibreNMS device data and validation results.

        Args:
            *args (tuple): Positional arguments for the parent form.
            **kwargs (dict): Keyword arguments for the parent form. Accepts these additional values:
                libre_device: LibreNMS device dictionary
                validation: Validation result dictionary
                suggested_site: Pre-selected site
                suggested_device_type: Pre-selected device type
                suggested_role: Pre-selected device role

        """
        # Extract custom kwargs
        libre_device = kwargs.pop("libre_device", {})
        validation = kwargs.pop("validation", {})
        suggested_site = kwargs.pop("suggested_site", None)
        suggested_device_type = kwargs.pop("suggested_device_type", None)
        suggested_role = kwargs.pop("suggested_role", None)

        super().__init__(*args, **kwargs)

        # Import Platform here to avoid circular imports
        from dcim.models import Platform

        self.fields["platform"].queryset = Platform.objects.all()

        # Set initial values from LibreNMS device
        if libre_device:
            self.fields["device_id"].initial = libre_device.get("device_id")
            self.fields["hostname"].initial = libre_device.get("hostname", "")
            self.fields["hardware"].initial = libre_device.get("hardware", "")
            self.fields["librenms_location"].initial = libre_device.get("location", "")

        # Set suggested values from validation
        if suggested_site:
            self.fields["site"].initial = suggested_site
        elif validation and validation.get("site", {}).get("site"):
            self.fields["site"].initial = validation["site"]["site"]

        if suggested_device_type:
            self.fields["device_type"].initial = suggested_device_type
        elif validation and validation.get("device_type", {}).get("device_type"):
            self.fields["device_type"].initial = validation["device_type"]["device_type"]

        if suggested_role:
            self.fields["device_role"].initial = suggested_role
        elif validation and validation.get("device_role", {}).get("role"):
            self.fields["device_role"].initial = validation["device_role"]["role"]

        if validation and validation.get("platform", {}).get("platform"):
            self.fields["platform"].initial = validation["platform"]["platform"]

        # Filter device types by suggestions if available
        if validation and validation.get("device_type", {}).get("suggestions"):
            suggestions = validation["device_type"]["suggestions"]
            if suggestions:
                # Annotate with suggested_order so suggested types sort first
                suggested_ids = [s["device_type"].id for s in suggestions]
                priority = Case(
                    *[When(id=pk, then=Value(i)) for i, pk in enumerate(suggested_ids)],
                    default=Value(len(suggested_ids)),
                    output_field=IntegerField(),
                )
                self.fields["device_type"].queryset = DeviceType.objects.annotate(suggested_order=priority).order_by(
                    "suggested_order", "manufacturer__name", "model"
                )
