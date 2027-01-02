from django.core.exceptions import ValidationError
from django.http import HttpResponse, HttpResponseBadRequest
from django.views import View
from netbox.views import generic
from utilities.views import register_model_view

from netbox_librenms_plugin.filters import (
    CarrierAutoInstallRuleFilterSet,
    DeviceTypeMappingFilterSet,
    InterfaceTypeMappingFilterSet,
    InventoryIgnoreRuleFilterSet,
    IPAddressMappingFilterSet,
    LocationMappingFilterSet,
    ModuleBayMappingFilterSet,
    ModuleTypeMappingFilterSet,
    NormalizationRuleFilterSet,
    PlatformMappingFilterSet,
    PortStackLagPatternFilterSet,
    SerialSensorTypePatternFilterSet,
    VCMemberNumberingRuleFilterSet,
)
from netbox_librenms_plugin.forms import (
    CarrierAutoInstallRuleFilterForm,
    CarrierAutoInstallRuleForm,
    CarrierAutoInstallRuleImportForm,
    DeviceTypeMappingFilterForm,
    DeviceTypeMappingForm,
    DeviceTypeMappingImportForm,
    InterfaceTypeMappingFilterForm,
    InterfaceTypeMappingForm,
    InterfaceTypeMappingImportForm,
    InventoryIgnoreRuleFilterForm,
    InventoryIgnoreRuleForm,
    InventoryIgnoreRuleImportForm,
    IPAddressMappingFilterForm,
    IPAddressMappingForm,
    IPAddressMappingImportForm,
    LocationMappingFilterForm,
    LocationMappingForm,
    LocationMappingImportForm,
    ModuleBayMappingFilterForm,
    ModuleBayMappingForm,
    ModuleBayMappingImportForm,
    ModuleTypeMappingFilterForm,
    ModuleTypeMappingForm,
    ModuleTypeMappingImportForm,
    NormalizationRuleFilterForm,
    NormalizationRuleForm,
    NormalizationRuleImportForm,
    PlatformMappingFilterForm,
    PlatformMappingForm,
    PlatformMappingImportForm,
    PortStackLagPatternFilterForm,
    PortStackLagPatternForm,
    PortStackLagPatternImportForm,
    SerialSensorTypePatternFilterForm,
    SerialSensorTypePatternForm,
    SerialSensorTypePatternImportForm,
    VCMemberNumberingRuleFilterForm,
    VCMemberNumberingRuleForm,
    VCMemberNumberingRuleImportForm,
)
from netbox_librenms_plugin.models import (
    CarrierAutoInstallRule,
    DeviceTypeMapping,
    InterfaceTypeMapping,
    InventoryIgnoreRule,
    IPAddressMapping,
    LocationMapping,
    ModuleBayMapping,
    ModuleTypeMapping,
    NormalizationRule,
    PlatformMapping,
    PortStackLagPattern,
    SerialSensorTypePattern,
    VCMemberNumberingRule,
)
from netbox_librenms_plugin.tables.mappings import (
    CarrierAutoInstallRuleTable,
    DeviceTypeMappingTable,
    InterfaceTypeMappingTable,
    InventoryIgnoreRuleTable,
    IPAddressMappingTable,
    LocationMappingTable,
    ModuleBayMappingTable,
    ModuleTypeMappingTable,
    NormalizationRuleTable,
    PlatformMappingTable,
    PortStackLagPatternTable,
    SerialSensorTypePatternTable,
    VCMemberNumberingRuleTable,
)
from netbox_librenms_plugin.views.mixins import (
    LibreNMSGenericPermissionMixin,
    LibreNMSGenericWritePermissionMixin,
    LibreNMSPermissionMixin,
    NetBoxObjectPermissionMixin,
)


class InterfaceTypeMappingListView(LibreNMSGenericPermissionMixin, generic.ObjectListView):
    """Provides a view for listing all `InterfaceTypeMapping` objects."""

    queryset = InterfaceTypeMapping.objects.select_related("platform")
    table = InterfaceTypeMappingTable
    filterset = InterfaceTypeMappingFilterSet
    filterset_form = InterfaceTypeMappingFilterForm
    template_name = "netbox_librenms_plugin/interfacetypemapping_list.html"


class InterfaceTypeMappingCreateView(LibreNMSGenericWritePermissionMixin, generic.ObjectEditView):
    """Provides a view for creating a new `InterfaceTypeMapping` object."""

    queryset = InterfaceTypeMapping.objects.all()
    form = InterfaceTypeMappingForm


class _RefuseCsvRegexColumnsMixin:
    """Refuse a CSV import that carries a column in ``verbatim_fields``: NetBox's CSV parser strips every cell."""

    verbatim_fields = ("name_pattern",)

    def create_and_update_objects(self, form, request):
        """Refuse the import before any row is written when a regex column arrives through CSV."""
        # NetBox sets _csv_headers (normalized, so "name_pattern.x" is "name_pattern") only for CSV input.
        headers = getattr(form, "_csv_headers", {})
        columns = [field for field in self.verbatim_fields if field in headers]
        if columns:
            raise ValidationError(
                "CSV import strips spaces at the start and end of each cell, and spaces are part of a regex, "
                f"so rules with a {', '.join(columns)} column must be imported as YAML or JSON."
            )
        return super().create_and_update_objects(form, request)


