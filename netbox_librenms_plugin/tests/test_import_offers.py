"""
The validation dialog and the import actions read one decision: what the dialog offers is what a request writes.

Each test opens the real dialog and posts to the real views, with the database and the LibreNMS stub.
"""

import re
from copy import deepcopy
from html import unescape
from itertools import product
from urllib.parse import urlencode

import pytest
from dcim.models import Device, DeviceType, Interface, Manufacturer, Platform, Rack, Site
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db import connection
from django.urls import resolve, reverse
from ipam.models import IPAddress
from lxml import html as lxml_html
from virtualization.models import VirtualMachine, VMInterface

from netbox_librenms_plugin.identity_replacement import INTENT_FIELD
from netbox_librenms_plugin.identity_rule import REFUSALS, Reason
from netbox_librenms_plugin.import_plan import parse_import_row_intent
from netbox_librenms_plugin.import_utils.device_operations import VALIDATION_ERROR_ISSUE_PREFIX
from netbox_librenms_plugin.import_utils.disclosure import OUT_OF_SCOPE_MATCH_MESSAGE, OUT_OF_SCOPE_MERGE_MESSAGE
from netbox_librenms_plugin.models import (
    DeviceTypeMapping,
    IPAddressMapping,
    LibreNMSSettings,
    NormalizationRule,
    PlatformMapping,
)
from netbox_librenms_plugin.server_mappings import read_mapping
from netbox_librenms_plugin.tests._html_helpers import element_text, open_tags
from netbox_librenms_plugin.tests.conftest import (
    bind_librenms_server,
    ip_on,
    make_cluster,
    make_device,
    make_ip,
    make_superuser,
    make_virtual_chassis,
    make_vm,
)
from netbox_librenms_plugin.tests.import_action_cases import (
    ADDRESS,
    DONOR_ID,
    HIDDEN,
    HOST_ID,
    LINK,
    MERGE,
    OOB,
    PROMOTE,
    ROW_ID,
    SERIAL,
    SERVER,
    AttachCase,
    LinkCase,
    MergeCase,
    PromoteCase,
    hold_oob_ip,
    open_dialog,
    post,
    read_dialog,
    respond,
    serve,
    stored,
)
from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping, seed_stored_mapping
from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms, with_shown
from netbox_librenms_plugin.views.imports.offers import DEVICE_GONE, NOT_CHANGEABLE
from netbox_librenms_plugin.views.imports.shown import SHOWN_CHANGED, SHOWN_FACTS, SHOWN_FIELD

ACTIONS = (
    "link",
    "update",
    "update_serial",
    "update_type",
    "sync_name",
    "sync_serial",
    "sync_platform",
    "migrate_librenms_id",
)
DECLARED = f"declared_{ROW_ID}"
MAP_TYPE, MAP_PLATFORM = "add_device_type_mapping", "add_platform_mapping"


@pytest.fixture
def server(settings, librenms_server):
    """Bind the plugin to the LibreNMS stub."""
    bind_librenms_server(settings, librenms_server, server_key=SERVER)
    return librenms_server


@pytest.fixture
def user(client):
    """Log a superuser in."""
    superuser = make_superuser("import-offer-user")
    client.force_login(superuser)
    return superuser


def _device_type(model, manufacturer="Test Mfg"):
    maker, _created = Manufacturer.objects.get_or_create(
        name=manufacturer, defaults={"slug": manufacturer.lower().replace(" ", "-")}
    )
    return DeviceType.objects.get_or_create(
        manufacturer=maker, model=model, defaults={"slug": model.lower().replace(" ", "-")}
    )[0]


def _limited_platform(device):
    """Give *device* a platform that only device types of its manufacturer can have."""
    maker = device.device_type.manufacturer
    device.platform = Platform.objects.create(name="Limited", slug="limited", manufacturer=maker)
    device.save()


# Each state: the NetBox objects, and the live row. It returns the parameters of the dialog, which the requests repeat.
def _state_of(case_class):
    def build(server):
        serve(server, **case_class(server).row)

    build.__name__ = case_class.__name__
    return build


def linked_with_drift(server):
    device = seed_mapping(make_device("drift", serial="OLD-SERIAL"), SERVER, own=ROW_ID)
    _device_type("Row type")
    Platform.objects.create(name="ios", slug="ios")
    serve(server, hostname="renamed.example.net", serial=SERIAL, hardware="Row type")
    return device


def linked_with_a_serial_of_another_device(server):
    seed_mapping(make_device("drift"), SERVER, own=ROW_ID)
    make_device("serial-owner", serial=SERIAL)
    serve(server, hostname="drift", serial=SERIAL)


def linked_with_a_type_that_the_platform_refuses(server):
    device = seed_mapping(make_device("drift"), SERVER, own=ROW_ID)
    _device_type("Other type", "Other maker")
    _limited_platform(device)
    serve(server, hostname="drift", hardware="Other type")


def linked_with_values_that_are_too_long(server):
    seed_mapping(make_device("drift"), SERVER, own=ROW_ID)
    serve(server, hostname="n" * 65, serial="S" * 51)


def linked_with_an_invalid_rack_face(server):
    """The platform write validates the whole Device; the other writes do not."""
    device = linked_with_drift(server)
    Device.objects.filter(pk=device.pk).update(face="front")


def linked_to_a_foreign_controller(server):
    device = linked_with_drift(server)
    hold_oob_ip()
    return device


def linked_as_the_controller(server):
    seed_mapping(make_device("owner", serial=SERIAL), SERVER, own=HOST_ID, oob=ROW_ID)
    Platform.objects.create(name="ios", slug="ios")
    serve(server, hostname="owner-bmc.example.net", serial="BMC-SERIAL")


def chassis_member_with_another_name(server):
    member = seed_mapping(make_device("old-name"), SERVER, own=ROW_ID)
    make_virtual_chassis("offer-vc", member, make_device("second-member"))
    serve(server, hostname="stack.example.net")


def name_match_with_another_type(server):
    LinkCase(server)
    _device_type("Row type")
    serve(server, hostname="link.example.net", hardware="Row type")


def name_match_with_another_type_and_another_host(server):
    name_match_with_another_type(server)
    seed_mapping(Device.objects.get(name="link.example.net"), SERVER, own=HOST_ID)


def name_match_with_another_host(server):
    seed_mapping(LinkCase(server).target, SERVER, own=HOST_ID)
    serve(server, hostname="link.example.net")


def name_match_with_a_type_that_the_platform_refuses(server):
    _limited_platform(LinkCase(server).target)
    _device_type("Other type", "Other maker")
    serve(server, hostname="link.example.net", hardware="Other type")


def name_match_with_another_serial(server):
    make_device("serial.example.net", serial="OLD-SERIAL")
    serve(server, hostname="serial.example.net", serial=SERIAL)


def name_match_with_a_legacy_id(server):
    make_device("legacy.example.net", librenms_cf=HOST_ID)
    serve(server, hostname="legacy.example.net")


def name_match_of_the_controller(server):
    make_device("same-name.example.net")
    serve(server, hostname="same-name.example.net", os="idrac")


def name_match_of_the_controller_with_a_taken_slot(server):
    seed_mapping(make_device("same-name.example.net"), SERVER, own=HOST_ID, oob=DONOR_ID)
    serve(server, hostname="same-name.example.net", os="idrac")


def name_match_with_a_generic_controller_name(server):
    make_device("same-name.example.net")
    serve(server, hostname="same-name-oob.example.net", sysName="same-name.example.net")


def serial_match_with_another_name(server):
    make_device("old-name", serial=SERIAL)
    serve(server, hostname="new-name.example.net", serial=SERIAL)


def serial_match_of_a_controller_that_only_its_sysname_names(server, sysname="edge-oob"):
    make_device("edge", serial=SERIAL)
    serve(server, hostname="edge-mgmt.example.net", sysName=sysname, serial=SERIAL)


def serial_match_with_the_same_name_in_a_chassis(server):
    holder = seed_mapping(make_device("chassis-holder"), SERVER, own=HOST_ID)
    make_virtual_chassis("offer-vc", holder, make_device("chassis-member", serial=SERIAL))
    serve(server, hostname="chassis-bmc.example.net", serial=SERIAL, os="idrac")


def address_match(server):
    device = make_device("by-address")
    device.primary_ip4 = ip_on(device, f"{ADDRESS}/32", "eth0")
    device.save()
    serve(server, hostname="new-name.example.net")
    return device


def address_match_at_the_oob_ip(server):
    device = make_device("by-address")
    device.oob_ip = ip_on(device, f"{ADDRESS}/32", "mgmt0")
    device.save()
    serve(server, hostname="new-name.example.net")
    return device


def address_match_at_an_oob_ip_that_is_also_primary(server):
    device = address_match_at_the_oob_ip(server)
    device.primary_ip4 = device.oob_ip
    device.save()


def legacy_id_with_the_serial(server):
    make_device("legacy.example.net", serial=SERIAL, librenms_cf=ROW_ID)
    serve(server, hostname="legacy.example.net", serial=SERIAL)


def legacy_id_without_the_serial(server):
    make_device("legacy.example.net", librenms_cf=ROW_ID)
    serve(server, hostname="legacy.example.net")


def vm_by_name(server):
    make_vm("vm.example.net")
    serve(server, hostname="vm.example.net")


def vm_by_address(server):
    interface = VMInterface.objects.create(virtual_machine=make_vm("by-address"), name="eth0")
    make_ip(f"{ADDRESS}/32", assigned_object=interface)
    serve(server, hostname="new-name.example.net")


def vm_with_another_host(server):
    seed_mapping(make_vm("vm.example.net"), SERVER, own=HOST_ID)
    serve(server, hostname="vm.example.net")


def linked_vm_with_drift(server):
    seed_mapping(make_vm("drift"), SERVER, own=ROW_ID)
    Platform.objects.create(name="ios", slug="ios")
    serve(server, hostname="renamed.example.net", serial=SERIAL)


def promotion_with_every_value(server):
    """The type of the row belongs to another maker, and the platforms of both makers are limited to them."""
    case = PromoteCase(server)
    _limited_platform(case.target)
    other = _device_type("Other type", "Other maker")
    Platform.objects.create(name="ios", slug="ios", manufacturer=other.manufacturer)
    serve(server, **case.row, hardware="Other type")


def promotion_of_a_foreign_controller(server):
    serve(server, **PromoteCase(server).row)
    hold_oob_ip()


def _modelled_as_a_controller(obj, *, by_platform=False):
    if by_platform:
        obj.platform = Platform.objects.create(name="Dell iDRAC", slug="dell-idrac")
    else:
        obj.device_type = _device_type("iDRAC9", "Dell")
    obj.save()
    return obj


def linked_controller_with_another_type(server):
    """Only the device type of the matched object lets it have the link of this controller."""
    device = _modelled_as_a_controller(seed_mapping(make_device("own-bmc"), SERVER, own=ROW_ID))
    _device_type("Row type")
    serve(server, hostname=device.name, os="idrac", hardware="Row type")
    return device


def _controller_with_another_platform(obj, server):
    _modelled_as_a_controller(seed_mapping(obj, SERVER, own=ROW_ID), by_platform=True)
    Platform.objects.create(name="linux", slug="linux")
    serve(server, hostname=obj.name, os="linux", hardware="iDRAC 9")
    return obj


