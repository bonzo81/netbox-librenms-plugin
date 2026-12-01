"""
Virtual Chassis member numbering rules through the import, its previews, its caches and module sync.

LibreNMS reports Cisco stack members from 0, and Cisco numbers its switches from 1. A rule of the
imported DeviceType decides the NetBox ``vc_position``. The LibreNMS HTTP boundary is a real
loopback server; everything else is the real ORM, views and cache.
"""

import copy
import re

import pytest
from django.urls import reverse

from netbox_librenms_plugin.data_shapes.envelope import unwrap_response
from netbox_librenms_plugin.sync_cache import SyncCacheConsistency, SyncTab
from netbox_librenms_plugin.tests.conftest import _shared_infra, make_superuser
from netbox_librenms_plugin.tests.recordings import load_recording
from netbox_librenms_plugin.tests.test_bulk_import_job_control import _libre_device

pytestmark = pytest.mark.django_db

CISCO = "cisco-stackwise-3member"
JUNIPER = "juniper-vc-2member"
# The recorded hardware and chassis model of the Cisco stack.
CISCO_MODEL = "MODEL-f93a92"


def _cisco_type(model=CISCO_MODEL, slug="cisco"):
    from dcim.models import DeviceType, Manufacturer

    manufacturer, _ = Manufacturer.objects.get_or_create(slug=slug, defaults={"name": slug.title()})
    device_type, _ = DeviceType.objects.get_or_create(
        manufacturer=manufacturer, model=model, defaults={"slug": f"{slug}-{model}".lower()}
    )
    return device_type


def _rule(mode="one_based", manufacturer=None, pattern=""):
    from netbox_librenms_plugin.models import VCMemberNumberingRule

    return VCMemberNumberingRule.objects.create(
        manufacturer=manufacturer, device_type_pattern=pattern, numbering_mode=mode
    )


def _reported_device(recording):
    device_id = recording["device_id"]
    return unwrap_response(recording["responses"][f"GET /api/v0/devices/{device_id}"])[1]["devices"][0]


def _serve(server, recording, tag, hardware):
    """Load *recording* on *server* under a device row named after *tag*; return the row."""
    site, _mfr, _dt, _role = _shared_infra()
    device_id = recording["device_id"]
    row = _libre_device(
        device_id, f"{tag}-{device_id}", hardware=hardware, serial=_reported_device(recording)["serial"]
    )
    row["location"] = site.name
    server.load_recording(recording)
    server.register(f"/api/v0/devices/{device_id}", {"status": "ok", "devices": [row]}, method="GET")
    return row


def _bulk_import(rows, mappings=None):
    """Import *rows* through the shared bulk importer, as the import view and the background job do."""
    from netbox_librenms_plugin.import_utils.bulk_import import bulk_import_devices_shared

    site, _mfr, _dt, role = _shared_infra()
    return bulk_import_devices_shared(
        [row["device_id"] for row in rows],
        server_key="default",
        manual_mappings_per_device={
            row["device_id"]: {
                "site_id": site.pk,
                "device_role_id": role.pk,
                **(mappings or {}).get(row["device_id"], {}),
            }
            for row in rows
        },
        libre_devices_cache={row["device_id"]: row for row in rows},
        user=make_superuser("vc-numbering-importer"),
    )


def _chassis(row):
    from dcim.models import VirtualChassis

    chassis = VirtualChassis.objects.get(domain=f"librenms-default-{row['device_id']}")
    return chassis, {member.vc_position: member for member in chassis.members.all()}


def _cisco_recording(positions=None):
    """Return the Cisco recording; *positions* replaces the reported member positions in row order."""
    recording = copy.deepcopy(load_recording(CISCO))
    if positions is not None:
        for key, value in recording["responses"].items():
            if "/inventory/" in key:
                rows = [row for row in unwrap_response(value)[1]["inventory"] if row["entPhysicalClass"] == "chassis"]
                for row, position in zip(rows, positions if rows else (), strict=True):
                    row["entPhysicalParentRelPos"] = position
    return recording


def test_a_numbering_refusal_carries_only_a_fixed_text():
    """The modules verify answer shows the refusal text, so the exception cannot carry text from elsewhere."""
    from netbox_librenms_plugin.import_utils.virtual_chassis import (
        VC_NUMBERING_MISMATCH,
        VCNumberingError,
        numbering_refusal_text,
    )

    with pytest.raises(ValueError):
        VCNumberingError("member 2 holds serial ABC123")
    # An equal text of its own: the answer is the constant, not the text that the exception carries.
    carried = VC_NUMBERING_MISMATCH.encode().decode()
    assert carried is not VC_NUMBERING_MISMATCH
    assert numbering_refusal_text(VCNumberingError(carried)) is VC_NUMBERING_MISMATCH


def test_the_all_inventory_fallback_reads_containment_by_the_number_rule(live_librenms):
    """The filtered child request returns nothing, and /all reports the switches below "01"; that is root 1."""
    from netbox_librenms_plugin.import_utils.virtual_chassis import detect_virtual_chassis_from_inventory
    from netbox_librenms_plugin.serial_identity import SerialRules

    recording = _cisco_recording()
    device_id = recording["device_id"]
    responses = recording["responses"]
    children_key = f"GET /api/v0/inventory/{device_id}?entPhysicalContainedIn=1"
    children = unwrap_response(responses[children_key])[1]["inventory"]
    responses[children_key] = {"status": "ok", "inventory": []}
    roots = unwrap_response(responses[f"GET /api/v0/inventory/{device_id}?entPhysicalContainedIn=0"])[1]["inventory"]
    padded = [{**row, "entPhysicalContainedIn": "01"} for row in children]
    responses[f"GET /api/v0/inventory/{device_id}/all"] = {"status": "ok", "inventory": [*roots, *padded]}
    _serve(live_librenms.server, recording, "contained-in-padded", CISCO_MODEL)

    detected = detect_virtual_chassis_from_inventory(live_librenms.api, device_id, serial_rules=SerialRules.load())

    assert detected["is_stack"] is True
    assert detected["member_count"] == len([row for row in children if row["entPhysicalClass"] == "chassis"])