@register_model_view(InterfaceTypeMapping, "bulk_import", path="import", detail=False)
class InterfaceTypeMappingBulkImportView(
    _RefuseCsvRegexColumnsMixin, LibreNMSGenericWritePermissionMixin, generic.BulkImportView
):
    """
    Import `InterfaceTypeMapping` objects from CSV, JSON, or YAML.

    Supports three import methods: direct import, file upload, and data file.
    """

    queryset = InterfaceTypeMapping.objects.all()
    model_form = InterfaceTypeMappingImportForm


class InterfaceTypeMappingView(LibreNMSGenericPermissionMixin, generic.ObjectView):
    """Provides a view for displaying details of a specific `InterfaceTypeMapping` object."""

    queryset = InterfaceTypeMapping.objects.all()


class InterfaceTypeMappingEditView(LibreNMSGenericWritePermissionMixin, generic.ObjectEditView):
    """Provides a view for editing a specific `InterfaceTypeMapping` object."""

    queryset = InterfaceTypeMapping.objects.all()
    form = InterfaceTypeMappingForm


class InterfaceTypeMappingDeleteView(LibreNMSGenericWritePermissionMixin, generic.ObjectDeleteView):
    """Provides a view for deleting a specific `InterfaceTypeMapping` object."""

    queryset = InterfaceTypeMapping.objects.all()


class InterfaceTypeMappingBulkDeleteView(LibreNMSGenericWritePermissionMixin, generic.BulkDeleteView):
    """Provides a view for deleting multiple `InterfaceTypeMapping` objects."""

    queryset = InterfaceTypeMapping.objects.all()
    table = InterfaceTypeMappingTable


class InterfaceTypeMappingChangeLogView(LibreNMSGenericPermissionMixin, generic.ObjectChangeLogView):
    """Provides a view for displaying the change log of a specific `InterfaceTypeMapping` object."""

    queryset = InterfaceTypeMapping.objects.all()


# --- IPAddressMapping views ---


class IPAddressMappingListView(LibreNMSGenericPermissionMixin, generic.ObjectListView):
    """Provides a view for listing all IPAddressMapping objects."""

    queryset = IPAddressMapping.objects.select_related("vrf")
    table = IPAddressMappingTable
    filterset = IPAddressMappingFilterSet
    filterset_form = IPAddressMappingFilterForm
    template_name = "netbox_librenms_plugin/ipaddressmapping_list.html"


class IPAddressMappingCreateView(LibreNMSGenericWritePermissionMixin, generic.ObjectEditView):
    """Provides a view for creating a new IPAddressMapping object."""

    queryset = IPAddressMapping.objects.all()
    form = IPAddressMappingForm


@register_model_view(IPAddressMapping, "bulk_import", path="import", detail=False)
class IPAddressMappingBulkImportView(LibreNMSGenericWritePermissionMixin, generic.BulkImportView):
    """Provides a view for bulk importing IPAddressMapping objects."""

    queryset = IPAddressMapping.objects.all()
    model_form = IPAddressMappingImportForm


class IPAddressMappingView(LibreNMSGenericPermissionMixin, generic.ObjectView):
    """Provides a view for displaying details of a specific IPAddressMapping object."""

    queryset = IPAddressMapping.objects.select_related("vrf")


class IPAddressMappingEditView(LibreNMSGenericWritePermissionMixin, generic.ObjectEditView):
    """Provides a view for editing a specific IPAddressMapping object."""

    queryset = IPAddressMapping.objects.all()
    form = IPAddressMappingForm


class IPAddressMappingDeleteView(LibreNMSGenericWritePermissionMixin, generic.ObjectDeleteView):
    """Provides a view for deleting a specific IPAddressMapping object."""

    queryset = IPAddressMapping.objects.all()


class IPAddressMappingBulkDeleteView(LibreNMSGenericWritePermissionMixin, generic.BulkDeleteView):
    """Provides a view for deleting multiple IPAddressMapping objects."""

    queryset = IPAddressMapping.objects.all()
    table = IPAddressMappingTable


class IPAddressMappingChangeLogView(LibreNMSGenericPermissionMixin, generic.ObjectChangeLogView):
    """Provides a view for displaying the change log of a specific IPAddressMapping object."""

    queryset = IPAddressMapping.objects.all()


# --- DeviceTypeMapping views ---


class DeviceTypeMappingListView(LibreNMSGenericPermissionMixin, generic.ObjectListView):
    """Provides a view for listing all DeviceTypeMapping objects."""

    queryset = DeviceTypeMapping.objects.select_related("netbox_device_type")
    table = DeviceTypeMappingTable
    filterset = DeviceTypeMappingFilterSet
    filterset_form = DeviceTypeMappingFilterForm
    template_name = "netbox_librenms_plugin/devicetypemapping_list.html"


