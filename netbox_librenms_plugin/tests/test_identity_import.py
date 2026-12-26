"""
A new Device or VM is imported from a LibreNMS row only when the row can be that object.

The dialog, the POST and the background job take one decision. Each test goes through a real view or job,
the database and the LibreNMS stub.
"""

from html import unescape

import pytest
from dcim.models import Device, DeviceType, Platform, Site
from django.core.cache import cache
from django.urls import reverse
from virtualization.models import VirtualMachine

from netbox_librenms_plugin.identity_rule import ANOTHER_DEVICE_ROW, REFUSALS, Discovery, Reason, checked_host_row
from netbox_librenms_plugin.import_utils import get_import_device_cache_key
from netbox_librenms_plugin.import_utils.cache import DEVICE_ROW_FETCHED_AT, fetch_time
from netbox_librenms_plugin.models import PlatformMapping
from netbox_librenms_plugin.tests.conftest import (
    bind_librenms_server,
    delete_keeping_pk,
    ip_on,
    make_cluster,
    make_device,
    make_superuser,
)
from netbox_librenms_plugin.tests.mapping_fixtures import seed_stored_mapping, stored_mapping_for_test
from netbox_librenms_plugin.tests.view_test_helpers import with_shown, queued_request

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


def _dialog(client, *, as_vm=False, **data):
    """Open the validation dialog and return its text."""
    query = {"server_key": SERVER, **data}
    if as_vm:
        query |= {f"object_type_{ROW_ID}": "virtualmachine", f"vm_placement_{ROW_ID}": "site"}
    url = reverse("plugins:netbox_librenms_plugin:device_validation_details", args=[ROW_ID])
    response = client.get(url, query, headers={"HX-Request": "true"})
    assert response.status_code == 200
    return unescape(response.content.decode())