def linked_controller_with_another_platform(server):
    return _controller_with_another_platform(make_device("own-bmc"), server)


def linked_vm_controller_with_another_platform(server):
    return _controller_with_another_platform(make_vm("own-bmc"), server)


def name_match_of_a_modelled_controller(server):
    device = _modelled_as_a_controller(LinkCase(server).target)
    _device_type("Row type")
    serve(server, hostname=device.name, os="idrac", hardware="Row type")
    return device


def promotion_that_takes_the_controller_type(server):
    device = _modelled_as_a_controller(PromoteCase(server).target)
    _device_type("Row type")
    serve(server, hostname="other-idrac.example.net", serial=SERIAL, hardware="Row type")
    return device


def merge_of_a_foreign_controller(server):
    serve(server, **MergeCase(server).row)
    hold_oob_ip()


def merge_with_an_empty_controller_slot(server):
    case = MergeCase(server)
    seed_stored_mapping(case.target, {SERVER: {"id": HOST_ID, "oob": {}}}, save=True)
    serve(server, HOST_ID, hostname="winner.example.net", ip="198.51.100.74")
    serve(server, **case.row)


def merge_with_full_slots(server):
    case = MergeCase(server)
    seed_mapping(case.target, SERVER, own=HOST_ID, oob=DONOR_ID + 1)
    serve(server, HOST_ID, hostname="winner.example.net", ip="198.51.100.74")
    serve(server, **case.row)


def merge_inside_one_chassis(server):
    case = MergeCase(server)
    seed_stored_mapping(case.donor, {}, save=True)
    make_virtual_chassis("offer-vc", case.target, case.donor)
    serve(server, **case.row)


def merge_that_would_lose_a_controller(server):
    """The serial match can take the links of the name match only by the loss of its controller."""
    named = seed_mapping(make_device("merge.example.net"), SERVER, oob=30)
    seed_mapping(make_device("merge-donor", serial=SERIAL), SERVER, own=DONOR_ID, oob=50)
    for device_id in (30, 50):
        serve(server, device_id, os="idrac", ip=f"198.51.100.{device_id}")
    server.register(f"/api/v0/devices/{DONOR_ID}", {"status": "error"}, status=404, method="GET")
    serve(server, hostname=named.name, serial=SERIAL)


def _merge_of_a_split_chassis(server, side):
    case = MergeCase(server)
    sibling = seed_mapping(make_device("split-sibling"), SERVER, oob=DONOR_ID + 1)
    make_virtual_chassis("split-chassis", getattr(case, side), sibling)
    serve(server, HOST_ID, hostname="winner.example.net", ip="198.51.100.74")
    serve(server, **case.row)


def merge_with_a_split_winner(server):
    _merge_of_a_split_chassis(server, "target")


def merge_with_a_split_donor(server):
    _merge_of_a_split_chassis(server, "donor")


def _merge_with_a_link_on_a_sibling(server, side):
    """The other member of the chassis of one candidate holds its link."""
    case = MergeCase(server)
    device = getattr(case, side)
    holder = seed_stored_mapping(make_device("chassis-holder"), stored(device), save=True)
    seed_stored_mapping(device, {}, save=True)
    make_virtual_chassis("merge-chassis", holder, device)
    serve(server, HOST_ID, hostname="winner.example.net", ip="198.51.100.74")
    serve(server, **case.row)
    return case


def merge_with_the_winner_link_on_a_sibling(server):
    _merge_with_a_link_on_a_sibling(server, "target")


def merge_with_the_donor_link_on_a_sibling(server):
    _merge_with_a_link_on_a_sibling(server, "donor")


def merge_of_an_unlinked_name_match_and_its_controller(server):
    """Without the serial match, the row looks like the controller of the name match."""
    make_device("ambiguous.example.net")
    seed_mapping(make_device("serial-holder", serial=SERIAL), SERVER, own=HOST_ID)
    serve(server, HOST_ID, hostname="serial-holder.example.net", ip="198.51.100.74")
    _device_type("iDRAC9", "Dell")
    Platform.objects.create(name="idrac", slug="idrac")
    serve(server, hostname="ambiguous.example.net", serial=SERIAL, os="idrac", hardware="iDRAC9")


def name_match_with_the_serial_of_an_unlinked_member_of_a_linked_chassis(server):
    """Neither matched Device holds a link, so the row proves no pair."""
    make_device("ambiguous.example.net")
    master = seed_mapping(make_device("chassis-master"), SERVER, own=HOST_ID)
    make_virtual_chassis("linked-chassis", master, make_device("serial-holder", serial=SERIAL))
    serve(server, HOST_ID, hostname="chassis-master.example.net", ip="198.51.100.74")
    serve(server, hostname="ambiguous.example.net", serial=SERIAL, os="idrac", hardware="iDRAC9")


def name_match_with_the_serial_of_another_device(server):
    make_device("ambiguous.example.net")
    make_device("serial-holder", serial=SERIAL)
    serve(server, hostname="ambiguous.example.net", serial=SERIAL, os="idrac")


def serial_match_with_its_address_on_the_matched_member(server):
    """The member with the serial has the address, and another member has the link and gets the controller."""
    serial_match_with_the_same_name_in_a_chassis(server)
    ip_on(Device.objects.get(name="chassis-member"), f"{ADDRESS}/32", "idrac0")


def legacy_vm_in_a_cluster(server):
    vm = make_vm("vm.example.net")
    seed_stored_mapping(vm, ROW_ID, save=True)
    serve(server, hostname=vm.name)
    return vm


STATES = [
    *map(_state_of, (LinkCase, AttachCase, PromoteCase, MergeCase)),
    linked_with_drift,
    linked_with_a_serial_of_another_device,
    linked_with_a_type_that_the_platform_refuses,
    linked_with_values_that_are_too_long,
    linked_with_an_invalid_rack_face,
    linked_to_a_foreign_controller,
    linked_as_the_controller,
    chassis_member_with_another_name,
    name_match_with_another_type,
    name_match_with_another_type_and_another_host,
    name_match_with_a_type_that_the_platform_refuses,
    name_match_with_another_serial,
    name_match_with_a_legacy_id,
    name_match_of_the_controller,
    name_match_of_the_controller_with_a_taken_slot,
    name_match_with_a_generic_controller_name,
    serial_match_with_another_name,
    serial_match_of_a_controller_that_only_its_sysname_names,
    serial_match_with_the_same_name_in_a_chassis,
    address_match,
    address_match_at_the_oob_ip,
    address_match_at_an_oob_ip_that_is_also_primary,
    legacy_id_with_the_serial,
    legacy_id_without_the_serial,
    vm_by_name,
    vm_by_address,
    vm_with_another_host,
    linked_vm_with_drift,
    promotion_with_every_value,
    promotion_of_a_foreign_controller,
    linked_controller_with_another_type,
    linked_controller_with_another_platform,
    linked_vm_controller_with_another_platform,
    name_match_of_a_modelled_controller,
    promotion_that_takes_the_controller_type,
    merge_of_a_foreign_controller,
    merge_with_an_empty_controller_slot,
    merge_with_full_slots,
    merge_inside_one_chassis,
    merge_that_would_lose_a_controller,
    merge_with_a_split_winner,
    merge_with_a_split_donor,
    merge_with_the_winner_link_on_a_sibling,
    merge_with_the_donor_link_on_a_sibling,
    merge_of_an_unlinked_name_match_and_its_controller,
    name_match_with_the_serial_of_an_unlinked_member_of_a_linked_chassis,
    name_match_with_the_serial_of_another_device,
    serial_match_with_its_address_on_the_matched_member,
    legacy_vm_in_a_cluster,
]


def _snapshot():
    """Return what an import action can change on each Device and VM."""
    columns = ("pk", "name", "serial", "platform_id", "custom_field_data")
    return (
        list(Device.objects.order_by("pk").values_list(*columns, "device_type_id", "oob_ip_id")),
        list(VirtualMachine.objects.order_by("pk").values_list(*columns)),
    )


def _written(client, view, data):
    """Return what one request writes and its text, and undo it: a view can refuse to run in an atomic block."""
    before = _snapshot()
    savepoint = connection.savepoint()
    text = post(client, view, **data)
    changed = _snapshot() != before
    confirmed = None
    if INTENT_FIELD in text:
        assert not changed
        (form,) = read_dialog(text).forms
        post(client, view, **form.fields)
        confirmed = _snapshot() != before
    connection.savepoint_rollback(savepoint)
    cache.clear()
    return changed, confirmed, text


def _requests(dialog, answer):
    """Yield the view, the data and the form of each operation that an import action knows, offered or not."""
    for obj in [*Device.objects.order_by("pk"), *VirtualMachine.objects.order_by("pk")]:
        target = {"existing_device_id": str(obj.pk), "existing_device_type": obj._meta.model_name}
        for action in ACTIONS:
            data = {**target, "action": action}
            yield LINK, data | answer, dialog.form(LINK, **data)
        if isinstance(obj, Device):
            data = {"existing_device_id": str(obj.pk)}
            form = dialog.form(OOB, **data)
            yield OOB, data | answer | {"oob_interface_id": "__new__", "oob_new_interface_name": "bmc"}, form
            yield from _promotions(dialog, data, answer)
            yield from _merges(dialog, obj, answer)


def _promotions(dialog, data, answer):
    form = dialog.form(PROMOTE, **data)
    if form is None:
        yield PROMOTE, data | answer, None
        return
    overrides = ("override_name", "override_device_type_id", "override_platform_id")
    offered = [form.options[f"_promote_{name}_choice"] for name in ("name", "dt", "pl")]
    others = (
        "not-offered",
        str(_device_type("Not offered").pk),
        str(Platform.objects.get_or_create(name="No", slug="no")[0].pk),
    )
    for picked in product(
        *[
            ["", *dict.fromkeys(value for value in [*values, other] if value != "keep")]
            for values, other in zip(offered, others, strict=True)
        ]
    ):
        key = "".join("1" if value else "0" for value in picked)
        shown = all(not value or value in values for value, values in zip(picked, offered, strict=True))
        possible = shown and key not in dialog.promote_refusals
        yield PROMOTE, {**data, **answer, **dict(zip(overrides, picked, strict=True))}, form if possible else None


