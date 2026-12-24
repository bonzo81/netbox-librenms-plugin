"""
A new Device or VM is imported from a LibreNMS row only when the row can be that object.

The dialog, the POST and the background job take one decision. Each test goes through a real view or job,
the database and the LibreNMS stub.
"""

from html import unescape

import pytest
from dcim.models import Device, DeviceType, Platform
from django.core.cache import cache
from django.urls import reverse
from virtualization.models import VirtualMachine

from netbox_librenms_plugin.identity_rule import ANOTHER_DEVICE_ROW, REFUSALS, Discovery, Reason, checked_host_row
from netbox_librenms_plugin.import_utils import get_import_device_cache_key
from netbox_librenms_plugin.models import PlatformMapping
from netbox_librenms_plugin.tests.conftest import (
    bind_librenms_server,
    delete_keeping_pk,
    ip_on,
    make_cluster,
    make_device,
    make_superuser,
)
from netbox_librenms_plugin.tests.mapping_fixtures import seed_stored_mapping
from netbox_librenms_plugin.tests.view_test_helpers import queued_request

SERVER = "default"
ROW_ID = 6601
NAME = "identity-import.example.net"
ADDRESS = "198.51.100.66"
CONTROLLER_TEXT = REFUSALS[Reason.CONTROLLER_TYPE]


@pytest.fixture
def api(settings, librenms_server):
    """Bind the plugin to the LibreNMS stub and return its client."""
    return bind_librenms_server(settings, librenms_server, server_key=SERVER)


@pytest.fixture
def user(client):
    """Log a superuser in."""
    superuser = make_superuser("identity-import-user")
    client.force_login(superuser)
    return superuser


def _prerequisites():
    """Create the shared site, device type and role, and keep no Device."""
    device = make_device("identity-import-prerequisites")
    prerequisites = {"site": device.site, "device_type": device.device_type, "role": device.role}
    delete_keeping_pk(device)
    return prerequisites


def _serve(server, seed, **row):
    """Let the stub answer the row's ID with one row that has every prerequisite of an import."""
    row = {
        "hostname": NAME,
        "sysName": NAME,
        "serial": "",
        "os": "drac",
        "hardware": seed["device_type"].model,
        "version": "",
        "location": seed["site"].name,
        "status": 1,
        **row,
    }
    server.register_device_row(ROW_ID, ROW_ID, **{"ip": ADDRESS, **row})
    server.vc_inventory_callable(ROW_ID, [], {})
    return {"device_id": ROW_ID, "ip": ADDRESS, **row}


def _dialog(client, *, as_vm=False):
    """Open the validation dialog and return its text."""
    query = {"server_key": SERVER}
    if as_vm:
        query |= {f"object_type_{ROW_ID}": "virtualmachine", f"vm_placement_{ROW_ID}": "site"}
    url = reverse("plugins:netbox_librenms_plugin:device_validation_details", args=[ROW_ID])
    response = client.get(url, query, headers={"HX-Request": "true"})
    assert response.status_code == 200
    return unescape(response.content.decode())


def _confirm(client, role):
    """Open the bulk import confirmation and return its text."""
    response = client.post(
        reverse("plugins:netbox_librenms_plugin:bulk_import_confirm"),
        {"select": [str(ROW_ID)], "server_key": SERVER, f"role_{ROW_ID}": str(role.pk)},
        headers={"HX-Request": "true"},
    )
    return unescape(response.content.decode())


def _import(client, role, **data):
    """Post the import of the row and return the response text."""
    response = client.post(
        reverse("plugins:netbox_librenms_plugin:bulk_import_devices"),
        {"select": [str(ROW_ID)], "server_key": SERVER, f"role_{ROW_ID}": str(role.pk), **data},
        headers={"HX-Request": "true"},
    )
    assert response.status_code == 200
    return unescape(response.content.decode())


def _import_vm(client, role, cluster):
    return _import(
        client,
        role,
        **{
            f"object_type_{ROW_ID}": "virtualmachine",
            f"vm_placement_{ROW_ID}": "cluster",
            f"cluster_{ROW_ID}": str(cluster.pk),
        },
    )