class TestImport:
    """A1, A2, A4: the import writes the numbers that the DeviceType's rule gives."""

    def test_a_cisco_stack_reported_from_zero_imports_its_members_from_one(self, live_librenms):
        from netbox_librenms_plugin.utils import get_virtual_chassis_member

        cisco_type = _cisco_type()
        _rule(manufacturer=cisco_type.manufacturer)
        recording = _cisco_recording()
        row = _serve(live_librenms.server, recording, "cisco-one-based", CISCO_MODEL)

        result = _bulk_import([row])

        assert result["failed"] == []
        assert result["virtual_chassis_created"] == 1
        chassis, members = _chassis(row)
        assert sorted(members) == [1, 2, 3]
        assert [members[position].serial for position in (1, 2, 3)] == recording["expected"]["virtual_chassis"][
            "member_serials"
        ]
        assert {position: member.name for position, member in members.items()} == {
            position: f"{row['hostname']}-M{position}" for position in (1, 2, 3)
        }
        assert chassis.master.vc_position == 1
        # A4: the first number of a Cisco port name is the switch that owns the port.
        assert get_virtual_chassis_member(chassis.master, "GigabitEthernet1/0/1") == members[1]
        assert get_virtual_chassis_member(members[1], "GigabitEthernet3/0/1") == members[3]

    def test_an_interface_sync_writes_a_cisco_port_to_the_switch_its_name_names(self, client, live_librenms):
        """A4 through the writer: Gi2/0/1 goes to the member at 2, and Gi1/0/1 to the member at 1, not to 0's."""
        from dcim.models import Interface

        from netbox_librenms_plugin.tests.interface_sync_post_helpers import post_interface_sync, seed_ports, sync_port

        cisco_type = _cisco_type()
        _rule(manufacturer=cisco_type.manufacturer)
        recording = _cisco_recording()
        row = _serve(live_librenms.server, recording, "cisco-ports", CISCO_MODEL)
        _bulk_import([row])
        chassis, _members = _chassis(row)
        # LibreNMS reports switch 1 at 0 and switch 2 at 1.
        switch_1, switch_2 = recording["expected"]["virtual_chassis"]["member_serials"][:2]
        seed_ports(chassis.master, [sync_port(9101, "GigabitEthernet1/0/1"), sync_port(9102, "GigabitEthernet2/0/1")])
        client.force_login(make_superuser("vc-numbering-ports"))

        response = post_interface_sync(client, chassis.master, [9101, 9102], htmx=False)

        assert response.status_code == 302
        assert {
            interface.name: interface.device.serial for interface in Interface.objects.filter(name__endswith="/0/1")
        } == {"GigabitEthernet1/0/1": switch_1, "GigabitEthernet2/0/1": switch_2}

    def test_the_single_row_import_button_numbers_the_stack_from_one(self, client, live_librenms):
        """The row button posts one selected row to the bulk import view, which runs the shared importer."""
        cisco_type = _cisco_type()
        _rule(manufacturer=cisco_type.manufacturer)
        row = _serve(live_librenms.server, _cisco_recording(), "cisco-button", CISCO_MODEL)
        _site, _mfr, _dt, role = _shared_infra()
        client.force_login(make_superuser("vc-numbering-button"))

        response = client.post(
            reverse("plugins:netbox_librenms_plugin:bulk_import_devices"),
            {"select": [str(row["device_id"])], "server_key": "default", f"role_{row['device_id']}": str(role.pk)},
            headers={"HX-Request": "true"},
        )

        assert response.status_code == 200
        _chassis_row, members = _chassis(row)
        assert sorted(members) == [1, 2, 3]

    def test_a_batch_numbers_each_stack_by_its_own_device_type(self, live_librenms):
        """A2: the Cisco rule leaves a Juniper Virtual Chassis at its reported 0 and 1."""
        cisco_type = _cisco_type()
        _rule(manufacturer=cisco_type.manufacturer)
        _site, _mfr, generic_type, _role = _shared_infra()
        cisco_row = _serve(live_librenms.server, _cisco_recording(), "batch-cisco", CISCO_MODEL)
        juniper_row = _serve(live_librenms.server, load_recording(JUNIPER), "batch-juniper", generic_type.model)

        result = _bulk_import([cisco_row, juniper_row])

        assert result["failed"] == []
        assert result["virtual_chassis_created"] == 2
        assert sorted(_chassis(cisco_row)[1]) == [1, 2, 3]
        assert sorted(_chassis(juniper_row)[1]) == [0, 1]

    def test_without_a_rule_a_stack_keeps_its_reported_numbers(self, live_librenms):
        _cisco_type()
        row = _serve(live_librenms.server, _cisco_recording(), "cisco-no-rule", CISCO_MODEL)

        _bulk_import([row])

        assert sorted(_chassis(row)[1]) == [0, 1, 2]

    @pytest.mark.parametrize(
        ("reported", "stored"), [((1, 2, 3), [1, 2, 3]), ((0, 2, 4), [1, 3, 5]), ((2, 4, 6), [2, 4, 6])]
    )
    def test_number_from_1_shifts_only_a_stack_numbered_from_0(self, live_librenms, reported, stored):
        cisco_type = _cisco_type()
        _rule(manufacturer=cisco_type.manufacturer)
        row = _serve(live_librenms.server, _cisco_recording(reported), f"cisco-{reported[0]}", CISCO_MODEL)

        _bulk_import([row])

        assert sorted(_chassis(row)[1]) == stored

    @pytest.mark.parametrize(
        ("matched_mode", "override_mode", "stored"),
        [("one_based", "reported", [0, 1, 2]), ("reported", "one_based", [1, 2, 3])],
    )
    def test_a_device_type_override_numbers_the_stack_by_the_override_rule(
        self, live_librenms, matched_mode, override_mode, stored
    ):
        """The validation numbered the stack for the matched type; the import numbers it again, once."""
        matched = _cisco_type()
        override = _cisco_type(model="C9300-48P")
        _rule(matched_mode, matched.manufacturer, pattern=CISCO_MODEL)
        _rule(override_mode, override.manufacturer, pattern="C9300-48P")
        row = _serve(live_librenms.server, _cisco_recording(), f"override-{override_mode}", CISCO_MODEL)

        result = _bulk_import([row], {row["device_id"]: {"device_type_id": override.pk}})

        assert result["failed"] == []
        chassis, members = _chassis(row)
        assert sorted(members) == stored
        assert {member.device_type_id for member in members.values()} == {override.pk}

    def test_a_device_type_override_names_the_members_by_the_override_numbering(self, live_librenms):
        """Reported numbers give two members one name; the override's numbering names them apart, so it imports."""
        from netbox_librenms_plugin.models import LibreNMSSettings

        plugin_settings = LibreNMSSettings.objects.order_by("pk").first() or LibreNMSSettings()
        plugin_settings.vc_member_name_pattern = "-{position}{serial}"
        plugin_settings.save()
        matched = _cisco_type()
        override = _cisco_type(model="C9300-48P")
        _rule("reported", matched.manufacturer, pattern=CISCO_MODEL)
        _rule("one_based", override.manufacturer, pattern="C9300-48P")
        recording = _cisco_recording((0, 1, 12))
        for value in recording["responses"].values():
            rows = [
                row for row in unwrap_response(value)[1].get("inventory", []) if row["entPhysicalClass"] == "chassis"
            ]
            # Members 1 and 12 get the suffixes "-123ABC" and "-123ABC" under the reported numbers.
            for row, serial in zip(rows[1:], ("23ABC", "3ABC"), strict=True) if rows else ():
                row["entPhysicalSerialNum"] = serial
        row = _serve(live_librenms.server, recording, "override-names", CISCO_MODEL)

        refused = _bulk_import([row])
        imported = _bulk_import([row], {row["device_id"]: {"device_type_id": override.pk}})

        assert [failure["device_id"] for failure in refused["failed"]] == [row["device_id"]]
        assert imported["failed"] == []
        assert sorted(_chassis(row)[1]) == [1, 2, 13]

    def test_a_number_outside_the_vc_position_range_imports_nothing(self, live_librenms):
        from dcim.models import Device

        from netbox_librenms_plugin.import_utils.virtual_chassis import VC_NUMBERING_INVALID

        cisco_type = _cisco_type()
        _rule(manufacturer=cisco_type.manufacturer)
        top = Device._meta.get_field("vc_position").validators[-1].limit_value
        row = _serve(live_librenms.server, _cisco_recording((0, 1, top)), "cisco-overflow", CISCO_MODEL)

        result = _bulk_import([row])

        assert [failure["device_id"] for failure in result["failed"]] == [row["device_id"]]
        # The numbering refusal, not a generic detection failure.
        assert VC_NUMBERING_INVALID in result["failed"][0]["error"]
        assert not Device.objects.filter(name__startswith="cisco-overflow").exists()

    def test_a_broken_stored_rule_imports_nothing_and_never_falls_back_to_a_broader_rule(self, live_librenms):
        from dcim.models import Device

        from netbox_librenms_plugin.models import VCMemberNumberingRule

        cisco_type = _cisco_type()
        _rule("reported", cisco_type.manufacturer)
        VCMemberNumberingRule.objects.bulk_create(
            [
                VCMemberNumberingRule(
                    manufacturer=cisco_type.manufacturer, device_type_pattern="MODEL-(", numbering_mode="one_based"
                )
            ]
        )
        row = _serve(live_librenms.server, _cisco_recording(), "cisco-broken-rule", CISCO_MODEL)

        result = _bulk_import([row])

        assert [failure["device_id"] for failure in result["failed"]] == [row["device_id"]]
        assert not Device.objects.filter(name__startswith="cisco-broken-rule").exists()


class TestProjection:
    """The one projection reads only the reported numbers, so a second projection changes nothing."""

    def test_projecting_a_projected_stack_again_gives_the_same_numbers(self):
        from netbox_librenms_plugin.import_utils.virtual_chassis import project_vc_members

        members = [
            {"index": 100 + position, "inventory_position": position, "position": position, "serial": f"S{position}"}
            for position in (0, 1, 2)
        ]

        once = project_vc_members(members, "one_based")
        twice = project_vc_members(once, "one_based")

        assert [member["position"] for member in once] == [1, 2, 3]
        assert twice == once
        assert [member["position"] for member in members] == [0, 1, 2]

    @pytest.mark.parametrize(
        "positions",
        [(0, 0), (0, None), (-1, 0), (True, 1), ("1", 2)],
        ids=["shared", "missing", "negative", "bool", "text"],
    )
    def test_a_malformed_source_vector_is_refused(self, positions):
        from netbox_librenms_plugin.import_utils.virtual_chassis import (
            VC_NUMBERING_INVALID,
            VCNumberingError,
            project_vc_members,
        )

        members = [{"index": number, "inventory_position": position} for number, position in enumerate(positions, 1)]
        with pytest.raises(VCNumberingError, match=re.escape(VC_NUMBERING_INVALID)):
            project_vc_members(members, "reported")

    @pytest.mark.parametrize("indexes", [(100, 100), (100, None), (100, 0)], ids=["shared", "missing", "zero"])
    def test_a_member_without_its_own_entity_index_is_refused(self, indexes):
        """A member is known by its ENTITY index, so a missing or shared one is no known stack."""
        from netbox_librenms_plugin.import_utils.virtual_chassis import (
            VC_NUMBERING_UNRECOGNIZED,
            VCNumberingError,
            project_vc_members,
        )

        members = [{"index": index, "inventory_position": position} for position, index in enumerate(indexes)]
        with pytest.raises(VCNumberingError, match=re.escape(VC_NUMBERING_UNRECOGNIZED)):
            project_vc_members(members, "reported")

    def test_a_stored_mode_that_is_no_choice_is_refused(self):
        from netbox_librenms_plugin.import_utils.virtual_chassis import (
            VC_NUMBERING_RULE_INVALID,
            VCNumberingError,
            project_vc_members,
        )

        with pytest.raises(VCNumberingError, match=re.escape(VC_NUMBERING_RULE_INVALID)):
            project_vc_members(
                [{"index": 1, "inventory_position": 0}, {"index": 2, "inventory_position": 1}], "zero_based"
            )


def _validation(api, row, **options):
    from netbox_librenms_plugin.import_utils.device_operations import validate_device_for_import

    return validate_device_for_import(row, api=api, server_key=api.server_key, include_vc_detection=True, **options)