def _merges(dialog, winner, answer):
    form = dialog.form(MERGE)
    offered = form is not None and form.enabled and str(winner.pk) in form.options.get("winner_pk", [])
    yield MERGE, {"winner_pk": str(winner.pk)} | answer, form if offered else None


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
@pytest.mark.parametrize("answer", ["address", "host", "controller"])
@pytest.mark.parametrize("build", STATES)
def test_the_dialog_offers_exactly_what_a_request_writes(client, server, build, answer):
    build(server)
    answers = {}
    if answer != "address":
        _drop_the_address(server)
        answers = {DECLARED: answer}
    dialog = open_dialog(client, **answers)
    cache.clear()
    assert {form.fields["server_key"] for form in dialog.forms} <= {SERVER}

    for view, data, form in _requests(dialog, answers):
        label = f"{view} {data}"
        forced = form is not None and (form.fields.get("force") == "on" or "force" in form.options)
        changed, confirmed, text = _written(client, view, data)
        if forced:
            assert (changed, confirmed) == (False, None), label
            changed, confirmed, text = _written(client, view, {**data, "force": "on"})
        assert (form is not None) == (changed or confirmed is not None), f"{label}: {text}"
        assert confirmed is not False, label
        if form is None:
            assert _written(client, view, {**data, "force": "on"})[:2] == (False, None), label


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
def test_a_generic_controller_name_offers_both_roles(client, server):
    """The word "oob" can name a switch or its controller, so the user decides."""
    name_match_with_a_generic_controller_name(server)

    dialog = open_dialog(client)

    assert dialog.form(LINK, action="link") is not None
    assert dialog.form(OOB) is not None


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
def test_a_generic_controller_name_keeps_the_type_confirmation_of_the_host_link(client, server):
    """The row can still be the host, so a link must confirm that its hardware is another DeviceType."""
    from dcim.models import DeviceType

    host = make_device("same-name.example.net")
    DeviceType.objects.create(
        manufacturer=host.device_type.manufacturer, model="Other hardware", slug="other-hw", part_number="OTHER-HW"
    )
    serve(server, hostname="same-name-oob.example.net", sysName="same-name.example.net", hardware="OTHER-HW")

    dialog = open_dialog(client)

    link = dialog.form(LINK, action="link").fields
    assert _written(client, LINK, {name: value for name, value in link.items() if name != "force"})[:2] == (False, None)
    assert dialog.form(OOB) is not None


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
@pytest.mark.parametrize("slot_taken", [False, True])
@pytest.mark.parametrize("hostname", ["edge", "other-name.example.net"])
def test_a_serial_match_at_the_own_oob_ip_compares_no_hardware(client, server, hostname, slot_taken):
    """Neither the name nor the hardware shows a controller, only the address does."""
    host = make_device("edge", serial=SERIAL)
    if slot_taken:
        seed_mapping(host, SERVER, own=HOST_ID, oob=DONOR_ID)
    host.oob_ip = ip_on(host, f"{ADDRESS}/32", "mgmt0")
    host.save()
    _device_type("Row type")
    serve(server, hostname=hostname, serial=SERIAL, hardware="Row type")

    dialog = open_dialog(client)

    assert (dialog.form(OOB) is None) is slot_taken
    assert dialog.form(LINK) is None
    assert "Type mismatch" not in dialog.html
    assert "Device type mismatch" not in dialog.html


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
def test_a_promotion_can_map_unknown_hardware_when_the_row_can_have_both_roles(client, server):
    """The dialog preselects the controller, but the promotion takes a device type only from mapped hardware."""
    seed_mapping(make_device("neutral-old-name", serial=SERIAL), SERVER, own=HOST_ID)
    serve(server, HOST_ID, hostname="neutral-old-name", ip="198.51.100.72")
    serve(server, hostname="neutral-new-name", serial=SERIAL, hardware="Unmapped hardware")

    dialog = open_dialog(client)

    assert dialog.form(OOB) is not None
    assert dialog.form(PROMOTE) is not None
    fields = dialog.form(MAP_TYPE).fields | {"device_type_id": str(_device_type("Row type").pk)}
    assert read_dialog(post(client, MAP_TYPE, **fields)).form(PROMOTE) is not None


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
def test_a_controller_whose_raw_hostname_names_the_host_is_attached(client, server):
    """The import prefers the sysName, which names no Device; only the raw hostname matches."""
    host = make_device("raw-edge.example")
    serve(server, hostname="raw-edge.example", sysName="raw-edge-oob")
    naming = {"use-sysname-toggle": "on"}
    form = open_dialog(client, **naming).form(OOB)

    post(client, OOB, **form.fields | naming)

    assert read_mapping(Device.objects.get(pk=host.pk)).oob_id(SERVER) == ROW_ID


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
def test_a_serial_match_as_the_controller_gives_its_host_no_new_platform(client, server):
    """The row has the role of the controller only by its serial: its name and OS name no controller type."""
    host = make_device("platform-edge", serial=f"\u00a0{SERIAL}\u00a0")
    serve(server, hostname="platform-edge-oob", serial=SERIAL)
    dialog = open_dialog(client)
    assert dialog.form(OOB) is not None
    assert "Map or create platform" not in dialog.html

    text = post(client, "create_platform_from_import", platform_name="Controller OS")

    assert REFUSALS[Reason.OWN_CONTROLLER_ID] in text
    assert not Platform.objects.filter(name="Controller OS").exists()
    assert Device.objects.get(pk=host.pk).platform is None


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
@pytest.mark.parametrize("oob_type", ["oob", "idrac"])
def test_a_serial_match_with_an_oob_sysname_is_offered_only_as_the_controller(client, server, oob_type):
    """LibreNMS often knows a device by its address, so the hostname says nothing about the role."""
    serial_match_of_a_controller_that_only_its_sysname_names(server, f"edge-{oob_type}")
    dialog = open_dialog(client)
    assert dialog.form(LINK, action="update") is None

    post(client, OOB, **dialog.form(OOB).fields)

    assert stored(Device.objects.get(name="edge")) == {SERVER: {"oob": {"id": ROW_ID, "type": oob_type}}}


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
def test_the_hardware_of_a_controller_is_not_compared_with_the_type_of_its_host(client, server):
    _device_type("iDRAC9", "Dell")
    case = AttachCase(server)
    serve(server, **case.row, hardware="iDRAC9")

    details = reverse("plugins:netbox_librenms_plugin:device_validation_details", args=[ROW_ID])
    response = client.get(details, {"server_key": SERVER})
    validation = response.context["validation"]
    (type_cell,) = re.findall(r">Device Type</td>\s*<td>(.*?)</td>", response.content.decode(), flags=re.S)

    assert validation["existing_device"] == case.target
    assert validation["device_type_mismatch"] is False
    assert str(case.target.device_type) in type_cell
    assert "mdi-check-circle" not in type_cell


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
def test_the_own_name_with_an_oob_domain_is_no_controller_name(client, server):
    make_device("edge", serial=SERIAL)
    serve(server, hostname=ADDRESS, sysName="edge.oob.example", serial=SERIAL)
    naming = {"use-sysname-toggle": "on", "strip-domain-toggle": "off"}

    dialog = open_dialog(client, **naming)

    assert dialog.form(LINK, action="update") is not None
    assert dialog.form(OOB) is None


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
def test_the_domain_of_the_own_name_gives_the_controller_no_type(client, server):
    make_device("edge", serial=SERIAL)
    serve(server, hostname="edge-oob", sysName="edge.ilo.example", serial=SERIAL)
    naming = {"use-sysname-toggle": "on", "strip-domain-toggle": "off"}

    post(client, OOB, **open_dialog(client, **naming).form(OOB).fields)

    assert stored(Device.objects.get(name="edge")) == {SERVER: {"oob": {"id": ROW_ID, "type": "oob"}}}


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
def test_a_host_at_a_shared_primary_and_oob_address_can_take_a_new_platform(client, server):
    """The address is also the primary one, and nothing else names a controller."""
    address_match_at_an_oob_ip_that_is_also_primary(server)
    form = _window(client, open_dialog(client)).form("create_platform_from_import")

    post(client, "create_platform_from_import", **form.fields | {"platform_name": "Shared address OS"})

    assert Device.objects.get(name="by-address").platform.name == "Shared address OS"


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
def test_a_host_at_a_shared_primary_and_oob_address_keeps_its_field_actions(client, server):
    Platform.objects.create(name="ios", slug="ios")
    address_match_at_an_oob_ip_that_is_also_primary(server)

    form = open_dialog(client).form(LINK, action="sync_platform")
    post(client, LINK, **form.fields)

    assert Device.objects.get(name="by-address").platform.name == "ios"


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
def test_a_shared_name_with_a_broken_serial_rule_offers_no_action(client, server):
    """The serial names the first Device, but the broken rule of another manufacturer leaves the match unproved."""
    first = make_device("shared-name.example.net", serial=SERIAL)
    site = Site.objects.create(name="Shared name site", slug="shared-name-site")
    Device.objects.create(name=first.name, device_type=first.device_type, role=first.role, site=site, status="active")
    rule = NormalizationRule.objects.create(
        scope="serial",
        match_pattern=r"^OTHER-(.+)$",
        replacement=r"\1",
        manufacturer=Manufacturer.objects.create(name="Broken rule maker", slug="broken-rule-maker"),
    )
    # A stored row from before the model check of the replacement.
    NormalizationRule.objects.filter(pk=rule.pk).update(replacement=r"KEY-\1")
    Platform.objects.create(name="ios", slug="ios")
    serve(server, hostname=first.name, serial=SERIAL, os="ios")
    dialog = open_dialog(client)

    target = {"existing_device_id": str(first.pk), "existing_device_type": "device"}
    text = post(client, LINK, **target, action="sync_platform")

    assert dialog.forms == []
    assert "Map or create platform" not in dialog.html
    assert VALIDATION_ERROR_ISSUE_PREFIX in text
    assert not Device.objects.exclude(platform=None).exists()


def _drop_the_address(server):
    """Serve the row of the state again without an address."""
    (row,) = server.routes[f"GET /api/v0/devices/{ROW_ID}"][1]["devices"]
    row["ip"] = ""


def _row_html(client, **data):
    """Change a control of the import row, and return the HTML of the new row."""
    response = client.post(
        reverse("plugins:netbox_librenms_plugin:device_import_plan_update", args=[ROW_ID]),
        {"server_key": SERVER, **data},
        headers={"HX-Request": "true"},
    )
    assert response.status_code == 200
    return f"<table>{response.content.decode()}</table>"


def _import_row(client, **data):
    """Change a control of the import row, and return what the new row lets the user choose."""
    return read_dialog(_row_html(client, **data), url_attribute="hx-post")