def _create_platform(client, name, *, os="drac"):
    """Use the create-platform action of the dialog, with a mapping from *os*."""
    response = client.post(
        reverse("plugins:netbox_librenms_plugin:create_platform_from_import", args=[ROW_ID]),
        {"server_key": SERVER, "platform_name": name, "librenms_os": os, "create_mapping": "true"},
        headers={"HX-Request": "true"},
    )
    assert response.status_code == 200
    assert Platform.objects.filter(name=name).exists()


def _imported(model=Device):
    return model.objects.filter(name=NAME).first()


@pytest.mark.django_db
class TestControllerRowWithoutAMatch:
    """A controller row that matches nothing is imported only as a modelled controller."""

    @pytest.mark.parametrize("row", [{"os": "drac"}, {"os": "linux", "hardware_token": "iLO 5"}, {"os": "oob"}])
    def test_the_dialog_the_confirmation_and_the_import_withhold_it(self, client, api, librenms_server, user, row):
        """A vendor OS, a vendor hardware or only the generic token marks the row; each one gives the same text."""
        seed = _prerequisites()
        hardware = row.pop("hardware_token", seed["device_type"].model)
        if hardware != seed["device_type"].model:
            _map_hardware(hardware, seed["device_type"])
        _serve(librenms_server, seed, hardware=hardware, **row)

        assert CONTROLLER_TEXT in _dialog(client)
        assert CONTROLLER_TEXT in _dialog(client, as_vm=True)
        assert CONTROLLER_TEXT in _confirm(client, seed["role"])
        _import(client, seed["role"])
        _import_vm(client, seed["role"], make_cluster("identity-import-cluster"))

        assert _imported() is None
        assert _imported(VirtualMachine) is None

    def test_the_job_withholds_it_and_says_why(self, api, librenms_server, user):
        """The background import takes the same decision for a Device and for a VM."""
        from uuid import uuid4

        from core.models import Job

        from netbox_librenms_plugin.jobs import ImportDevicesJob

        seed = _prerequisites()
        _serve(librenms_server, seed)
        cluster = make_cluster("identity-import-job-cluster")
        device_plan = {"object_type": "device", "role_id": seed["role"].pk, "rack_id": None}
        vm_plan = {
            "object_type": "virtualmachine",
            "placement": {"method": "cluster", "cluster_id": cluster.pk},
            "role_id": None,
        }
        for plan in (device_plan, vm_plan):
            job = Job.objects.create(name="identity import", user=user, job_id=uuid4(), data={})

            ImportDevicesJob(job).run(
                request=queued_request(user),
                import_plans=[{"source_device_id": ROW_ID, **plan}],
                server_key=SERVER,
            )

            job.refresh_from_db()
            assert job.data["success_count"] == 0
            assert CONTROLLER_TEXT in job.data["errors"][0]["error"]

    @pytest.mark.parametrize("os", ["drac", "oob"])
    @pytest.mark.parametrize("modelled_by", ["platform name", "platform mapping", "device type"])
    def test_a_modelled_controller_is_imported_and_its_first_read_passes(
        self, client, api, librenms_server, user, modelled_by, os
    ):
        """The stored read after the import accepts the row, so the import never creates a refused object."""
        seed = _prerequisites()
        if modelled_by == "device type":
            seed["device_type"] = DeviceType.objects.create(
                manufacturer=seed["device_type"].manufacturer, model="iDRAC9 card", slug="idrac9-card"
            )
        elif modelled_by == "platform mapping":
            platform = Platform.objects.create(name="Dell iDRAC", slug="dell-idrac")
            PlatformMapping.objects.create(librenms_os=os, netbox_platform=platform)
        else:
            os = "idrac"
            Platform.objects.create(name="iDRAC", slug="idrac")
        _serve(librenms_server, seed, os=os)

        assert CONTROLLER_TEXT not in _dialog(client)
        _import(client, seed["role"])

        device = _imported()
        assert device is not None
        assert checked_host_row(api, device, live=True, discovery=Discovery.NONE).host_id == ROW_ID

    def test_a_controller_platform_lets_a_vm_through(self, client, api, librenms_server, user):
        """A VM has no device type, so only its platform models a controller."""
        seed = _prerequisites()
        PlatformMapping.objects.create(
            librenms_os="drac", netbox_platform=Platform.objects.create(name="Virtual BMC", slug="virtual-bmc")
        )
        _serve(librenms_server, seed)

        _import_vm(client, seed["role"], make_cluster("identity-import-vm-cluster"))

        assert _imported(VirtualMachine) is not None

    def test_the_create_platform_action_with_a_vendor_word_offers_the_import(self, client, api, librenms_server, user):
        """The next dialog offers what the user just modelled."""
        seed = _prerequisites()
        _serve(librenms_server, seed)
        assert CONTROLLER_TEXT in _dialog(client)

        _create_platform(client, "Dell iDRAC")

        assert CONTROLLER_TEXT not in _dialog(client)
        _import(client, seed["role"])
        assert _imported().platform.name == "Dell iDRAC"

    def test_a_created_platform_without_a_vendor_word_leaves_the_import_withheld(
        self, client, api, librenms_server, user
    ):
        """The text still names the words that a platform or a device type needs."""
        seed = _prerequisites()
        _serve(librenms_server, seed)

        _create_platform(client, "Management card")

        assert CONTROLLER_TEXT in _dialog(client)
        _import(client, seed["role"])
        assert _imported() is None


