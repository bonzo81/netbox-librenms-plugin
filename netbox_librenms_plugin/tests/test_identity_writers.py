"""
Guard which code writes NetBox or LibreNMS fields in the views that read an identity row.

Each call of a field sink in these modules comes from a registered writer. A new writer fails here until
someone decides how it checks its LibreNMS row. The guard reads only the named modules and sinks.
"""

import ast
import inspect
from pathlib import Path

import pytest

from netbox_librenms_plugin.platform_versions import apply_platform
from netbox_librenms_plugin.server_mappings import (
    assign_own,
    attach_oob,
    convert_legacy,
    link_import,
    merge_links,
    promote_to_host,
)
from netbox_librenms_plugin.views.imports.actions import _save_device, _save_merge_group
from netbox_librenms_plugin.views.sync.device_fields import _write_device_field, _write_device_serial
from netbox_librenms_plugin.views.sync.devices import _push_location

VIEWS = Path(__file__).parents[1] / "views"
SINKS = {
    "_push_location",
    "_save_device",
    "_save_fields",
    "_save_merge_group",
    "_write_device_field",
    "_write_device_serial",
    "apply_platform",
    "update_device_field",
    "update_existing_row",
}

# A sink that requires a CheckedRow, or a locked callback that calls recheck().
CHECKED = "checked row"
# A sink that requires the verdict of each LibreNMS ID that it moves.
VERDICTS = "verdicts of the moved IDs"
# The caller decided its checked row again under the lock, in the same transaction.
AFTER_RECHECK = "after recheck in the same transaction"
# No LibreNMS fact of the host row reaches the write.
NO_ROW = "no host row"

WRITERS = {
    ("sync/device_fields.py", "AssignVCSerialView._assign_member_serial", "update_existing_row"): CHECKED,
    ("sync/device_fields.py", "ConvertLegacyLibreNMSIdView.post", "update_existing_row"): CHECKED,
    ("sync/device_fields.py", "CreateAndAssignPlatformView.post", "apply_platform"): CHECKED,
    ("sync/device_fields.py", "UpdateDeviceNameView.post", "_write_device_field"): CHECKED,
    ("sync/device_fields.py", "UpdateDevicePlatformView.post", "apply_platform"): CHECKED,
    ("sync/device_fields.py", "UpdateDeviceSerialView.post", "_write_device_serial"): CHECKED,
    ("sync/device_fields.py", "UpdateDeviceTypeView.post", "_write_device_field"): CHECKED,
    ("sync/device_fields.py", "_write_device_field", "update_existing_row"): CHECKED,
    ("sync/device_fields.py", "_write_device_serial", "update_existing_row"): CHECKED,
    ("sync/devices.py", "UpdateDeviceLocationView.post", "_push_location"): CHECKED,
    ("sync/devices.py", "_push_location", "update_device_field"): CHECKED,
    ("imports/actions.py", "CreatePlatformFromImportView.post", "apply_platform"): CHECKED,
    ("imports/actions.py", "AddAsOOBView._attach_oob_ip", "update_existing_row"): AFTER_RECHECK,
    ("imports/actions.py", "AddAsOOBView.post", "_save_device"): CHECKED,
    ("imports/actions.py", "DeviceConflictActionView._write_fields", "_save_device"): CHECKED,
    ("imports/actions.py", "DeviceConflictActionView._write_host", "_save_device"): CHECKED,
    ("imports/actions.py", "DeviceConflictActionView._write_platform", "apply_platform"): CHECKED,
    ("imports/actions.py", "PromoteToHostView.post", "_save_device"): CHECKED,
    ("imports/actions.py", "_save_device", "_save_fields"): CHECKED,
    ("imports/actions.py", "MergeNetBoxDevicesView.post", "_save_merge_group"): VERDICTS,
    ("imports/actions.py", "_save_merge_group.save_group", "_save_fields"): VERDICTS,
    ("imports/actions.py", "_write_mapping_rows", "update_existing_row"): NO_ROW,
}


def sink_calls(source):
    """Return ``(writer, sink)`` of each sink call; the writer is the qualified name of its function."""
    calls = set()

    def visit(node, scope):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                visit(child, (*scope, child.name))
                continue
            if isinstance(child, ast.Call):
                name = getattr(child.func, "id", None) or getattr(child.func, "attr", None)
                if name in SINKS:
                    calls.add((".".join(scope), name))
            visit(child, scope)

    visit(ast.parse(source), ())
    return calls


def test_every_field_sink_call_comes_from_a_registered_writer():
    """A new call needs an entry, and an entry without its call must go."""
    modules = sorted({module for module, _writer, _sink in WRITERS})
    found = {(module, *call) for module in modules for call in sink_calls((VIEWS / module).read_text(encoding="utf-8"))}

    assert found == set(WRITERS)


@pytest.mark.parametrize(
    ("source", "call"),
    [
        (
            "class NewSyncView:\n    def post(self):\n        update_existing_row(rows, lambda row: None)\n",
            ("NewSyncView.post", "update_existing_row"),
        ),
        ("def push(api):\n    api.update_device_field(1, {})\n", ("push", "update_device_field")),
        ("def outer():\n    def inner():\n        return _save_device(row, [])\n", ("outer.inner", "_save_device")),
    ],
)
def test_the_guard_sees_a_planted_writer(source, call):
    assert sink_calls(source) == {call}


@pytest.mark.parametrize(
    ("sink", "requirement"),
    [
        (_write_device_field, "checked"),
        (_write_device_serial, "checked"),
        (apply_platform, "checked"),
        (_push_location, "checked"),
        (_save_device, "checked"),
        (_save_merge_group, "verdicts"),
        (assign_own, "verdict"),
        (link_import, "verdict"),
        (attach_oob, "verdict"),
        (convert_legacy, "verdict"),
        (promote_to_host, "verdicts"),
        (merge_links, "verdicts"),
    ],
)
def test_a_binding_or_a_field_write_cannot_be_called_without_its_check(sink, requirement):
    parameters = inspect.signature(sink).parameters.values()
    positional = [
        object() for item in parameters if item.kind is item.POSITIONAL_OR_KEYWORD and item.default is item.empty
    ]
    named = {item.name: None for item in parameters if item.kind is item.KEYWORD_ONLY and item.name != requirement}

    with pytest.raises(TypeError, match=f"'{requirement}'"):
        sink(*positional, **named)