class TestPreviews:
    """A3: every preview shows the numbers and names that the import writes."""

    def test_the_table_the_details_dialog_and_the_confirmation_show_what_the_import_writes(self, client, live_librenms):
        import json
        from html import unescape

        from netbox_librenms_plugin.tables.device_status import DeviceImportTable

        cisco_type = _cisco_type()
        _rule(manufacturer=cisco_type.manufacturer)
        row = _serve(live_librenms.server, _cisco_recording(), "cisco-preview", CISCO_MODEL)
        _site, _mfr, _dt, role = _shared_infra()
        client.force_login(make_superuser("vc-numbering-preview"))

        validation = _validation(live_librenms.api, row)
        table_payload = DeviceImportTable._build_vc_attributes(validation, row)
        table = json.loads(unescape(table_payload.split('data-vc-info="')[1].split('"')[0]))
        details = client.get(
            reverse("plugins:netbox_librenms_plugin:device_vc_details", args=[row["device_id"]]),
            {"server_key": "default"},
        ).context["vc_data"]
        confirm = client.post(
            reverse("plugins:netbox_librenms_plugin:bulk_import_confirm"),
            {"select": [str(row["device_id"])], "server_key": "default", f"role_{row['device_id']}": str(role.pk)},
        ).context["devices"][0]["validation"]["virtual_chassis"]
        _bulk_import([row])

        _chassis_row, members = _chassis(row)
        written = sorted((position, member.name) for position, member in members.items())
        assert sorted((m["position"], m["suggested_name"]) for m in table["members"]) == written
        assert sorted((m["position"], m["suggested_name"]) for m in details["members"]) == written
        assert sorted((m["position"], m["suggested_name"]) for m in confirm["members"]) == written
        assert [m["position"] for m in details["members"] if m["is_master"]] == [1]

    def test_every_preview_names_members_with_the_naming_of_the_row(self, client, live_librenms):
        """Hostname without its domain, not the sysName: the table, its details link, the confirmation and the import agree."""
        import json
        from html import unescape

        from netbox_librenms_plugin.tables.device_status import DeviceImportTable

        cisco_type = _cisco_type()
        _rule(manufacturer=cisco_type.manufacturer)
        row = _serve(live_librenms.server, _cisco_recording(), "naming", CISCO_MODEL)
        row.update(hostname="naming-stack.example.com", sysName="sysname-stack.example.com")
        live_librenms.server.register(
            f"/api/v0/devices/{row['device_id']}", {"status": "ok", "devices": [row]}, method="GET"
        )
        naming = {"use_sysname": False, "strip_domain": True}
        _site, _mfr, _dt, role = _shared_infra()
        user = make_superuser("vc-numbering-naming")
        client.force_login(user)

        validation = _validation(live_librenms.api, row, **naming)
        record = {**row, "_validation": validation}
        table = json.loads(
            unescape(
                DeviceImportTable._build_vc_attributes(validation, record).split('data-vc-info="')[1].split('"')[0]
            )
        )
        details_url = unescape(
            DeviceImportTable([record], server_key="default", user=user)
            .render_virtual_chassis(None, record)
            .split('hx-get="')[1]
            .split('"')[0]
        )
        details = client.get(details_url).context["vc_data"]
        confirm = client.post(
            reverse("plugins:netbox_librenms_plugin:bulk_import_confirm"),
            {
                "select": [str(row["device_id"])],
                "server_key": "default",
                f"role_{row['device_id']}": str(role.pk),
                "use_sysname": "false",
                "strip_domain": "true",
            },
        ).context["devices"][0]["validation"]["virtual_chassis"]
        from netbox_librenms_plugin.import_utils.bulk_import import bulk_import_devices_shared

        bulk_import_devices_shared(
            [row["device_id"]],
            server_key="default",
            sync_options=naming,
            manual_mappings_per_device={row["device_id"]: {"site_id": _site.pk, "device_role_id": role.pk}},
            libre_devices_cache={row["device_id"]: row},
            user=user,
        )

        _chassis_row, members = _chassis(row)
        written = sorted((position, member.name) for position, member in members.items())
        assert written == [(position, f"naming-stack-M{position}") for position in (1, 2, 3)]
        for preview in (table, details, confirm):
            assert sorted((m["position"], m["suggested_name"]) for m in preview["members"]) == written

    def test_the_details_dialog_names_members_with_the_live_naming_controls(self, client, live_librenms):
        """The user turns on sysName after the table renders; the dialog follows the controls, not the row's URL."""
        from html import unescape
        from urllib.parse import urlencode

        from netbox_librenms_plugin.import_plan import IMPORT_NAMING_INCLUDE
        from netbox_librenms_plugin.tables.device_status import DeviceImportTable

        cisco_type = _cisco_type()
        _rule(manufacturer=cisco_type.manufacturer)
        row = _serve(live_librenms.server, _cisco_recording(), "live-naming", CISCO_MODEL)
        row.update(hostname="live-stack.example.com", sysName="live-sysname.example.com")
        live_librenms.server.register(
            f"/api/v0/devices/{row['device_id']}", {"status": "ok", "devices": [row]}, method="GET"
        )
        user = make_superuser("vc-numbering-live-naming")
        client.force_login(user)
        validation = _validation(live_librenms.api, row, use_sysname=False, strip_domain=True)
        record = {**row, "_validation": validation}
        button = str(DeviceImportTable([record], server_key="default", user=user).render_virtual_chassis(None, record))
        assert f'hx-include="{IMPORT_NAMING_INCLUDE}"' in button

        # htmx adds the hidden "off" input and the checked box of each included control.
        live = {"use-sysname-toggle": ["off", "on"], "strip-domain-toggle": ["off", "on"]}
        details_url = unescape(button.split('hx-get="')[1].split('"')[0])
        details = client.get(f"{details_url}&{urlencode(live, doseq=True)}").context["vc_data"]

        assert sorted(member["suggested_name"] for member in details["members"]) == [
            f"live-sysname-M{position}" for position in (1, 2, 3)
        ]

    def test_without_a_device_type_the_numbers_are_unavailable(self, live_librenms):
        row = _serve(live_librenms.server, _cisco_recording(), "cisco-no-type", "UNMATCHED-HARDWARE")

        vc = _validation(live_librenms.api, row)["virtual_chassis"]

        assert vc["is_stack"] is True
        assert vc["numbering_available"] is False
        assert {member["position"] for member in vc["members"]} == {None}

    def test_a_numbering_error_blocks_the_row_and_names_no_rule(self, client, live_librenms):
        """The validation is cached and shown to any import user, so its refusal names no rule, field or value."""
        from netbox_librenms_plugin.models import VCMemberNumberingRule

        cisco_type = _cisco_type()
        (broken,) = VCMemberNumberingRule.objects.bulk_create(
            [VCMemberNumberingRule(manufacturer=cisco_type.manufacturer, device_type_pattern="(SECRET-MARKER")]
        )
        row = _serve(live_librenms.server, _cisco_recording(), "cisco-preview-error", CISCO_MODEL)
        client.force_login(make_superuser("vc-numbering-preview-error"))

        validation = _validation(live_librenms.api, row)
        details = client.get(
            reverse("plugins:netbox_librenms_plugin:device_vc_details", args=[row["device_id"]]),
            {"server_key": "default"},
        )

        assert validation["can_import"] is False
        assert validation["virtual_chassis"]["numbering_error"] in validation["issues"]
        assert {member["position"] for member in validation["virtual_chassis"]["members"]} == {None}
        assert details.context["vc_data"]["numbering_error"]
        for text in (validation["virtual_chassis"]["numbering_error"], details.content.decode()):
            assert "SECRET-MARKER" not in text
            assert broken.get_absolute_url() not in text
            assert "device_type_pattern" not in text

    def test_a_broken_serial_rule_is_not_reported_as_a_broken_numbering_rule(self, client, live_librenms):
        """The master is found by its serial, so a broken serial rule also stops the numbering."""
        from netbox_librenms_plugin.import_utils.virtual_chassis import VC_SERIAL_RULE_INVALID
        from netbox_librenms_plugin.models import NormalizationRule

        NormalizationRule.objects.bulk_create(
            [
                NormalizationRule(
                    scope="serial", match_pattern="(", replacement="", manufacturer=_cisco_type().manufacturer
                )
            ]
        )
        row = _serve(live_librenms.server, _cisco_recording(), "cisco-serial-rule", CISCO_MODEL)
        client.force_login(make_superuser("vc-numbering-serial-rule"))

        details = client.get(
            reverse("plugins:netbox_librenms_plugin:device_vc_details", args=[row["device_id"]]),
            {"server_key": "default"},
        )

        assert details.context["vc_data"]["numbering_error"] == VC_SERIAL_RULE_INVALID