@pytest.mark.django_db
def test_a_switch_with_the_generic_word_in_its_management_name_is_imported(client, api, librenms_server, user):
    seed = _prerequisites()
    _serve(librenms_server, seed, os="linux", hostname="identity-import-oob.example.net")

    assert CONTROLLER_TEXT not in _dialog(client)
    _import(client, seed["role"])

    assert _imported() is not None


@pytest.mark.django_db
def test_a_controller_with_a_version_platform_is_imported(client, api, librenms_server, user):
    """The version platform has only the version as its name, so its parent names the controller type."""
    from netbox_librenms_plugin.models import LibreNMSSettings

    LibreNMSSettings.objects.update_or_create(pk=1, defaults={"platform_version_tracking": True})
    seed = _prerequisites()
    parent = Platform.objects.create(name="Dell iDRAC", slug="dell-idrac")
    Platform.objects.create(name="7.10.50", slug="7-10-50", parent=parent)
    PlatformMapping.objects.create(librenms_os="drac", netbox_platform=parent)
    _serve(librenms_server, seed, version="7.10.50")

    assert CONTROLLER_TEXT not in _dialog(client)
    _import(client, seed["role"])

    assert _imported().platform.name == "7.10.50"


@pytest.mark.django_db
@pytest.mark.parametrize("answer", [{}, {"device_id": ROW_ID + 1}])
def test_a_row_of_no_requested_device_has_one_text_in_the_preview_and_the_write(api, librenms_server, answer):
    """The row names no device ID or another one."""
    from netbox_librenms_plugin.import_utils import import_single_device, validate_device_for_import

    seed = _prerequisites()
    row = {"hostname": NAME, "hardware": seed["device_type"].model, "location": seed["site"].name, "ip": ADDRESS}
    mappings = {"device_role_id": seed["role"].pk}
    librenms_server.vc_inventory_callable(ROW_ID + 1, [], {})

    preview = validate_device_for_import(row, server_key=SERVER)
    result = import_single_device(
        ROW_ID, server_key=SERVER, libre_device={**row, **answer}, manual_mappings=mappings, sync_options={}
    )

    assert ANOTHER_DEVICE_ROW in preview["issues"]
    assert ANOTHER_DEVICE_ROW in result["error"]
    assert _imported() is None


def _map_hardware(hardware, device_type):
    from netbox_librenms_plugin.models import DeviceTypeMapping

    DeviceTypeMapping.objects.create(librenms_hardware=hardware, netbox_device_type=device_type)