class DeviceTypeMappingCreateView(LibreNMSGenericWritePermissionMixin, generic.ObjectEditView):
    """Provides a view for creating a new DeviceTypeMapping object."""

    queryset = DeviceTypeMapping.objects.all()
    form = DeviceTypeMappingForm


@register_model_view(DeviceTypeMapping, "bulk_import", path="import", detail=False)
class DeviceTypeMappingBulkImportView(LibreNMSGenericWritePermissionMixin, generic.BulkImportView):
    """Provides a view for bulk importing DeviceTypeMapping objects."""

    queryset = DeviceTypeMapping.objects.all()
    model_form = DeviceTypeMappingImportForm


class DeviceTypeMappingView(LibreNMSGenericPermissionMixin, generic.ObjectView):
    """Provides a view for displaying details of a specific DeviceTypeMapping object."""

    queryset = DeviceTypeMapping.objects.all()


class DeviceTypeMappingEditView(LibreNMSGenericWritePermissionMixin, generic.ObjectEditView):
    """Provides a view for editing a specific DeviceTypeMapping object."""

    queryset = DeviceTypeMapping.objects.all()
    form = DeviceTypeMappingForm


class DeviceTypeMappingDeleteView(LibreNMSGenericWritePermissionMixin, generic.ObjectDeleteView):
    """Provides a view for deleting a specific DeviceTypeMapping object."""

    queryset = DeviceTypeMapping.objects.all()


class DeviceTypeMappingBulkDeleteView(LibreNMSGenericWritePermissionMixin, generic.BulkDeleteView):
    """Provides a view for deleting multiple DeviceTypeMapping objects."""

    queryset = DeviceTypeMapping.objects.all()
    table = DeviceTypeMappingTable


class DeviceTypeMappingChangeLogView(LibreNMSGenericPermissionMixin, generic.ObjectChangeLogView):
    """Provides a view for displaying the change log of a specific DeviceTypeMapping object."""

    queryset = DeviceTypeMapping.objects.all()


# --- ModuleTypeMapping views ---


class ModuleTypeMappingListView(LibreNMSGenericPermissionMixin, generic.ObjectListView):
    """Provides a view for listing all ModuleTypeMapping objects."""

    queryset = ModuleTypeMapping.objects.select_related("netbox_module_type")
    table = ModuleTypeMappingTable
    filterset = ModuleTypeMappingFilterSet
    filterset_form = ModuleTypeMappingFilterForm
    template_name = "netbox_librenms_plugin/moduletypemapping_list.html"


class ModuleTypeMappingCreateView(LibreNMSGenericWritePermissionMixin, generic.ObjectEditView):
    """Provides a view for creating a new ModuleTypeMapping object."""

    queryset = ModuleTypeMapping.objects.all()
    form = ModuleTypeMappingForm


@register_model_view(ModuleTypeMapping, "bulk_import", path="import", detail=False)
class ModuleTypeMappingBulkImportView(LibreNMSGenericWritePermissionMixin, generic.BulkImportView):
    """Provides a view for bulk importing ModuleTypeMapping objects."""

    queryset = ModuleTypeMapping.objects.all()
    model_form = ModuleTypeMappingImportForm


class ModuleTypeMappingView(LibreNMSGenericPermissionMixin, generic.ObjectView):
    """Provides a view for displaying details of a specific ModuleTypeMapping object."""

    queryset = ModuleTypeMapping.objects.all()


class ModuleTypeMappingEditView(LibreNMSGenericWritePermissionMixin, generic.ObjectEditView):
    """Provides a view for editing a specific ModuleTypeMapping object."""

    queryset = ModuleTypeMapping.objects.all()
    form = ModuleTypeMappingForm


class ModuleTypeMappingDeleteView(LibreNMSGenericWritePermissionMixin, generic.ObjectDeleteView):
    """Provides a view for deleting a specific ModuleTypeMapping object."""

    queryset = ModuleTypeMapping.objects.all()


class ModuleTypeMappingBulkDeleteView(LibreNMSGenericWritePermissionMixin, generic.BulkDeleteView):
    """Provides a view for deleting multiple ModuleTypeMapping objects."""

    queryset = ModuleTypeMapping.objects.all()
    table = ModuleTypeMappingTable


class ModuleTypeMappingChangeLogView(LibreNMSGenericPermissionMixin, generic.ObjectChangeLogView):
    """Provides a view for displaying the change log of a specific ModuleTypeMapping object."""

    queryset = ModuleTypeMapping.objects.all()


# --- ModuleBayMapping views ---


class ModuleBayMappingListView(LibreNMSGenericPermissionMixin, generic.ObjectListView):
    """Provides a view for listing all ModuleBayMapping objects."""

    queryset = ModuleBayMapping.objects.all()
    table = ModuleBayMappingTable
    filterset = ModuleBayMappingFilterSet
    filterset_form = ModuleBayMappingFilterForm
    template_name = "netbox_librenms_plugin/modulebaymapping_list.html"