def _row_hostname(client):
    """Return the LibreNMS hostname that the import row shows."""
    return element_text(_row_html(client), "data-import-column", "hostname")


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
class TestMatchedRowWithoutAnAddress:
    """The user says what the row is, in the import row and in the dialog."""

    @pytest.fixture(params=[_state_of(LinkCase), vm_by_name], ids=["device", "vm"])
    def matched(self, request, server):
        request.param(server)
        _drop_the_address(server)

    @pytest.mark.usefixtures("matched")
    def test_host_is_preselected(self, client):
        dialog = open_dialog(client)

        assert (_import_row(client).declared, dialog.declared) == ("host", "host")
        assert dialog.form(LINK, action="link").fields[DECLARED] == "host"
        assert dialog.reasons == set()

    @pytest.mark.usefixtures("matched")
    def test_the_controller_choice_withholds_the_link(self, client):
        dialog = open_dialog(client, **{DECLARED: "controller"})

        assert (_import_row(client, **{DECLARED: "controller"}).declared, dialog.declared) == ("controller",) * 2
        assert dialog.form(LINK, action="link") is None
        assert dialog.reasons == {Reason.CONTROLLER_TYPE}

    def test_the_control_of_the_dialog_asks_for_the_offers_of_the_new_choice(self, client, server):
        LinkCase(server)
        serve(server, hostname="link.example.net", ip="")
        url = open_dialog(client).declared_url

        response = client.get(f"{url}&{DECLARED}=controller", headers={"HX-Request": "true"})
        dialog = read_dialog(response.content.decode())

        assert dialog.declared == "controller"
        assert dialog.form(OOB).fields[DECLARED] == "controller"

    @pytest.mark.parametrize("build", [linked_with_drift, linked_as_the_controller])
    def test_a_linked_row_has_no_choice(self, client, server, build):
        build(server)
        _drop_the_address(server)

        assert (_import_row(client).declared, open_dialog(client).declared) == (None, None)

    def test_a_row_with_an_address_has_no_choice(self, client, server):
        name_match_with_another_type(server)

        assert (_import_row(client).declared, open_dialog(client).declared) == (None, None)


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
def test_the_dialog_reads_the_row_live(client, server):
    """The search row can be older than the dialog; the import row stays on it."""
    linked_with_drift(server)
    _import_row(client)
    assert open_dialog(client).form(LINK, action="sync_name") is not None
    serve(server, hostname="drift")
    before = len(server.requests)

    assert _row_hostname(client) == "renamed.example.net"
    assert len(server.requests) == before
    assert open_dialog(client).form(LINK, action="sync_name") is None


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
def test_only_a_write_drops_the_cached_search_row(client, server):
    linked_with_drift(server)
    _import_row(client)
    serve(server, hostname="drift", hardware="Row type")

    dialog = open_dialog(client)
    _window(client, dialog)
    assert _row_hostname(client) == "renamed.example.net"

    post(client, LINK, **dialog.form(LINK, action="update_type").fields)
    assert _row_hostname(client) == "drift"


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
def test_a_linked_row_that_is_not_the_object_says_why_in_a_text(client, server):
    linked_to_a_foreign_controller(server)

    assert (
        'role="note" data-offer-refusal data-identity-refusal="foreign_controller_address"' in open_dialog(client).html
    )


@pytest.mark.django_db
class TestLimitedViewer:
    def test_an_object_that_the_viewer_cannot_change_gets_no_action(self, client, server):
        case = LinkCase(server)
        serve(server, **case.row)
        viewer = make_user_with_perms("import-offer-viewer", [("view", Device), ("view", VirtualMachine)])
        viewer = grant(viewer, "change", Device, constraints={"name": "another-device"})
        client.force_login(viewer)
        dialog = open_dialog(client)
        cache.clear()

        assert dialog.form(LINK, action="link") is None
        assert _written(client, LINK, case.data)[:2] == (False, None)

    @pytest.mark.parametrize("build", [_state_of(LinkCase), linked_with_drift, _state_of(PromoteCase)])
    def test_the_dialog_names_no_hidden_holder_of_the_address(self, client, server, build):
        build(server)
        holder = seed_mapping(hold_oob_ip(), SERVER, own=99871)
        viewer = make_user_with_perms("import-offer-viewer", [])
        for action in ("view", "change"):
            viewer = grant(
                viewer,
                action,
                Device,
                constraints=[{"name__contains": "."}, {"name": "drift"}, {"name__startswith": "promote"}],
            )
        client.force_login(viewer)
        dialog = open_dialog(client)

        assert Reason.FOREIGN_CONTROLLER_ADDRESS in dialog.reasons
        assert HIDDEN not in dialog.html
        assert "99871" not in dialog.html
        assert holder.get_absolute_url() not in dialog.html


def _viewer_of_all_but(name):
    """Return a user who may do what a superuser may, except to see or change the Device *name*."""
    others = (VirtualMachine, Interface, IPAddress, DeviceType, Platform)
    perms = [(action, model) for action in ("view", "add", "change") for model in others]
    viewer = make_user_with_perms("import-offer-limited", perms)
    for action in ("view", "change"):
        viewer = grant(viewer, action, Device, constraints=[{"name__lt": name}, {"name__gt": name}])
    return viewer


def _offered_writes(client):
    """Return the operations that the dialog offers and that a request writes; the two must be the same."""
    dialog = open_dialog(client)
    cache.clear()
    writes = set()
    for view, data, form in list(_requests(dialog, dialog.answer)):
        force = {"force": "on"} if view == LINK else {}
        changed, confirmed, text = _written(client, view, data | force)
        assert (form is not None) or not (changed or confirmed), (view, data, text)
        if changed or confirmed:
            writes.add((view, *sorted(data.items())))
    return writes


@pytest.mark.django_db
@pytest.mark.parametrize("build", STATES)
def test_a_viewer_who_sees_less_gets_no_action_that_a_full_viewer_does_not_get(client, server, build):
    build(server)
    client.force_login(make_superuser("import-offer-full"))
    full = _offered_writes(client)

    for name in list(Device.objects.order_by("pk").values_list("name", flat=True)):
        savepoint = connection.savepoint()
        client.force_login(_viewer_of_all_but(name))
        assert _offered_writes(client) <= full, name
        connection.savepoint_rollback(savepoint)


@pytest.mark.django_db
class TestAMergeWithACandidateThatTheViewerMayNotSee:
    @pytest.fixture
    def dialog(self, client, server):
        merge_of_an_unlinked_name_match_and_its_controller(server)
        client.force_login(_viewer_of_all_but("serial-holder"))
        return open_dialog(client)

    def test_the_dialog_says_it_without_the_name_or_the_id(self, dialog):
        holder = Device.objects.get(name="serial-holder")

        assert OUT_OF_SCOPE_MERGE_MESSAGE in unescape(dialog.html)
        for hidden in (holder.name, holder.get_absolute_url(), str(HOST_ID)):
            assert hidden not in dialog.html

    def test_no_request_binds_the_row_or_takes_its_values(self, client, dialog):
        matched = Device.objects.get(name="ambiguous.example.net")
        before = _snapshot()

        for view, data, form in list(_requests(dialog, dialog.answer)):
            assert form is None, (view, data)
            post(client, view, **data | ({"force": "on"} if view == LINK else {}))

        assert _snapshot() == before
        assert not stored(matched)

    def test_the_hardware_mapping_form_stays(self, client, server):
        """The mapping is global and binds the row to no Device, so the hidden serial match does not matter."""
        matched = make_device("ambiguous.example.net")
        seed_mapping(make_device("serial-holder", serial=SERIAL), SERVER, own=HOST_ID)
        serve(server, HOST_ID, hostname="serial-holder.example.net", ip="198.51.100.74")
        serve(server, hostname="ambiguous.example.net", serial=SERIAL, hardware="Unmapped hardware")
        client.force_login(grant(_viewer_of_all_but("serial-holder"), "add", DeviceTypeMapping))
        dialog = open_dialog(client)
        assert OUT_OF_SCOPE_MERGE_MESSAGE in unescape(dialog.html)

        post(client, MAP_TYPE, **dialog.form(MAP_TYPE).fields)

        assert DeviceTypeMapping.objects.get().netbox_device_type == matched.device_type


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
def test_the_hardware_of_a_member_beside_the_link_holder_can_be_mapped(client, server):
    """The chassis has its link on another member, so this member gets none; the mapping is global and needs none."""
    holder = seed_mapping(make_device("chassis-holder"), SERVER, own=HOST_ID)
    member = make_device("chassis-member")
    make_virtual_chassis("offer-map-vc", holder, member)
    serve(server, hostname="chassis-member", hardware="Unmapped hardware")
    dialog = open_dialog(client)
    assert dialog.reasons == {Reason.LINK_HELD_ELSEWHERE}

    post(client, MAP_TYPE, **dialog.form(MAP_TYPE).fields)

    assert DeviceTypeMapping.objects.get().netbox_device_type == member.device_type


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("build", "hidden", "message"),
    [
        (merge_of_an_unlinked_name_match_and_its_controller, "serial-holder", OUT_OF_SCOPE_MERGE_MESSAGE),
        (_state_of(AttachCase), "attach-host", OUT_OF_SCOPE_MATCH_MESSAGE),
    ],
    ids=["merge candidate", "match"],
)
def test_a_row_with_a_hidden_match_creates_no_platform(client, server, build, hidden, message):
    build(server)
    client.force_login(_viewer_of_all_but(hidden))
    dialog = open_dialog(client)
    window = reverse("plugins:netbox_librenms_plugin:create_platform_from_import", args=[ROW_ID])
    before = _snapshot()

    text = post(client, "create_platform_from_import", platform_name="new-platform")
    shown = with_shown(client, ROW_ID, {"server_key": SERVER})
    opened = client.get(window, shown, headers={"HX-Request": "true"}).content.decode()

    assert window not in dialog.html
    # The dialog already says it, so the refusal tells the viewer nothing new.
    assert all(message in answer for answer in (unescape(dialog.html), text, unescape(opened)))
    assert _snapshot() == before
    assert not Platform.objects.filter(name="new-platform").exists()


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
class TestTheStateThatTheWriteLeaves:
    """A new device type or platform must not end the only reason why the row may be the host."""

    @pytest.mark.parametrize(
        ("build", "action"),
        [
            (linked_controller_with_another_type, "update_type"),
            (linked_controller_with_another_platform, "sync_platform"),
            (linked_vm_controller_with_another_platform, "sync_platform"),
            (name_match_of_a_modelled_controller, "link"),
        ],
    )
    def test_a_write_that_the_rule_refuses_afterwards_is_not_offered(self, client, server, build, action):
        target = build(server)
        dialog = open_dialog(client)
        cache.clear()

        data = {"existing_device_id": str(target.pk), "existing_device_type": target._meta.model_name}
        changed, _confirmed, text = _written(client, LINK, {**data, "action": action, "force": "on"})

        assert (changed, REFUSALS[Reason.CONTROLLER_TYPE] in text) == (False, True)
        assert dialog.form(LINK, action=action) is None
        assert dialog.reasons == {Reason.CONTROLLER_TYPE}

    def test_a_promotion_keeps_only_the_values_that_the_rule_accepts(self, client, server):
        target = promotion_that_takes_the_controller_type(server)
        dialog = open_dialog(client)
        cache.clear()
        data = {"existing_device_id": str(target.pk)}

        assert _written(client, PROMOTE, data)[0]
        changed, _confirmed, text = _written(
            client, PROMOTE, {**data, "override_device_type_id": str(_device_type("Row type").pk)}
        )

        assert (changed, REFUSALS[Reason.CONTROLLER_TYPE] in text) == (False, True)
        assert dialog.promote_refusals["010"] == REFUSALS[Reason.CONTROLLER_TYPE]

    def test_the_locked_row_decides_it_again(self, client, server):
        """The offer sees a controller platform, and the row that the save locks has none."""
        target = _modelled_as_a_controller(linked_controller_with_another_type(server), by_platform=True)
        data = {"existing_device_id": str(target.pk), "existing_device_type": "device", "action": "update_type"}
        removed = []

        def lose_the_platform(execute, sql, params, many, context):
            if "FOR UPDATE" in sql and not removed:
                removed.append(True)
                Device.objects.filter(pk=target.pk).update(platform=None)
            return execute(sql, params, many, context)

        with connection.execute_wrapper(lose_the_platform):
            text = post(client, LINK, **data, force="on")

        assert removed
        assert REFUSALS[Reason.CONTROLLER_TYPE] in text
        assert Device.objects.get(pk=target.pk).device_type_id == target.device_type_id


