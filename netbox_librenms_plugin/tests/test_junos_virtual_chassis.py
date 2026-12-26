"""
Junos Virtual Chassis detection from the EX4400 capture.

LibreNMS models a Junos VC as one chassis root ("... Virtual Chassis ...") whose members are
direct "FPC" container children, each with the member's own serial. The root serial is the
master's. Detection replays the bundled capture through the real client and HTTP.
"""

import copy
import uuid

import pytest

from netbox_librenms_plugin.data_shapes.envelope import unwrap_response
from netbox_librenms_plugin.tests.recordings import load_recording

pytestmark = pytest.mark.django_db

_RECORDING = "juniper-ex4400-vc-2member"
_DEVICE_ID = load_recording(_RECORDING)["device_id"]
_ROOT_KEY = f"GET /api/v0/inventory/{_DEVICE_ID}?entPhysicalContainedIn=0"
_CHILDREN_KEY = f"GET /api/v0/inventory/{_DEVICE_ID}?entPhysicalContainedIn=1"
_ALL_KEY = f"GET /api/v0/inventory/{_DEVICE_ID}/all"


def _rows(recording, key):
    return unwrap_response(recording["responses"][key])[1]["inventory"]


def _edit_rows(recording, index, change):
    """Apply *change* to the row with *index* in every inventory body; None drops the row."""
    for key in (_ROOT_KEY, _CHILDREN_KEY, _ALL_KEY):
        rows = _rows(recording, key)
        for row in list(rows):
            if row["entPhysicalIndex"] == index:
                if change is None:
                    rows.remove(row)
                else:
                    change(row)


def _detect(recording_server, recording):
    from netbox_librenms_plugin.import_utils.virtual_chassis import detect_virtual_chassis_from_inventory

    _server, api = recording_server(recording)
    return detect_virtual_chassis_from_inventory(api, recording["device_id"])


@pytest.mark.parametrize("anonymized", [False, True])
def test_fpc_members_carry_their_member_number_serial_and_model(recording_server, anonymized):
    from netbox_librenms_plugin.import_utils.virtual_chassis import identify_vc_master
    from netbox_librenms_plugin.serial_identity import SerialRules

    recording = load_recording(_RECORDING)
    if anonymized:
        from netbox_librenms_plugin.data_shapes.anonymize import anonymize_recording

        recording = anonymize_recording(recording)
    device_id = recording["device_id"]
    fpcs = {
        row["entPhysicalIndex"]: row
        for row in _rows(recording, f"GET /api/v0/inventory/{device_id}?entPhysicalContainedIn=1")
        if row["entPhysicalIndex"] in (120, 121)
    }

    result = _detect(recording_server, recording)

    assert result["is_stack"] is True
    assert [member["index"] for member in result["members"]] == [120, 121]
    assert [member["position"] for member in result["members"]] == [0, 1]
    assert [member["serial"] for member in result["members"]] == [
        fpcs[120]["entPhysicalSerialNum"],
        fpcs[121]["entPhysicalSerialNum"],
    ]
    # The LibreNMS device serial is the root serial, which FPC 0 carries.
    device = unwrap_response(recording["responses"][f"GET /api/v0/devices/{device_id}"])[1]["devices"][0]
    assert (
        identify_vc_master(result["members"], device["serial"], SerialRules.load().context(None))
        is result["members"][0]
    )
    # Junos reports the member model as the FPC name; the model-name field holds a part number.
    assert [member["model"] for member in result["members"]] == [
        fpcs[120]["entPhysicalName"],
        fpcs[121]["entPhysicalName"],
    ]


def _drop_vc_marker(row):
    row["entPhysicalDescr"] = "entity-19748e"


def _serial_of_no_fpc(row):
    row["entPhysicalSerialNum"] = "SN-ffffff"