class ModuleBayMappingCreateView(LibreNMSGenericWritePermissionMixin, generic.ObjectEditView):
    """Provides a view for creating a new ModuleBayMapping object."""

    queryset = ModuleBayMapping.objects.all()
    form = ModuleBayMappingForm


@register_model_view(ModuleBayMapping, "bulk_import", path="import", detail=False)
class ModuleBayMappingBulkImportView(LibreNMSGenericWritePermissionMixin, generic.BulkImportView):
    """Provides a view for bulk importing ModuleBayMapping objects."""

    queryset = ModuleBayMapping.objects.all()
    model_form = ModuleBayMappingImportForm


class ModuleBayMappingView(LibreNMSGenericPermissionMixin, generic.ObjectView):
    """Provides a view for displaying details of a specific ModuleBayMapping object."""

    queryset = ModuleBayMapping.objects.all()


class ModuleBayMappingEditView(LibreNMSGenericWritePermissionMixin, generic.ObjectEditView):
    """Provides a view for editing a specific ModuleBayMapping object."""

    queryset = ModuleBayMapping.objects.all()
    form = ModuleBayMappingForm


class ModuleBayMappingDeleteView(LibreNMSGenericWritePermissionMixin, generic.ObjectDeleteView):
    """Provides a view for deleting a specific ModuleBayMapping object."""

    queryset = ModuleBayMapping.objects.all()


class ModuleBayMappingBulkDeleteView(LibreNMSGenericWritePermissionMixin, generic.BulkDeleteView):
    """Provides a view for deleting multiple ModuleBayMapping objects."""

    queryset = ModuleBayMapping.objects.all()
    table = ModuleBayMappingTable


class ModuleBayMappingChangeLogView(LibreNMSGenericPermissionMixin, generic.ObjectChangeLogView):
    """Provides a view for displaying the change log of a specific ModuleBayMapping object."""

    queryset = ModuleBayMapping.objects.all()


# --- NormalizationRule views ---


class NormalizationRuleListView(LibreNMSGenericPermissionMixin, generic.ObjectListView):
    """Provides a view for listing all NormalizationRule objects."""

    queryset = NormalizationRule.objects.select_related("manufacturer")
    table = NormalizationRuleTable
    filterset = NormalizationRuleFilterSet
    filterset_form = NormalizationRuleFilterForm
    template_name = "netbox_librenms_plugin/normalizationrule_list.html"


class NormalizationRuleCreateView(LibreNMSGenericWritePermissionMixin, generic.ObjectEditView):
    """Provides a view for creating a new NormalizationRule object."""

    queryset = NormalizationRule.objects.all()
    form = NormalizationRuleForm


@register_model_view(NormalizationRule, "bulk_import", path="import", detail=False)
class NormalizationRuleBulkImportView(LibreNMSGenericWritePermissionMixin, generic.BulkImportView):
    """Provides a view for bulk importing NormalizationRule objects."""

    queryset = NormalizationRule.objects.all()
    model_form = NormalizationRuleImportForm


class NormalizationRuleView(LibreNMSGenericPermissionMixin, generic.ObjectView):
    """Provides a view for displaying details of a specific NormalizationRule object."""

    queryset = NormalizationRule.objects.all()


class NormalizationRuleEditView(LibreNMSGenericWritePermissionMixin, generic.ObjectEditView):
    """Provides a view for editing a specific NormalizationRule object."""

    queryset = NormalizationRule.objects.all()
    form = NormalizationRuleForm


class NormalizationRuleDeleteView(LibreNMSGenericWritePermissionMixin, generic.ObjectDeleteView):
    """Provides a view for deleting a specific NormalizationRule object."""

    queryset = NormalizationRule.objects.all()


class NormalizationRuleBulkDeleteView(LibreNMSGenericWritePermissionMixin, generic.BulkDeleteView):
    """Provides a view for deleting multiple NormalizationRule objects."""

    queryset = NormalizationRule.objects.all()
    table = NormalizationRuleTable


class NormalizationRuleChangeLogView(LibreNMSGenericPermissionMixin, generic.ObjectChangeLogView):
    """Provides a view for displaying the change log of a specific NormalizationRule object."""

    queryset = NormalizationRule.objects.all()


# --- InventoryIgnoreRule views ---


class InventoryIgnoreRuleListView(LibreNMSGenericPermissionMixin, generic.ObjectListView):
    """Provides a view for listing all InventoryIgnoreRule objects."""

    queryset = InventoryIgnoreRule.objects.all()
    table = InventoryIgnoreRuleTable
    filterset = InventoryIgnoreRuleFilterSet
    filterset_form = InventoryIgnoreRuleFilterForm
    template_name = "netbox_librenms_plugin/inventoryignorerule_list.html"


class InventoryIgnoreRuleCreateView(LibreNMSGenericWritePermissionMixin, generic.ObjectEditView):
    """Provides a view for creating a new InventoryIgnoreRule object."""

    queryset = InventoryIgnoreRule.objects.all()
    form = InventoryIgnoreRuleForm