def _window(client, dialog):
    """Open the platform window with the button of *dialog*."""
    (button,) = [tag for tag in open_tags(dialog.html, "button") if tag.get("aria-label") == "Map or create platform"]
    response = client.get(f"{button['hx-get']}&{urlencode(dialog.answer)}", headers={"HX-Request": "true"})
    return read_dialog(response.content.decode())


def _confirmation(client, dialog):
    """Ask to replace the host link of the matched Device, and return the confirmation."""
    return read_dialog(post(client, LINK, **dialog.form(LINK, action="link").fields | {"force": "on"}))


def _dialog(_client, dialog):
    return dialog


# Each operation: the state that offers it, the window that has its form, its view, and the fields that the user picks.
OPERATIONS = {
    "link": (_state_of(LinkCase), _dialog, LINK, {"action": "link"}),
    "update": (serial_match_with_another_name, _dialog, LINK, {"action": "update"}),
    "update_serial": (name_match_with_another_serial, _dialog, LINK, {"action": "update_serial"}),
    "update_type": (linked_with_drift, _dialog, LINK, {"action": "update_type"}),
    "sync_name": (linked_with_drift, _dialog, LINK, {"action": "sync_name"}),
    "sync_serial": (linked_with_drift, _dialog, LINK, {"action": "sync_serial"}),
    "sync_platform": (linked_with_drift, _dialog, LINK, {"action": "sync_platform"}),
    "migrate": (legacy_id_with_the_serial, _dialog, LINK, {"action": "migrate_librenms_id"}),
    "replace": (name_match_with_another_host, _confirmation, LINK, {}),
    "attach": (_state_of(AttachCase), _dialog, OOB, {}),
    "promote": (_state_of(PromoteCase), _dialog, PROMOTE, {}),
    "merge": (_state_of(MergeCase), _dialog, MERGE, {}),
    "map_type": (_state_of(LinkCase), _dialog, MAP_TYPE, {}),
    "map_platform": (_state_of(LinkCase), _window, MAP_PLATFORM, {}),
    "create_platform": (_state_of(LinkCase), _window, "create_platform_from_import", {"platform_name": "Shown OS"}),
}


def _submission(client, operation):
    """Open the dialog of the served row, and return the view and the fields that *operation* submits from it."""
    _build, window, view, picked = OPERATIONS[operation]
    dialog = window(client, open_dialog(client))
    fields = dialog.form(view, **{name: value for name, value in picked.items() if name == "action"}).fields | picked
    if view == MERGE:
        fields["winner_pk"] = str(Device.objects.get(name="merge.example.net").pk)
    elif view == MAP_TYPE:
        fields["device_type_id"] = str(_device_type("Chosen type").pk)
    elif view == MAP_PLATFORM:
        fields["platform_id"] = str(Platform.objects.create(name="Chosen", slug="chosen").pk)
    return view, fields


def _records():
    """Return every record that an operation of the dialog can write."""
    models = (DeviceTypeMapping, PlatformMapping, Platform, Interface, IPAddress)
    return _snapshot(), [list(model.objects.order_by("pk").values()) for model in models]


def _submitted(client, view, fields):
    """Return whether the request wrote, whether it was refused because the data changed, and its text."""
    before = _records()
    text = post(client, view, **fields)
    return _records() != before, SHOWN_CHANGED in text, text


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
@pytest.mark.parametrize("operation", OPERATIONS)
class TestTheRequestWritesWhatTheDialogShowed:
    """Each operation writes from its own open dialog, and refuses when that dialog showed other data."""

    @pytest.fixture(autouse=True)
    def _state(self, server, operation):
        OPERATIONS[operation][0](server)

    def test_the_open_dialog_writes(self, client, operation):
        written, refused, text = _submitted(client, *_submission(client, operation))

        assert (written, refused) == (True, False), text

    @pytest.mark.parametrize("fact", SHOWN_FACTS)
    def test_a_changed_fact_is_refused(self, client, server, operation, fact):
        submission = _submission(client, operation)
        (row,) = server.routes[f"GET /api/v0/devices/{ROW_ID}"][1]["devices"]
        row[fact] = "198.51.100.99" if fact == "ip" else f"other {row.get(fact)}"

        written, refused, text = _submitted(client, *submission)

        assert (written, refused) == (False, True), text

    @pytest.mark.parametrize("digest", ["", "0" * 64], ids=["missing", "wrong"])
    def test_a_request_without_the_digest_is_refused(self, client, operation, digest):
        view, fields = _submission(client, operation)

        written, refused, text = _submitted(client, view, fields | {SHOWN_FIELD: digest})

        assert (written, refused) == (False, True), text

    def test_an_object_that_was_edited_is_refused(self, client, operation):
        """The match, or a merge candidate."""
        _assert_each_edit_is_refused(client, _submission(client, operation))


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
def test_a_serial_that_changes_from_zero_to_missing_is_refused(client, server):
    """LibreNMS sends an all-digit serial as a JSON number, so 0 is a serial."""
    OPERATIONS["sync_name"][0](server)
    (row,) = server.routes[f"GET /api/v0/devices/{ROW_ID}"][1]["devices"]
    row["serial"] = 0
    submission = _submission(client, "sync_name")
    row["serial"] = None

    written, refused, text = _submitted(client, *submission)

    assert (written, refused) == (False, True), text


class _ReadRecorder(dict):
    """A LibreNMS row that keeps the names of the facts that its readers ask for."""

    def __init__(self, row, read):
        super().__init__(row)
        self._read = read

    def __getitem__(self, name):
        self._read.add(name)
        return super().__getitem__(name)

    def get(self, name, default=None):
        self._read.add(name)
        return super().get(name, default)


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
@pytest.mark.parametrize("operation", OPERATIONS)
def test_an_operation_reads_no_fact_that_the_digest_leaves_out(client, server, operation, monkeypatch):
    from netbox_librenms_plugin.librenms_api import LibreNMSAPI

    OPERATIONS[operation][0](server)
    submission = _submission(client, operation)
    request_row, read = LibreNMSAPI.get_device_info, set()

    def recorded(api, *args, **kwargs):
        found, row = request_row(api, *args, **kwargs)
        return found, _ReadRecorder(row, read)

    monkeypatch.setattr(LibreNMSAPI, "get_device_info", recorded)

    assert _submitted(client, *submission)[0]
    # The ID names the row, the table adds "_validation" to it, and the status is only shown.
    assert read - {"device_id", "_validation", "status"} == set(SHOWN_FACTS)


def _assert_each_edit_is_refused(client, submission):
    objects = [*Device.objects.order_by("pk"), *VirtualMachine.objects.order_by("pk")]
    assert objects
    for obj in objects:
        savepoint = connection.savepoint()
        obj.comments = "Edited"
        obj.save()

        written, refused, text = _submitted(client, *submission)

        assert (written, refused) == (False, True), f"{obj}: {text}"
        connection.savepoint_rollback(savepoint)
        cache.clear()

    written, refused, text = _submitted(client, *submission)
    assert (written, refused) == (True, False), text


def _move_the_link_to_a_new_sibling(server, device):
    """Put *device* in a chassis whose first member stores its LibreNMS link, and has the name of the linked row."""
    sibling = make_device(f"{device.name}-sibling")
    seed_stored_mapping(sibling, stored(device), save=True)
    seed_stored_mapping(device, {}, save=True)
    make_virtual_chassis("shown-chassis", sibling, device)
    if read_mapping(sibling).own_id(SERVER) == DONOR_ID:
        serve(server, DONOR_ID, hostname=sibling.name, ip="198.51.100.73")


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
@pytest.mark.parametrize(
    "operation",
    ["link", "attach", "merge", "map_type", "map_platform", "create_platform"],
)
def test_an_edited_member_with_the_link_of_the_chassis_is_refused(client, server, operation):
    """A promotion needs the link on the matched Device, so no other member has it."""
    OPERATIONS[operation][0](server)
    # In a merge, the donor is the last Device of the state.
    _move_the_link_to_a_new_sibling(server, Device.objects.order_by("pk").last())

    _assert_each_edit_is_refused(client, _submission(client, operation))


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
def test_a_chassis_position_that_the_netbox_form_changed_is_refused(client, server):
    """The position is a part of the offered name."""
    chassis_member_with_another_name(server)
    members = list(Device.objects.order_by("vc_position"))
    submission = _submission(client, "sync_name")
    form = {"name": "offer-vc", "form-TOTAL_FORMS": 2, "form-INITIAL_FORMS": 2}
    for index, member in enumerate(members):
        form |= {f"form-{index}-id": member.pk, f"form-{index}-vc_position": member.vc_position + 2}

    response = client.post(reverse("dcim:virtualchassis_edit", args=[members[0].virtual_chassis_id]), form)

    assert response.status_code == 302
    assert [Device.objects.get(pk=member.pk).vc_position for member in members] == [3, 4]
    written, refused, text = _submitted(client, *submission)
    assert (written, refused) == (False, True), text


def _member_name_pattern(pattern):
    LibreNMSSettings.objects.update_or_create(pk=1, defaults={"vc_member_name_pattern": pattern})


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
@pytest.mark.parametrize(("pattern", "current"), [("-M{position}", True), ("-F{position}", False)])
def test_the_name_of_a_chassis_member_is_the_shown_one(client, server, pattern, current):
    _member_name_pattern("-M{position}")
    chassis_member_with_another_name(server)
    submission = _submission(client, "sync_name")
    _member_name_pattern(pattern)

    written, refused, text = _submitted(client, *submission)

    assert (written, refused) == (current, not current), text
    names = set(Device.objects.values_list("name", flat=True))
    assert names == {"second-member", "stack.example.net-M1" if current else "old-name"}


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
@pytest.mark.parametrize("tracking", [True, False])
@pytest.mark.parametrize("name", ["Shown OS", "Renamed OS"])
def test_the_name_of_a_platform_is_the_shown_one(client, server, tracking, name):
    """With tracking, the name of the OS platform is a part of the name of the version platform that is created."""
    LibreNMSSettings.objects.update_or_create(pk=1, defaults={"platform_version_tracking": tracking})
    device = seed_mapping(make_device("tracked"), SERVER, own=ROW_ID)
    platform = Platform.objects.create(name="Shown OS", slug="shown-os")
    PlatformMapping.objects.create(librenms_os="ios", netbox_platform=platform)
    serve(server, hostname=device.name, version="1.0")
    submission = _submission(client, "sync_platform")
    platform.name = name
    platform.save()

    written, refused, text = _submitted(client, *submission)

    current = name == "Shown OS"
    assert (written, refused) == (current, not current), text
    device.refresh_from_db()
    assert str(device.platform) == (("Shown OS 1.0" if tracking else "Shown OS") if current else "None")


def _another_match():
    Device.objects.filter(name="link.example.net").update(name="moved-away")
    make_device("link.example.net")


def _another_host_link():
    seed_mapping(Device.objects.get(name="link.example.net"), SERVER, own=HOST_ID)


def _another_donor():
    Device.objects.filter(serial=SERIAL).update(serial="MOVED-SERIAL")
    make_device("unseen-donor", serial=SERIAL)


def _another_type():
    DeviceTypeMapping.objects.create(librenms_hardware="row type", netbox_device_type=_device_type("Unseen type"))