@pytest.mark.parametrize(
    ("index", "change"),
    [
        pytest.param(1, _drop_vc_marker, id="root-does-not-name-a-virtual-chassis"),
        pytest.param(1, _serial_of_no_fpc, id="root-serial-matches-no-fpc"),
        pytest.param(121, None, id="single-fpc"),
        pytest.param(121, lambda row: row.update(entPhysicalSerialNum="BUILTIN"), id="fpc-without-a-real-serial"),
        pytest.param(121, lambda row: row.update(entPhysicalSerialNum=""), id="fpc-without-a-serial"),
    ],
)
def test_an_incomplete_fpc_shape_is_not_a_stack(recording_server, index, change):
    """A false stack creates bogus member devices on import, so every condition must hold."""
    recording = copy.deepcopy(load_recording(_RECORDING))
    _edit_rows(recording, index, change)

    assert _detect(recording_server, recording) is None


def test_two_fpcs_that_share_a_serial_refuse_detection(recording_server):
    """A repeated FPC serial is no proof of a non-stack, so detection refuses and caches no non-stack."""
    from netbox_librenms_plugin.import_utils.virtual_chassis import VC_NUMBERING_UNRECOGNIZED

    recording = copy.deepcopy(load_recording(_RECORDING))
    master_serial = next(row for row in _rows(recording, _CHILDREN_KEY) if row["entPhysicalIndex"] == 120)[
        "entPhysicalSerialNum"
    ]
    _edit_rows(recording, 121, lambda row: row.update(entPhysicalSerialNum=master_serial))

    detected = _detect(recording_server, recording)

    assert (detected["detection_failed"], detected["detection_error"]) == (True, VC_NUMBERING_UNRECOGNIZED)


# "FPC 1" and more text names FPC 1, whatever blanks separate the words; a bare "FPC 1" is an FPC.
_FPC_ACCESSORIES = [
    pytest.param("FPC 1\tPower Supply Bay", False, id="tab"),
    pytest.param("FPC 1  Power Supply Bay", False, id="two-spaces"),
    pytest.param("FPC\t1 Power Supply Bay", False, id="tab-before-the-slot"),
    pytest.param("FPC 1 Power Supply Bay", False, id="one-space"),
    pytest.param("FPC\t1", True, id="bare-fpc"),
]


def _with_fpc_accessory(descr):
    """Return the recording with FPC 121 replaced by a container under the root that *descr* describes."""
    recording = copy.deepcopy(load_recording(_RECORDING))
    _edit_rows(recording, 121, None)
    accessory = {
        "entPhysicalIndex": 9001,
        "entPhysicalClass": "container",
        "entPhysicalDescr": descr,
        "entPhysicalName": "Power Supply Bay",
        "entPhysicalModelName": "",
        "entPhysicalSerialNum": "PSU-ACCESSORY-9001",
        "entPhysicalParentRelPos": 1,
        "entPhysicalContainedIn": 1,
    }
    for key in (_CHILDREN_KEY, _ALL_KEY):
        _rows(recording, key).append(dict(accessory))
    return recording


@pytest.mark.parametrize("anonymized", [False, True], ids=["live", "anonymized-replay"])
@pytest.mark.parametrize(("descr", "is_fpc"), _FPC_ACCESSORIES)
def test_an_fpc_accessory_container_gives_no_member_serial(recording_server, descr, is_fpc, anonymized):
    """The root and one FPC report one serial; only a real FPC row can give the second member serial."""
    from netbox_librenms_plugin.data_shapes.anonymize import anonymize_recording

    recording = _with_fpc_accessory(descr)
    if anonymized:
        # The anonymizer keeps the slot of an "FPC <n>" description with the same parser.
        recording = anonymize_recording(recording)

    result = _detect(recording_server, recording)

    if is_fpc:
        assert result["is_stack"] is True
    else:
        # A completed detection that finds no stack, not a failed read: the device imports as one device.
        assert result is None