@register_model_view(InventoryIgnoreRule, "bulk_import", path="import", detail=False)
class InventoryIgnoreRuleBulkImportView(
    _RefuseCsvRegexColumnsMixin, LibreNMSGenericWritePermissionMixin, generic.BulkImportView
):
    """Provides a view for bulk importing InventoryIgnoreRule objects."""

    queryset = InventoryIgnoreRule.objects.all()
    model_form = InventoryIgnoreRuleImportForm
    verbatim_fields = tuple(InventoryIgnoreRule.FILTER_SOURCES)


class InventoryIgnoreRuleView(LibreNMSGenericPermissionMixin, generic.ObjectView):
    """Provides a view for displaying details of a specific InventoryIgnoreRule object."""

    queryset = InventoryIgnoreRule.objects.all()


class InventoryIgnoreRuleEditView(LibreNMSGenericWritePermissionMixin, generic.ObjectEditView):
    """Provides a view for editing a specific InventoryIgnoreRule object."""

    queryset = InventoryIgnoreRule.objects.all()
    form = InventoryIgnoreRuleForm


class InventoryIgnoreRuleDeleteView(LibreNMSGenericWritePermissionMixin, generic.ObjectDeleteView):
    """Provides a view for deleting a specific InventoryIgnoreRule object."""

    queryset = InventoryIgnoreRule.objects.all()


class InventoryIgnoreRuleBulkDeleteView(LibreNMSGenericWritePermissionMixin, generic.BulkDeleteView):
    """Provides a view for deleting multiple InventoryIgnoreRule objects."""

    queryset = InventoryIgnoreRule.objects.all()
    table = InventoryIgnoreRuleTable


class InventoryIgnoreRuleChangeLogView(LibreNMSGenericPermissionMixin, generic.ObjectChangeLogView):
    """Provides a view for displaying the change log of a specific InventoryIgnoreRule object."""

    queryset = InventoryIgnoreRule.objects.all()


# --- BulkExportYAML views ---


class BulkExportYAMLView(LibreNMSPermissionMixin, NetBoxObjectPermissionMixin, View):
    """Base view that exports selected mapping objects as YAML."""

    queryset = None

    @property
    def required_object_permissions(self):
        return {"POST": [("view", self.queryset.model)]}

    def post(self, request):
        if error := self.require_object_permissions("POST"):
            return error
        pks = request.POST.getlist("pk")
        if not pks:
            return HttpResponseBadRequest("No objects selected.")
        try:
            int_pks = [int(pk) for pk in pks]
        except (ValueError, TypeError):
            return HttpResponseBadRequest("Invalid pk value.")
        objects = self.queryset.restrict(request.user, "view").filter(pk__in=int_pks).order_by("pk")
        if not objects:
            return HttpResponseBadRequest("No matching objects found.")
        yaml_parts = [obj.to_yaml() for obj in objects]
        content = "---\n".join(yaml_parts)
        response = HttpResponse(content, content_type="text/yaml; charset=utf-8")
        response["Content-Disposition"] = 'attachment; filename="export.yaml"'
        return response


class InterfaceTypeMappingBulkExportYAMLView(BulkExportYAMLView):
    queryset = InterfaceTypeMapping.objects.select_related("platform")


class IPAddressMappingBulkExportYAMLView(BulkExportYAMLView):
    queryset = IPAddressMapping.objects.select_related("vrf")


class DeviceTypeMappingBulkExportYAMLView(BulkExportYAMLView):
    queryset = DeviceTypeMapping.objects.select_related("netbox_device_type")


class ModuleTypeMappingBulkExportYAMLView(BulkExportYAMLView):
    queryset = ModuleTypeMapping.objects.select_related("netbox_module_type")


class ModuleBayMappingBulkExportYAMLView(BulkExportYAMLView):
    queryset = ModuleBayMapping.objects.all()


class NormalizationRuleBulkExportYAMLView(BulkExportYAMLView):
    queryset = NormalizationRule.objects.select_related("manufacturer")


class InventoryIgnoreRuleBulkExportYAMLView(BulkExportYAMLView):
    queryset = InventoryIgnoreRule.objects.all()


class PlatformMappingBulkExportYAMLView(BulkExportYAMLView):
    queryset = PlatformMapping.objects.select_related("netbox_platform")


class LocationMappingBulkExportYAMLView(BulkExportYAMLView):
    queryset = LocationMapping.objects.select_related("content_type").prefetch_related("netbox_object")


# --- PlatformMapping views ---


class PlatformMappingListView(LibreNMSGenericPermissionMixin, generic.ObjectListView):
    """Provides a view for listing all PlatformMapping objects."""

    queryset = PlatformMapping.objects.select_related("netbox_platform")
    table = PlatformMappingTable
    filterset = PlatformMappingFilterSet
    filterset_form = PlatformMappingFilterForm
    template_name = "netbox_librenms_plugin/platformmapping_list.html"


class PlatformMappingCreateView(LibreNMSGenericWritePermissionMixin, generic.ObjectEditView):
    """Provides a view for creating a new PlatformMapping object."""

    queryset = PlatformMapping.objects.all()
    form = PlatformMappingForm