def _another_platform():
    Platform.objects.filter(name="ios").update(name="Shown", slug="shown")
    Platform.objects.create(name="ios", slug="ios")


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
class TestTheNetBoxObjectsThatTheDialogShowed:
    @pytest.mark.parametrize(
        ("operation", "change"),
        [
            ("link", _another_match),
            ("link", _another_host_link),
            ("map_type", _another_match),
            ("merge", _another_donor),
            ("update_type", _another_type),
            ("sync_platform", _another_platform),
        ],
    )
    def test_another_match_is_refused(self, client, server, operation, change):
        OPERATIONS[operation][0](server)
        submission = _submission(client, operation)
        change()

        written, refused, text = _submitted(client, *submission)

        assert (written, refused) == (False, True), text

    def test_a_new_platform_goes_to_no_device_that_the_window_did_not_show(self, client, server):
        serve(server, hostname="late-match.example.net")
        submission = _submission(client, "create_platform")
        make_device("late-match.example.net")

        written, refused, text = _submitted(client, *submission)

        assert (written, refused) == (False, True), text

    def test_the_platform_window_opens_only_for_the_data_of_the_dialog(self, client, server):
        LinkCase(server)
        serve(server, hostname="link.example.net")
        dialog = open_dialog(client)
        serve(server, hostname="link.example.net", os="other")

        window = _window(client, dialog)

        assert SHOWN_CHANGED in window.html
        assert window.forms == []


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
class TestTheOpenDialogStaysUsable:
    """A choice of the user, or an action that renders the dialog again, gives no false refusal."""

    @pytest.mark.parametrize("use_sysname", ["on", "off"])
    def test_a_naming_switch_changed_behind_the_dialog(self, client, server, user, use_sysname):
        """The request writes the name that the dialog showed, not the name of the new preference."""
        device = seed_mapping(make_device("old-name"), SERVER, own=ROW_ID)
        serve(server, hostname="by-hostname", sysName="by-sysname")
        form = open_dialog(client, **{"use-sysname-toggle": use_sysname}).form(LINK, action="sync_name")
        user.config.data = deepcopy(user.config.data)
        user.config.set("plugins.netbox_librenms_plugin.use_sysname", use_sysname == "off", commit=True)

        written, refused, text = _submitted(client, LINK, form.fields)

        device.refresh_from_db()
        assert (written, refused) == (True, False), text
        assert device.name == ("by-sysname" if use_sysname == "on" else "by-hostname")

    @pytest.mark.parametrize(
        ("os", "answer", "view"), [("ios", "host", LINK), ("ios", "controller", OOB), ("idrac", "controller", OOB)]
    )
    def test_the_host_or_controller_choice(self, client, server, os, answer, view):
        device = make_device("answered.example.net")
        serve(server, hostname=device.name, os=os, ip="")
        url = open_dialog(client).declared_url
        response = client.get(f"{url}&{DECLARED}={answer}", headers={"HX-Request": "true"})
        form = read_dialog(response.content.decode()).form(view)

        written, refused, text = _submitted(client, view, form.fields)

        assert (written, refused) == (True, False), text

    def test_a_second_action_after_a_new_platform(self, client, server):
        """The first action saved the matched Device."""
        device = seed_mapping(make_device("old-name"), SERVER, own=ROW_ID)
        serve(server, hostname="new-name", os="new-os")
        view, fields = _submission(client, "create_platform")

        dialog = read_dialog(post(client, view, **fields))
        written, refused, text = _submitted(client, LINK, dialog.form(LINK, action="sync_name").fields)

        assert (written, refused) == (True, False), text
        device.refresh_from_db()
        assert (device.name, device.platform.name) == ("new-name", "Shown OS")

    def test_a_second_action_after_a_mapping(self, client, server):
        device = linked_with_drift(server)
        serve(server, hostname="drift", hardware="Unmapped hardware")
        fields = open_dialog(client).form(MAP_TYPE).fields | {"device_type_id": str(_device_type("Row type").pk)}

        dialog = read_dialog(post(client, MAP_TYPE, **fields))
        form = dialog.form(LINK, action="update_type")

        assert _submitted(client, LINK, form.fields | {SHOWN_FIELD: fields[SHOWN_FIELD]})[:2] == (False, True)
        assert _submitted(client, LINK, form.fields)[:2] == (True, False)
        device.refresh_from_db()
        assert device.device_type == _device_type("Row type")


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
class TestTheFormsRepeatTheChoicesOfTheRow:
    def test_a_vm_match_that_only_the_vm_mode_finds(self, client, server):
        vm_by_address(server)
        make_device("serial-owner", serial=SERIAL)
        serve(server, hostname="new-name.example.net", serial=SERIAL)
        form = open_dialog(client, **{f"object_type_{ROW_ID}": "virtualmachine"}).form(LINK, action="update")

        written, refused, text = _submitted(client, LINK, form.fields)

        assert (written, refused) == (True, False), text
        assert stored(VirtualMachine.objects.get()) == {SERVER: ROW_ID}

    @pytest.mark.parametrize("as_vm", [False, True])
    @pytest.mark.parametrize("ip", [ADDRESS, ""])
    def test_each_form_has_the_choices_that_the_dialog_was_validated_with(self, client, server, as_vm, ip):
        device = LinkCase(server).target
        role = device.role_id
        if as_vm:
            choices = {"object_type": "virtualmachine", "vm_placement": "cluster", "cluster": make_cluster("offer").pk}
        else:
            choices = {"object_type": "device", "rack": Rack.objects.create(name="offer", site=device.site).pk}
        row = {f"{name}_{ROW_ID}": str(value) for name, value in {**choices, "role": role, "declared": "host"}.items()}
        serve(server, hostname=device.name, ip=ip)
        intent = parse_import_row_intent(row, ROW_ID)
        seed_mapping(device, SERVER, own=HOST_ID)

        dialog = open_dialog(client, **row)

        forms = dialog.forms + _window(client, dialog).forms + _confirmation(client, dialog).forms
        assert {MAP_TYPE, LINK, MAP_PLATFORM, "create_platform_from_import"} <= {
            resolve(form.url).url_name for form in forms
        }
        assert {parse_import_row_intent(form.fields, ROW_ID) for form in forms} == {intent}


class _ImportPage:
    """The import row in the browser: a control that the user changes answers at once, the server later."""

    def __init__(self, client, html):
        self._client = client
        (self._row,) = lxml_html.fromstring(f"<body>{html}</body>").xpath("//tr[@id=$row]", row=f"device-row-{ROW_ID}")

    def _control(self, name):
        (control,) = self._row.xpath(".//select[@name=$name]", name=f"{name}_{ROW_ID}")
        return control

    def choose(self, **choices):
        """Select the values, before the server answers the change with a new row."""
        for name, value in choices.items():
            self._control(name).value = str(value)

    def chosen(self, *names):
        return {name: self._control(name).value for name in names}

    @property
    def can_import(self):
        """Return whether the Import button of the row is enabled."""
        (button,) = self._row.xpath(".//button[@data-import-mode='single']") or [None]
        return button is not None and button.get("disabled") is None

    def open_details(self):
        """Click the button that opens the dialog, with the controls that its hx-include names, as htmx does."""
        (button,) = self._row.xpath(".//button[contains(@hx-get, '/validation/')]")
        included = []
        for selector in button.get("hx-include").split(", "):
            element_id, name = re.fullmatch(r"#(\S+)(?: \[name=(\S+)\])?", selector).groups()
            scope = self._row.xpath("self::*[@id=$id]", id=element_id)
            included += [control for row in scope for control in row.xpath(".//select[@name=$name]", name=name)]
        query = urlencode([(control.name, control.value) for control in included])
        response = self._client.get(f"{button.get('hx-get')}&{query}", headers={"HX-Request": "true"})
        assert response.status_code == 200, response.content
        return read_dialog(response.content.decode())

    def submit(self, view, fields):
        """Post *fields* from the dialog, and return the import page with the new row."""
        return _ImportPage(self._client, respond(self._client, view, **fields).content.decode())


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
class TestTheDialogHasTheChoicesOfTheRow:
    """The user opens the dialog immediately after a choice, before the server answers the choice."""

    @pytest.fixture
    def known(self, server):
        """Serve a row that needs only a role, and return the NetBox objects that it can use."""
        device = make_device("known")
        serve(server, hostname="new.example.net", os="new-os", hardware="Test chassis", location=device.site.name)
        _device_type("Test chassis")
        return device

    @staticmethod
    def _page(client, **row):
        return _ImportPage(client, _row_html(client, **{f"{name}_{ROW_ID}": str(value) for name, value in row.items()}))

    @staticmethod
    def _mapping(client, dialog, view):
        """Return the fields that the user submits with one of the three mapping forms of *dialog*."""
        if view == MAP_TYPE:
            return dialog.form(view).fields | {"device_type_id": str(_device_type("Chosen type").pk)}
        form = _window(client, dialog).form(view)
        if view == MAP_PLATFORM:
            return form.fields | {"platform_id": str(Platform.objects.create(name="Chosen", slug="chosen").pk)}
        return form.fields | {"platform_name": "Chosen"}

    @pytest.mark.parametrize("answered", [False, True], ids=["before the answer", "after the answer"])
    @pytest.mark.parametrize("view", [MAP_TYPE, MAP_PLATFORM, "create_platform_from_import"])
    def test_a_mapping_keeps_the_role_and_the_rack(self, client, server, known, view, answered):
        if view == MAP_TYPE:
            serve(server, hostname="new.example.net", hardware="Unmapped", location=known.site.name)
        choices = {"role": str(known.role_id), "rack": str(Rack.objects.create(name="offer", site=known.site).pk)}
        page = self._page(client, **(choices if answered else {}))
        page.choose(**choices)

        page = page.submit(view, self._mapping(client, page.open_details(), view))

        assert page.chosen("role", "rack") == choices
        assert page.can_import

    @pytest.mark.parametrize("answered", [False, True], ids=["before the answer", "after the answer"])
    def test_a_mapping_keeps_the_cluster_of_a_vm(self, client, known, answered):
        vm = {"object_type": "virtualmachine", "vm_placement": "cluster"}
        choices = {**vm, "cluster": str(make_cluster("offer").pk), "role": str(known.role_id)}
        page = self._page(client, **(choices if answered else vm))
        page.choose(**choices)

        page = page.submit(MAP_PLATFORM, self._mapping(client, page.open_details(), MAP_PLATFORM))

        assert page.chosen(*choices) == choices
        assert page.can_import

    @pytest.mark.parametrize(
        ("answered", "changed"),
        [
            ({}, {}),
            ({}, {"object_type": "virtualmachine"}),
            ({"object_type": "virtualmachine"}, {"vm_placement": "cluster"}),
            ({"object_type": "virtualmachine", "vm_placement": "cluster"}, {}),
            ({"object_type": "virtualmachine", "vm_placement": "host"}, {}),
            ({"object_type": "virtualmachine", "vm_placement": "host"}, {"object_type": "device"}),
        ],
    )
    @pytest.mark.usefixtures("known")
    def test_an_incomplete_row_opens_the_dialog(self, client, answered, changed):
        page = self._page(client, **answered)
        page.choose(**changed)

        form = _window(client, page.open_details()).form(MAP_PLATFORM)

        shown = parse_import_row_intent(form.fields, ROW_ID)
        chosen = {"object_type": "device"} | answered | changed
        assert shown == parse_import_row_intent({f"{name}_{ROW_ID}": value for name, value in chosen.items()}, ROW_ID)

    @pytest.mark.parametrize(("first", "then"), [("host", "controller"), ("controller", "host")])
    def test_an_identity_action_has_the_answer_of_the_row(self, client, server, first, then):
        """The row of a matched Device has a control for the answer and none for the other choices."""
        device = LinkCase(server).target
        serve(server, hostname=device.name, ip="")
        page = self._page(client, declared=first)
        page.choose(declared=then)
        dialog = page.open_details()
        view, fields = (LINK, {"action": "link"}) if then == "host" else (OOB, {})

        written, refused, text = _submitted(client, view, dialog.form(view, **fields).fields)

        assert (dialog.declared, written, refused) == (then, True, False), text

    def test_an_identity_action_of_a_matched_vm(self, client, server):
        """Only the VM mode finds the VM, and its row has no control for the mode."""
        vm_by_address(server)
        page = self._page(client, object_type="virtualmachine")

        written, refused, text = _submitted(client, LINK, page.open_details().form(LINK, action="update").fields)

        assert (written, refused) == (True, False), text
        assert stored(VirtualMachine.objects.get()) == {SERVER: ROW_ID}