class TestConfirmation:
    """The confirmation shows a numbering-blocked row and does not submit it."""

    def _confirm(self, client, rows):
        _site, _mfr, _dt, role = _shared_infra()
        client.force_login(make_superuser("vc-numbering-confirm"))
        response = client.post(
            reverse("plugins:netbox_librenms_plugin:bulk_import_confirm"),
            {
                "select": [str(row["device_id"]) for row in rows],
                "server_key": "default",
                **{f"role_{row['device_id']}": str(role.pk) for row in rows},
            },
        )
        assert response.status_code == 200
        return response.content.decode()

    def _broken_cisco_rule(self):
        from netbox_librenms_plugin.models import VCMemberNumberingRule

        VCMemberNumberingRule.objects.bulk_create(
            [VCMemberNumberingRule(manufacturer=_cisco_type().manufacturer, device_type_pattern="(")]
        )

    def test_a_blocked_row_is_shown_and_not_submitted(self, client, live_librenms):
        self._broken_cisco_rule()
        _site, _mfr, generic_type, _role = _shared_infra()
        blocked = _serve(live_librenms.server, _cisco_recording(), "confirm-blocked", CISCO_MODEL)
        ready = _serve(live_librenms.server, load_recording(JUNIPER), "confirm-ready", generic_type.model)

        body = self._confirm(client, [blocked, ready])

        assert f'name="select" value="{ready["device_id"]}"' in body
        assert f'name="select" value="{blocked["device_id"]}"' not in body
        assert blocked["hostname"] in body
        assert "data-bulk-confirm-submit disabled" not in body
        assert not re.search(r"<code[^>]*>\s*None\b", body)

    def test_a_confirmation_of_only_blocked_rows_cannot_be_submitted(self, client, live_librenms):
        self._broken_cisco_rule()
        blocked = _serve(live_librenms.server, _cisco_recording(), "confirm-only-blocked", CISCO_MODEL)

        body = self._confirm(client, [blocked])

        assert 'name="select"' not in body
        assert "data-bulk-confirm-submit disabled" in body


@pytest.fixture
def caching_librenms(configure_librenms, monkeypatch):
    """A loopback LibreNMS whose import searches the plugin caches."""
    from types import SimpleNamespace

    from netbox_librenms_plugin.librenms_api import LibreNMSAPI
    from netbox_librenms_plugin.tests.mock_librenms_server import MockLibreNMSServer

    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    server = MockLibreNMSServer().start()
    configure_librenms(
        {"default": {"librenms_url": server.url, "api_token": "test-token", "cache_timeout": 300, "verify_ssl": False}}
    )
    try:
        yield SimpleNamespace(server=server, api=LibreNMSAPI(server_key="default"))
    finally:
        server.stop()


def _search(librenms, row):
    """Run the import search for *row* through the shared validation and its cache; return the row's validation."""
    from netbox_librenms_plugin.import_utils.bulk_import import process_device_filters

    librenms.server.register("/api/v0/devices", {"status": "ok", "devices": [row]}, method="GET")
    (found,) = process_device_filters(
        librenms.api, {"hostname": row["hostname"]}, vc_detection_enabled=True, clear_cache=False, show_disabled=True
    )
    return found["_validation"]


def _positions(validation):
    return [member["position"] for member in validation["virtual_chassis"]["members"]]


def _completed_job(librenms, row, user):
    from uuid import uuid4

    from core.models import Job

    from netbox_librenms_plugin.import_utils.cache import fetch_time, store_filter_job_rows

    job = Job.objects.create(
        name="Completed import search",
        user=user,
        job_id=uuid4(),
        status="completed",
        data={
            "filters": {"hostname": row["hostname"]},
            "server_key": librenms.api.server_key,
            "vc_detection_enabled": True,
            "exclude_existing": False,
            "use_sysname": True,
            "strip_domain": False,
        },
    )
    # The results page reads the rows that the job stored, as a finished filter job leaves them.
    store_filter_job_rows(job.pk, [row], {}, fetch_time(), 300)
    return job


def _job_rows(job, user):
    from netbox_librenms_plugin.views.imports.list import LibreNMSImportView

    return LibreNMSImportView()._load_job_results(job.pk, user)


class TestCachedValidations:
    """With warm caches, a search and a completed job show the numbers of the current configuration."""

    def _edits(self):
        """Return ``{name: (setup, edit)}``: each edit changes the rule that numbers the cached Cisco row."""
        from dcim.models import DeviceType

        from netbox_librenms_plugin.models import DeviceTypeMapping

        def rule_deleted():
            rule = _rule(manufacturer=_cisco_type().manufacturer)
            return rule.delete

        def rule_edited():
            rule = _rule(manufacturer=_cisco_type().manufacturer)

            def edit():
                rule.numbering_mode = "reported"
                rule.save()

            return edit

        def mapping_remapped():
            reported = _cisco_type(model="C9300-REPORTED")
            numbered = _cisco_type(model="C9300-NUMBERED")
            _rule("one_based", numbered.manufacturer, pattern="C9300-NUMBERED")
            _rule("reported", reported.manufacturer, pattern="C9300-REPORTED")
            mapping = DeviceTypeMapping.objects.create(librenms_hardware="MAPPED-HARDWARE", netbox_device_type=numbered)

            def edit():
                mapping.netbox_device_type = reported
                mapping.save()

            return edit

        def device_type_renamed():
            cisco_type = _cisco_type()
            _rule("one_based", cisco_type.manufacturer, pattern=CISCO_MODEL)
            _rule("reported", cisco_type.manufacturer, pattern="RENAMED")

            def edit():
                renamed = DeviceType.objects.get(pk=cisco_type.pk)
                renamed.model = "RENAMED"
                renamed.part_number = CISCO_MODEL
                renamed.save()

            return edit

        return {
            "rule-deleted": (rule_deleted, CISCO_MODEL),
            "rule-edited": (rule_edited, CISCO_MODEL),
            "mapping-remapped": (mapping_remapped, "MAPPED-HARDWARE"),
            "device-type-renamed": (device_type_renamed, CISCO_MODEL),
        }

    @pytest.mark.parametrize("change", ["rule-deleted", "rule-edited", "mapping-remapped", "device-type-renamed"])
    def test_a_cached_search_shows_the_numbers_of_the_current_configuration(
        self, caching_librenms, django_capture_on_commit_callbacks, change
    ):
        setup, hardware = self._edits()[change]
        edit = setup()
        row = _serve(caching_librenms.server, _cisco_recording(), f"cached-{change}", hardware)
        assert _positions(_search(caching_librenms, row)) == [1, 2, 3]

        with django_capture_on_commit_callbacks(execute=True):
            edit()

        assert _positions(_search(caching_librenms, row)) == [0, 1, 2]

    def test_a_cached_search_shows_a_rule_edit_that_sends_no_save_signal(self, caching_librenms):
        """A queryset update sends no signal; the search validates every row again, so it shows the new numbers."""
        from netbox_librenms_plugin.models import VCMemberNumberingRule

        rule = _rule(manufacturer=_cisco_type().manufacturer)
        row = _serve(caching_librenms.server, _cisco_recording(), "cached-bulk-rule-edit", CISCO_MODEL)
        assert _positions(_search(caching_librenms, row)) == [1, 2, 3]

        VCMemberNumberingRule.objects.filter(pk=rule.pk).update(numbering_mode="reported")

        assert _positions(_search(caching_librenms, row)) == [0, 1, 2]

    @pytest.mark.parametrize("change", ["rule-deleted", "mapping-remapped", "device-type-renamed"])
    def test_a_completed_job_shows_the_numbers_of_the_current_configuration(
        self, caching_librenms, django_capture_on_commit_callbacks, change
    ):
        setup, hardware = self._edits()[change]
        edit = setup()
        user = make_superuser(f"vc-numbering-job-{change}")
        row = _serve(caching_librenms.server, _cisco_recording(), f"job-{change}", hardware)
        _search(caching_librenms, row)
        job = _completed_job(caching_librenms, row, user)
        (cached,) = _job_rows(job, user)
        assert _positions(cached["_validation"]) == [1, 2, 3]

        with django_capture_on_commit_callbacks(execute=True):
            edit()

        # The job page validates its rows again, so it reads the edited configuration.
        (validated,) = _job_rows(job, user)
        assert _positions(validated["_validation"]) == [0, 1, 2]

    def test_a_repaired_rule_makes_a_blocked_row_importable_again(
        self, caching_librenms, django_capture_on_commit_callbacks
    ):
        from netbox_librenms_plugin.models import VCMemberNumberingRule

        cisco_type = _cisco_type()
        (broken,) = VCMemberNumberingRule.objects.bulk_create(
            [VCMemberNumberingRule(manufacturer=cisco_type.manufacturer, device_type_pattern="(")]
        )
        row = _serve(caching_librenms.server, _cisco_recording(), "cached-repair", CISCO_MODEL)
        blocked = _search(caching_librenms, row)
        assert blocked["virtual_chassis"]["numbering_error"] in blocked["issues"]

        with django_capture_on_commit_callbacks(execute=True):
            broken.device_type_pattern = CISCO_MODEL
            broken.numbering_mode = "one_based"
            broken.save()

        repaired = _search(caching_librenms, row)
        assert repaired["virtual_chassis"].get("numbering_error") is None
        assert not any(issue == blocked["virtual_chassis"]["numbering_error"] for issue in repaired["issues"])
        assert _positions(repaired) == [1, 2, 3]


def test_a_lone_chassis_at_entity_index_0_is_no_stack_in_the_import_preview(caching_librenms):
    """A root at index 0 holds no row, so its containment 0 is no second read that counts the chassis twice."""
    recording = copy.deepcopy(load_recording(CISCO))
    device_id = recording["device_id"]
    chassis = {
        "entPhysicalIndex": 0,
        "entPhysicalContainedIn": 0,
        "entPhysicalClass": "chassis",
        "entPhysicalName": "Chassis",
        "entPhysicalDescr": "Chassis",
        "entPhysicalModelName": CISCO_MODEL,
        "entPhysicalSerialNum": _reported_device(recording)["serial"],
        "entPhysicalParentRelPos": -1,
    }
    responses = recording["responses"]
    for key in [key for key in responses if "/inventory/" in key]:
        del responses[key]
    responses[f"GET /api/v0/inventory/{device_id}?entPhysicalContainedIn=0"] = {"status": "ok", "inventory": [chassis]}
    responses[f"GET /api/v0/inventory/{device_id}/all"] = {"status": "ok", "inventory": [chassis]}
    row = _serve(caching_librenms.server, recording, "lone-chassis-zero", CISCO_MODEL)

    validation = _search(caching_librenms, row)

    assert not validation["virtual_chassis"].get("is_stack")
    assert not validation["virtual_chassis"].get("members")