@register_model_view(PlatformMapping, "bulk_import", path="import", detail=False)
class PlatformMappingBulkImportView(LibreNMSGenericWritePermissionMixin, generic.BulkImportView):
    """Provides a view for bulk importing PlatformMapping objects."""

    queryset = PlatformMapping.objects.all()
    model_form = PlatformMappingImportForm


class PlatformMappingView(LibreNMSGenericPermissionMixin, generic.ObjectView):
    """Provides a view for displaying details of a specific PlatformMapping object."""

    queryset = PlatformMapping.objects.all()


class PlatformMappingEditView(LibreNMSGenericWritePermissionMixin, generic.ObjectEditView):
    """Provides a view for editing a specific PlatformMapping object."""

    queryset = PlatformMapping.objects.all()
    form = PlatformMappingForm


class PlatformMappingDeleteView(LibreNMSGenericWritePermissionMixin, generic.ObjectDeleteView):
    """Provides a view for deleting a specific PlatformMapping object."""

    queryset = PlatformMapping.objects.all()


class PlatformMappingBulkDeleteView(LibreNMSGenericWritePermissionMixin, generic.BulkDeleteView):
    """Provides a view for deleting multiple PlatformMapping objects."""

    queryset = PlatformMapping.objects.all()
    table = PlatformMappingTable


class PlatformMappingChangeLogView(LibreNMSGenericPermissionMixin, generic.ObjectChangeLogView):
    """Provides a view for displaying the change log of a specific PlatformMapping object."""

    queryset = PlatformMapping.objects.all()


# --- LocationMapping views ---


class LocationMappingListView(LibreNMSGenericPermissionMixin, generic.ObjectListView):
    """Provides a view for listing all LocationMapping objects."""

    queryset = LocationMapping.objects.select_related("content_type").prefetch_related("netbox_object")
    table = LocationMappingTable
    filterset = LocationMappingFilterSet
    filterset_form = LocationMappingFilterForm
    template_name = "netbox_librenms_plugin/locationmapping_list.html"


class LocationMappingCreateView(LibreNMSGenericWritePermissionMixin, generic.ObjectEditView):
    """Provides a view for creating a new LocationMapping object."""

    queryset = LocationMapping.objects.all()
    form = LocationMappingForm
    template_name = "netbox_librenms_plugin/locationmapping_edit.html"


@register_model_view(LocationMapping, "bulk_import", path="import", detail=False)
class LocationMappingBulkImportView(LibreNMSGenericWritePermissionMixin, generic.BulkImportView):
    """Provides a view for bulk importing LocationMapping objects."""

    queryset = LocationMapping.objects.all()
    model_form = LocationMappingImportForm


class LocationMappingView(LibreNMSGenericPermissionMixin, generic.ObjectView):
    """Provides a view for displaying details of a specific LocationMapping object."""

    queryset = LocationMapping.objects.all()


class LocationMappingEditView(LibreNMSGenericWritePermissionMixin, generic.ObjectEditView):
    """Provides a view for editing a specific LocationMapping object."""

    queryset = LocationMapping.objects.all()
    form = LocationMappingForm
    template_name = "netbox_librenms_plugin/locationmapping_edit.html"


class LocationMappingDeleteView(LibreNMSGenericWritePermissionMixin, generic.ObjectDeleteView):
    """Provides a view for deleting a specific LocationMapping object."""

    queryset = LocationMapping.objects.all()


class LocationMappingBulkDeleteView(LibreNMSGenericWritePermissionMixin, generic.BulkDeleteView):
    """Provides a view for deleting multiple LocationMapping objects."""

    queryset = LocationMapping.objects.all()
    table = LocationMappingTable


class LocationMappingChangeLogView(LibreNMSGenericPermissionMixin, generic.ObjectChangeLogView):
    """Provides a view for displaying the change log of a specific LocationMapping object."""

    queryset = LocationMapping.objects.all()


# --- CarrierAutoInstallRule views ---


class CarrierAutoInstallRuleListView(LibreNMSGenericPermissionMixin, generic.ObjectListView):
    """Provides a view for listing all CarrierAutoInstallRule objects."""

    queryset = CarrierAutoInstallRule.objects.select_related("manufacturer", "carrier_module_type")
    table = CarrierAutoInstallRuleTable
    filterset = CarrierAutoInstallRuleFilterSet
    filterset_form = CarrierAutoInstallRuleFilterForm
    template_name = "netbox_librenms_plugin/carrierautoinstallrule_list.html"


class CarrierAutoInstallRuleCreateView(LibreNMSGenericWritePermissionMixin, generic.ObjectEditView):
    """Provides a view for creating a new CarrierAutoInstallRule object."""

    queryset = CarrierAutoInstallRule.objects.all()
    form = CarrierAutoInstallRuleForm