@pytest.mark.parametrize(("descr", "is_fpc"), [param for param in _FPC_ACCESSORIES if not param.values[1]])
def test_an_fpc_accessory_container_follows_the_fpc_that_it_names(descr, is_fpc):
    """The accessory has no serial: it is no FPC, so the stack holds and the accessory goes to member 1."""
    from netbox_librenms_plugin.import_utils.virtual_chassis import attribute_inventory
    from netbox_librenms_plugin.serial_identity import SerialRules
    from netbox_librenms_plugin.tests.conftest import junos_vc_inventory, make_junos_vc_members

    master, member = make_junos_vc_members(f"fpc-accessory-{uuid.uuid4().hex[:8]}")
    accessory = {
        "entPhysicalIndex": 9002,
        "entPhysicalClass": "container",
        "entPhysicalDescr": descr,
        "entPhysicalName": "Power Supply Bay",
        "entPhysicalSerialNum": "",
        "entPhysicalParentRelPos": 3,
        "entPhysicalContainedIn": 1,
    }

    inventory = [*junos_vc_inventory(), accessory]
    owners = attribute_inventory(inventory, [master, member], SerialRules.load().for_device(master), "reported")

    assert owners[-1] == (member, "junos-member")


@pytest.mark.parametrize("live_capture", [False, True], ids=["offline", "live-capture"])
def test_anonymization_keeps_a_placeholder_fpc_serial_so_the_shape_stays_rejected(recording_server, live_capture):
    """A BUILTIN FPC serial is no member serial; anonymizing it must not turn the shape into a stack."""
    from netbox_librenms_plugin.data_shapes.anonymize import anonymize_recording
    from netbox_librenms_plugin.data_shapes.signature import compute_shape_signature
    from netbox_librenms_plugin.serial_identity import SerialRules

    recording = copy.deepcopy(load_recording(_RECORDING))
    _edit_rows(recording, 121, lambda row: row.update(entPhysicalSerialNum="BUILTIN"))
    anonymized = anonymize_recording(
        recording, serial_context=SerialRules.load().context(None) if live_capture else None
    )

    routes = (f"{anonymized['device_id']}?entPhysicalContainedIn=1", f"{anonymized['device_id']}/all")
    serials = {
        row["entPhysicalSerialNum"]
        for route in routes
        for row in _rows(anonymized, f"GET /api/v0/inventory/{route}")
        if row["entPhysicalIndex"] == 121
    }
    assert serials == {"BUILTIN"}
    assert _detect(recording_server, recording) is None
    assert _detect(recording_server, anonymized) is None
    assert compute_shape_signature(anonymized) == compute_shape_signature(recording)


@pytest.mark.parametrize("scoped", [False, True], ids=["global", "manufacturer"])
@pytest.mark.parametrize("surface", ["signature", "anonymized-replay"])
def test_recordings_keep_the_production_serial_equality(recording_server, scoped, surface):
    from dcim.models import Manufacturer

    from netbox_librenms_plugin.data_shapes.anonymize import anonymize_recording
    from netbox_librenms_plugin.data_shapes.signature import compute_shape_signature
    from netbox_librenms_plugin.serial_identity import SerialRules
    from netbox_librenms_plugin.models import NormalizationRule

    NormalizationRule.objects.filter(scope="serial").delete()
    manufacturer = Manufacturer.objects.create(name="Capture maker", slug="capture-maker")
    NormalizationRule.objects.create(
        scope="serial",
        manufacturer=manufacturer if scoped else None,
        match_pattern=r"^S/N\s+(.+)$",
        replacement=r"\1",
    )
    recording = copy.deepcopy(load_recording(_RECORDING))
    _edit_rows(recording, 1, lambda row: row.update(entPhysicalSerialNum="S/N MEMBER-A"))
    _edit_rows(recording, 120, lambda row: row.update(entPhysicalSerialNum="MEMBER-A"))
    _edit_rows(recording, 121, lambda row: row.update(entPhysicalSerialNum="MEMBER-B"))
    device = unwrap_response(recording["responses"][f"GET /api/v0/devices/{_DEVICE_ID}"])[1]["devices"][0]
    device["serial"] = "S/N MEMBER-A"
    recording["expected"]["virtual_chassis"]["member_serials"] = ["MEMBER-A", "MEMBER-B"]
    original = copy.deepcopy(recording)
    assert _detect(recording_server, recording)["member_count"] == 2
    serial_context = SerialRules.load().context(manufacturer.pk)

    if surface == "signature":
        signature = compute_shape_signature(recording, serial_context=serial_context)
    else:
        anonymized = anonymize_recording(recording, serial_context=serial_context)
        # A recording must replay on a host that has none of the capture's rules.
        NormalizationRule.objects.filter(scope="serial").delete()
        assert _detect(recording_server, anonymized)["member_count"] == 2
        signature = compute_shape_signature(anonymized)
        import json

        assert "MEMBER-A" not in json.dumps(anonymized)
        assert "MEMBER-B" not in json.dumps(anonymized)
    assert signature["virtual_chassis"]["present"] is True
    assert signature["virtual_chassis"]["member_count"] == 2
    assert recording == original


