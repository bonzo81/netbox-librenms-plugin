import re
from urllib.parse import urlencode, urlparse

import django_tables2 as tables
from django.urls import reverse
from django.utils.html import format_html, mark_safe
from netbox.tables.columns import ToggleColumn

from netbox_librenms_plugin.module_grants import (
    ACTION_INSTALL_BRANCH,
    ACTION_INSTALL_MODULE,
    ACTION_INSTALL_SELECTED_ROW,
    ACTION_MARK_BUILT_IN,
    ACTION_MISMATCH_PREVIEW,
    ACTION_MOVE_MODULE,
    ACTION_UPDATE_INTERFACE,
    ACTION_UPDATE_SERIAL,
    ACTION_VERIFY_MODULE,
    RENDER_ATTRIBUTED,
    RENDER_PINNED,
    Placement,
    installed_module_target,
    sign_module_grant,
    signed_device_id,
)
from netbox_librenms_plugin.serial_identity import page_text
from netbox_librenms_plugin.utils import (
    SYNC_TABLE_HEADER_ATTRS,
    coerce_positive_int,
    note_icon,
    oob_badge_html,
    paginate_sync_table,
    render_vc_member_options,
)

# Child-row marker; the no-break space keeps the glyph on the first line when the cell wraps.
TREE_PREFIX = "└─\u00a0"

# Only an install keeps its visible label; carrier installs differ from each other only by that label.
LABELLED_MODULE_ACTIONS = frozenset({"install", "install-carrier"})

# The Module Bay cell of a row that depends on a bay outside the view scope.
BAY_WITHHELD_TEXT = "Not shown: outside your view permission"
UNATTRIBUTED_ROW_REASON = (
    "The plugin cannot tell which stack member reported this part, so it offers no write action. "
    "Select the member to show its actions."
)
# The member check signs the row's index, so it cannot run while LibreNMS reports an index twice.
UNATTRIBUTED_ROW_INDEX_AMBIGUOUS = (
    "The plugin cannot tell which stack member reported this part, so it offers no write action. "
    "LibreNMS reports one index for more than one row, so no member check runs. "
    "Refresh Modules when LibreNMS reports each index once."
)
# The data-action of each control that writes the row's modules or interfaces, or an inventory rule for the row.
MODULE_WRITE_ACTIONS = frozenset(
    {
        "install",
        "install-branch",
        "install-carrier",
        "update-serial",
        "update-interface",
        "review-interface-types",
        "replace",
        "move",
        "mark-built-in",
    }
)
# The controls that write a bay template, a bay mapping or a carrier rule from the page device's bays or types.
PAGE_DEVICE_WRITE_ACTIONS = frozenset(
    {"add-bay-mapping", "map-existing-bay", "add-carrier-rule", "fix-model", "fix-device-type"}
)
# The controls that only a row below a bay outside the view scope withholds: rules and types keyed by LibreNMS
# text, and the read-only VC report.
UNGATED_ACTIONS = frozenset({"add-type-mapping", "add-module-type", "report-vc-issue"})
# The one rule of the controls that a row flag withholds.
ROW_FLAG_WITHHELD_ACTIONS = {
    # The row can belong to any member, so no control may write it onto the page device.
    "member_unattributed": MODULE_WRITE_ACTIONS | PAGE_DEVICE_WRITE_ACTIONS,
    # Nothing links the optic to an entity or the occupant, so no control may write a module for it.
    "unlinked_optic": MODULE_WRITE_ACTIONS,
    # The interface writers, the comparison dialog and the VC report read the installed module in the view scope.
    "module_outside_view": frozenset({"update-interface", "review-interface-types", "replace", "report-vc-issue"}),
    # The row depends on a bay that the user may not view, so it names nothing of that bay and offers no control.
    "bay_withheld": MODULE_WRITE_ACTIONS | PAGE_DEVICE_WRITE_ACTIONS | UNGATED_ACTIONS,
}


def withheld_actions(record) -> frozenset:
    """Return the data-action of each control that the row flags of *record* withhold."""
    return frozenset().union(*(actions for flag, actions in ROW_FLAG_WITHHELD_ACTIONS.items() if record.get(flag)))


def module_action_control(tag, action, css, attrs, title, icon, label):
    """Render one actions-column control; a secondary action is icon-only and named by aria-label."""
    if action in LABELLED_MODULE_ACTIONS:
        return format_html(
            '<{} class="btn btn-sm {}" data-action="{}"{} title="{}"><i class="mdi {}" aria-hidden="true"></i> {}</{}>',
            tag,
            css,
            action,
            attrs,
            title,
            icon,
            label,
            tag,
        )
    return format_html(
        '<{} class="btn btn-sm {}" data-action="{}"{} title="{}" aria-label="{}">'
        '<i class="mdi {}" aria-hidden="true"></i></{}>',
        tag,
        css,
        action,
        attrs,
        title,
        label,
        icon,
        tag,
    )