@register_model_view(CarrierAutoInstallRule, "bulk_import", path="import", detail=False)
class CarrierAutoInstallRuleBulkImportView(LibreNMSGenericWritePermissionMixin, generic.BulkImportView):
    """Provides a view for bulk importing CarrierAutoInstallRule objects."""

    queryset = CarrierAutoInstallRule.objects.all()
    model_form = CarrierAutoInstallRuleImportForm


class CarrierAutoInstallRuleView(LibreNMSGenericPermissionMixin, generic.ObjectView):
    """Provides a view for displaying details of a specific CarrierAutoInstallRule object."""

    queryset = CarrierAutoInstallRule.objects.select_related("manufacturer", "carrier_module_type")


class CarrierAutoInstallRuleEditView(LibreNMSGenericWritePermissionMixin, generic.ObjectEditView):
    """Provides a view for editing a specific CarrierAutoInstallRule object."""

    queryset = CarrierAutoInstallRule.objects.all()
    form = CarrierAutoInstallRuleForm


class CarrierAutoInstallRuleDeleteView(LibreNMSGenericWritePermissionMixin, generic.ObjectDeleteView):
    """Provides a view for deleting a specific CarrierAutoInstallRule object."""

    queryset = CarrierAutoInstallRule.objects.all()


class CarrierAutoInstallRuleBulkDeleteView(LibreNMSGenericWritePermissionMixin, generic.BulkDeleteView):
    """Provides a view for deleting multiple CarrierAutoInstallRule objects."""

    queryset = CarrierAutoInstallRule.objects.all()
    table = CarrierAutoInstallRuleTable


class CarrierAutoInstallRuleChangeLogView(LibreNMSGenericPermissionMixin, generic.ObjectChangeLogView):
    """Provides a view for displaying the change log of a specific CarrierAutoInstallRule object."""

    queryset = CarrierAutoInstallRule.objects.all()


class CarrierAutoInstallRuleBulkExportYAMLView(BulkExportYAMLView):
    queryset = CarrierAutoInstallRule.objects.select_related("manufacturer", "carrier_module_type")


# --- VCMemberNumberingRule views ---


class VCMemberNumberingRuleListView(LibreNMSGenericPermissionMixin, generic.ObjectListView):
    """Provides a view for listing all VCMemberNumberingRule objects."""

    queryset = VCMemberNumberingRule.objects.select_related("manufacturer")
    table = VCMemberNumberingRuleTable
    filterset = VCMemberNumberingRuleFilterSet
    filterset_form = VCMemberNumberingRuleFilterForm
    template_name = "netbox_librenms_plugin/vcmembernumberingrule_list.html"


class VCMemberNumberingRuleCreateView(LibreNMSGenericWritePermissionMixin, generic.ObjectEditView):
    """Provides a view for creating a new VCMemberNumberingRule object."""

    queryset = VCMemberNumberingRule.objects.all()
    form = VCMemberNumberingRuleForm


@register_model_view(VCMemberNumberingRule, "bulk_import", path="import", detail=False)
class VCMemberNumberingRuleBulkImportView(
    _RefuseCsvRegexColumnsMixin, LibreNMSGenericWritePermissionMixin, generic.BulkImportView
):
    """Provides a view for bulk importing VCMemberNumberingRule objects."""

    queryset = VCMemberNumberingRule.objects.all()
    model_form = VCMemberNumberingRuleImportForm
    verbatim_fields = ("device_type_pattern",)


class VCMemberNumberingRuleView(LibreNMSGenericPermissionMixin, generic.ObjectView):
    """Provides a view for displaying details of a specific VCMemberNumberingRule object."""

    queryset = VCMemberNumberingRule.objects.select_related("manufacturer")


class VCMemberNumberingRuleEditView(LibreNMSGenericWritePermissionMixin, generic.ObjectEditView):
    """Provides a view for editing a specific VCMemberNumberingRule object."""

    queryset = VCMemberNumberingRule.objects.all()
    form = VCMemberNumberingRuleForm


class VCMemberNumberingRuleDeleteView(LibreNMSGenericWritePermissionMixin, generic.ObjectDeleteView):
    """Provides a view for deleting a specific VCMemberNumberingRule object."""

    queryset = VCMemberNumberingRule.objects.all()


class VCMemberNumberingRuleBulkDeleteView(LibreNMSGenericWritePermissionMixin, generic.BulkDeleteView):
    """Provides a view for deleting multiple VCMemberNumberingRule objects."""

    queryset = VCMemberNumberingRule.objects.all()
    table = VCMemberNumberingRuleTable


class VCMemberNumberingRuleChangeLogView(LibreNMSGenericPermissionMixin, generic.ObjectChangeLogView):
    """Provides a view for displaying the change log of a specific VCMemberNumberingRule object."""

    queryset = VCMemberNumberingRule.objects.all()


class VCMemberNumberingRuleBulkExportYAMLView(BulkExportYAMLView):
    queryset = VCMemberNumberingRule.objects.select_related("manufacturer")


# --- PortStackLagPattern views ---