NEW_INTERFACE = {"oob_interface_id": "__new__", "oob_new_interface_name": "new-bmc"}


def _attach_user(*perms):
    """Return a user who may change each Device, and has only *perms* for the OOB IP."""
    return make_user_with_perms("import-offer-ports", [("view", Device), ("change", Device), *perms])


@pytest.mark.django_db
class TestTheInterfaceOfTheOobIp:
    @pytest.mark.parametrize("action", ["view", "change"])
    @pytest.mark.parametrize("by_name", [False, True])
    def test_a_user_can_use_an_interface_that_they_may_view_or_change(self, client, server, action, by_name):
        case = AttachCase(server)
        serve(server, **case.row)
        hidden = Interface.objects.create(device=case.target, name="idrac0", type="other")
        usable = Interface.objects.create(device=case.target, name="usable-port", type="other")
        client.force_login(
            grant(_attach_user(("add", IPAddress)), action, Interface, constraints={"name": usable.name})
        )
        dialog = open_dialog(client)
        fields = dialog.form(OOB).fields
        choice = NEW_INTERFACE | {"oob_new_interface_name": usable.name} if by_name else {"oob_interface_id": usable.pk}

        post(client, OOB, **fields | choice)

        assert f'<option value="{usable.pk}"' in dialog.html
        assert f'<option value="{hidden.pk}"' not in dialog.html
        assert Device.objects.get(pk=case.target.pk).oob_ip.assigned_object == usable

    @pytest.mark.parametrize("by_name", [False, True])
    def test_a_user_cannot_use_another_interface(self, client, server, by_name):
        case = AttachCase(server)
        serve(server, **case.row)
        hidden = Interface.objects.create(device=case.target, name="idrac0", type="other")
        client.force_login(_attach_user(("add", IPAddress), ("add", Interface)))
        fields = open_dialog(client).form(OOB).fields
        choice = NEW_INTERFACE | {"oob_new_interface_name": hidden.name} if by_name else {"oob_interface_id": hidden.pk}

        post(client, OOB, **fields | choice)

        assert stored(case.target) == case.linked
        assert Device.objects.get(pk=case.target.pk).oob_ip is None
        assert not IPAddress.objects.exists()

    @pytest.mark.parametrize("may_add", [False, True])
    def test_the_form_offers_a_new_interface_only_to_a_user_who_may_add_one(self, client, server, may_add):
        case = AttachCase(server)
        serve(server, **case.row)
        Interface.objects.create(device=case.target, name="usable-port", type="other")
        perms = [("add", IPAddress), ("view", Interface), *([("add", Interface)] if may_add else [])]
        client.force_login(_attach_user(*perms))

        form = open_dialog(client).form(OOB)

        assert form.fields["oob_interface_id"] == ("__new__" if may_add else "")
        assert ("oob_new_interface_name" in form.fields) is may_add

    def test_the_browser_keeps_a_form_without_an_interface(self, client, server):
        """A required select refuses an empty value only when the empty option is the first one."""
        case = AttachCase(server)
        serve(server, **case.row)
        Interface.objects.create(device=case.target, name="usable-port", type="other")
        client.force_login(_attach_user(("add", IPAddress), ("view", Interface)))

        root = lxml_html.fromstring(open_dialog(client).html)

        [select] = root.xpath("//select[@name='oob_interface_id']")
        assert "required" in select.attrib
        assert [option.get("value") == "" for option in select.xpath("option")] == [True, False]
        assert "selected" in select.xpath("option")[0].attrib


def _an_ignored_address(case):
    IPAddressMapping.objects.create(prefix="198.51.100.0/24", action="ignore")


def _another_oob_ip(case):
    case.target.oob_ip = ip_on(case.target, "198.51.100.99/32", "mgmt0")
    case.target.save()


def _the_same_oob_ip(case):
    case.target.oob_ip = ip_on(case.target, f"{ADDRESS}/32", "mgmt0")
    case.target.save()


def _an_address_on_another_device(case):
    ip_on(make_device(HIDDEN), f"{ADDRESS}/32", "eth0")


def _an_unassigned_oob_ip_of_another_device(case):
    holder = make_device(HIDDEN)
    Device.objects.filter(pk=holder.pk).update(oob_ip=make_ip(f"{ADDRESS}/32"))


def _two_rows_of_the_address(case):
    make_ip(f"{ADDRESS}/32")
    make_ip(f"{ADDRESS}/24")


# What keeps the OOB IP of the Device as it is, by the reason that the decision gives.
KEPT = {
    "ignored": _an_ignored_address,
    "slot_taken": _another_oob_ip,
    "already_set": _the_same_oob_ip,
    "address_taken": _an_address_on_another_device,
    "ambiguous": _two_rows_of_the_address,
}