@pytest.mark.parametrize(
    ("pattern", "replacement"), [(r"^CAPTURE-.+()$", r"\1"), (r"^CAPTURE-(X)?.+$", r"\1"), (r"^CAPTURE-(.)$", r"\1")]
)
def test_a_serial_rule_that_removes_identity_does_not_publish_the_original_serial(pattern, replacement):
    import json

    from netbox_librenms_plugin.data_shapes.anonymize import anonymize_recording
    from netbox_librenms_plugin.serial_identity import SerialRules, display, is_identity, plain_context
    from netbox_librenms_plugin.models import NormalizationRule

    NormalizationRule.objects.filter(scope="serial").delete()
    NormalizationRule.objects.create(scope="serial", match_pattern=pattern, replacement=replacement)
    recording = {"device_id": 1, "responses": {"GET /api/v0/devices/1": {"devices": [{"serial": "CAPTURE-A"}]}}}
    context = SerialRules.load().context(None)

    anonymized = anonymize_recording(recording, serial_context=context)

    assert "CAPTURE-A" not in json.dumps(anonymized)
    stored = anonymized["responses"][f"GET /api/v0/devices/{anonymized['device_id']}"]["devices"][0]["serial"]
    # Replay has none of the capture rules, so the pseudonym must have no identity without them.
    assert display(stored) and not is_identity(stored, plain_context())
    assert recording["responses"]["GET /api/v0/devices/1"]["devices"][0]["serial"] == "CAPTURE-A"