class PortStackLagPatternListView(LibreNMSGenericPermissionMixin, generic.ObjectListView):
    """Provides a view for listing all PortStackLagPattern objects."""

    queryset = PortStackLagPattern.objects.all()
    table = PortStackLagPatternTable
    filterset = PortStackLagPatternFilterSet
    filterset_form = PortStackLagPatternFilterForm
    template_name = "netbox_librenms_plugin/portstacklagpattern_list.html"


class PortStackLagPatternCreateView(LibreNMSGenericWritePermissionMixin, generic.ObjectEditView):
    """Provides a view for creating a new PortStackLagPattern object."""

    queryset = PortStackLagPattern.objects.all()
    form = PortStackLagPatternForm


@register_model_view(PortStackLagPattern, "bulk_import", path="import", detail=False)
class PortStackLagPatternBulkImportView(LibreNMSGenericWritePermissionMixin, generic.BulkImportView):
    """Provides a view for bulk importing PortStackLagPattern objects from CSV/JSON/YAML."""

    queryset = PortStackLagPattern.objects.all()
    model_form = PortStackLagPatternImportForm


class PortStackLagPatternView(LibreNMSGenericPermissionMixin, generic.ObjectView):
    """Provides a view for displaying a PortStackLagPattern object."""

    queryset = PortStackLagPattern.objects.all()


class PortStackLagPatternEditView(LibreNMSGenericWritePermissionMixin, generic.ObjectEditView):
    """Provides a view for editing a PortStackLagPattern object."""

    queryset = PortStackLagPattern.objects.all()
    form = PortStackLagPatternForm


class PortStackLagPatternDeleteView(LibreNMSGenericWritePermissionMixin, generic.ObjectDeleteView):
    """Provides a view for deleting a PortStackLagPattern object."""

    queryset = PortStackLagPattern.objects.all()


class PortStackLagPatternBulkDeleteView(LibreNMSGenericWritePermissionMixin, generic.BulkDeleteView):
    """Provides a view for bulk deleting PortStackLagPattern objects."""

    queryset = PortStackLagPattern.objects.all()
    table = PortStackLagPatternTable


class PortStackLagPatternChangeLogView(LibreNMSGenericPermissionMixin, generic.ObjectChangeLogView):
    """Provides a view for displaying the changelog of a PortStackLagPattern object."""

    queryset = PortStackLagPattern.objects.all()


class PortStackLagPatternBulkExportYAMLView(BulkExportYAMLView):
    queryset = PortStackLagPattern.objects.all()


class SerialSensorTypePatternListView(LibreNMSGenericPermissionMixin, generic.ObjectListView):
    """Provides a view for listing all SerialSensorTypePattern objects."""

    queryset = SerialSensorTypePattern.objects.all()
    table = SerialSensorTypePatternTable
    filterset = SerialSensorTypePatternFilterSet
    filterset_form = SerialSensorTypePatternFilterForm
    template_name = "netbox_librenms_plugin/serialsensortypepattern_list.html"


class SerialSensorTypePatternCreateView(LibreNMSGenericWritePermissionMixin, generic.ObjectEditView):
    """Provides a view for creating a new SerialSensorTypePattern object."""

    queryset = SerialSensorTypePattern.objects.all()
    form = SerialSensorTypePatternForm


@register_model_view(SerialSensorTypePattern, "bulk_import", path="import", detail=False)
class SerialSensorTypePatternBulkImportView(LibreNMSGenericWritePermissionMixin, generic.BulkImportView):
    """Provides a view for bulk importing SerialSensorTypePattern objects from CSV/JSON/YAML."""

    queryset = SerialSensorTypePattern.objects.all()
    model_form = SerialSensorTypePatternImportForm


class SerialSensorTypePatternView(LibreNMSGenericPermissionMixin, generic.ObjectView):
    """Provides a view for displaying a SerialSensorTypePattern object."""

    queryset = SerialSensorTypePattern.objects.all()


class SerialSensorTypePatternEditView(LibreNMSGenericWritePermissionMixin, generic.ObjectEditView):
    """Provides a view for editing a SerialSensorTypePattern object."""

    queryset = SerialSensorTypePattern.objects.all()
    form = SerialSensorTypePatternForm


class SerialSensorTypePatternDeleteView(LibreNMSGenericWritePermissionMixin, generic.ObjectDeleteView):
    """Provides a view for deleting a SerialSensorTypePattern object."""

    queryset = SerialSensorTypePattern.objects.all()


class SerialSensorTypePatternBulkDeleteView(LibreNMSGenericWritePermissionMixin, generic.BulkDeleteView):
    """Provides a view for bulk deleting SerialSensorTypePattern objects."""

    queryset = SerialSensorTypePattern.objects.all()
    table = SerialSensorTypePatternTable


class SerialSensorTypePatternChangeLogView(LibreNMSGenericPermissionMixin, generic.ObjectChangeLogView):
    """Provides a view for displaying the changelog of a SerialSensorTypePattern object."""

    queryset = SerialSensorTypePattern.objects.all()


class SerialSensorTypePatternBulkExportYAMLView(BulkExportYAMLView):
    queryset = SerialSensorTypePattern.objects.all()