@pytest.mark.django_db
class TestTheOobIpThatAnAttachSets:
    """The dialog and the request take one decision about the OOB IP, before the request creates an interface."""

    @pytest.fixture
    def case(self, server):
        case = AttachCase(server)
        serve(server, **case.row)
        return case

    @staticmethod
    def _shown_reason(dialog):
        return next(
            (attrs["data-no-oob-ip"] for attrs in open_tags(dialog.html, "div") if "data-no-oob-ip" in attrs), None
        )

    def _assert_kept(self, client, case, reason, fields):
        dialog = open_dialog(client)
        form = dialog.form(OOB)
        before = Device.objects.get(pk=case.target.pk).oob_ip

        text = post(client, OOB, **form.fields | fields)

        assert not Interface.objects.filter(name="new-bmc").exists()
        assert "oob_interface_id" not in form.fields
        assert self._shown_reason(dialog) == reason
        assert Device.objects.get(pk=case.target.pk).oob_ip == before
        assert stored(case.target) == case.linked
        assert HIDDEN not in dialog.html + text

    @pytest.mark.usefixtures("user")
    @pytest.mark.parametrize("reason", KEPT)
    def test_a_state_that_keeps_the_oob_ip(self, client, case, reason):
        KEPT[reason](case)

        self._assert_kept(client, case, reason, NEW_INTERFACE)

    @pytest.mark.usefixtures("user")
    def test_the_unassigned_oob_ip_of_another_device(self, client, server):
        """The identity rule decides first, because the address is the one of another controller."""
        case = AttachCase(server)
        _an_unassigned_oob_ip_of_another_device(case)
        serve(server, **case.row)

        dialog = open_dialog(client)
        text = post(client, OOB, **case.data | NEW_INTERFACE)

        assert dialog.form(OOB) is None
        assert not Interface.objects.filter(name="new-bmc").exists()
        assert HIDDEN not in dialog.html + text

    @pytest.mark.usefixtures("user")
    def test_no_address(self, client, server):
        case = AttachCase(server)
        serve(server, **case.row, ip="")
        dialog = open_dialog(client, **{DECLARED: "controller"})

        post(client, OOB, **dialog.form(OOB).fields | NEW_INTERFACE)

        assert self._shown_reason(dialog) == "no_address"
        assert not Interface.objects.exists()
        assert stored(case.target) == case.linked

    @pytest.mark.parametrize(
        ("perms", "reason"),
        [
            ([("add", Interface)], "add_address"),
            ([("add", IPAddress)], "add_interface"),
        ],
    )
    def test_a_missing_permission(self, client, case, perms, reason):
        client.force_login(_attach_user(*perms))

        self._assert_kept(client, case, reason, NEW_INTERFACE)

    def test_an_address_that_the_user_may_not_change(self, client, case):
        make_ip(f"{ADDRESS}/32")
        client.force_login(_attach_user(("add", Interface), ("add", IPAddress)))

        self._assert_kept(client, case, "change_address", NEW_INTERFACE)

    @pytest.mark.usefixtures("user")
    def test_the_address_of_the_matched_member_does_not_go_to_the_member_with_the_link(self, client, server):
        serial_match_with_its_address_on_the_matched_member(server)
        holder, matched = Device.objects.get(name="chassis-holder"), Device.objects.get(name="chassis-member")
        dialog = open_dialog(client)
        form = dialog.form(OOB)

        post(client, OOB, **form.fields | NEW_INTERFACE)

        assert not Interface.objects.filter(device=holder).exists()
        assert "oob_interface_id" not in form.fields
        assert self._shown_reason(dialog) == "address_taken"
        assert stored(holder)[SERVER]["oob"]["id"] == ROW_ID
        assert Device.objects.get(pk=holder.pk).oob_ip is None
        assert IPAddress.objects.get().assigned_object.device == matched

    @pytest.mark.usefixtures("user")
    @pytest.mark.parametrize("change", [_an_ignored_address, _an_address_on_another_device, _two_rows_of_the_address])
    def test_a_decision_that_changed_behind_the_dialog_is_refused(self, client, case, change):
        form = open_dialog(client).form(OOB)
        change(case)

        written, refused, text = _submitted(client, OOB, form.fields)

        assert (written, refused) == (False, True), text
        assert not Interface.objects.filter(device=case.target).exists()

    @pytest.mark.usefixtures("user")
    def test_an_address_that_netbox_refuses_leaves_no_interface(self, client, server):
        """Only the save of the address sees that it is a broadcast address."""
        case = AttachCase(server)
        serve(server, **case.row, ip="198.51.100.255")
        make_ip("198.51.100.255/24")

        post(client, OOB, **open_dialog(client).form(OOB).fields | NEW_INTERFACE)

        assert stored(case.target) == case.linked
        assert Device.objects.get(pk=case.target.pk).oob_ip is None
        assert not Interface.objects.exists()

    @pytest.mark.usefixtures("user")
    def test_an_address_that_another_request_takes_leaves_no_interface(self, client, case):
        """The address goes to another Device after the decision, before the lock."""
        address = make_ip(f"{ADDRESS}/32")
        other = Interface.objects.create(device=make_device(HIDDEN), name="eth0", type="other")
        form = open_dialog(client).form(OOB)
        taken = []

        def take(execute, sql, params, many, context):
            if 'FOR UPDATE OF "ipam_ipaddress"' in sql and not taken:
                taken.append(sql)
                IPAddress.objects.filter(pk=address.pk).update(
                    assigned_object_type=ContentType.objects.get_for_model(Interface), assigned_object_id=other.pk
                )
            return execute(sql, params, many, context)

        with connection.execute_wrapper(take):
            post(client, OOB, **form.fields | NEW_INTERFACE)

        assert taken
        assert stored(case.target) == case.linked
        assert Device.objects.get(pk=case.target.pk).oob_ip is None
        assert not Interface.objects.filter(device=case.target).exists()


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
def test_a_failed_read_of_the_dialog_keeps_the_search_row(client, server):
    linked_with_drift(server)
    _import_row(client)
    server.register(f"/api/v0/devices/{ROW_ID}", {"status": "error"}, status=500, method="GET")

    assert open_dialog(client).forms == []
    assert _row_hostname(client) == "renamed.example.net"


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
@pytest.mark.parametrize("gone", ["target", "donor"])
@pytest.mark.parametrize("read", range(1, 5))
def test_a_merge_candidate_that_disappears_gives_a_refusal(client, server, gone, read):
    """The device goes after each of the queries that read the pair."""
    case = MergeCase(server)
    serve(server, **case.row)
    pair, reads = (case.target.pk, case.donor.pk), []

    def delete(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if '"dcim_device"."id" IN (' in sql and all(pk in (params or ()) for pk in pair):
            reads.append(sql)
            if len(reads) == read:
                Device.objects.filter(pk=getattr(case, gone).pk).delete()
        return result

    shown = with_shown(client, ROW_ID, {"server_key": SERVER})
    with connection.execute_wrapper(delete):
        text = post(client, MERGE, **case.data, **shown)

    assert len(reads) >= read
    assert not Device.objects.filter(pk=getattr(case, gone).pk).exists()
    assert any(refusal in text for refusal in (SHOWN_CHANGED, DEVICE_GONE, NOT_CHANGEABLE))


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
def test_a_modelled_controller_takes_the_controller_row_as_its_own_link(client, server):
    target = _modelled_as_a_controller(LinkCase(server).target, by_platform=True)
    serve(server, hostname=target.name, os="idrac", ip="")

    form = open_dialog(client, **{DECLARED: "controller"}).form(LINK, action="link")
    post(client, LINK, **form.fields)

    assert read_mapping(Device.objects.get(pk=target.pk)).own_id(SERVER) == ROW_ID


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
@pytest.mark.parametrize(("hostname", "action"), [("link.example.net", "link"), ("bmc-2.example.net", "update")])
def test_a_modelled_controller_with_the_serial_of_its_row_takes_its_own_link(client, server, hostname, action):
    target = _modelled_as_a_controller(LinkCase(server).target, by_platform=True)
    Device.objects.filter(pk=target.pk).update(serial=SERIAL)
    serve(server, hostname=hostname, os="idrac", serial=SERIAL)

    form = open_dialog(client).form(LINK, action=action)
    post(client, LINK, **form.fields)

    assert read_mapping(Device.objects.get(pk=target.pk)).own_id(SERVER) == ROW_ID


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
def test_a_modelled_controller_in_a_linked_chassis_takes_no_own_link(client, server):
    """The chassis has another host ID, so its member cannot take the row as its own; the row is the controller."""
    holder = seed_mapping(make_device("chassis-holder"), SERVER, own=HOST_ID)
    member = _modelled_as_a_controller(make_device("chassis-bmc", serial=SERIAL), by_platform=True)
    make_virtual_chassis("offer-vc", holder, member)
    serve(server, hostname=member.name, serial=SERIAL, os="idrac")
    dialog = open_dialog(client)

    assert dialog.form(LINK) is None
    post(client, OOB, **dialog.form(OOB).fields)

    assert read_mapping(Device.objects.get(pk=holder.pk)).oob_id(SERVER) == ROW_ID
    assert stored(member) is None


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
def test_the_dialog_offers_only_a_winner_that_keeps_each_link(client, server):
    merge_that_would_lose_a_controller(server)
    dialog = open_dialog(client)

    form = dialog.form(MERGE)

    assert (form.enabled, form.options.get("winner_pk")) == (False, None)
    assert any("#30" in text for _reason, text in dialog.refusals)


def _link_text(dialog, candidate):
    return element_text(dialog.html, "for", f"merge-winner-{candidate.pk}-{ROW_ID}")


@pytest.mark.django_db
class TestThePreviewsNameWhatTheRequestWrites:
    """A chassis has its links on one member, which is not always the matched one."""

    @pytest.mark.usefixtures("user")
    def test_the_attach_preview_names_the_member_that_gets_the_controller(self, client, server):
        serial_match_with_the_same_name_in_a_chassis(server)
        holder, matched = Device.objects.get(name="chassis-holder"), Device.objects.get(name="chassis-member")
        dialog = open_dialog(client)

        preview = element_text(dialog.html, "data-attach-effect", str(holder.pk))
        pane = element_text(dialog.html, "id", f"serial-role-oob-{ROW_ID}")
        post(client, OOB, **dialog.form(OOB).fields)

        assert (f"#{HOST_ID}" in preview, f"#{ROW_ID}" in preview) == (True, True)
        assert pane.endswith(holder.name)
        assert stored(holder)[SERVER]["oob"]["id"] == ROW_ID
        assert Device.objects.get(pk=holder.pk).oob_ip.address.ip.format() == ADDRESS
        assert not stored(matched)
        assert Device.objects.get(pk=matched.pk).oob_ip is None

    @pytest.mark.usefixtures("user")
    @pytest.mark.parametrize("side", ["target", "donor"])
    def test_the_merge_candidates_show_the_links_of_their_chassis(self, client, server, side):
        case = _merge_with_a_link_on_a_sibling(server, side)
        holders = {"target": case.target, "donor": case.donor, side: Device.objects.get(name="chassis-holder")}
        winner, donor = holders["target"], holders["donor"]
        dialog = open_dialog(client)

        for candidate, holder, device_id in ((case.target, winner, HOST_ID), (case.donor, donor, DONOR_ID)):
            text = _link_text(dialog, candidate)
            assert (f"#{device_id}" in text, holder.name in text) == (True, True), text
        effect = element_text(dialog.html, "data-merge-effect", str(case.target.pk))
        post(client, MERGE, **dialog.form(MERGE).fields | {"winner_pk": str(case.target.pk)})

        assert [part for part in (f"#{DONOR_ID}", donor.name, winner.name) if part not in effect] == []
        assert f"#{HOST_ID}" not in effect
        assert stored(winner)[SERVER] == {"id": HOST_ID, "oob": {"id": DONOR_ID, "type": "oob"}}
        assert "id" not in stored(donor)[SERVER]

    @pytest.mark.usefixtures("user")
    def test_a_match_by_name_shows_the_link_of_its_chassis(self, client, server):
        target = LinkCase(server).target
        holder = seed_mapping(make_device("chassis-holder"), SERVER, own=HOST_ID)
        make_virtual_chassis("offer-vc", holder, target)
        serve(server, hostname=target.name)

        html = open_dialog(client).html

        assert f"#{HOST_ID}" in html
        assert holder.name in html
        assert "not linked to LibreNMS" not in html

    @pytest.mark.parametrize("side", ["target", "donor"])
    def test_a_link_holder_outside_the_view_scope_is_not_disclosed(self, client, server, side):
        """The offers that would write it are withheld, and the previews keep its name and its IDs."""
        case = _merge_with_a_link_on_a_sibling(server, side)
        holder = Device.objects.get(name="chassis-holder")
        viewer = make_user_with_perms("import-offer-viewer", [])
        for action in ("view", "change"):
            viewer = grant(viewer, action, Device, constraints={"name__startswith": "merge"})
        client.force_login(viewer)

        dialog = open_dialog(client)

        assert not dialog.form(MERGE).enabled
        assert NOT_CHANGEABLE in {text for _reason, text in dialog.refusals}
        assert "#" not in _link_text(dialog, getattr(case, side))
        for hidden in (holder.name, holder.get_absolute_url()):
            assert hidden not in dialog.html
        # A random token in the page can contain the digits of the ID.
        hidden_id = HOST_ID if side == "target" else DONOR_ID
        assert not re.search(rf"(?<![0-9A-Za-z]){hidden_id}(?![0-9A-Za-z])", dialog.html)

    @pytest.mark.usefixtures("user")
    @pytest.mark.parametrize(
        ("build", "action"),
        [
            (serial_match_with_another_name, "update"),
            (name_match_with_another_serial, "update_serial"),
            (name_match_with_another_type, "link"),
        ],
    )
    def test_the_host_form_lists_each_field_that_it_writes(self, client, server, build, action):
        build(server)
        dialog = open_dialog(client)
        before = Device.objects.get()

        post(client, LINK, **dialog.form(LINK, action=action).fields | {"force": "on"})

        shown = element_text(dialog.html, "data-host-changes")
        written = [
            str(getattr(Device.objects.get(), field))
            for field in ("name", "serial", "device_type")
            if getattr(Device.objects.get(), field) != getattr(before, field)
        ]
        assert written
        assert [value for value in written if value not in shown] == []


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
@pytest.mark.parametrize("mode", ["device", "virtualmachine"])
@pytest.mark.parametrize("build", [legacy_vm_in_a_cluster, *(state for state, *_rest in OPERATIONS.values())])
def test_no_form_submits_a_field_twice(client, server, build, mode):
    """The reader of the dialog refuses a second field of the same name."""
    build(server)
    vm = VirtualMachine.objects.first()
    cluster = vm.cluster if vm is not None else make_cluster("offer")
    row = {f"object_type_{ROW_ID}": mode}
    if mode == "virtualmachine":
        row |= {f"vm_placement_{ROW_ID}": "cluster", f"cluster_{ROW_ID}": str(cluster.pk)}

    dialog = open_dialog(client, **row)

    windows = [dialog]
    # The row of a controller opens no platform window.
    if build is not OPERATIONS["attach"][0] or mode == "virtualmachine":
        windows.append(_window(client, dialog))
    link = dialog.form(LINK, action="link")
    if link is not None:
        windows.append(_confirmation(client, dialog))
    forms = [form for window in windows for form in window.forms]
    assert forms
    for form in forms:
        assert parse_import_row_intent(form.fields, ROW_ID) == parse_import_row_intent(row, ROW_ID)


@pytest.mark.django_db
@pytest.mark.usefixtures("user")
def test_a_legacy_vm_is_migrated_with_the_cluster_of_the_import_row(client, server):
    vm = legacy_vm_in_a_cluster(server)
    row = {"object_type": "virtualmachine", "vm_placement": "cluster", "cluster": vm.cluster_id}
    dialog = open_dialog(client, **{f"{name}_{ROW_ID}": str(value) for name, value in row.items()})

    written, refused, text = _submitted(
        client, LINK, dialog.form(LINK, action="migrate_librenms_id").fields | {"force": "on"}
    )

    assert (written, refused) == (True, False), text
    assert stored(vm) == {SERVER: ROW_ID}