def test_an_import_refuses_a_stack_whose_member_rows_repeat_an_index(live_librenms):
    """LibreNMS returns Switch 2 twice at index 200, so detection refuses the stack and import writes nothing for it."""
    from dcim.models import Device, VirtualChassis

    from netbox_librenms_plugin.import_utils.device_operations import STACK_DETECTION_FAILED_MESSAGE

    _rule(manufacturer=_cisco_type().manufacturer)
    recording = copy.deepcopy(load_recording(CISCO))
    device_id = recording["device_id"]
    children_key = f"GET /api/v0/inventory/{device_id}?entPhysicalContainedIn=1"
    children = unwrap_response(recording["responses"][children_key])[1]["inventory"]
    second = next(row for row in children if row["entPhysicalIndex"] == 200)
    repeated = [*children, {**second, "entPhysicalSerialNum": ""}]
    recording["responses"][children_key] = {"status": "ok", "inventory": repeated}
    row = _serve(live_librenms.server, recording, "repeated-member", CISCO_MODEL)
    devices_before = Device.objects.count()

    result = _bulk_import([row])

    assert result["virtual_chassis_created"] == 0
    assert [entry["error"] for entry in result["failed"]] == [STACK_DETECTION_FAILED_MESSAGE]
    assert Device.objects.count() == devices_before
    assert not VirtualChassis.objects.filter(domain=f"librenms-default-{device_id}").exists()


def test_an_import_refuses_a_stack_whose_root_index_a_module_row_repeats(live_librenms):
    """A module below the stack root also reports the root index 1, so the parent of each switch is ambiguous."""
    from dcim.models import Device

    _rule(manufacturer=_cisco_type().manufacturer)
    recording = copy.deepcopy(load_recording(CISCO))
    device_id = recording["device_id"]
    children_key = f"GET /api/v0/inventory/{device_id}?entPhysicalContainedIn=1"
    children = unwrap_response(recording["responses"][children_key])[1]["inventory"]
    module = {
        "entPhysicalIndex": 1,
        "entPhysicalContainedIn": 1,
        "entPhysicalClass": "module",
        "entPhysicalName": "Uplink Module",
        "entPhysicalDescr": "Uplink Module",
        "entPhysicalSerialNum": "SN-UPLINK",
        "entPhysicalModelName": "C9300-NM-8X",
    }
    recording["responses"][children_key] = {"status": "ok", "inventory": [*children, module]}
    row = _serve(live_librenms.server, recording, "root-index-repeated", CISCO_MODEL)
    devices_before = Device.objects.count()

    result = _bulk_import([row])

    assert result["virtual_chassis_created"] == 0
    _assert_refused_and_nothing_written(result, device_id, devices_before)


def test_an_import_refuses_a_stack_whose_member_row_has_no_index(live_librenms):
    """Switch 2 comes back twice at index 0, so no index tells the copies apart, and import writes nothing for it."""
    from dcim.models import Device

    _rule(manufacturer=_cisco_type().manufacturer)
    recording = copy.deepcopy(load_recording(CISCO))
    device_id = recording["device_id"]
    children_key = f"GET /api/v0/inventory/{device_id}?entPhysicalContainedIn=1"
    children = unwrap_response(recording["responses"][children_key])[1]["inventory"]
    second = next(row for row in children if row["entPhysicalIndex"] == 200)
    copy_at_0 = {**second, "entPhysicalIndex": 0, "entPhysicalSerialNum": ""}
    recording["responses"][children_key] = {
        "status": "ok",
        "inventory": [row for row in children if row["entPhysicalIndex"] != 200] + [copy_at_0, dict(copy_at_0)],
    }
    row = _serve(live_librenms.server, recording, "indexless-member", CISCO_MODEL)
    devices_before = Device.objects.count()

    result = _bulk_import([row])

    _assert_refused_and_nothing_written(result, device_id, devices_before)


@pytest.mark.parametrize("root_index", ["missing", 0], ids=["missing", "zero"])
def test_an_import_refuses_a_stack_root_without_an_index(live_librenms, root_index):
    """The only root row is the stack with no valid index, so detection proves no standalone device."""
    from dcim.models import Device

    _rule(manufacturer=_cisco_type().manufacturer)
    recording = copy.deepcopy(load_recording(CISCO))
    device_id = recording["device_id"]
    root_key = f"GET /api/v0/inventory/{device_id}?entPhysicalContainedIn=0"
    (root,) = unwrap_response(recording["responses"][root_key])[1]["inventory"]
    del root["entPhysicalIndex"]
    if root_index != "missing":
        root["entPhysicalIndex"] = root_index
    recording["responses"][root_key] = {"status": "ok", "inventory": [root]}
    row = _serve(live_librenms.server, recording, f"indexless-root-{root_index}", CISCO_MODEL)
    devices_before = Device.objects.count()

    result = _bulk_import([row])

    _assert_refused_and_nothing_written(result, device_id, devices_before)


@pytest.mark.parametrize("index", ["missing", "kept"])
@pytest.mark.parametrize("stack", ["stack-root", "junos-root"])
def test_an_import_refuses_a_stack_root_without_a_parent_index(live_librenms, stack, index):
    """The root response holds a row that names a stack but no parent, so no root selection proves a standalone device."""
    from dcim.models import Device

    if stack == "stack-root":
        _rule(manufacturer=_cisco_type().manufacturer)
        recording, hardware = copy.deepcopy(load_recording(CISCO)), CISCO_MODEL
    else:
        _site, _mfr, generic_type, _role = _shared_infra()
        recording, hardware = _junos_fpc_recording(), generic_type.model
    device_id = recording["device_id"]
    root_key = f"GET /api/v0/inventory/{device_id}?entPhysicalContainedIn=0"
    (root,) = unwrap_response(recording["responses"][root_key])[1]["inventory"]
    del root["entPhysicalContainedIn"]
    if index == "missing":
        del root["entPhysicalIndex"]
    recording["responses"][root_key] = {"status": "ok", "inventory": [root]}
    row = _serve(live_librenms.server, recording, f"parentless-{stack}-{index}", hardware)
    devices_before = Device.objects.count()

    result = _bulk_import([row])

    _assert_refused_and_nothing_written(result, device_id, devices_before)


def _junos_fpc_recording(*, repeat_fpc=False, more_fpc_serials=()):
    """Return the Juniper recording as a Junos FPC stack; *repeat_fpc* lists FPC 1 twice, verbatim.

    *more_fpc_serials* adds an FPC at slots 2, 3, ... for each serial.
    """
    recording = copy.deepcopy(load_recording(JUNIPER))
    device_id = recording["device_id"]
    serial = _reported_device(recording)["serial"]
    root = {
        "entPhysicalIndex": 1,
        "entPhysicalContainedIn": 0,
        "entPhysicalClass": "chassis",
        "entPhysicalName": "Virtual Chassis",
        "entPhysicalDescr": "Juniper Virtual Chassis Switch",
        "entPhysicalModelName": "",
        "entPhysicalSerialNum": serial,
    }

    def fpc(index, slot, fpc_serial):
        return {
            "entPhysicalIndex": index,
            "entPhysicalContainedIn": 1,
            "entPhysicalClass": "container",
            "entPhysicalName": "EX4400-24X",
            "entPhysicalDescr": f"FPC: EX4400-24X @ {slot}/*/*",
            "entPhysicalModelName": "",
            "entPhysicalSerialNum": fpc_serial,
            "entPhysicalParentRelPos": slot,
        }

    fpcs = [fpc(120, 0, serial), fpc(121, 1, "SN-FPC-ONE")]
    if repeat_fpc:
        fpcs.append(dict(fpcs[1]))
    fpcs += [fpc(122 + number, 2 + number, extra) for number, extra in enumerate(more_fpc_serials)]
    responses = recording["responses"]
    for key in [key for key in responses if "/inventory/" in key]:
        del responses[key]
    responses[f"GET /api/v0/inventory/{device_id}?entPhysicalContainedIn=0"] = {"status": "ok", "inventory": [root]}
    responses[f"GET /api/v0/inventory/{device_id}?entPhysicalContainedIn=1"] = {"status": "ok", "inventory": fpcs}
    responses[f"GET /api/v0/inventory/{device_id}/all"] = {"status": "ok", "inventory": [root, *fpcs]}
    return recording