class LibreNMSModuleTable(tables.Table):
    """Table for displaying LibreNMS inventory items mapped to NetBox modules."""

    selection = ToggleColumn(
        orderable=False,
        visible=True,
        accessor="ent_physical_index",
        attrs={"td": {"data-col": "selection"}, "input": {"name": "select"}},
    )
    name = tables.Column(
        verbose_name="Name",
        empty_values=(),
        attrs={
            "td": {"data-col": "name"},
            "th": {
                **SYNC_TABLE_HEADER_ATTRS,
                "title": "Name from ENTITY-MIB (entPhysicalName). May differ from interface names in ifDescr/ifName.",
            },
        },
    )
    model = tables.Column(verbose_name="Model", empty_values=(), attrs={"td": {"data-col": "model"}})
    serial = tables.Column(verbose_name="Serial", empty_values=(), attrs={"td": {"data-col": "serial"}})
    description = tables.Column(verbose_name="Description", empty_values=(), attrs={"td": {"data-col": "description"}})
    item_class = tables.Column(verbose_name="Class", empty_values=(), attrs={"td": {"data-col": "item_class"}})
    module_bay = tables.Column(verbose_name="Module Bay", empty_values=(), attrs={"td": {"data-col": "module_bay"}})
    module_type = tables.Column(verbose_name="Module Type", empty_values=(), attrs={"td": {"data-col": "module_type"}})
    status = tables.Column(verbose_name="Status", empty_values=(), attrs={"td": {"data-col": "status"}})
    actions = tables.Column(
        verbose_name="Actions", orderable=False, empty_values=(), attrs={"td": {"data-col": "actions"}}
    )

    class Meta:
        attrs = {"class": "table table-hover object-list", "id": "librenms-module-table", "th": SYNC_TABLE_HEADER_ATTRS}
        row_attrs = {
            "data-ent-index": lambda record: record.get("ent_physical_index", ""),
            "data-status": lambda record: record.get("status", ""),
            "data-depth": lambda record: str(record.get("depth", 0)),
            "data-item-class": lambda record: record.get("item_class", ""),
        }

    def __init__(
        self,
        *args,
        device=None,
        server_key="",
        has_write_permission=False,
        can_install_module=False,
        can_change_interface=False,
        can_review_interface_types=False,
        can_open_comparison=False,
        can_replace_module=False,
        can_move_module=False,
        can_update_module_serial=False,
        can_add_module_bay_template=False,
        can_add_module_type=False,
        can_add_carrier_rule=False,
        can_add_module_bay_mapping=False,
        can_map_existing_bay=False,
        can_add_module_type_mapping=False,
        can_change_device_type=False,
        can_add_inventory_rule=False,
        can_change_inventory_rule=False,
        **kwargs,
    ):
        """Initialize table with optional device context."""
        self.device = device
        self.csrf_token = ""
        self.server_key = server_key
        self.inventory_snapshot_digest = ""
        self.policy_fingerprint = ""
        self.render_mode = RENDER_ATTRIBUTED
        self.has_write_permission = has_write_permission
        self.can_install_module = can_install_module
        self.can_change_interface = can_change_interface
        self.can_review_interface_types = can_review_interface_types
        # Each action flag holds every object permission that the action's writer requires.
        self.can_open_comparison = can_open_comparison
        self.can_replace_module = can_replace_module
        self.can_move_module = can_move_module
        self.can_update_module_serial = can_update_module_serial
        self.can_add_module_bay_template = can_add_module_bay_template
        self.can_add_module_type = can_add_module_type
        self.can_add_carrier_rule = can_add_carrier_rule
        self.can_add_module_bay_mapping = can_add_module_bay_mapping
        self.can_map_existing_bay = can_map_existing_bay
        self.can_add_module_type_mapping = can_add_module_type_mapping
        self.can_change_device_type = can_change_device_type
        self.can_add_inventory_rule = can_add_inventory_rule
        self.can_change_inventory_rule = can_change_inventory_rule
        super().__init__(*args, **kwargs)
        # Batch-load the installed modules (with module_type + interface templates) referenced by
        # the rows, so render_actions' VC "Report VC issue" diagnostic doesn't run a per-row
        # Module.objects.get() + interfacetemplates.all() — an N+1 over the whole module table.
        # Only VC devices reach that branch, so skip the query otherwise.
        self._installed_modules_by_id = {}
        if isinstance(getattr(self.device, "virtual_chassis_id", None), int):
            data_rows = args[0] if args else kwargs.get("data") or []
            installed_ids = {
                row["installed_module_id"]
                for row in data_rows
                if isinstance(row, dict) and row.get("installed_module_id")
            }
            if installed_ids:
                from dcim.models import Module
                from django.db import DatabaseError

                try:
                    self._installed_modules_by_id = {
                        m.pk: m
                        for m in Module.objects.select_related(
                            "module_type",
                            "module_type__manufacturer",
                            "module_bay",
                            "device",
                            "device__device_type",
                            "device__virtual_chassis",
                        )
                        .prefetch_related("module_type__interfacetemplates")
                        .filter(pk__in=installed_ids)
                    }
                except (DatabaseError, RuntimeError):
                    # RuntimeError: pytest "Database access not allowed" in unit-test contexts
                    # whose self.device is a MagicMock with a real-looking virtual_chassis_id.
                    self._installed_modules_by_id = {}
        if not (has_write_permission and can_install_module) and hasattr(self, "columns"):
            self.columns["selection"].column.visible = False
        self.tab = "modules"
        self.htmx_url = None
        self.prefix = "modules_"

    @property
    def selection_allowed(self) -> bool:
        """Return whether the viewer may select rows for a selected install."""
        return bool(self.has_write_permission and self.can_install_module)

    @property
    def grants_enabled(self) -> bool:
        """Return whether the table signs indexed actions: it knows its snapshot and an unambiguous policy."""
        return bool(self.server_key and self.inventory_snapshot_digest and self.policy_fingerprint)

    def grant_index(self, record):
        """Return the row's index when the table may sign an action for it, else None."""
        return coerce_positive_int(record.get("ent_physical_index")) if self.grants_enabled else None

    def grant(self, action, record, *, action_target=None, rows=None):
        """Sign one action of *record* for this page, snapshot, policy and render mode."""
        return sign_module_grant(
            page_device_id=self.device.pk,
            device_id=signed_device_id(record, self.device.pk),
            server_key=self.server_key,
            action=action,
            ent_index=record.get("ent_physical_index"),
            action_target=action_target,
            rows=rows,
            inventory_digest=self.inventory_snapshot_digest,
            policy_fingerprint=self.policy_fingerprint,
            render_mode=self.render_mode,
        )

    def selection_override(self, record):
        """Sign the selected install of *record* onto its target and where the verify render placed it."""
        return self.grant(ACTION_INSTALL_SELECTED_ROW, record, action_target=Placement.of(record).action_target)

    def render_selection(self, value, record):
        """Render the row checkbox; a row a selected install can not act on gets a disabled one."""
        disabled = (
            ""
            if record.get("selectable")
            else mark_safe(' disabled title="A selected install can not act on this row"')
        )
        return format_html(
            '<input type="checkbox" name="select" value="{}" class="form-check-input" aria-label="Select {}"{}>',
            "" if value is None else value,
            record.get("name") or value,
            disabled,
        )

    def configure(self, request):
        """Configure pagination settings and CSRF token."""
        from django.middleware.csrf import get_token
        from django.utils.http import url_has_allowed_host_and_scheme

        self.csrf_token = get_token(request)
        # Use HX-Current-URL (the real browser URL) when available so that
        # after saving a mapping the redirect lands on the browsable tab page
        # (which handles GET) rather than the HTMX-only POST endpoint.
        if request:
            # HX-Current-URL is the real browser URL (full absolute URL).
            # Extract only the path+query so return_url stays relative, which
            # is what NetBox's ObjectEditView expects. Validate via
            # url_has_allowed_host_and_scheme to prevent open-redirect attacks
            # from client-controlled values like "//@example.com/...". Fall
            # back to the HTMX endpoint path when the header is absent or the
            # value fails validation.
            htmx_current = request.headers.get("HX-Current-URL", "")
            safe_relative = ""
            if htmx_current and url_has_allowed_host_and_scheme(
                htmx_current,
                allowed_hosts={request.get_host()},
                require_https=request.is_secure(),
            ):
                parsed = urlparse(htmx_current)
                safe_relative = parsed.path
                if parsed.query:
                    safe_relative = f"{safe_relative}?{parsed.query}"
            self.return_url = safe_relative or request.get_full_path()
        else:
            self.return_url = ""
        paginate_sync_table(self, request)

    def render_name(self, value, record):
        """Render inventory item name with tree indentation for sub-components."""
        display_name = value or "-"
        matched_interface_url = record.get("matched_interface_url")
        matched_interface_name = record.get("matched_interface_name") or display_name
        matched_interface_source = record.get("matched_interface_source")
        matched_interface_confidence = record.get("matched_interface_confidence")
        source_label = str(matched_interface_source or "").replace("_", " ").strip()
        confidence_label = str(matched_interface_confidence or "").replace("_", " ").strip()
        title_parts = []
        if source_label:
            title_parts.append(f"Matched by {source_label}")
        if confidence_label:
            title_parts.append(f"confidence {confidence_label}")
        title = ", ".join(title_parts)
        if matched_interface_url:
            rendered_name = format_html(
                '<a href="{}" title="{}">{}</a>',
                matched_interface_url,
                title,
                matched_interface_name,
            )
        else:
            rendered_name = display_name

        depth = record.get("depth", 0)
        oob_badge = oob_badge_html(record)
        if depth == 0:
            return format_html("{}{}", rendered_name, oob_badge)
        # Build visual tree prefix based on nesting depth
        padding_px = depth * 20
        # Keep the OOB badge inside the padded container so it stays indented
        # with the module name on nested rows (was rendering at column 0).
        return format_html(
            '<span class="d-inline-block" style="padding-left:{}px">{}{}{}</span>',
            padding_px,
            TREE_PREFIX,
            rendered_name,
            oob_badge,
        )

    def render_model(self, value, record):
        """Render model with link to module type if matched."""
        if not value or value == "-":
            return "-"
        if url := record.get("module_type_url"):
            return format_html('<a href="{}">{}</a>', url, value)
        return format_html("{}", value)

    def render_serial(self, value, record):
        """Render the LibreNMS serial, mark a stored form that differs, and say why a serial update is not offered."""
        value = page_text(value) or "-"
        html = format_html("{}", value)
        if record.get("serial_stored_form_differs"):
            # The bay loader does not apply the viewer's Module scope, so the badge names no stored serial.
            html = format_html(
                '{} <span class="badge text-bg-info" title="NetBox stores another form of this serial, which names '
                'the same hardware. Update the serial to store the LibreNMS text.">stored form differs</span>',
                value,
            )
        if refusal := record.get("serial_fit_refusal"):
            # The minimum width keeps a narrow column from wrapping the reason one word per line.
            html = format_html(
                '{} <span class="d-inline-block text-muted small" style="min-width: 10rem" data-serial-fit-refusal>{}</span>',
                html,
                refusal,
            )
        return html

    def render_description(self, value, record):
        """Render description, truncated for display."""
        if not value:
            return "-"
        if len(value) > 60:
            return format_html('<span title="{}">{}&hellip;</span>', value, value[:57])
        return format_html("{}", value)

    def render_item_class(self, value, record):
        """Render the entPhysicalClass with an icon."""
        icons = {
            "module": "mdi-expansion-card",
            "ioModule": "mdi-expansion-card",
            "cpmModule": "mdi-expansion-card",
            "mdaModule": "mdi-expansion-card",
            "fabricModule": "mdi-expansion-card",
            "xioModule": "mdi-expansion-card",
            "powerSupply": "mdi-power-plug",
            "fan": "mdi-fan",
            "port": "mdi-ethernet",
            "other": "mdi-card-outline",
        }
        icon = icons.get(value, "mdi-card-outline")
        return format_html('<i class="mdi {} me-1"></i> {}', icon, value)

    @staticmethod
    def _unmatched_bay_html(record):
        """
        Report where this row's serial already sits in NetBox, when bay matching found nothing.

        A failed bay match does not mean the part is absent. The serial may already name an
        installed module, and saying only "No matching bay" hides that from the operator who
        then cannot tell a mapping mistake from missing hardware.
        """
        if record.get("serial_conflict_ambiguous"):
            return format_html(
                '<span class="text-warning">{}</span>',
                "No matching bay; this serial matches more than one module",
            )
        conflict = record.get("serial_conflict_module")
        if conflict is None:
            return format_html('<span class="text-danger">{}</span>', "No matching bay")
        if not record.get("serial_conflict_visible"):
            # The module holding this serial is outside the operator's scope. Its existence is
            # what matters here; naming its device or bay would disclose an object they cannot view.
            return format_html(
                '<span class="text-warning">{}</span>',
                "No matching bay; this serial is already installed elsewhere in NetBox",
            )
        return format_html(
            '<span class="text-warning">No matching bay; installed at <a href="{}">{} / {}</a></span>',
            conflict.get_absolute_url(),
            conflict.device.name,
            record["serial_conflict_bay_name"],
        )

    def render_module_bay(self, value, record):
        """Render module bay with link if found in NetBox."""
        if record.get("status") == "Integrated":
            # Informational rows for components fused into a parent module have
            # no bay of their own; show a plain placeholder, not a red warning,
            # to match the muted status badge and absent actions on these rows.
            rendered_value = "-"
        elif record.get("bay_withheld") and record.get("module_bay_id"):
            rendered_value = format_html('<span class="text-muted">{}</span>', BAY_WITHHELD_TEXT)
        elif not value or value == "-":
            rendered_value = self._unmatched_bay_html(record)
        elif url := record.get("module_bay_url"):
            rendered_value = format_html('<a href="{}">{}</a>', url, value)
        else:
            rendered_value = value

        # Mirror Name-column hierarchy marker in Module Bay for child rows.
        depth = record.get("depth", 0)
        if depth > 0:
            padding_px = depth * 20
            return format_html(
                '<span class="d-inline-block" style="padding-left:{}px">{}{}</span>',
                padding_px,
                TREE_PREFIX,
                rendered_value,
            )

        return rendered_value

    def render_module_type(self, value, record):
        """Render module type match status."""
        if not value or value == "-":
            return format_html('<span class="text-warning">{}</span>', "No matching type")
        if url := record.get("module_type_url"):
            return format_html('<a href="{}">{}</a>', url, value)
        return format_html("{}", value)

    def render_status(self, value, record):
        """
        Render the sync-status badge alongside a hidden in-flight spinner badge.

        The live badge is wrapped so CSS (see ``_module_sync.html``) can swap it
        for the spinner badge while a row-action POST is in flight. The row forms
        set ``hx-indicator="closest tr"``, so HTMX marks the row with ``htmx-request``
        for the duration. The spinner label tracks the row's action: "Updating…" on an
        installed-module row offering Update Serial / Update Interface, "Installing…"
        on an install / install-branch / carrier-install row. It stays hidden in every
        other state, including the inline verify-endpoint cell updates.

        Args:
            value (str): The sync status to render.
            record (dict): The table row with the action and status details.

        Returns:
            SafeString: The live status badge and hidden in-flight spinner badge.

        """
        # An update action (Update Serial / Update Interface) acts on an already-installed module
        # and a row never offers it alongside an install-flavoured action, so a row with an update
        # flag and no install/branch/carrier action shows "Updating…"; everything else "Installing…".
        in_flight_label = (
            "Updating"
            if (
                record.get("installed_module_id")
                and (record.get("can_update_serial") or record.get("can_update_interface_binding"))
                and not record.get("can_install")
                and not record.get("has_installable_children")
                and not record.get("carrier_install_options")
            )
            else "Installing"
        )
        badge = self._status_badge_html(value, record) + self._parent_report_html(record)
        return format_html(
            '<span class="lnms-status-live">{}</span>'
            '<span class="lnms-installing badge bg-primary text-white" role="status" title="{}…">'
            '<span class="spinner-border spinner-border-sm" aria-hidden="true"></span>{}…</span>',
            badge,
            in_flight_label,
            in_flight_label,
        )

    @staticmethod
    def _parent_report_html(record):
        """Render the warning for a parent index that is not in the inventory, or the note for a repaired one."""
        if (dangling := record.get("dangling_parent")) is not None:
            return format_html(
                ' <span class="badge bg-warning text-dark" title="{}">'
                '<i class="mdi mdi-file-tree-outline"></i> Parent Missing</span>',
                f"LibreNMS reports parent index {dangling}, which is not in the inventory.",
            )
        if (reported := record.get("reported_parent")) is not None:
            note = f"LibreNMS reports parent index {reported}; the @ locator in the description sets the parent."
            return format_html(" {}", note_icon("mdi-information-outline text-muted", note))
        return mark_safe("")

    def _status_badge_html(self, value, record):
        """Render sync status with badge."""
        # Promote No Bay → Missing Carrier when concrete carrier-install rules
        # produced suggestions for this row (one-click install offered below).
        carrier_options = record.get("carrier_install_options")
        if value == "No Bay" and carrier_options:
            value = "Missing Carrier"

        badge_classes = {
            "Installed": "bg-success text-white",
            "Matched": "bg-info text-white",
            "No Bay": "bg-warning text-dark",
            "No Type": "bg-warning text-dark",
            "Missing Carrier": "bg-warning text-dark",
            "Unmatched": "bg-secondary text-white",
            "Serial Mismatch": "bg-danger text-white",
            "Name Conflict": "bg-warning text-dark",
            "Type Mismatch": "bg-warning text-dark",
            "Integrated": "bg-body-secondary text-body border",
            "Ambiguous Bay": "bg-warning text-dark",
        }
        badge_class = badge_classes.get(value, "bg-secondary text-white")
        warning = record.get("model_warning")

        # More descriptive labels for root-cause specific no-bay cases.
        no_bay_reason = record.get("no_bay_reason")
        if no_bay_reason == "empty_parent_bays":
            display_text = "No Bay on Parent"
        elif no_bay_reason == "interface_child":
            display_text = "Missing Child Bay"
        elif no_bay_reason == "ambiguous_parent":
            display_text = "Ambiguous Parent"
        else:
            display_text = value

        # Small "Possible Carrier?" hint badge: holder hint fired but no
        # concrete CarrierAutoInstallRule matched. Encourages the user to add
        # a rule (button rendered in the actions column). Built upfront so
        # every return path below can append it.
        if record.get("holder_hint_present") and not record.get("carrier_install_options"):
            possible_carrier_html = mark_safe(
                ' <span class="badge bg-info text-white"'
                ' title="Possible missing carrier/holder module">'
                '<i class="mdi mdi-puzzle-outline"></i> Possible Carrier?</span>'
            )
        else:
            possible_carrier_html = mark_safe("")

        mismatch_count = record.get("interface_type_mismatch_count") or 0
        if mismatch_count:
            mismatch_names = record.get("interface_type_mismatch_names") or []
            more_count = max(0, mismatch_count - len(mismatch_names))
            names_text = ", ".join(mismatch_names)
            if more_count:
                names_text = f"{names_text}, +{more_count} more" if names_text else f"+{more_count} more"
            noun = "interface type differs" if mismatch_count == 1 else "interface types differ"
            pronoun = "its" if mismatch_count == 1 else "their"
            title = f"{mismatch_count} {noun} from {pronoun} module template"
            if names_text:
                title = f"{title}: {names_text}"
            interface_type_html = format_html(
                ' <span class="badge bg-warning text-dark" title="{}">'
                '<i class="mdi mdi-swap-vertical"></i> Interface Type</span>',
                title,
            )
        else:
            interface_type_html = mark_safe("")

        if value == "Integrated":
            parent_name = record.get("integrated_in_name") or "parent module"
            tooltip = (
                f"Duplicate SNMP entry for the same physical card as '{parent_name}' "
                f"(matching entPhysicalSerialNum + entPhysicalModelName). "
                "No separate NetBox bay/type is needed — this row is informational."
            )
            return format_html(
                '<span class="badge text-wrap text-start {}" title="{}">Integrated in {}</span>',
                badge_class,
                tooltip,
                parent_name,
            )

        if value == "Name Conflict" and (conflict_reason := record.get("name_conflict_reason")):
            status_html = format_html(
                '<span class="badge {}">{}</span> {}',
                badge_class,
                display_text,
                note_icon("mdi-alert-outline text-warning", conflict_reason),
            )
        elif warning:
            status_html = format_html(
                '<span class="badge {}" title="{}">{}</span> {}',
                badge_class,
                warning,
                display_text,
                note_icon("mdi-alert-outline text-warning", warning),
            )
        else:
            status_html = format_html('<span class="badge {}">{}</span>', badge_class, display_text)

        withheld = withheld_actions(record)
        # "Fix Model" badge on the parent row when its installed module type is missing bay templates.
        if record.get("model_incomplete") and "fix-model" not in withheld:
            url = record.get("model_incomplete_url", "")
            name = record.get("model_incomplete_name", "module type")
            target_pk = record.get("model_incomplete_target_pk")
            suggestion = record.get("model_incomplete_suggestion") or {}
            title = f"Module type '{name}' has no bay templates — click to add them so sub-components can be installed"
            fix_html = self._render_fix_bay_template_badge(
                title=title,
                target_kind="module_type",
                target_pk=target_pk,
                target_label=name,
                suggestion=suggestion,
                fallback_url=url,
                label="Fix Model",
                action="fix-model",
            )
            return status_html + fix_html + possible_carrier_html + interface_type_html

        # "Fix Device Type" badge when the device type is missing bay templates for this component.
        if record.get("device_type_incomplete") and "fix-device-type" not in withheld:
            url = record.get("device_type_incomplete_url", "")
            name = record.get("device_type_incomplete_name", "device type")
            target_pk = record.get("device_type_incomplete_target_pk")
            suggestion = record.get("device_type_incomplete_suggestion") or {}
            title = f"Device type '{name}' is missing bay templates for this component — click to add them"
            fix_html = self._render_fix_bay_template_badge(
                title=title,
                target_kind="device_type",
                target_pk=target_pk,
                target_label=name,
                suggestion=suggestion,
                fallback_url=url,
                label="Fix Device Type",
                action="fix-device-type",
            )
            return status_html + fix_html + possible_carrier_html + interface_type_html

        return status_html + possible_carrier_html + interface_type_html

    def _render_fix_bay_template_badge(
        self, *, title, target_kind, target_pk, target_label, suggestion, fallback_url, label, action
    ):
        """
        Render a "Fix Model" / "Fix Device Type" badge.

        When this table has a bound device, a numeric ``target_pk`` and the
        viewer has ``dcim.add_modulebaytemplate``, the badge becomes an HTMX
        trigger that opens the Add Bay Template modal pre-filled with the
        LibreNMS-derived suggestion.

        When the viewer cannot add bay templates, the badge is hidden so it
        does not act as a dead-end control (the modal would only return a 403
        for them). The ``<a href>`` and ``<span>`` fallbacks below are kept
        for callers that do not have a bound device (e.g. unit tests built via
        ``object.__new__``) or have no ``target_pk`` / URL available.

        Args:
            title (str): The badge tooltip text.
            target_kind (str): The target model kind sent to the modal.
            target_pk (int | None): The target object's primary key, or ``None`` when it is unavailable.
            target_label (str): The target label. This function does not use it.
            suggestion (dict): The LibreNMS-derived bay template fields.
            fallback_url (str): The URL for the linked fallback, or an empty string when it is unavailable.
            label (str): The text shown on the badge.
            action (str): The badge's data-action, one of :data:`PAGE_DEVICE_WRITE_ACTIONS`.

        Returns:
            SafeString: The HTMX button, empty safe string, linked fallback, or non-interactive fallback markup.

        """
        device = getattr(self, "device", None)
        can_add_template = getattr(self, "can_add_module_bay_template", False)
        if device and target_pk and can_add_template:
            modal_url = reverse(
                "plugins:netbox_librenms_plugin:add_bay_template",
                kwargs={"pk": device.pk},
            )
            params = urlencode(
                {
                    "target_kind": target_kind,
                    "target_pk": target_pk,
                    "suggested_name": suggestion.get("name", ""),
                    "suggested_position": suggestion.get("position", ""),
                    "suggested_label": suggestion.get("label", ""),
                    "librenms_name": suggestion.get("librenms_name", ""),
                    "librenms_class": suggestion.get("librenms_class", ""),
                    "server_key": getattr(self, "server_key", "") or "",
                }
            )
            return format_html(
                ' <button type="button" class="badge bg-warning text-dark border-0" data-action="{}"'
                ' title="{}"'
                ' hx-get="{}?{}"'
                ' hx-target="#htmx-modal-content"'
                ' hx-swap="innerHTML">'
                '<i class="mdi mdi-wrench-outline"></i> {}</button>',
                action,
                title,
                modal_url,
                params,
                label,
            )
        if device and not can_add_template:
            # Viewer lacks dcim.add_modulebaytemplate — don't render a clickable
            # badge that would only surface a permission error. mark_safe("")
            # preserves the SafeString-ness of the surrounding concatenation
            # (`status_html + fix_html + possible_carrier_html`); a bare ""
            # would downgrade the result to a plain str and trigger escaping.
            return mark_safe("")
        if fallback_url:
            return format_html(
                ' <a href="{}" class="badge bg-warning text-dark" data-action="{}" title="{}">'
                '<i class="mdi mdi-wrench-outline"></i> {}</a>',
                fallback_url,
                action,
                title,
                label,
            )
        return format_html(
            ' <span class="badge bg-warning text-dark" data-action="{}" title="{}">'
            '<i class="mdi mdi-wrench-outline"></i> {}</span>',
            action,
            title,
            label,
        )

    def render_actions(self, value, record):  # noqa: C901
        """Render install button for matched modules and install branch for parents."""
        if not self.device:
            return ""
        if not self.has_write_permission:
            return ""
        # "Integrated" rows are duplicate SNMP entries for a single physical
        # card (parent + integrated child sharing serial+model) — there's
        # nothing to install, so no actions.
        if record.get("status") == "Integrated":
            return ""
        # A row on a member the user may not view names none of its objects, so it offers no action.
        if record.get("member_withheld"):
            return ""
        buttons = []
        withheld = withheld_actions(record)

        def offered(action):
            return action not in withheld

        if record.get("member_unattributed"):
            buttons.append(
                format_html(
                    '<span class="d-inline-block text-muted small" style="min-width: 12rem" data-member-unattributed>{}</span>',
                    UNATTRIBUTED_ROW_REASON if self.grant_index(record) else UNATTRIBUTED_ROW_INDEX_AMBIGUOUS,
                )
            )

        # Single install button (requires add permission). The view resolves the row by index, so a
        # row without one can only submit a form the view refuses; the carrier action below has no
        # inventory row of its own and stays indexless.
        if offered("install") and self.can_install_module and record.get("can_install") and self.grant_index(record):
            url = reverse("plugins:netbox_librenms_plugin:install_module", kwargs={"pk": self.device.pk})
            placement = Placement.of(record)
            inventory_binding = self.grant(
                ACTION_INSTALL_MODULE,
                record,
                action_target={**placement.action_target, "module_type_id": record.get("module_type_id")},
            )
            buttons.append(
                format_html(
                    # hx-post: the view answers with the module tab fragment, swapped into
                    # #module-sync-content; method/action keep it working without JS.
                    '<form method="post" action="{}" hx-post="{}"'
                    ' hx-target="#module-sync-content" hx-swap="innerHTML"'
                    ' hx-sync="#module-sync-content:drop"'
                    ' hx-indicator="closest tr" hx-disabled-elt="find button" style="display:inline">'
                    '<input type="hidden" name="csrfmiddlewaretoken" value="{}">'
                    '<input type="hidden" name="server_key" value="{}">'
                    '<input type="hidden" name="selected_device_id" value="{}">'
                    '<input type="hidden" name="ent_index" value="{}">'
                    '<input type="hidden" name="module_bay_id" value="{}">'
                    '<input type="hidden" name="holder_index" value="{}">'
                    '<input type="hidden" name="module_type_id" value="{}">'
                    '<input type="hidden" name="inventory_binding" value="{}">{}</form>',
                    url,
                    url,
                    self.csrf_token,
                    self.server_key,
                    record.get("selected_device_id") or self.device.pk,
                    record.get("ent_physical_index", ""),
                    record.get("module_bay_id", ""),
                    placement.parent_index or "",
                    record.get("module_type_id", ""),
                    inventory_binding,
                    module_action_control(
                        "button",
                        "install",
                        "btn-success",
                        mark_safe(' type="submit"'),
                        "Install module in bay",
                        "mdi-download",
                        "Install",
                    ),
                )
            )

        # Install branch button for parents with installable children (requires add)
        if (
            offered("install-branch")
            and self.can_install_module
            and record.get("has_installable_children")
            and record.get("branch_rows")
            and self.grant_index(record)
        ):
            url = reverse("plugins:netbox_librenms_plugin:install_branch", kwargs={"pk": self.device.pk})
            inventory_binding = self.grant(
                ACTION_INSTALL_BRANCH,
                record,
                action_target={"parent_index": record.get("ent_physical_index")},
                rows=record["branch_rows"],
            )
            branch_title, branch_label = "Install this module and all installable children", "Install Branch"
            if self.render_mode == RENDER_PINNED:
                # A verified branch installs onto the member the user picked, so the control names it.
                member = record.get("selected_device_name") or ""
                branch_title = f"Install this module and its installable children on {member}"
                branch_label = f"Install Branch on {member}"
            buttons.append(
                format_html(
                    # hx-post: the view answers with the module tab fragment, swapped into
                    # #module-sync-content; method/action keep it working without JS.
                    '<form method="post" action="{}" hx-post="{}"'
                    ' hx-target="#module-sync-content" hx-swap="innerHTML"'
                    ' hx-sync="#module-sync-content:drop"'
                    ' hx-indicator="closest tr" hx-disabled-elt="find button" style="display:inline">'
                    '<input type="hidden" name="csrfmiddlewaretoken" value="{}">'
                    '<input type="hidden" name="server_key" value="{}">'
                    '<input type="hidden" name="selected_device_id" value="{}">'
                    '<input type="hidden" name="parent_index" value="{}">'
                    '<input type="hidden" name="inventory_binding" value="{}">{}</form>',
                    url,
                    url,
                    self.csrf_token,
                    self.server_key,
                    record.get("selected_device_id") or self.device.pk,
                    record.get("ent_physical_index", ""),
                    inventory_binding,
                    module_action_control(
                        "button",
                        "install-branch",
                        "btn-primary",
                        mark_safe(' type="submit"'),
                        branch_title,
                        "mdi-file-tree",
                        branch_label,
                    ),
                )
            )

        # Update serial button for serial mismatch rows (requires change). The view resolves the
        # serial through the cached row, so a row without an index has no usable action.
        if (
            self.can_update_module_serial
            and record.get("can_update_serial")
            and record.get("installed_module_id")
            and offered("update-serial")
            and self.grant_index(record)
        ):
            url = reverse("plugins:netbox_librenms_plugin:update_module_serial", kwargs={"pk": self.device.pk})
            holder_index = Placement.of(record).parent_index
            inventory_binding = self.grant(
                ACTION_UPDATE_SERIAL,
                record,
                action_target=installed_module_target(
                    record["installed_module_id"], record["module_bay_id"], holder_index
                ),
            )
            buttons.append(
                format_html(
                    # hx-post: the view answers with the module tab fragment, swapped into
                    # #module-sync-content; method/action keep it working without JS.
                    '<form method="post" action="{}" hx-post="{}"'
                    ' hx-target="#module-sync-content" hx-swap="innerHTML"'
                    ' hx-sync="#module-sync-content:drop"'
                    ' hx-indicator="closest tr" hx-disabled-elt="find button" style="display:inline">'
                    '<input type="hidden" name="csrfmiddlewaretoken" value="{}">'
                    '<input type="hidden" name="server_key" value="{}">'
                    '<input type="hidden" name="selected_device_id" value="{}">'
                    '<input type="hidden" name="module_id" value="{}">'
                    '<input type="hidden" name="ent_index" value="{}">'
                    '<input type="hidden" name="holder_index" value="{}">'
                    '<input type="hidden" name="inventory_binding" value="{}">{}</form>',
                    url,
                    url,
                    self.csrf_token,
                    self.server_key,
                    record.get("selected_device_id") or self.device.pk,
                    record["installed_module_id"],
                    record.get("ent_physical_index") or "",
                    holder_index or "",
                    inventory_binding,
                    module_action_control(
                        "button",
                        "update-serial",
                        "btn-warning",
                        mark_safe(' type="submit"'),
                        "Update serial in NetBox to match LibreNMS",
                        "mdi-sync",
                        "Update Serial",
                    ),
                )
            )

        if (
            getattr(self, "can_change_interface", False)
            and record.get("can_update_interface_binding")
            and record.get("installed_module_id")
            and offered("update-interface")
            and self.grant_index(record)
        ):
            url = reverse("plugins:netbox_librenms_plugin:update_module_interface", kwargs={"pk": self.device.pk})
            inventory_binding = self.grant(
                ACTION_UPDATE_INTERFACE,
                record,
                action_target=installed_module_target(record["installed_module_id"], record["module_bay_id"]),
            )
            buttons.append(
                format_html(
                    # hx-post: the view answers with the module tab fragment, swapped into
                    # #module-sync-content; method/action keep it working without JS.
                    '<form method="post" action="{}" hx-post="{}"'
                    ' hx-target="#module-sync-content" hx-swap="innerHTML"'
                    ' hx-sync="#module-sync-content:drop"'
                    ' hx-indicator="closest tr" hx-disabled-elt="find button" style="display:inline">'
                    '<input type="hidden" name="csrfmiddlewaretoken" value="{}">'
                    '<input type="hidden" name="server_key" value="{}">'
                    '<input type="hidden" name="selected_device_id" value="{}">'
                    '<input type="hidden" name="module_id" value="{}">'
                    '<input type="hidden" name="ent_index" value="{}">'
                    '<input type="hidden" name="inventory_binding" value="{}">{}</form>',
                    url,
                    url,
                    self.csrf_token,
                    self.server_key,
                    record.get("selected_device_id") or self.device.pk,
                    record["installed_module_id"],
                    record.get("ent_physical_index", ""),
                    inventory_binding,
                    module_action_control(
                        "button",
                        "update-interface",
                        "btn-outline-warning",
                        mark_safe(' type="submit"'),
                        "Associate matching NetBox interface with installed module",
                        "mdi-link-variant",
                        "Update Interface",
                    ),
                )
            )

        if (
            getattr(self, "can_review_interface_types", False)
            and record.get("interface_type_mismatch_count")
            and record.get("installed_module_id")
            and offered("review-interface-types")
        ):
            preview_url = reverse(
                "plugins:netbox_librenms_plugin:module_interface_type_preview",
                kwargs={"pk": self.device.pk},
            )
            preview_params = urlencode(
                {
                    "module_id": record["installed_module_id"],
                    "server_key": self.server_key or "",
                    "selected_device_id": record.get("selected_device_id") or self.device.pk,
                }
            )
            buttons.append(
                module_action_control(
                    "button",
                    "review-interface-types",
                    "btn-outline-warning",
                    format_html(
                        ' type="button" hx-get="{}?{}" hx-target="#htmx-modal-content"'
                        ' hx-swap="innerHTML" hx-sync="#htmx-modal-content:replace" hx-disabled-elt="this"',
                        preview_url,
                        preview_params,
                    ),
                    "Review interface type differences",
                    "mdi-swap-vertical",
                    "Review Interface Types",
                )
            )

        # Replace button for type/serial mismatch rows: it opens the comparison dialog, which also offers Move and
        # Update Serial Only, so a user who may open the dialog and run one of them gets it.
        if (
            self.can_open_comparison
            and (
                self.can_replace_module
                or self.can_move_module
                or (self.can_update_module_serial and record.get("can_update_serial"))
            )
            and record.get("can_replace")
            and record.get("installed_module_id")
            and offered("replace")
            and self.grant_index(record)
        ):
            preview_url = reverse(
                "plugins:netbox_librenms_plugin:module_mismatch_preview", kwargs={"pk": self.device.pk}
            )
            holder_index = Placement.of(record).parent_index
            preview_params = urlencode(
                {
                    "module_id": record["installed_module_id"],
                    "ent_index": record.get("ent_physical_index", ""),
                    "holder_index": holder_index or "",
                    "server_key": self.server_key or "",
                    "selected_device_id": record.get("selected_device_id") or self.device.pk,
                    "inventory_binding": self.grant(
                        ACTION_MISMATCH_PREVIEW,
                        record,
                        action_target=installed_module_target(
                            record["installed_module_id"], record["module_bay_id"], holder_index
                        ),
                    ),
                }
            )
            buttons.append(
                module_action_control(
                    "button",
                    "replace",
                    "btn-danger",
                    # hx-get: the preview carries hx- forms, so it must arrive through an HTMX swap to bind.
                    format_html(
                        ' type="button" hx-get="{}?{}" hx-target="#htmx-modal-content" hx-swap="innerHTML"'
                        ' hx-sync="#htmx-modal-content:replace" hx-disabled-elt="this"',
                        preview_url,
                        preview_params,
                    ),
                    "Replace module — opens comparison dialog",
                    "mdi-swap-horizontal",
                    "Replace",
                )
            )

        # Move button for an empty bay whose serial one other module holds; ``move_refusal`` set can_move_from.
        if (
            self.can_move_module
            and record.get("can_move_from")
            and offered("move")
            and record.get("serial_conflict_module")
            and record.get("serial_conflict_visible")
            and record.get("module_bay_id")
            and self.grant_index(record)
        ):
            move_url = reverse("plugins:netbox_librenms_plugin:move_module", kwargs={"pk": self.device.pk})
            conflict_module = record["serial_conflict_module"]
            placement = Placement.of(record)
            buttons.append(
                format_html(
                    '<form method="post" action="{}" style="display:inline">'
                    '<input type="hidden" name="csrfmiddlewaretoken" value="{}">'
                    '<input type="hidden" name="server_key" value="{}">'
                    '<input type="hidden" name="selected_device_id" value="{}">'
                    '<input type="hidden" name="conflict_module_id" value="{}">'
                    '<input type="hidden" name="target_bay_id" value="{}">'
                    '<input type="hidden" name="ent_index" value="{}">'
                    '<input type="hidden" name="holder_index" value="{}">'
                    '<input type="hidden" name="inventory_binding" value="{}">'
                    '<input type="hidden" name="move_token" value="{}">{}</form>',
                    move_url,
                    self.csrf_token,
                    self.server_key,
                    record.get("selected_device_id") or self.device.pk,
                    conflict_module.pk,
                    record["module_bay_id"],
                    record.get("ent_physical_index", ""),
                    placement.parent_index or "",
                    self.grant(ACTION_MOVE_MODULE, record, action_target=placement.action_target),
                    record.get("move_token", ""),
                    module_action_control(
                        "button",
                        "move",
                        "btn-info",
                        mark_safe(' type="submit"'),
                        f"Move module from {conflict_module.device.name} / {record['serial_conflict_bay_name']} to this bay",
                        "mdi-arrow-right",
                        "Move",
                    ),
                )
            )

        # "Install Carrier" buttons for No Bay rows where one or more
        # CarrierAutoInstallRule rows match. One button per (rule, empty bay)
        # candidate. Suggest-only — the user clicks to install.
        # The carrier form posts no inventory row, so the rule is the only gate of a flagged row.
        if self.can_install_module and record.get("carrier_install_options") and offered("install-carrier"):
            install_url = reverse("plugins:netbox_librenms_plugin:install_module", kwargs={"pk": self.device.pk})
            for opt in record["carrier_install_options"]:
                buttons.append(
                    format_html(
                        # hx-post: install_module answers with the module tab fragment, swapped
                        # into #module-sync-content; method/action keep it working without JS.
                        '<form method="post" action="{}" hx-post="{}"'
                        ' hx-target="#module-sync-content" hx-swap="innerHTML"'
                        ' hx-sync="#module-sync-content:drop"'
                        ' hx-indicator="closest tr" hx-disabled-elt="find button" style="display:inline">'
                        '<input type="hidden" name="csrfmiddlewaretoken" value="{}">'
                        '<input type="hidden" name="server_key" value="{}">'
                        '<input type="hidden" name="selected_device_id" value="{}">'
                        '<input type="hidden" name="module_bay_id" value="{}">'
                        '<input type="hidden" name="module_type_id" value="{}">'
                        '<input type="hidden" name="serial" value="">{}</form>',
                        install_url,
                        install_url,
                        self.csrf_token,
                        self.server_key,
                        record.get("selected_device_id") or self.device.pk,
                        opt["bay_id"],
                        opt["module_type_id"],
                        module_action_control(
                            "button",
                            "install-carrier",
                            "btn-success",
                            mark_safe(' type="submit"'),
                            f"Install carrier {opt['module_type_name']} into empty bay '{opt['bay_name']}'",
                            "mdi-puzzle-plus-outline",
                            f"Install {opt['module_type_name']} into '{opt['bay_name']}'",
                        ),
                    )
                )

        # "Add Carrier Rule" prefilled link when the holder hint fires but no
        # concrete CarrierAutoInstallRule matched. Pre-fills the form with
        # manufacturer / class / regex for the orphan child name and a regex
        # alternation across the device's empty bay names so the user only
        # needs to pick the carrier ModuleType.
        if (
            record.get("status") == "No Bay"
            and record.get("holder_hint_present")
            and not record.get("carrier_install_options")
            and getattr(self, "can_add_carrier_rule", False)
            and (manufacturer_pk := record.get("carrier_rule_manufacturer"))
            and offered("add-carrier-rule")
        ):
            base_url = reverse("plugins:netbox_librenms_plugin:carrierautoinstallrule_add")
            return_url = getattr(self, "return_url", "") or ""
            params = {"manufacturer": manufacturer_pk}
            phys_class = (record.get("item_class") or "").strip()
            if phys_class:
                params["librenms_child_class"] = phys_class
            child_name = (record.get("name") or "").strip()
            if child_name:
                params["librenms_child_name_pattern"] = "^" + re.escape(child_name) + "$"
            empty_names = sorted(record.get("device_empty_bay_names") or [])
            if empty_names:
                params["netbox_bay_name_pattern"] = "^(" + "|".join(re.escape(n) for n in empty_names) + ")$"
            if return_url:
                params["return_url"] = return_url
            qs = urlencode(params)
            buttons.append(
                module_action_control(
                    "a",
                    "add-carrier-rule",
                    "btn-outline-info",
                    format_html(' href="{}?{}"', base_url, qs),
                    "Open the Carrier Auto-Install Rule create form pre-filled"
                    " with this device's manufacturer, the orphan child class/name"
                    " and the device's empty bay names so you only need to pick the"
                    " carrier ModuleType",
                    "mdi-puzzle-plus-outline",
                    "Add Carrier Rule",
                )
            )

        # "Add mapping" button for No Bay rows where we can suggest a mapping.
        # Opens the ModuleBayMapping create form pre-filled with the regex
        # capturing the trailing-number pattern (e.g. ^0/(\d+)$ -> Slot \1),
        # so one entry covers the whole device-type slot family rather than
        # one mapping per slot.
        if (
            record.get("status") == "No Bay"
            and record.get("model_suggestion")
            and getattr(self, "can_add_module_bay_mapping", False)
            and offered("add-bay-mapping")
        ):
            sug = record["model_suggestion"]
            base_url = reverse("plugins:netbox_librenms_plugin:modulebaymapping_add")
            return_url = getattr(self, "return_url", "") or ""
            params = {
                "librenms_name": sug["librenms_name"],
                "librenms_class": sug.get("librenms_class") or "",
                "netbox_bay_name": sug["netbox_bay_name"],
                "is_regex": "true" if sug.get("is_regex") else "false",
                "description": sug.get("description") or "",
            }
            # Pre-fill manufacturer FK so the new mapping is auto-scoped to the
            # device's vendor; user can clear it in the form to make it global.
            if sug.get("manufacturer"):
                params["manufacturer"] = sug["manufacturer"]
            if return_url:
                params["return_url"] = return_url
            qs = urlencode(params)
            buttons.append(
                module_action_control(
                    "a",
                    "add-bay-mapping",
                    "btn-outline-primary",
                    format_html(' href="{}?{}"', base_url, qs),
                    "Open the ModuleBayMapping create form pre-filled with a suggested regex"
                    " mapping that covers this slot family",
                    "mdi-plus-box-outline",
                    "Add Bay Mapping",
                )
            )

        if (
            record.get("status") == "No Bay"
            and not record.get("model_suggestion")
            and record.get("mappable_bay_names")
            and not record.get("depth")
            and not record.get("no_bay_reason")
            and record.get("item_class") != "port"
            and record.get("mapping_source_name")
            and getattr(self, "can_map_existing_bay", False)
            and offered("map-existing-bay")
        ):
            mapping_url = reverse(
                "plugins:netbox_librenms_plugin:add_bay_template",
                kwargs={"pk": record.get("selected_device_id") or self.device.pk},
            )
            mapping_params = urlencode(
                {
                    "mode": "map_existing",
                    "librenms_name": record["mapping_source_name"],
                    "librenms_class": record.get("item_class") or "",
                    "server_key": self.server_key or "",
                }
            )
            buttons.append(
                module_action_control(
                    "button",
                    "map-existing-bay",
                    "btn-outline-primary",
                    format_html(
                        ' type="button" hx-get="{}?{}" hx-target="#htmx-modal-content" hx-swap="innerHTML"'
                        ' hx-sync="#htmx-modal-content:replace" hx-disabled-elt="this"',
                        mapping_url,
                        mapping_params,
                    ),
                    "Choose an existing bay and review the proposed mapping",
                    "mdi-link-variant",
                    "Map Existing Bay",
                )
            )

        # "Add mapping" button for No Type rows where we can suggest a mapping.
        # Opens the ModuleTypeMapping create form pre-filled with the LibreNMS
        # model name and a helpful description so the user only needs to pick
        # or create the matching NetBox ModuleType.
        if (
            record.get("status") == "No Type"
            and record.get("type_suggestion")
            and getattr(self, "can_add_module_type_mapping", False)
            and offered("add-type-mapping")
        ):
            sug = record["type_suggestion"]
            base_url = reverse("plugins:netbox_librenms_plugin:moduletypemapping_add")
            return_url = getattr(self, "return_url", "") or ""
            params = {
                "librenms_model": sug["librenms_model"],
                "description": sug.get("description") or "",
            }
            if sug.get("manufacturer"):
                params["manufacturer"] = sug["manufacturer"]
            if return_url:
                params["return_url"] = return_url
            qs = urlencode(params)
            buttons.append(
                module_action_control(
                    "a",
                    "add-type-mapping",
                    "btn-outline-primary",
                    format_html(' href="{}?{}"', base_url, qs),
                    "Open the ModuleTypeMapping create form pre-filled with the LibreNMS"
                    " model name; select or create the matching NetBox ModuleType to complete the mapping",
                    "mdi-plus-box-outline",
                    "Add Type Mapping",
                )
            )

        # "Add Module Type" button for No Type rows — opens NetBox's native
        # ModuleType create form pre-filled with details we know from LibreNMS
        # (manufacturer, model, part number, description). This is the
        # alternative to "Add Mapping": rather than aliasing the LibreNMS
        # model string to an existing NetBox type, the user creates the
        # missing ModuleType directly so subsequent matches work natively.
        if (
            record.get("status") == "No Type"
            and record.get("module_type_create")
            and getattr(self, "can_add_module_type", False)
            and offered("add-module-type")
        ):
            create = record["module_type_create"]
            base_url = reverse("dcim:moduletype_add")
            return_url = getattr(self, "return_url", "") or ""
            params = {k: v for k, v in create.items() if v not in ("", None)}
            if return_url:
                params["return_url"] = return_url
            qs = urlencode(params)
            buttons.append(
                module_action_control(
                    "a",
                    "add-module-type",
                    "btn-outline-success",
                    format_html(' href="{}?{}"', base_url, qs),
                    "Open the NetBox ModuleType create form pre-filled with the LibreNMS"
                    " model, part number, manufacturer and description so the missing type can be"
                    " created in one step",
                    "mdi-plus-circle-outline",
                    "Add Module Type",
                )
            )

        if offered("mark-built-in") and (built_in_control := self._built_in_control(record)):
            buttons.append(built_in_control)

        # Report-VC-normalization-issue button: appears only on installed-module rows when
        # the page device is a VC member AND template-name VC rewriting would no-op for
        # the installed module's interface templates (typically: unsupported vendor naming).
        # `virtual_chassis_id` is an int in production (or None); MagicMock-only tests
        # see a MagicMock here, which the isinstance check correctly skips.
        if (
            offered("report-vc-issue")
            and record.get("installed_module_id")
            and isinstance(getattr(self.device, "virtual_chassis_id", None), int)
        ):
            from netbox_librenms_plugin.utils import detect_vc_normalization_noop

            # Served from the __init__ batch prefetch (with interface templates), so this
            # diagnostic adds no per-row query. A missing id (deleted concurrently, or a
            # unit-test MagicMock device that skipped the prefetch) yields None → no button.
            installed_module = self._installed_modules_by_id.get(record["installed_module_id"])

            if installed_module is not None and detect_vc_normalization_noop(installed_module.device, installed_module):
                report_url = reverse(
                    "plugins:netbox_librenms_plugin:vc_normalization_report",
                    kwargs={"pk": self.device.pk},
                )
                buttons.append(
                    module_action_control(
                        "button",
                        "report-vc-issue",
                        "btn-outline-secondary vc-report-btn",
                        format_html(
                            ' type="button" data-report-url="{}" data-module-id="{}" data-selected-device-id="{}"',
                            report_url,
                            record["installed_module_id"],
                            record.get("selected_device_id") or self.device.pk,
                        ),
                        "Report VC naming-convention issue — opens a copyable diagnostic for a GitHub issue",
                        "mdi-bug-outline",
                        "Report VC issue",
                    )
                )

        if not buttons:
            return ""
        return format_html(
            '<span class="d-inline-flex flex-wrap align-items-center gap-1">{}</span>', mark_safe("".join(buttons))
        )

    def _built_in_control(self, record):
        """
        Render the "Mark built-in" control of a candidate row, or None when the viewer may not use it.

        The confirm modal records the row's model as the part number of a device type without one, or only
        adds the rule when the device type already holds the model. A device type with another part number
        keeps it, so the control opens the rule form instead, pre-filled with a transparent class rule that
        matches this exact model.
        """
        built_in = record.get("built_in")
        if not built_in:
            return None
        records = built_in["records_part_number"]
        if not (records and (built_in["part_number"] or "").strip()):
            rule_permission = self.can_change_inventory_rule if built_in["rule_id"] else self.can_add_inventory_rule
            type_permission = self.can_change_device_type or not records
            if not (type_permission and rule_permission and self.grant_index(record)):
                return None
            modal_url = reverse("plugins:netbox_librenms_plugin:mark_built_in", kwargs={"pk": self.device.pk})
            params = urlencode(
                {
                    "server_key": self.server_key or "",
                    "selected_device_id": record.get("selected_device_id") or self.device.pk,
                    "ent_index": record.get("ent_physical_index", ""),
                    "inventory_binding": self.grant(
                        ACTION_MARK_BUILT_IN, record, action_target={"device_type_id": built_in["device_type_id"]}
                    ),
                }
            )
            return module_action_control(
                "button",
                "mark-built-in",
                "btn-outline-secondary",
                format_html(
                    ' type="button" hx-get="{}?{}" hx-target="#htmx-modal-content" hx-swap="innerHTML"'
                    ' hx-sync="#htmx-modal-content:replace" hx-disabled-elt="this"',
                    modal_url,
                    params,
                ),
                "Mark this unit as built into the chassis and hide the units that report its model",
                "mdi-chip",
                "Mark Built-in",
            )
        # The link names the manufacturer that limits the rule.
        if not self.can_add_inventory_rule or built_in["manufacturer_id"] is None:
            return None
        params = {
            "name": f"Built-in {built_in['model']}"[:100],
            "match_type": "class_is",
            "pattern": record.get("item_class") or "",
            "action": "transparent",
            # A filter searches the raw model, which LibreNMS can pad with spaces.
            "model_pattern": rf"^\s*{re.escape(built_in['model'])}\s*$",
            # An empty value leaves the checkbox clear: the built-in unit can carry its own serial.
            "require_serial_match_parent": "",
            "manufacturer": built_in["manufacturer_id"],
        }
        if return_url := getattr(self, "return_url", ""):
            params["return_url"] = return_url
        return module_action_control(
            "a",
            "mark-built-in",
            "btn-outline-secondary",
            format_html(
                ' href="{}?{}"', reverse("plugins:netbox_librenms_plugin:inventoryignorerule_add"), urlencode(params)
            ),
            "Mark this unit as built into the chassis: open a transparent rule for this class and exact model",
            "mdi-chip",
            "Mark Built-in",
        )

    def format_module_data(self, record):
        """Format a module row for verify endpoint partial updates."""
        return {
            "selection": str(self.render_selection(record.get("ent_physical_index"), record)),
            "name": str(self.render_name(record.get("name"), record)),
            "model": str(self.render_model(record.get("model"), record)),
            "serial": str(self.render_serial(record.get("serial"), record)),
            "description": str(self.render_description(record.get("description"), record)),
            "item_class": str(self.render_item_class(record.get("item_class"), record)),
            "module_bay": str(self.render_module_bay(record.get("module_bay"), record)),
            "module_type": str(self.render_module_type(record.get("module_type"), record)),
            "status": str(self.render_status(record.get("status"), record)),
            "actions": str(self.render_actions(None, record)),
        }