@pytest.mark.django_db
class TestRowThatBelongsToAnotherObject:
    """The other reasons of the rule withhold an import too."""

    def test_the_controller_of_another_device_is_no_new_device(self, client, api, librenms_server, user):
        """The row answers at the OOB IP of a Device, and the text names no object."""
        seed = _prerequisites()
        other = make_device("identity-import-oob-owner")
        other.oob_ip = ip_on(other, f"{ADDRESS}/32", "mgmt0")
        # A linked controller of the other Device ends the match of the address.
        seed_stored_mapping(other, {SERVER: {"oob": {"id": 6602, "type": "bmc"}}})
        other.save()
        _serve(librenms_server, seed, os="linux", ip="", hostname=ADDRESS)

        assert REFUSALS[Reason.FOREIGN_CONTROLLER_ADDRESS] in _dialog(client)
        _import(client, seed["role"])

        assert _imported() is None

    def test_a_legacy_owner_that_no_match_finds_keeps_its_id(self, client, api, librenms_server, user):
        """The dialog withholds the import that the write would refuse."""
        seed = _prerequisites()
        owner = make_device("identity-import-legacy-owner")
        seed_stored_mapping(owner, "6_601", save=True)
        _serve(librenms_server, seed, os="linux")

        text = _dialog(client)
        _import(client, seed["role"])

        assert REFUSALS[Reason.IDENTITY_OWNED] in text
        assert owner.name not in text
        assert _imported() is None


@pytest.mark.django_db
class TestImportReadsItsRowLive:
    """The import decides on what LibreNMS says now, not on the row that the search cached."""

    @pytest.mark.parametrize("as_vm", [False, True])
    def test_a_row_that_became_a_controller_after_the_search_is_withheld(
        self, client, api, librenms_server, user, as_vm
    ):
        seed = _prerequisites()
        live = _serve(librenms_server, seed)
        cache.set(get_import_device_cache_key(ROW_ID, SERVER), {**live, "os": "linux"}, timeout=300)

        if as_vm:
            _import_vm(client, seed["role"], make_cluster("identity-import-live-cluster"))
        else:
            _import(client, seed["role"])

        assert _imported() is None
        assert _imported(VirtualMachine) is None

    def test_one_import_reads_its_row_once_and_stores_the_live_facts(self, client, api, librenms_server, user):
        """The pre-check, the import and the row render share one live read."""
        seed = _prerequisites()
        live = _serve(librenms_server, seed, os="linux", serial="LIVE-SERIAL")
        cache.set(get_import_device_cache_key(ROW_ID, SERVER), {**live, "serial": "OLD-SERIAL"}, timeout=300)

        _import(client, seed["role"])

        assert _imported().serial == "LIVE-SERIAL"
        path = f"/api/v0/devices/{ROW_ID}"
        assert [request["path"] for request in librenms_server.requests].count(path) == 1


@pytest.mark.django_db
def test_a_cached_search_row_gets_and_loses_the_refusal_with_its_match(api, librenms_server):
    """A row that lost its cached match is a new import again; a row that found one is not."""
    from netbox_librenms_plugin.import_utils import validate_device_for_import
    from netbox_librenms_plugin.import_utils.bulk_import import _refresh_existing_device

    seed = _prerequisites()
    row = _serve(librenms_server, seed)
    device = make_device("identity-import-cached-match", librenms_cf={SERVER: ROW_ID})
    validation = validate_device_for_import(row, server_key=SERVER)
    assert validation["existing_device"] == device
    assert CONTROLLER_TEXT not in validation["issues"]

    delete_keeping_pk(device)
    _refresh_existing_device(validation, row, SERVER)
    assert validation["existing_device"] is None
    assert validation["issues"].count(CONTROLLER_TEXT) == 1

    make_device("identity-import-second-match", librenms_cf={SERVER: ROW_ID})
    _refresh_existing_device(validation, row, SERVER)
    assert validation["existing_device"] is not None
    assert CONTROLLER_TEXT not in validation["issues"]