@pytest.mark.django_db
@pytest.mark.parametrize("rule_owner", ["global", "manufacturer", "other-manufacturer"])
def test_capture_download_replays_the_same_normalized_virtual_chassis(client, recording_server, rule_owner):
    import json
    from copy import deepcopy

    from dcim.models import Manufacturer
    from django.urls import reverse

    from netbox_librenms_plugin.data_shapes.envelope import unwrap_response
    from netbox_librenms_plugin.data_shapes.signature import compute_shape_signature
    from netbox_librenms_plugin.import_utils.virtual_chassis import (
        detect_virtual_chassis_from_inventory,
        identify_vc_master,
    )
    from netbox_librenms_plugin.serial_identity import SerialRules
    from netbox_librenms_plugin.models import NormalizationRule
    from netbox_librenms_plugin.tests.conftest import make_device, make_superuser
    from netbox_librenms_plugin.tests.test_data_shapes_view import _captured_recording, _override_servers

    recording = deepcopy(load_recording("juniper-ex4400-vc-2member"))
    device_id = recording["device_id"]
    _edit_rows(recording, 1, lambda row: row.update(entPhysicalSerialNum="S/N CAPTURE-A"))
    _edit_rows(recording, 120, lambda row: row.update(entPhysicalSerialNum="CAPTURE-A"))
    _edit_rows(recording, 121, lambda row: row.update(entPhysicalSerialNum="CAPTURE-B"))
    unwrap_response(recording["responses"][f"GET /api/v0/devices/{device_id}"])[1]["devices"][0]["serial"] = (
        "S/N CAPTURE-A"
    )
    device = make_device("normalized-capture", librenms_cf={"test": {"id": device_id}})
    NormalizationRule.objects.filter(scope="serial").delete()
    # Detection accepts a stack that the rules of any manufacturer explain, not only the device's.
    owners = {
        "global": None,
        "manufacturer": device.device_type.manufacturer,
        "other-manufacturer": Manufacturer.objects.create(name="Other capture maker", slug="other-capture-maker"),
    }
    NormalizationRule.objects.create(
        scope="serial",
        manufacturer=owners[rule_owner],
        match_pattern=r"^S/N\s+(.+)$",
        replacement=r"\1",
    )
    server, api = recording_server(recording)
    for suffix, field in [
        ("ports", "ports"),
        ("port_stack", "mappings"),
        ("ip", "addresses"),
        ("links", "links"),
        ("transceivers", "transceivers"),
    ]:
        server.register(f"/api/v0/devices/{device_id}/{suffix}", {"status": "ok", field: []})
    assert detect_virtual_chassis_from_inventory(api, device_id)["member_count"] == 2
    client.force_login(make_superuser("normalized-capture-user"))

    with _override_servers(server):
        response = client.get(
            reverse("plugins:netbox_librenms_plugin:capture_data_shape", kwargs={"device_id": device.pk}),
            {"server_key": "test"},
            HTTP_HX_REQUEST="true",
        )

    assert response.status_code == 200
    assert b'id="capture-json"' in response.content, response.content.decode()
    captured = _captured_recording(response)
    assert compute_shape_signature(captured)["virtual_chassis"]["member_count"] == 2
    assert "CAPTURE-A" not in json.dumps(captured)
    assert "CAPTURE-B" not in json.dumps(captured)
    NormalizationRule.objects.filter(scope="serial").delete()
    _server, replay_api = recording_server(captured)
    replay_id = captured["device_id"]
    detected = detect_virtual_chassis_from_inventory(replay_api, replay_id)
    assert detected["member_count"] == 2
    ok, replay_device = replay_api.get_device_info(replay_id)
    assert ok
    assert (
        identify_vc_master(detected["members"], replay_device["serial"], SerialRules.load().context(None))
        is detected["members"][0]
    )


def _import_named_stack(live_librenms, rule_owner):
    """Serve a decorated-serial Junos VC with a serial rule and a ``-{serial}`` pattern; return its row and preview."""
    return _import_stack(
        live_librenms,
        f"named-stack-{rule_owner}",
        rule=(r"^S/N\s+(.+)$", r"\1", rule_owner),
        master_serial="S/N NAMED-A",
        member_serial="S/N NAMED-B",
    )