def _confirm(client, role, **data):
    """Open the bulk import confirmation and return its text."""
    response = client.post(
        reverse("plugins:netbox_librenms_plugin:bulk_import_confirm"),
        {"select": [str(ROW_ID)], "server_key": SERVER, f"role_{ROW_ID}": str(role.pk), **data},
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


def _import_vm(client, role, cluster, **data):
    return _import(
        client,
        role,
        **{
            f"object_type_{ROW_ID}": "virtualmachine",
            f"vm_placement_{ROW_ID}": "cluster",
            f"cluster_{ROW_ID}": str(cluster.pk),
            **data,
        },
    )


def _create_platform(client, name, *, os="drac"):
    """Use the create-platform action of the dialog, with a mapping from *os*."""
    response = client.post(
        reverse("plugins:netbox_librenms_plugin:create_platform_from_import", args=[ROW_ID]),
        with_shown(client, ROW_ID, {"server_key": SERVER, "platform_name": name, "create_mapping": "true"}),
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
    from netbox_librenms_plugin.import_utils.bulk_import import process_device_filters

    def search():
        (shown,) = process_device_filters(api, {}, vc_detection_enabled=False, clear_cache=False, show_disabled=True)
        return shown["_validation"]

    row = _serve(librenms_server, _prerequisites())
    librenms_server.register("/api/v0/devices", {"status": "ok", "devices": [row]})
    device = make_device("identity-import-cached-match", librenms_cf={SERVER: ROW_ID})
    validation = search()
    assert validation["existing_device"] == device
    assert CONTROLLER_TEXT not in validation["issues"]

    delete_keeping_pk(device)
    validation = search()
    assert validation["existing_device"] is None
    assert validation["issues"].count(CONTROLLER_TEXT) == 1

    make_device("identity-import-second-match", librenms_cf={SERVER: ROW_ID})
    validation = search()
    assert validation["existing_device"] is not None
    assert CONTROLLER_TEXT not in validation["issues"]


UNKNOWN_TEXT = REFUSALS[Reason.ADDRESS_UNKNOWN]


def _declare(value):
    return {f"declared_{ROW_ID}": value}


def _refresh_row(client, **data):
    """Post a change of the import row, as its controls do, and return the new row."""
    response = client.post(
        reverse("plugins:netbox_librenms_plugin:device_import_plan_update", args=[ROW_ID]),
        {"server_key": SERVER, **data},
        headers={"HX-Request": "true"},
    )
    assert response.status_code == 200
    return response.content.decode()


def _choice(html):
    """Return the selected value of the row's choice, or None without the control."""
    from lxml import html as lxml_html

    control = lxml_html.fromstring(f"<table>{html}</table>").xpath(f"//select[@name='declared_{ROW_ID}']")
    return control[0].xpath("string(.//option[@selected]/@value)") if control else None


def _model_controller():
    platform = Platform.objects.create(name="Dell iDRAC", slug="dell-idrac")
    PlatformMapping.objects.create(librenms_os="custom", netbox_platform=platform)


def _run_job(user, plan):
    from uuid import uuid4

    from core.models import Job

    from netbox_librenms_plugin.jobs import ImportDevicesJob

    job = Job.objects.create(name="identity import", user=user, job_id=uuid4(), data={})
    ImportDevicesJob(job).run(request=queued_request(user), import_plans=[plan], server_key=SERVER)
    job.refresh_from_db()
    return job.data


@pytest.mark.django_db
class TestRowWithoutAnAddress:
    """LibreNMS reports no IP address, so the user says whether the row is a host or a controller."""

    @pytest.fixture
    def seed(self, api, librenms_server, user):
        seed = _prerequisites()
        _serve(librenms_server, seed, os="custom", ip="")
        return seed

    def test_the_search_offers_the_row_as_a_host(self, client, librenms_server, seed):
        """The first render needs no action of the user."""
        row = _serve(librenms_server, seed, os="custom", ip="")
        librenms_server.register("/api/v0/devices", {"status": "ok", "devices": [row]})

        response = client.get(
            reverse("plugins:netbox_librenms_plugin:librenms_import"),
            {"server_key": SERVER, "apply_filters": "1", "librenms_hostname": NAME},
        )

        html = response.content.decode()
        assert response.status_code == 200
        assert _choice(html) == "host"
        assert UNKNOWN_TEXT not in unescape(html)

    def test_the_dialog_of_the_first_render_checks_the_row_as_a_host(self, client, seed):
        assert UNKNOWN_TEXT not in _dialog(client)
        assert CONTROLLER_TEXT not in _dialog(client)

    @pytest.mark.parametrize("as_vm", [False, True])
    def test_the_host_choice_imports_the_row_and_the_link_works(self, client, api, seed, as_vm):
        if as_vm:
            _import_vm(client, seed["role"], make_cluster("identity-import-host-cluster"), **_declare("host"))
            imported = _imported(VirtualMachine)
        else:
            _import(client, seed["role"], **_declare("host"))
            imported = _imported()

        assert imported is not None
        assert checked_host_row(api, imported, live=True, discovery=Discovery.NONE).host_id == ROW_ID

    def test_the_first_write_of_the_sync_page_accepts_the_imported_device(self, client, librenms_server, seed):
        _import(client, seed["role"], **_declare("host"))
        device = _imported()
        _serve(librenms_server, seed, os="custom", ip="", sysName="identity-renamed.example.net")

        client.post(
            reverse("plugins:netbox_librenms_plugin:update_device_name", args=[device.pk]), {"server_key": SERVER}
        )

        device.refresh_from_db()
        assert device.name == "identity-renamed.example.net"

    @pytest.mark.parametrize("as_vm", [False, True])
    def test_a_controller_needs_its_platform(self, client, api, seed, as_vm):
        def import_row():
            if as_vm:
                cluster = make_cluster("identity-import-declared-cluster")
                _import_vm(client, seed["role"], cluster, **_declare("controller"))
            else:
                _import(client, seed["role"], **_declare("controller"))
            return _imported(VirtualMachine if as_vm else Device)

        assert import_row() is None
        _model_controller()

        imported = import_row()

        assert imported.platform.name == "Dell iDRAC"
        assert checked_host_row(api, imported, live=True, discovery=Discovery.NONE).host_id == ROW_ID

    def test_a_chosen_value_stays_over_a_refresh_and_applies_its_rule(self, client, seed):
        """Another control of the row posts the choice again."""
        row = _refresh_row(client, **_declare("controller"))
        assert _choice(row) == "controller"

        row = _refresh_row(client, **_declare("controller"), **{f"role_{ROW_ID}": str(seed["role"].pk)})

        assert _choice(row) == "controller"
        assert CONTROLLER_TEXT in _dialog(client, **_declare("controller"))
        assert _choice(_refresh_row(client, **_declare("host"))) == "host"

    @pytest.mark.parametrize("declared", ["host", "controller"])
    def test_the_confirmation_submits_only_a_choice_that_the_rule_accepts(self, client, seed, declared):
        """A refused card keeps its choice and its reason, so the user can change the choice."""
        from lxml import html as lxml_html

        text = _confirm(client, seed["role"], **_declare(declared))

        root = lxml_html.fromstring(f"<body>{text}</body>")
        [form_id] = root.xpath("//form/@id")
        submitted = root.xpath(f"//input[@form='{form_id}']/@name")
        assert _choice(text) == declared
        assert (CONTROLLER_TEXT in text) == (declared == "controller")
        assert ("select" in submitted) == (declared == "host")
        assert bool(root.xpath("//button[@type='submit']/@disabled")) == (declared == "controller")

    def test_the_confirmation_submits_no_row_whose_id_two_devices_hold(self, client, seed):
        for name in ("identity-import-first", "identity-import-second"):
            make_device(name, librenms_cf={SERVER: ROW_ID})

        text = _confirm(client, seed["role"], **_declare("host"))

        assert f'id="bulk-entry-{ROW_ID}"' in text
        assert 'name="select"' not in text

    def test_the_confirmation_submits_no_row_whose_name_two_devices_have(self, client, seed):
        for number in (1, 2):
            site = Site.objects.create(name=f"identity-import-{number}", slug=f"identity-import-{number}")
            Device.objects.create(name=NAME, site=site, device_type=seed["device_type"], role=seed["role"])

        text = _confirm(client, seed["role"], **_declare("host"))

        assert f'id="bulk-entry-{ROW_ID}"' in text
        assert 'name="select"' not in text

    def test_an_update_of_a_refused_card_can_accept_it(self, client, seed):
        """The form has no selection for a refused card, so the update names the card."""
        data = {"server_key": SERVER, f"role_{ROW_ID}": str(seed["role"].pk), "updated_card": str(ROW_ID)}
        url = reverse("plugins:netbox_librenms_plugin:bulk_import_confirm")

        response = client.post(url, {**data, **_declare("host")}, headers={"HX-Request": "true"})

        assert f'name="select" value="{ROW_ID}"' in response.content.decode()

    @pytest.mark.parametrize("answered_id", [ROW_ID + 1, None], ids=["another device", "no answer"])
    def test_a_refreshed_card_without_a_row_says_so_and_is_not_imported(
        self, client, librenms_server, seed, answered_id
    ):
        """The cached row expires while the confirmation is open."""
        from lxml import html as lxml_html

        def card_and_fields(text):
            root = lxml_html.fromstring(f"<body>{text}</body>")
            [card] = root.xpath(f"//*[@id='bulk-entry-{ROW_ID}']")
            fields = [name for name in root.xpath("//input/@name") if name == "select" or name.endswith(f"_{ROW_ID}")]
            return card.text_content(), fields

        card, fields = card_and_fields(_confirm(client, seed["role"], **_declare("host")))
        assert ANOTHER_DEVICE_ROW not in card
        assert {"select", f"role_{ROW_ID}"} <= set(fields)

        cache.clear()
        path = f"/api/v0/devices/{ROW_ID}"
        if answered_id:
            librenms_server.register_device_row(ROW_ID, answered_id, hostname="other.example.net")
        else:
            librenms_server.register(path, {"status": "error"}, status=500, method="GET")
        card, fields = card_and_fields(_confirm(client, seed["role"], **_declare("controller")))

        assert ANOTHER_DEVICE_ROW in card
        assert fields == []

    def test_a_write_without_the_field_is_refused(self, client, user, seed):
        """The server does not fill in the preselected value for a write."""
        plan = {"source_device_id": ROW_ID, "object_type": "device", "role_id": seed["role"].pk, "rack_id": None}

        assert UNKNOWN_TEXT in _confirm(client, seed["role"])
        _import(client, seed["role"])
        _import_vm(client, seed["role"], make_cluster("identity-import-silent-cluster"))
        data = _run_job(user, plan)

        assert data["success_count"] == 0
        assert UNKNOWN_TEXT in data["errors"][0]["error"]
        assert _imported() is None
        assert _imported(VirtualMachine) is None

    @pytest.mark.parametrize("declared", ["host", "controller"])
    @pytest.mark.parametrize("as_vm", [False, True])
    def test_the_serialized_plan_of_a_job_carries_the_choice(self, user, seed, as_vm, declared):
        """The job reads the value that the POST wrote into its plan."""
        import json

        from django.http import QueryDict

        from netbox_librenms_plugin.import_plan import parse_import_row_plan, serialize_import_plans

        query = f"declared_{ROW_ID}={declared}&role_{ROW_ID}={seed['role'].pk}"
        if as_vm:
            cluster = make_cluster("identity-import-plan-cluster")
            query += f"&object_type_{ROW_ID}=virtualmachine&vm_placement_{ROW_ID}=cluster&cluster_{ROW_ID}={cluster.pk}"
        [plan] = json.loads(json.dumps(serialize_import_plans([parse_import_row_plan(QueryDict(query), ROW_ID)])))

        data = _run_job(user, plan)

        imported = _imported(VirtualMachine if as_vm else Device)
        if declared == "host":
            assert imported is not None
        else:
            assert imported is None
            assert CONTROLLER_TEXT in data["errors"][0]["error"]

    def test_an_invalid_choice_writes_nothing(self, client, user, seed):
        response = client.post(
            reverse("plugins:netbox_librenms_plugin:bulk_import_devices"),
            {
                "select": [str(ROW_ID)],
                "server_key": SERVER,
                f"role_{ROW_ID}": str(seed["role"].pk),
                **_declare("switch"),
            },
            headers={"HX-Request": "true"},
        )

        assert response.status_code == 400
        assert _imported() is None
        with pytest.raises(ValueError):
            _run_job(user, {"source_device_id": ROW_ID, "object_type": "device", "declared": "switch"})
        assert _imported() is None

    def test_the_host_choice_hides_no_controller_type(self, client, librenms_server, seed):
        _serve(librenms_server, seed, os="drac", ip="")

        _import(client, seed["role"], **_declare("host"))

        assert CONTROLLER_TEXT in _dialog(client, **_declare("host"))
        assert _imported() is None

    @pytest.mark.parametrize("declared", ["host", "controller"])
    def test_a_choice_for_a_row_with_an_address_is_ignored(self, client, librenms_server, seed, declared):
        """The OOB IP of another Device refuses; the row alone passes with each choice."""
        other = make_device("identity-import-declared-owner")
        other.oob_ip = ip_on(other, f"{ADDRESS}/32", "mgmt0")
        seed_stored_mapping(other, {SERVER: {"oob": {"id": 6602, "type": "bmc"}}})
        other.save()
        _serve(librenms_server, seed, os="custom", ip="", hostname=ADDRESS)

        _import(client, seed["role"], **_declare(declared))
        assert _choice(_refresh_row(client, **_declare(declared))) is None
        assert _imported() is None

        _serve(librenms_server, seed, os="custom", ip="198.51.100.67")
        cache.clear()
        _import(client, seed["role"], **_declare(declared))

        assert _imported() is not None

    def test_a_matched_row_has_no_choice(self, client, seed):
        make_device("identity-import-matched", librenms_cf={SERVER: ROW_ID})

        assert _choice(_refresh_row(client)) is None


def _update_row(client):
    return client.post(
        reverse("plugins:netbox_librenms_plugin:device_import_plan_update", args=[ROW_ID]), {"server_key": SERVER}
    )


def _open(client, view_name):
    return client.get(reverse(f"plugins:netbox_librenms_plugin:{view_name}", args=[ROW_ID]), {"server_key": SERVER})


def _confirm_row(client):
    return client.post(
        reverse("plugins:netbox_librenms_plugin:bulk_import_confirm"), {"select": [str(ROW_ID)], "server_key": SERVER}
    )


ROW_READERS = {
    "dialog": lambda client: _open(client, "device_validation_details"),
    "chassis dialog": lambda client: _open(client, "device_vc_details"),
    "platform dialog": lambda client: _open(client, "create_platform_from_import"),
    "confirmation": _confirm_row,
    "row update": _update_row,
}


def _act(client, view_name, target, **data):
    """Post one import action of the row for *target* and return its text."""
    target_fields = {"existing_device_id": str(target.pk), "device_pk": str(target.pk)}
    response = client.post(
        reverse(f"plugins:netbox_librenms_plugin:{view_name}", args=[ROW_ID]),
        with_shown(client, ROW_ID, {"server_key": SERVER, **target_fields, **data}),
        headers={"HX-Request": "true"},
    )
    assert response.status_code == 200
    return unescape(response.content.decode())


@pytest.mark.django_db
class TestAnswerForAnotherDevice:
    """LibreNMS answers the ID of the row with the row of another device."""

    OTHER_ID = ROW_ID + 1
    CACHE_KEY = get_import_device_cache_key(ROW_ID, SERVER)

    @pytest.fixture
    def target(self, api, librenms_server, user):
        """Link a Device to the other LibreNMS device, whose row answers for both IDs."""
        device = make_device("identity-import-other", librenms_cf={SERVER: self.OTHER_ID})
        row = {"hostname": "other.example.net", "sysName": "other.example.net", "os": "other-os", "version": "1.0"}
        row |= {"serial": "OTHER-SERIAL", "hardware": device.device_type.model, "location": device.site.name}
        for identifier in (ROW_ID, self.OTHER_ID):
            librenms_server.register_device_row(identifier, self.OTHER_ID, ip=ADDRESS, **row)
            librenms_server.vc_inventory_callable(identifier, [], {})
        Platform.objects.create(name="other-os", slug="other-os")
        return device

    @pytest.mark.parametrize("read", ROW_READERS.values(), ids=ROW_READERS)
    def test_no_view_shows_it_as_the_row(self, client, target, read):
        text = unescape(read(client).content.decode())

        assert ANOTHER_DEVICE_ROW in text
        assert "other.example.net" not in text
        assert cache.get(self.CACHE_KEY) is None

    def test_a_cached_row_of_another_device_is_read_again(self, client, librenms_server, target):
        other = {"device_id": self.OTHER_ID, "hostname": "other.example.net", DEVICE_ROW_FETCHED_AT: fetch_time()}
        cache.set(self.CACHE_KEY, other, 300)
        librenms_server.register_device_row(ROW_ID, ROW_ID, ip=ADDRESS, hostname=NAME, sysName=NAME)

        assert NAME in unescape(_update_row(client).content.decode())
        assert cache.get(self.CACHE_KEY)["device_id"] == ROW_ID

    @pytest.mark.parametrize(
        ("view_name", "data"),
        [
            ("device_conflict_action", {"action": "sync_platform"}),
            ("device_conflict_action", {"action": "sync_name"}),
            ("device_conflict_action", {"action": "sync_serial"}),
            ("device_conflict_action", {"action": "update"}),
            ("create_platform_from_import", {"platform_name": "New other OS", "librenms_os": "other-os"}),
        ],
    )
    def test_no_action_writes_it(self, client, target, view_name, data):
        text = _act(client, view_name, target, **data)

        stored = Device.objects.get(pk=target.pk)
        assert ANOTHER_DEVICE_ROW in text
        assert (stored.name, stored.serial, stored.platform) == (target.name, target.serial, None)
        assert stored_mapping_for_test(stored) == {SERVER: self.OTHER_ID}
        assert not Platform.objects.filter(name="New other OS").exists()
        assert cache.get(self.CACHE_KEY) is None

    def test_no_platform_is_created_from_its_live_row_for_a_row_without_a_match(self, client, target):
        """The cached row is the requested device, and only the live answer is another one."""
        cache.set(self.CACHE_KEY, {"device_id": ROW_ID, "hostname": NAME, "os": "other-os", "ip": "198.51.100.67"}, 300)

        text = _act(client, "create_platform_from_import", target, platform_name="New other OS", librenms_os="other-os")

        assert ANOTHER_DEVICE_ROW in text
        assert not Platform.objects.filter(name="New other OS").exists()


@pytest.mark.django_db
class TestAPlatformActionReadsTheLiveRow:
    """The cached row can be the matched Device, and the live row cannot."""

    @pytest.fixture
    def target(self, api, librenms_server, user):
        device = make_device(NAME, librenms_cf={SERVER: ROW_ID})
        row = {"hostname": NAME, "sysName": NAME, "serial": "", "version": "", "hardware": device.device_type.model}
        cached = {**row, "device_id": ROW_ID, "os": "accepted-os", "ip": "198.51.100.67", "location": device.site.name}
        cache.set(get_import_device_cache_key(ROW_ID, SERVER), cached, 300)
        librenms_server.vc_inventory_callable(ROW_ID, [], {})
        for name in ("accepted-os", "drac"):
            Platform.objects.create(name=name, slug=name)
        self.live = {**row, "os": "accepted-os", "ip": ADDRESS}
        self.server = librenms_server
        return device

    @pytest.fixture(params=["controller type", "OOB IP of another Device"])
    def refusal(self, request, target):
        """Serve a live row that the rule refuses, and return its text."""
        if request.param == "controller type":
            self.server.register_device_row(ROW_ID, ROW_ID, **{**self.live, "os": "drac"})
            return CONTROLLER_TEXT
        other = make_device("identity-import-live-owner")
        other.oob_ip = ip_on(other, f"{ADDRESS}/32", "mgmt0")
        other.save()
        self.server.register_device_row(ROW_ID, ROW_ID, **self.live)
        return REFUSALS[Reason.FOREIGN_CONTROLLER_ADDRESS]

    def test_the_platform_sync_refuses_it(self, client, target, refusal):
        text = _act(client, "device_conflict_action", target, action="sync_platform")

        assert refusal in text
        assert Device.objects.get(pk=target.pk).platform is None

    @pytest.mark.parametrize("os", ["accepted-os", ""])
    def test_the_platform_sync_names_the_row_of_another_device(self, client, target, os):
        """The text is the same when the other device has no OS."""
        self.server.register_device_row(ROW_ID, ROW_ID + 1, **{**self.live, "os": os})

        text = _act(client, "device_conflict_action", target, action="sync_platform")

        assert ANOTHER_DEVICE_ROW in text
        assert Device.objects.get(pk=target.pk).platform is None

    @pytest.mark.parametrize("os", ["accepted-os", "drac"])
    def test_the_create_platform_action_refuses_it(self, client, target, refusal, os):
        text = _act(
            client, "create_platform_from_import", target, platform_name="Live OS", librenms_os=os, create_mapping="1"
        )

        assert refusal in text
        assert Device.objects.get(pk=target.pk).platform is None
        assert not Platform.objects.filter(name="Live OS").exists()
        assert not PlatformMapping.objects.exists()