@pytest.mark.parametrize("repeat_fpc", [False, True], ids=["stack", "repeated-fpc"])
def test_a_repeated_junos_fpc_row_refuses_the_import_instead_of_a_standalone_device(live_librenms, repeat_fpc):
    """LibreNMS lists FPC 1 twice; that is no proof of a non-stack, so import creates no standalone device."""
    from dcim.models import Device, VirtualChassis

    from netbox_librenms_plugin.import_utils.device_operations import STACK_DETECTION_FAILED_MESSAGE

    _site, _mfr, generic_type, _role = _shared_infra()
    recording = _junos_fpc_recording(repeat_fpc=repeat_fpc)
    row = _serve(live_librenms.server, recording, f"junos-fpc-{repeat_fpc}", generic_type.model)
    devices_before = Device.objects.count()

    result = _bulk_import([row])

    if not repeat_fpc:
        assert (result["failed"], result["virtual_chassis_created"]) == ([], 1)
        return
    assert [entry["error"] for entry in result["failed"]] == [STACK_DETECTION_FAILED_MESSAGE]
    assert Device.objects.count() == devices_before
    assert not VirtualChassis.objects.filter(domain=f"librenms-default-{recording['device_id']}").exists()


@pytest.mark.parametrize("root_index", ["missing", 0], ids=["missing", "zero"])
def test_an_import_refuses_a_junos_virtual_chassis_root_without_an_index(live_librenms, root_index):
    """The only root row is the Junos Virtual Chassis root with no valid index, so detection proves no standalone device."""
    from dcim.models import Device

    _site, _mfr, generic_type, _role = _shared_infra()
    recording = _junos_fpc_recording()
    device_id = recording["device_id"]
    root_key = f"GET /api/v0/inventory/{device_id}?entPhysicalContainedIn=0"
    (root,) = recording["responses"][root_key]["inventory"]
    del root["entPhysicalIndex"]
    if root_index != "missing":
        root["entPhysicalIndex"] = root_index
    row = _serve(live_librenms.server, recording, f"junos-indexless-root-{root_index}", generic_type.model)
    devices_before = Device.objects.count()

    result = _bulk_import([row])

    _assert_refused_and_nothing_written(result, device_id, devices_before)


def test_an_import_keeps_a_plain_chassis_root_without_an_index_a_standalone_device(live_librenms):
    """A chassis root without the Virtual Chassis marker and without an index stays a standalone device."""
    from dcim.models import Device, VirtualChassis

    _site, _mfr, generic_type, _role = _shared_infra()
    recording = _junos_fpc_recording()
    device_id = recording["device_id"]
    (root,) = recording["responses"][f"GET /api/v0/inventory/{device_id}?entPhysicalContainedIn=0"]["inventory"]
    del root["entPhysicalIndex"]
    root["entPhysicalDescr"] = "Juniper EX4400-24X Switch"
    row = _serve(live_librenms.server, recording, "junos-indexless-plain-root", generic_type.model)
    devices_before = Device.objects.count()

    result = _bulk_import([row])

    assert (result["failed"], result["virtual_chassis_created"]) == ([], 0)
    assert Device.objects.count() == devices_before + 1
    assert not VirtualChassis.objects.filter(domain=f"librenms-default-{device_id}").exists()


@pytest.mark.parametrize("root_index", [0, 1])
def test_a_root_response_that_repeats_an_index_refuses_the_import(live_librenms, root_index):
    """Two FPC rows at the top level both report index 121, so no root selection proves a standalone device."""
    from dcim.models import Device

    _site, _mfr, generic_type, _role = _shared_infra()
    recording = _junos_fpc_recording()
    device_id = recording["device_id"]
    responses = recording["responses"]
    (root,) = responses[f"GET /api/v0/inventory/{device_id}?entPhysicalContainedIn=0"]["inventory"]
    fpcs = responses[f"GET /api/v0/inventory/{device_id}?entPhysicalContainedIn=1"]["inventory"]
    top = [{**root, "entPhysicalIndex": root_index}, *({**fpcs[1], "entPhysicalContainedIn": 0} for _copy in range(2))]
    responses[f"GET /api/v0/inventory/{device_id}?entPhysicalContainedIn=0"] = {"status": "ok", "inventory": top}
    responses[f"GET /api/v0/inventory/{device_id}/all"] = {"status": "ok", "inventory": top}
    row = _serve(live_librenms.server, recording, f"junos-root-repeat-{root_index}", generic_type.model)
    devices_before = Device.objects.count()

    result = _bulk_import([row])

    _assert_refused_and_nothing_written(result, device_id, devices_before)


def _assert_refused_and_nothing_written(result, device_id, devices_before):
    from dcim.models import Device, VirtualChassis

    from netbox_librenms_plugin.import_utils.device_operations import STACK_DETECTION_FAILED_MESSAGE

    assert [entry["error"] for entry in result["failed"]] == [STACK_DETECTION_FAILED_MESSAGE]
    assert Device.objects.count() == devices_before
    assert not VirtualChassis.objects.filter(domain=f"librenms-default-{device_id}").exists()


def test_two_fpc_serials_of_one_identity_refuse_the_import(live_librenms):
    """A rule strips "S/N ", so "ABC123" and "S/N ABC123" are one FPC that LibreNMS reported twice."""
    from dcim.models import Device

    from netbox_librenms_plugin.models import NormalizationRule

    NormalizationRule.objects.get_or_create(
        scope="serial", match_pattern=r"^S/N\s+(.+)$", manufacturer=None, defaults={"replacement": r"\1"}
    )
    _site, _mfr, generic_type, _role = _shared_infra()
    recording = _junos_fpc_recording(more_fpc_serials=("S/N SN-FPC-ONE",))
    row = _serve(live_librenms.server, recording, "junos-fpc-one-identity", generic_type.model)
    devices_before = Device.objects.count()

    result = _bulk_import([row])

    _assert_refused_and_nothing_written(result, recording["device_id"], devices_before)


def test_a_member_row_at_the_stack_roots_index_refuses_the_import(live_librenms):
    """Switch 2 reports index 1, the index of the stack root, so its row is no second member row."""
    from dcim.models import Device

    _rule(manufacturer=_cisco_type().manufacturer)
    recording = copy.deepcopy(load_recording(CISCO))
    device_id = recording["device_id"]
    children_key = f"GET /api/v0/inventory/{device_id}?entPhysicalContainedIn=1"
    children = unwrap_response(recording["responses"][children_key])[1]["inventory"]
    recording["responses"][children_key] = {
        "status": "ok",
        "inventory": [{**row, "entPhysicalIndex": 1} if row["entPhysicalIndex"] == 200 else row for row in children],
    }
    row = _serve(live_librenms.server, recording, "member-at-root-index", CISCO_MODEL)
    devices_before = Device.objects.count()

    result = _bulk_import([row])

    _assert_refused_and_nothing_written(result, device_id, devices_before)


def test_a_refused_refresh_under_other_serial_rules_drops_the_cached_non_stack(live_librenms):
    """A non-stack is cached, a rule is added, a refresh refuses a repeated FPC, and the rule is deleted again."""
    from dcim.models import Device

    from netbox_librenms_plugin.import_utils.bulk_import import process_device_filters
    from netbox_librenms_plugin.import_utils.virtual_chassis import get_virtual_chassis_data
    from netbox_librenms_plugin.models import NormalizationRule
    from netbox_librenms_plugin.serial_identity import SerialRules

    _site, _mfr, generic_type, _role = _shared_infra()
    lone = _junos_fpc_recording()
    device_id = lone["device_id"]
    children_key = f"GET /api/v0/inventory/{device_id}?entPhysicalContainedIn=1"
    lone["responses"][children_key]["inventory"] = lone["responses"][children_key]["inventory"][:1]
    _serve(live_librenms.server, lone, "junos-rules-sequence", generic_type.model)
    live_librenms.api.cache_timeout = 300
    assert not get_virtual_chassis_data(live_librenms.api, device_id, serial_rules=SerialRules.load())["is_stack"]
    rule = NormalizationRule.objects.create(scope="serial", match_pattern=r"^TAG-(.+)$", replacement=r"\1")
    row = _serve(
        live_librenms.server, _junos_fpc_recording(repeat_fpc=True), "junos-rules-sequence", generic_type.model
    )
    live_librenms.server.register("/api/v0/devices", {"status": "ok", "devices": [row]}, method="GET")
    process_device_filters(
        live_librenms.api,
        {"hostname": row["hostname"]},
        vc_detection_enabled=True,
        clear_cache=True,
        show_disabled=True,
    )
    rule.delete()
    devices_before = Device.objects.count()

    result = _bulk_import([row])

    _assert_refused_and_nothing_written(result, device_id, devices_before)


def test_a_refused_refresh_of_a_padded_device_id_drops_the_cached_non_stack(live_librenms):
    """A non-stack is cached for device 7, and a refresh that lists the device as "007" refuses a repeated FPC."""
    from dcim.models import Device

    from netbox_librenms_plugin.import_utils.bulk_import import process_device_filters
    from netbox_librenms_plugin.import_utils.virtual_chassis import get_virtual_chassis_data

    _site, _mfr, generic_type, _role = _shared_infra()
    lone = _junos_fpc_recording()
    device_id = lone["device_id"]
    children_key = f"GET /api/v0/inventory/{device_id}?entPhysicalContainedIn=1"
    lone["responses"][children_key]["inventory"] = lone["responses"][children_key]["inventory"][:1]
    _serve(live_librenms.server, lone, "junos-padded-id", generic_type.model)
    live_librenms.api.cache_timeout = 300
    assert not get_virtual_chassis_data(live_librenms.api, device_id)["is_stack"]
    row = _serve(live_librenms.server, _junos_fpc_recording(repeat_fpc=True), "junos-padded-id", generic_type.model)
    padded = {**row, "device_id": f"00{device_id}"}
    live_librenms.server.register("/api/v0/devices", {"status": "ok", "devices": [padded]}, method="GET")
    process_device_filters(
        live_librenms.api,
        {"hostname": row["hostname"]},
        vc_detection_enabled=True,
        clear_cache=True,
        show_disabled=True,
    )
    devices_before = Device.objects.count()

    result = _bulk_import([row])

    _assert_refused_and_nothing_written(result, device_id, devices_before)