def _import_stack(live_librenms, tag, *, rule, master_serial, member_serial):
    """Import the capture with *rule* ``(pattern, replacement, owner)`` and a ``-{serial}`` pattern; return its row and preview."""
    from dcim.models import DeviceType

    from netbox_librenms_plugin.import_utils.bulk_import import bulk_import_devices_shared
    from netbox_librenms_plugin.import_utils.device_operations import validate_device_for_import
    from netbox_librenms_plugin.models import LibreNMSSettings, NormalizationRule
    from netbox_librenms_plugin.tests.conftest import make_superuser
    from netbox_librenms_plugin.tests.test_bulk_import_job_control import _prerequisites

    prerequisites = _prerequisites(tag)
    manufacturer = DeviceType.objects.get(pk=prerequisites["device_type_id"]).manufacturer
    pattern, replacement, rule_owner = rule
    NormalizationRule.objects.filter(scope="serial").delete()
    NormalizationRule.objects.create(
        scope="serial",
        manufacturer=manufacturer if rule_owner == "manufacturer" else None,
        match_pattern=pattern,
        replacement=replacement,
    )
    LibreNMSSettings.objects.update_or_create(pk=1, defaults={"vc_member_name_pattern": "-{serial}"})
    recording = copy.deepcopy(load_recording(_RECORDING))
    _edit_rows(recording, 1, lambda row: row.update(entPhysicalSerialNum=master_serial))
    _edit_rows(recording, 120, lambda row: row.update(entPhysicalSerialNum=master_serial))
    _edit_rows(recording, 121, lambda row: row.update(entPhysicalSerialNum=member_serial))
    libre_device = unwrap_response(recording["responses"][f"GET /api/v0/devices/{_DEVICE_ID}"])[1]["devices"][0]
    libre_device.update(serial=master_serial, hardware=prerequisites["hardware"], location=prerequisites["location"])
    live_librenms.server.load_recording(recording)

    validation = validate_device_for_import(
        libre_device, api=live_librenms.api, server_key="default", include_vc_detection=True, force_vc_refresh=True
    )
    previewed = {member["position"]: member["suggested_name"] for member in validation["virtual_chassis"]["members"]}
    result = bulk_import_devices_shared(
        [_DEVICE_ID],
        server_key="default",
        manual_mappings_per_device={_DEVICE_ID: prerequisites},
        libre_devices_cache={_DEVICE_ID: libre_device},
        user=make_superuser(f"{tag}-user"),
    )
    assert result["failed"] == []
    master = result["success"][0]["device"]
    master.refresh_from_db()
    # Import stores the raw LibreNMS serial, so every reader must apply the rules itself.
    assert master.serial == master_serial
    return libre_device, previewed, master


def test_a_non_idempotent_rule_keys_a_member_serial_once_on_every_name_path(client, live_librenms):
    """Under ^X(.+)$ the member stores "XX123" and every name path names it "-X123", as import does."""
    from django.urls import reverse

    from netbox_librenms_plugin.tests.conftest import make_superuser
    from netbox_librenms_plugin.tests.view_test_helpers import messages_on
    from netbox_librenms_plugin.views.sync.device_fields import CHASSIS_MEMBER_FIELDS_REFUSAL

    _libre_device, previewed, master = _import_stack(
        live_librenms,
        "x-rule-stack",
        rule=(r"^X(.+)$", r"\1", "global"),
        master_serial="XAMASTER",
        member_serial="XX123",
    )
    member = master.virtual_chassis.members.exclude(pk=master.pk).get()
    assert member.serial == "XX123"
    assert member.name == previewed[member.vc_position]
    assert member.name.endswith("-X123")

    client.force_login(make_superuser("x-rule-stack-viewer"))
    page = client.get(
        reverse("plugins:netbox_librenms_plugin:device_librenms_sync", kwargs={"pk": member.pk}),
        {"server_key": "default"},
    )
    assert page.context["resolved_name"] == member.name
    synced = client.post(
        reverse("plugins:netbox_librenms_plugin:update_device_name", kwargs={"pk": member.pk}),
        {"server_key": "default"},
    )
    # The page shows field rows only for the chassis sync member, so the name sync of this member refuses.
    assert messages_on(synced.wsgi_request) == [("error", CHASSIS_MEMBER_FIELDS_REFUSAL)]
    assert type(member).objects.get(pk=member.pk).name == member.name


@pytest.mark.parametrize("rule_owner", ["global", "manufacturer"])
def test_the_import_preview_names_the_members_that_the_import_creates(live_librenms, rule_owner):
    """A ``{serial}`` member name reads the serial through the serial rules in the preview and in the import."""
    _libre_device, previewed, master = _import_named_stack(live_librenms, rule_owner)

    assert {device.vc_position: device.name for device in master.virtual_chassis.members.all()} == previewed