class VCModuleTable(LibreNMSModuleTable):
    """Module sync table variant with virtual chassis member selection."""

    device_selection = tables.Column(
        verbose_name="Virtual Chassis Member",
        accessor="selected_device_id",
        orderable=False,
        empty_values=(),
        attrs={"td": {"class": "device-selection-col", "data-col": "device_selection"}},
        visible=False,
    )

    def __init__(self, *args, device=None, allowed_vc_member_ids=None, **kwargs):
        super().__init__(*args, device=device, **kwargs)
        # Cache VC members once so render_device_selection doesn't re-query for
        # every row in large module tables.
        self._vc_members = []
        if hasattr(self.device, "virtual_chassis") and self.device.virtual_chassis:
            members = self.device.virtual_chassis.members.all()
            if allowed_vc_member_ids is not None:
                members = members.filter(pk__in=allowed_vc_member_ids)
            self._vc_members = list(members)
            self.columns.show("device_selection")

    def render_device_selection(self, value, record):
        selected_device_id = record.get("selected_device_id") or self.device.id
        ent_index = record.get("ent_physical_index", "")
        # The verify grant signs the page table's rows of this subtree; the grant field carries a verified retarget.
        verify_rows = record.get("verify_rows")
        # The verify view reads no target from the grant, so the client-readable token never names a hidden member.
        verify_record = {**record, "selected_device_id": self.device.pk}
        verify_binding = (
            self.grant(ACTION_VERIFY_MODULE, verify_record, rows=[[index] for index in dict.fromkeys(verify_rows)])
            if self.grant_index(record) and verify_rows is not None
            else ""
        )
        selection_grant = (
            format_html(
                '<input type="hidden" name="selection_grant_{}" value="{}">',
                ent_index,
                record.get("selection_grant", ""),
            )
            if self.grant_index(record)
            else ""
        )

        # A row that no member reported names no member, so a pick of any member, the page device too, runs the verify.
        shown_member_id = None if record.get("member_unattributed") else selected_device_id
        options = render_vc_member_options(self._vc_members, shown_member_id)
        # A row on a member the user may not view names no member.
        if not any(str(member.pk) == str(shown_member_id) for member in self._vc_members):
            options = format_html('<option value="" selected>Select a member</option>{}', options)
        return format_html(
            '<select name="device_selection_{0}" id="device_selection_{0}" '
            'class="form-select vc-member-select" data-module="{0}" data-row-id="{0}"'
            ' data-verify-binding="{1}">{2}</select>{3}',
            ent_index,
            verify_binding,
            options,
            selection_grant,
        )

    def format_module_data(self, record):
        formatted = super().format_module_data(record)
        if hasattr(self.device, "virtual_chassis") and self.device.virtual_chassis:
            formatted["device_selection"] = str(self.render_device_selection(record.get("selected_device_id"), record))
        return formatted

    class Meta(LibreNMSModuleTable.Meta):
        sequence = [
            "selection",
            "device_selection",
            "name",
            "model",
            "serial",
            "description",
            "item_class",
            "module_bay",
            "module_type",
            "status",
            "actions",
        ]