def test_a_forced_search_refresh_that_finds_a_repeated_fpc_drops_the_cached_non_stack(live_librenms):
    """The cache holds a non-stack from before; the refresh refuses the repeated FPC, so no import reads the old result."""
    from dcim.models import Device
    from django.core.cache import cache

    from netbox_librenms_plugin.import_utils.bulk_import import process_device_filters
    from netbox_librenms_plugin.import_utils.virtual_chassis import _vc_cache_key, empty_virtual_chassis_data
    from netbox_librenms_plugin.serial_identity import SerialRules

    _site, _mfr, generic_type, _role = _shared_infra()
    recording = _junos_fpc_recording(repeat_fpc=True)
    row = _serve(live_librenms.server, recording, "junos-fpc-warm", generic_type.model)
    live_librenms.api.cache_timeout = 300
    key = _vc_cache_key(live_librenms.api, recording["device_id"], SerialRules.load())
    cache.set(key, empty_virtual_chassis_data(), 300)
    live_librenms.server.register("/api/v0/devices", {"status": "ok", "devices": [row]}, method="GET")
    devices_before = Device.objects.count()

    process_device_filters(
        live_librenms.api,
        {"hostname": row["hostname"]},
        vc_detection_enabled=True,
        clear_cache=True,
        show_disabled=True,
    )
    result = _bulk_import([row])

    _assert_refused_and_nothing_written(result, recording["device_id"], devices_before)
    assert cache.get(key) is None


@pytest.mark.parametrize("module_first", [True, False], ids=["module-first", "chassis-first"])
def test_two_roots_at_the_stack_index_refuse_the_import(live_librenms, module_first):
    """A top-level module and the Junos root both report index 1; the response order must not decide the stack."""
    from dcim.models import Device

    _site, _mfr, generic_type, _role = _shared_infra()
    recording = _junos_fpc_recording()
    device_id = recording["device_id"]
    roots_key = f"GET /api/v0/inventory/{device_id}?entPhysicalContainedIn=0"
    (root,) = recording["responses"][roots_key]["inventory"]
    module = {**root, "entPhysicalClass": "module", "entPhysicalDescr": "Routing Engine", "entPhysicalSerialNum": ""}
    roots = [module, root] if module_first else [root, module]
    recording["responses"][roots_key] = {"status": "ok", "inventory": roots}
    row = _serve(live_librenms.server, recording, f"junos-two-roots-{module_first}", generic_type.model)
    devices_before = Device.objects.count()

    result = _bulk_import([row])

    _assert_refused_and_nothing_written(result, device_id, devices_before)


def test_the_details_dialog_shows_the_detection_refusal(client, live_librenms):
    from netbox_librenms_plugin.import_utils.virtual_chassis import VC_NUMBERING_UNRECOGNIZED

    _site, _mfr, generic_type, _role = _shared_infra()
    row = _serve(live_librenms.server, _junos_fpc_recording(repeat_fpc=True), "junos-details", generic_type.model)
    client.force_login(make_superuser("vc-numbering-details"))

    response = client.get(
        reverse("plugins:netbox_librenms_plugin:device_validation_details", kwargs={"device_id": row["device_id"]}),
        {"server_key": "default"},
        HTTP_HX_REQUEST="true",
    )

    assert response.status_code == 200
    assert VC_NUMBERING_UNRECOGNIZED in response.content.decode()


def _module_refresh(device):
    """POST a Modules refresh for *device* through the real view; return the rendered module context."""
    from netbox_librenms_plugin.tests.test_inventory_class_admission import _refresh

    _response, module_sync = _refresh(device, "default")
    return module_sync


def _module_render(device):
    """Render the Modules tab of *device* from its cached snapshot, as a page load does."""
    from netbox_librenms_plugin.tests.view_test_helpers import make_request
    from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

    view = DeviceModuleTableView()
    request = make_request("get", {"server_key": "default"}, user=make_superuser("vc-numbering-render"))
    view.setup(request)
    return view.get_context_data(request, device, server_key="default")


def _module_html(device):
    """Render the Modules tab fragment of *device* from its cached snapshot; return the HTML."""
    from netbox_librenms_plugin.tests.view_test_helpers import render_module_tab

    return render_module_tab(device, user=make_superuser("vc-numbering-html"))


def _inventory_rows(recording, *, drop_serial_of=None, extra=()):
    """Return the recorded ``/all`` rows, without the serial of the member row *drop_serial_of*, plus *extra*."""
    device_id = recording["device_id"]
    rows = copy.deepcopy(
        unwrap_response(recording["responses"][f"GET /api/v0/inventory/{device_id}/all"])[1]["inventory"]
    )
    for row in rows:
        if row["entPhysicalIndex"] == drop_serial_of:
            row["entPhysicalSerialNum"] = ""
    return [*rows, *extra]


def _board(index, parent):
    return {
        "entPhysicalIndex": index,
        "entPhysicalClass": "module",
        "entPhysicalName": f"Uplink module {index}",
        "entPhysicalDescr": "Uplink module",
        "entPhysicalModelName": "NM-UPLINK",
        "entPhysicalSerialNum": f"NM-SN-{index}",
        "entPhysicalContainedIn": parent,
        "entPhysicalParentRelPos": 1,
    }