@pytest.mark.parametrize("rule_owner", ["global", "manufacturer"])
def test_an_imported_stack_master_already_has_the_name_that_validation_and_the_sync_page_expect(
    client, live_librenms, rule_owner
):
    """Validation and the sync page header read the master serial through the same rules as import."""
    from django.urls import reverse

    from netbox_librenms_plugin.import_utils.device_operations import validate_device_for_import
    from netbox_librenms_plugin.tests.conftest import make_superuser

    libre_device, _previewed, master = _import_named_stack(live_librenms, rule_owner)

    validation = validate_device_for_import(libre_device, api=live_librenms.api, server_key="default")
    assert validation["existing_device"] == master
    assert (validation["name_matches"], validation["suggested_name"]) == (True, None)

    client.force_login(make_superuser(f"named-stack-{rule_owner}-viewer"))
    response = client.get(
        reverse("plugins:netbox_librenms_plugin:device_librenms_sync", kwargs={"pk": master.pk}),
        {"server_key": "default"},
    )
    assert response.status_code == 200
    assert response.context["resolved_name"] == master.name


def test_fpc_detection_checks_serial_rules_with_position_names(recording_server):
    from netbox_librenms_plugin.import_utils.virtual_chassis import get_virtual_chassis_data
    from netbox_librenms_plugin.models import LibreNMSSettings, NormalizationRule

    LibreNMSSettings.objects.all().update(vc_member_name_pattern="-M{position}")
    rule = NormalizationRule.objects.create(scope="serial", match_pattern=r"^(.+)$", replacement=r"\1")
    _server, api = recording_server(load_recording(_RECORDING))
    assert get_virtual_chassis_data(api, _DEVICE_ID, force_refresh=True)["is_stack"] is True

    NormalizationRule.objects.filter(pk=rule.pk).update(replacement=r"X\1")

    assert get_virtual_chassis_data(api, _DEVICE_ID, force_refresh=True)["detection_failed"] is True


def test_a_cached_no_stack_result_is_detected_again_after_a_serial_rule_change(recording_server):
    """The root "SERIAL-A" matches FPC "S/N SERIAL-A" only under the extractor that a later rule adds."""
    from netbox_librenms_plugin.import_utils.virtual_chassis import get_virtual_chassis_data
    from netbox_librenms_plugin.models import NormalizationRule
    from netbox_librenms_plugin.serial_identity import SerialRules

    NormalizationRule.objects.filter(scope=NormalizationRule.SCOPE_SERIAL).delete()
    recording = copy.deepcopy(load_recording(_RECORDING))
    _edit_rows(recording, 1, lambda row: row.update(entPhysicalSerialNum="SERIAL-A"))
    _edit_rows(recording, 120, lambda row: row.update(entPhysicalSerialNum="S/N SERIAL-A"))
    _edit_rows(recording, 121, lambda row: row.update(entPhysicalSerialNum="S/N SERIAL-B"))
    server, api = recording_server(recording, server_key=f"junos-rule-change-{uuid.uuid4().hex}")

    def inventory_reads():
        return sum(request["path"].startswith("/api/v0/inventory/") for request in server.requests)

    first = get_virtual_chassis_data(api, _DEVICE_ID, serial_rules=SerialRules.load())
    assert (first["is_stack"], first["detection_failed"]) == (False, False)
    reads = inventory_reads()
    assert reads > 0
    # The no-stack result is cached: the same rules read no inventory again.
    assert get_virtual_chassis_data(api, _DEVICE_ID, serial_rules=SerialRules.load())["is_stack"] is False
    assert inventory_reads() == reads

    NormalizationRule.objects.create(scope="serial", match_pattern=r"^S/N\s+(.+)$", replacement=r"\1")

    assert get_virtual_chassis_data(api, _DEVICE_ID, serial_rules=SerialRules.load())["is_stack"] is True
    assert inventory_reads() > reads