class TestModuleAttribution:
    """A5: module sync gives a row the member that import numbered, and refuses when the numbers disagree."""

    def _imported(self, live_librenms, tag):
        cisco_type = _cisco_type()
        rule = _rule(manufacturer=cisco_type.manufacturer)
        recording = _cisco_recording()
        row = _serve(live_librenms.server, recording, tag, CISCO_MODEL)
        assert _bulk_import([row])["virtual_chassis_created"] == 1
        _chassis_row, members = _chassis(row)
        return recording, rule, members

    def _serve_inventory(self, live_librenms, recording, rows):
        device_id = recording["device_id"]
        live_librenms.server.register(
            f"/api/v0/inventory/{device_id}/all", {"status": "ok", "inventory": rows}, method="GET"
        )
        live_librenms.server.register(
            f"/api/v0/devices/{device_id}/transceivers", {"status": "ok", "transceivers": []}, method="GET"
        )

    def test_only_a_member_row_serial_names_the_member_of_its_rows(self, live_librenms):
        """Member 0's row has no serial, so its board goes to no member; the serial reported at 2 names member 3."""
        from netbox_librenms_plugin.tests.view_test_helpers import assert_unattributed_module_row

        recording, _rule_row, members = self._imported(live_librenms, "attr-cisco")
        rows = _inventory_rows(recording, drop_serial_of=100, extra=[_board(101, 100), _board(301, 300)])
        self._serve_inventory(live_librenms, recording, rows)

        module_sync = _module_refresh(members[2])

        assert module_sync.get("vc_numbering_error") is None
        rendered = {row["ent_physical_index"]: row for row in module_sync["table"].data}
        assert rendered[101]["member_unattributed"] is True
        assert (rendered[301]["selected_device_id"], rendered[301]["member_unattributed"]) == (members[3].pk, False)
        assert_unattributed_module_row(_module_html(members[2]), 101)

    @staticmethod
    def _serial_less_members_1_and_2(recording):
        """Return the recorded inventory without member 0, whose member rows 1 and 2 report no serial, with boards."""
        rows = _inventory_rows(recording, extra=[_board(201, 200), _board(301, 300)])
        return [
            {**row, "entPhysicalSerialNum": ""} if row["entPhysicalIndex"] in (200, 300) else row
            for row in rows
            if row["entPhysicalIndex"] != 100
        ]

    def _assert_no_member(self, device, indexes):
        """Refresh the Modules tab of *device*; assert that each row of *indexes* is unattributed and offers no write."""
        from netbox_librenms_plugin.tests.view_test_helpers import assert_unattributed_module_row

        module_sync = _module_refresh(device)

        assert module_sync.get("vc_numbering_error") is None
        rendered = {row["ent_physical_index"]: row for row in module_sync["table"].data}
        assert [rendered[index]["member_unattributed"] for index in indexes] == [True] * len(indexes)
        html = _module_html(device)
        for index in indexes:
            assert_unattributed_module_row(html, index)

    def test_a_rule_deletion_gives_serial_less_member_rows_no_member(self, live_librenms):
        """Import numbered hardware 1 and 2 as members 2 and 3; without the rule their numbers name members 1 and 2."""
        recording, rule, members = self._imported(live_librenms, "attr-rule-gone")
        rule.delete()
        self._serve_inventory(live_librenms, recording, self._serial_less_members_1_and_2(recording))

        self._assert_no_member(members[1], (201, 301))

    def test_a_refresh_without_member_0_gives_serial_less_member_rows_no_member(self, live_librenms):
        """Import numbered hardware 0, 1, 2 as members 1, 2, 3; without hardware 0 the rule projects 1 and 2 unshifted."""
        recording, _rule_row, members = self._imported(live_librenms, "attr-member-0-gone")
        self._serve_inventory(live_librenms, recording, self._serial_less_members_1_and_2(recording))

        self._assert_no_member(members[1], (201, 301))

    def test_a_member_that_netbox_lacks_gives_serial_less_member_rows_no_member(self, live_librenms):
        """NetBox lacks member 3, as when import skipped it, so reported 1 and 2 can be members 1 and 2, or 2 and 3."""
        recording, _rule_row, members = self._imported(live_librenms, "attr-member-gone")
        members[3].delete()
        self._serve_inventory(live_librenms, recording, self._serial_less_members_1_and_2(recording))

        self._assert_no_member(members[1], (201, 301))

    @pytest.mark.parametrize("change", ["rule-deleted", "rule-reported"])
    def test_a_rule_change_after_the_import_refuses_the_module_table(self, live_librenms, change):
        """The members stay at 1, 2, 3 and the rule now projects 0, 1, 2: no row gets a member."""
        recording, rule, members = self._imported(live_librenms, f"attr-{change}")
        if change == "rule-deleted":
            rule.delete()
        else:
            rule.numbering_mode = "reported"
            rule.save()
        self._serve_inventory(live_librenms, recording, _inventory_rows(recording, extra=[_board(101, 100)]))

        module_sync = _module_refresh(members[1])

        assert module_sync["table"] is None
        assert module_sync["vc_numbering_error"]
        # The read succeeded, so the tab keeps the refusal instead of a "refresh failed" placeholder.
        status = SyncCacheConsistency(members[1]).status("default")[SyncTab.MODULES.value]
        assert (status["state"], status["snapshot_available"]) == ("ready", True)
        assert _module_render(members[1])["vc_numbering_error"] == module_sync["vc_numbering_error"]

    def test_a_member_row_whose_serial_names_another_member_refuses_the_module_table(self, live_librenms):
        from dcim.models import Device

        recording, _rule_row, members = self._imported(live_librenms, "attr-swapped")
        Device.objects.filter(pk=members[1].pk).update(serial="SWAP-TMP")
        Device.objects.filter(pk=members[2].pk).update(serial=members[1].serial)
        Device.objects.filter(pk=members[1].pk).update(serial=members[2].serial)
        self._serve_inventory(live_librenms, recording, _inventory_rows(recording))

        module_sync = _module_refresh(members[1])

        assert module_sync["table"] is None
        assert module_sync["vc_numbering_error"]

    @pytest.mark.parametrize("new_switch", [False, True], ids=["gap", "gap-filled-by-a-new-switch"])
    def test_row_order_names_no_member_for_a_blank_row_after_a_member_that_the_inventory_leaves_out(
        self, live_librenms, new_switch
    ):
        """Without reported positions the rows count 1, 2 (and 3), but the blank row after the gap is member 3."""
        from netbox_librenms_plugin.tests.view_test_helpers import assert_unattributed_module_row

        recording, _rule_row, members = self._imported(live_librenms, "attr-row-order-gap")
        rows = _inventory_rows(recording, drop_serial_of=300, extra=[_board(101, 100), _board(301, 300)])
        if new_switch:
            # A switch new to NetBox after the gap: the row count covers every member again.
            switch = next(row for row in rows if row["entPhysicalIndex"] == 300)
            rows += [{**switch, "entPhysicalIndex": 400}, _board(401, 400)]
        rows = [
            {
                key: value
                for key, value in row.items()
                if row["entPhysicalClass"] != "chassis" or key != "entPhysicalParentRelPos"
            }
            for row in rows
            if row["entPhysicalIndex"] != 200
        ]
        self._serve_inventory(live_librenms, recording, rows)

        module_sync = _module_refresh(members[1])

        rendered = {row["ent_physical_index"]: row for row in module_sync["table"].data}
        assert (rendered[101]["selected_device_id"], rendered[101]["member_unattributed"]) == (members[1].pk, False)
        blank = (301, 401) if new_switch else (301,)
        assert [rendered[index]["member_unattributed"] for index in blank] == [True] * len(blank)
        html = _module_html(members[1])
        for index in blank:
            assert_unattributed_module_row(html, index)

    def test_a_partial_inventory_after_a_rule_deletion_refuses_the_module_table(self, live_librenms):
        """One serial-less member row is no stack; it must not land on a member by its raw number."""
        recording, rule, members = self._imported(live_librenms, "attr-partial")
        rule.delete()
        rows = [
            row
            for row in _inventory_rows(recording, drop_serial_of=200, extra=[_board(201, 200)])
            if row["entPhysicalIndex"] in (1, 200, 201)
        ]
        self._serve_inventory(live_librenms, recording, rows)

        module_sync = _module_refresh(members[1])

        assert module_sync["table"] is None
        assert module_sync["vc_numbering_error"]

    @pytest.mark.parametrize("viewer", ["rule-viewer", "restricted"])
    def test_a_broken_numbering_rule_is_named_only_to_a_viewer_of_the_rule(self, live_librenms, viewer):
        from dcim.models import Device, Module, ModuleBay, ModuleType
        from django.test.signals import template_rendered

        from netbox_librenms_plugin.models import VCMemberNumberingRule
        from netbox_librenms_plugin.tests.view_test_helpers import make_request, make_user_with_perms, post
        from netbox_librenms_plugin.views.object_sync.devices import DeviceModuleTableView

        recording, _rule_row, members = self._imported(live_librenms, f"attr-broken-{viewer}")
        manufacturer = members[1].device_type.manufacturer
        (broken,) = VCMemberNumberingRule.objects.bulk_create(
            [VCMemberNumberingRule(manufacturer=manufacturer, device_type_pattern="(SECRET-MARKER")]
        )
        self._serve_inventory(live_librenms, recording, _inventory_rows(recording))
        perms = [("view", Device), ("view", Module), ("view", ModuleBay), ("view", ModuleType)]
        if viewer == "rule-viewer":
            perms.append(("view", VCMemberNumberingRule))
        user = make_user_with_perms(f"vc-numbering-{viewer}", perms)
        view = DeviceModuleTableView()
        contexts = []

        def capture(sender, template, context, **kwargs):
            if template.name == view.partial_template_name:
                contexts.append(context["module_sync"])

        template_rendered.connect(capture)
        try:
            response = post(view, make_request("post", {"server_key": "default"}, user=user), pk=members[1].pk)
        finally:
            template_rendered.disconnect(capture)

        (module_sync,) = contexts
        content = response.content.decode()
        assert module_sync["table"] is None
        assert module_sync["inventory_rule_error"].visible is (viewer == "rule-viewer")
        assert ("SECRET-MARKER" in content) is (viewer == "rule-viewer")
        assert (broken.get_absolute_url() in content) is (viewer == "rule-viewer")

    def test_a_broken_numbering_rule_of_another_manufacturer_refuses_the_tab_at_the_policy_load(self, live_librenms):
        """The policy load checks every numbering rule, as it checks every other rule that the tab applies."""
        from dcim.models import Manufacturer

        from netbox_librenms_plugin.models import VCMemberNumberingRule

        recording, _rule_row, members = self._imported(live_librenms, "attr-broken-other")
        other = Manufacturer.objects.create(name="Numbering other vendor", slug="numbering-other-vendor")
        # bulk_create skips clean(), so the stored regex does not compile, as old data or an import can leave it.
        (broken,) = VCMemberNumberingRule.objects.bulk_create(
            [VCMemberNumberingRule(manufacturer=other, device_type_pattern="(")]
        )
        self._serve_inventory(live_librenms, recording, _inventory_rows(recording, extra=[_board(101, 100)]))

        module_sync = _module_refresh(members[1])

        assert module_sync["table"] is None
        assert module_sync["inventory_rule_error"].rule_pk == broken.pk
        # The snapshot holds LibreNMS facts, so it and the ready state stay; the status check keeps the named rule.
        status = SyncCacheConsistency(members[1]).status("default")[SyncTab.MODULES.value]
        assert (status["state"], status["snapshot_available"]) == ("ready", True)
        read = _module_render(members[1])
        assert (read["table"], read["inventory_rule_error"].rule_pk) == (None, broken.pk)

    def test_a_device_outside_a_virtual_chassis_keeps_every_row(self, live_librenms):
        """Without members there is no numbering to check: the rows stay on the page device."""
        from netbox_librenms_plugin.tests.conftest import make_device, map_device_to_librenms

        recording = _cisco_recording()
        device = make_device("attr-standalone")
        map_device_to_librenms(device, recording["device_id"], server_key="default")
        _serve(live_librenms.server, recording, "attr-standalone", CISCO_MODEL)
        self._serve_inventory(live_librenms, recording, _inventory_rows(recording, extra=[_board(101, 100)]))

        module_sync = _module_refresh(device)

        assert module_sync.get("vc_numbering_error") is None
        assert {row["selected_device_id"] for row in module_sync["table"].data} == {device.pk}


def test_the_recording_signature_keeps_the_reported_numbers_under_a_rule():
    """The signature describes the LibreNMS data, so a numbering rule does not change its position base."""
    from netbox_librenms_plugin.data_shapes.signature import compute_shape_signature

    _rule(manufacturer=_cisco_type().manufacturer)

    assert compute_shape_signature(load_recording(CISCO))["virtual_chassis"]["position_base"] == 0
