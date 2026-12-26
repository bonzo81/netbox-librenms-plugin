"""Coverage tests for views/imports/actions.py missing lines."""

import json
import re
from contextlib import contextmanager
from functools import partial
from html import unescape
from itertools import chain
from types import SimpleNamespace as Namespace

import pytest
from django.db import connection, connections
from django.test import RequestFactory
from django.test.utils import CaptureQueriesContext
from django.urls import reverse as url_for

from netbox_librenms_plugin.identity_rule import ANOTHER_DEVICE_ROW, REFUSALS, Reason
from netbox_librenms_plugin.server_mappings import read_mapping
from netbox_librenms_plugin.tests.conftest import (
    _shared_infra,
    bounded_executor,
    ip_on,
    make_cluster,
    make_device,
    make_interface,
    make_ip,
    make_superuser,
    make_vm,
    transactional_db_with_all_apps,
)
from netbox_librenms_plugin.tests.lock_conflict_helpers import (
    commit_row_change,
    first_row_lock,
    lock_row,
    lock_timeout,
    second_connection,
)
from netbox_librenms_plugin.tests.mapping_fixtures import (
    checked_host,
    seed_mapping,
    seed_stored_mapping,
    seed_stored_mapping_row,
    stored_mapping_for_test,
)
from netbox_librenms_plugin.tests.mock_librenms_server import librenms_mock_server as run_librenms_server
from netbox_librenms_plugin.tests.test_modules_view import configure_servers as configure_test_servers
from netbox_librenms_plugin.tests.view_test_helpers import (
    with_shown,
    shown_values,
    assert_update_logged,
    change_logging,
    first_serial_lock,
    first_table_lock,
    get as get_view,
    grant as grant_view_permission,
    make_request as make_view_request,
    make_user_with_perms as make_view_user,
    message_texts as view_message_texts,
    open_dialog,
    post as post_view,
    retype_shape,
)
from netbox_librenms_plugin.transactions import TRY_AGAIN_MESSAGE
from netbox_librenms_plugin.views.imports.offers import (
    CONVERT_FIRST,
    FORCE_REQUIRED,
    NOT_CHANGEABLE,
    NOT_OFFERED,
    VALUE_NOT_OFFERED,
    Action,
)
from netbox_librenms_plugin.views.imports.shown import SHOWN_CHANGED


def _importable_row():
    """Return LibreNMS fields that match a NetBox site and DeviceType, and the role that the bulk form selects."""
    from netbox_librenms_plugin.tests.conftest import _shared_infra

    site, _manufacturer, device_type, role = _shared_infra()
    return {"hardware": device_type.model, "location": site.name}, role


def _import_user(name):
    """Return a user with the plugin grants and the model permissions of a Device and stack import."""
    from dcim.models import Device, DeviceRole, VirtualChassis

    return make_view_user(name, [("add", Device), ("change", Device), ("add", VirtualChassis), ("view", DeviceRole)])


@pytest.fixture(autouse=True)
def _configured_import_servers(settings):
    """Give action tests explicit local server keys unless a test replaces them."""
    configure_test_servers(
        settings,
        {
            key: {
                "librenms_url": f"http://127.0.0.1/{key}",
                "api_token": "test-token",
                "verify_ssl": False,
            }
            for key in ("default", "secondary", "prod")
        },
    )


def _make_request(post=None, get=None, headers=None, user_is_superuser=False):
    """Build a real Django request with QueryDict-backed POST and GET data."""
    from django.contrib.auth.models import AnonymousUser

    request = RequestFactory().post(
        "/actions/",
        {"server_key": "default", **(post or {})},
        headers=headers or {},
    )
    request.GET = (
        RequestFactory()
        .get(
            "/actions/",
            {"server_key": "default", **(get or {})},
        )
        .GET
    )
    request.user = make_superuser() if user_is_superuser else AnonymousUser()
    return request


def test_make_request_getlist_returns_a_copy_like_querydict():
    request = _make_request(post={"device_ids": ["1", "2"]})

    request.POST.getlist("device_ids").append("3")

    assert request.POST.getlist("device_ids") == ["1", "2"]


def test_make_request_getlist_matches_querydict_for_scalar_values():
    request = _make_request(get={"server_key": "secondary"})

    assert request.GET.getlist("server_key") == ["secondary"]


# A documentation address that no NetBox object holds.
ROW_ADDRESS = "192.0.2.200"


def _serve_linked_rows(server, server_key, *objects):
    """Let the stub answer each LibreNMS ID that *objects* or their chassis hold on *server_key*, as no controller."""
    chassis = [obj.virtual_chassis.members.all() for obj in objects if obj.virtual_chassis_id is not None]
    for obj in chain(objects, *chassis):
        mapping = read_mapping(obj)
        for device_id in {mapping.own_id(server_key), mapping.oob_id(server_key)} - {None}:
            server.register_device_row(device_id, device_id, ip=ROW_ADDRESS)


def _post_after_step(view, request, device_id, mutation, *, step="host_row_refusal"):
    """
    Post *request*, and commit *mutation* once after the view's method *step*, as a concurrent request does.

    The default step is the check of the LibreNMS row, so only the locked code can see the mutation.
    """
    run_step = getattr(view, step)
    done = []

    def run_then_mutate(*args, **kwargs):
        result = run_step(*args, **kwargs)
        if not done:
            done.append(step)
            mutation()
        return result

    setattr(view, step, run_then_mutate)
    response = post_view(view, request, device_id=device_id)
    assert done == [step]
    return response


def _post_at_the_first_lock(view, request, device_id, mutation):
    """Post *request*, and make *mutation* just before its first advisory lock, as a concurrent request does."""
    done = []

    def mutate_before_the_first_lock(execute, sql, params, many, context):
        if not done and "pg_advisory_xact_lock" in sql:
            done.append(sql)
            mutation()
        return execute(sql, params, many, context)

    with connection.execute_wrapper(mutate_before_the_first_lock):
        response = post_view(view, request, device_id=device_id)
    assert done
    return response


def _make_api():
    """Create the minimal API-shaped value needed by pure helper tests."""
    return Namespace(
        server_key="default",
        cache_timeout=300,
        librenms_url="http://127.0.0.1/default",
    )


def _constrained_device_writer(constraints, username):
    """Return a real user with plugin write access and a constrained change-device grant."""
    from core.models import ObjectType
    from dcim.models import Device
    from django.apps import apps
    from django.contrib.auth import get_user_model
    from users.models import ObjectPermission

    # Resolve via the app registry: the autouse config fixtures patch the models module during
    # the full suite, so a plain import could hand get_for_model() a mock class.
    LibreNMSSettings = apps.get_model("netbox_librenms_plugin", "LibreNMSSettings")

    user = get_user_model().objects.create_user(username=username, password="x")
    write = ObjectPermission.objects.create(name=f"{username}-plugin-write", actions=["change"])
    write.object_types.set([ObjectType.objects.get_for_model(LibreNMSSettings)])
    write.users.set([user])

    scoped = ObjectPermission.objects.create(
        name=f"{username}-scoped-change-device", actions=["change"], constraints=constraints
    )
    scoped.object_types.set([ObjectType.objects.get_for_model(Device)])
    scoped.users.set([user])

    return get_user_model().objects.get(pk=user.pk)  # clear the per-request perm cache


def _scoped_device_writer(in_scope_device, username):
    """Return a real user whose change-device grant covers only *in_scope_device*."""
    return _constrained_device_writer({"pk": in_scope_device.pk}, username)


@contextmanager
def _type_deleted_at_its_lock(device_type):
    """Delete *device_type* just before the first ``FOR NO KEY UPDATE`` read of a DeviceType row, as another request."""
    deleted = []

    def delete_before_the_type_lock(execute, sql, params, many, context):
        if not deleted and 'FROM "dcim_devicetype"' in sql and " FOR NO KEY UPDATE" in sql:
            deleted.append(sql)
            with connection.cursor() as cursor:
                cursor.execute('DELETE FROM "dcim_devicetype" WHERE id = %s', [device_type.pk])
        return execute(sql, params, many, context)

    with connection.execute_wrapper(delete_before_the_type_lock):
        yield
    assert deleted, "no locked DeviceType read ran"


class TestSaveDevice:
    """Tests for _save_device (lines 44-56)."""

    @pytest.mark.django_db
    def test_update_fields_dataerror_returns_400_not_500(self):
        """A REAL overlong value persisted via save(update_fields=...) (skips full_clean) raises Postgres DataError, which _save_device must turn into a 400, not a 500."""
        from netbox_librenms_plugin.views.imports.actions import _save_device

        device = make_device("dataerr-dev")
        # Exceed the Device.name varchar(64) column. update_fields skips full_clean(), so the
        # overlong value reaches the DB and the real backend raises DataError — proving the
        # production except clause catches the ACTUAL exception class, not an assumed one.
        device.name = "x" * 100

        response = _save_device(device, ["name"], checked=checked_host(device))

        assert response.status_code == 400
        assert b"field value is invalid" in response.content
        # No schema-revealing DB text (e.g. the column type) leaks to the client.
        assert b"character varying" not in response.content.lower()
        # NOTE: the real DataError aborts the surrounding test transaction, so no ORM query
        # may follow here — assert only on the returned response.

    @pytest.mark.django_db
    def test_update_fields_device_type_rack_overflow_is_blocked(self):
        """Changing to a 4U device type at U40 in a 42U rack is rejected when saving only ``device_type``."""
        from dcim.models import Device, DeviceRole, DeviceType, Manufacturer, Rack, Site

        from netbox_librenms_plugin.views.imports.actions import _save_device

        mfr, _ = Manufacturer.objects.get_or_create(name="RackFitMfr", slug="rackfit-mfr")
        role, _ = DeviceRole.objects.get_or_create(name="RackFitRole", slug="rackfit-role")
        site, _ = Site.objects.get_or_create(name="RackFitSite", slug="rackfit-site")
        rack = Rack.objects.create(name="RackFit-R1", site=site, u_height=42, status="active")
        one_u = DeviceType.objects.create(manufacturer=mfr, model="RackFit-1U", slug="rackfit-1u", u_height=1)
        four_u = DeviceType.objects.create(manufacturer=mfr, model="RackFit-4U", slug="rackfit-4u", u_height=4)
        device = Device.objects.create(
            name="rackfit-dev",
            device_type=one_u,
            role=role,
            site=site,
            rack=rack,
            position=40,
            face="front",
            status="active",
        )

        # Swap to the 4U type in memory and persist via the update_fields fast path.
        device.device_type = four_u
        response = _save_device(device, ["device_type"], checked=checked_host(device))

        # Blocked: an error response is returned (not a silent success/None)...
        assert response is not None
        assert b"sufficient space" in response.content
        # ...and the DB row still carries the original 1U type (nothing was persisted).
        assert Device.objects.get(pk=device.pk).device_type_id == one_u.pk

    @pytest.mark.django_db
    def test_update_fields_device_type_that_fits_still_saves(self):
        """The rack-fit guard must not block a legitimate device_type change that fits the slot."""
        from dcim.models import Device, DeviceRole, DeviceType, Manufacturer, Rack, Site

        from netbox_librenms_plugin.views.imports.actions import _save_device

        mfr, _ = Manufacturer.objects.get_or_create(name="RackFitMfr", slug="rackfit-mfr")
        role, _ = DeviceRole.objects.get_or_create(name="RackFitRole", slug="rackfit-role")
        site, _ = Site.objects.get_or_create(name="RackFitSite", slug="rackfit-site")
        rack = Rack.objects.create(name="RackFit-R2", site=site, u_height=42, status="active")
        one_u = DeviceType.objects.create(manufacturer=mfr, model="RackFit-1Ub", slug="rackfit-1ub", u_height=1)
        two_u = DeviceType.objects.create(manufacturer=mfr, model="RackFit-2U", slug="rackfit-2u", u_height=2)
        device = Device.objects.create(
            name="rackfit-ok-dev",
            device_type=one_u,
            role=role,
            site=site,
            rack=rack,
            position=10,
            face="front",
            status="active",
        )

        # A 2U type at U10 fits (U10-11 free); the write must succeed (None) and persist.
        device.device_type = two_u
        response = _save_device(device, ["device_type"], checked=checked_host(device))

        assert response is None
        assert Device.objects.get(pk=device.pk).device_type_id == two_u.pk

    @pytest.mark.django_db
    def test_update_fields_device_type_0u_at_rack_position_is_blocked(self):
        """The update-fields check rejects a 0U device type at a rack position even when the space check passes."""
        from dcim.models import Device, DeviceRole, DeviceType, Manufacturer, Rack, Site

        from netbox_librenms_plugin.views.imports.actions import _save_device

        mfr, _ = Manufacturer.objects.get_or_create(name="RackFitMfr", slug="rackfit-mfr")
        role, _ = DeviceRole.objects.get_or_create(name="RackFitRole", slug="rackfit-role")
        site, _ = Site.objects.get_or_create(name="RackFitSite", slug="rackfit-site")
        rack = Rack.objects.create(name="RackFit-R3", site=site, u_height=42, status="active")
        one_u = DeviceType.objects.create(manufacturer=mfr, model="RackFit-1Uc", slug="rackfit-1uc", u_height=1)
        zero_u = DeviceType.objects.create(manufacturer=mfr, model="RackFit-0U", slug="rackfit-0u", u_height=0)
        device = Device.objects.create(
            name="rackfit-0u-dev",
            device_type=one_u,
            role=role,
            site=site,
            rack=rack,
            position=20,
            face="front",
            status="active",
        )

        device.device_type = zero_u
        response = _save_device(device, ["device_type"], checked=checked_host(device))

        assert response is not None
        assert b"0U" in response.content
        assert Device.objects.get(pk=device.pk).device_type_id == one_u.pk

    @pytest.mark.django_db
    def test_update_fields_child_device_type_on_rack_face_is_blocked(self):
        """The update-fields check rejects a child device type on a rack face without a rack position."""
        from dcim.models import Device, DeviceRole, DeviceType, Manufacturer, Rack, Site

        from netbox_librenms_plugin.views.imports.actions import _save_device

        mfr, _ = Manufacturer.objects.get_or_create(name="RackFitMfr", slug="rackfit-mfr")
        role, _ = DeviceRole.objects.get_or_create(name="RackFitRole", slug="rackfit-role")
        site, _ = Site.objects.get_or_create(name="RackFitSite", slug="rackfit-site")
        rack = Rack.objects.create(name="RackFit-R4", site=site, u_height=42, status="active")
        zero_u = DeviceType.objects.create(manufacturer=mfr, model="RackFit-0Ud", slug="rackfit-0ud", u_height=0)
        child = DeviceType.objects.create(
            manufacturer=mfr,
            model="RackFit-Child",
            slug="rackfit-child",
            u_height=0,
            subdevice_role="child",
        )
        # A 0U device mounted on a rack face with no position — a valid NetBox placement.
        device = Device.objects.create(
            name="rackfit-child-dev",
            device_type=zero_u,
            role=role,
            site=site,
            rack=rack,
            position=None,
            face="front",
            status="active",
        )

        device.device_type = child
        response = _save_device(device, ["device_type"], checked=checked_host(device))

        assert response is not None
        assert b"hild device type" in response.content
        assert Device.objects.get(pk=device.pk).device_type_id == zero_u.pk


@pytest.mark.django_db
class TestResolveNamingPreferences:
    """Test the database fallbacks not covered by the real request/preference tests."""

    @staticmethod
    def _anonymous_request():
        from django.contrib.auth.models import AnonymousUser

        request = RequestFactory().get("/device-import/")
        request.user = AnonymousUser()
        return request

    def test_settings_fallback_when_no_pref(self):
        from netbox_librenms_plugin.models import LibreNMSSettings
        from netbox_librenms_plugin.utils import resolve_naming_preferences

        plugin_settings, _ = LibreNMSSettings.objects.get_or_create()
        plugin_settings.use_sysname_default = False
        plugin_settings.strip_domain_default = True
        plugin_settings.save(update_fields=["use_sysname_default", "strip_domain_default"])

        assert resolve_naming_preferences(self._anonymous_request()) == (False, True)

    def test_no_settings_defaults_to_true_false(self):
        from netbox_librenms_plugin.models import LibreNMSSettings
        from netbox_librenms_plugin.utils import resolve_naming_preferences

        LibreNMSSettings.objects.all().delete()

        assert resolve_naming_preferences(self._anonymous_request()) == (True, False)


class TestResolveVCDetectionEnabled:
    """Tests for shared VC detection resolver across confirm/import steps."""

    def test_prefers_post_value_over_get(self):
        from netbox_librenms_plugin.views.imports.actions import _resolve_vc_detection_enabled

        request = _make_request(post={"enable_vc_detection": "false"}, get={"enable_vc_detection": "true"})
        assert _resolve_vc_detection_enabled(request) is False

    def test_reads_get_when_post_missing(self):
        from netbox_librenms_plugin.views.imports.actions import _resolve_vc_detection_enabled

        request = _make_request(get={"enable_vc_detection": "true"})
        assert _resolve_vc_detection_enabled(request) is True

    def test_falls_back_to_return_url(self):
        from netbox_librenms_plugin.views.imports.actions import _resolve_vc_detection_enabled

        request = _make_request(
            post={"return_url": "/plugins/librenms_plugin/librenms-import/?enable_vc_detection=true"}
        )
        assert _resolve_vc_detection_enabled(request) is True


@pytest.mark.django_db
class TestBulkImportConfirmView:
    """BulkImportConfirmView.post: the preview/confirm render step."""

    @pytest.fixture(autouse=True)
    def _clear_django_cache(self):
        # fetch_device_with_cache reads/writes the real Django cache; isolate tests so a
        # device cached by one doesn't satisfy another's lookup.
        from django.core.cache import cache
        from netbox_librenms_plugin.tests.conftest import clear_test_cache

        clear_test_cache(cache)
        yield
        clear_test_cache(cache)

    @staticmethod
    def _make_view(settings, server, server_key):
        from netbox_librenms_plugin.views.imports.actions import BulkImportConfirmView

        configure_test_servers(
            settings,
            {
                server_key: {
                    "librenms_url": server.url,
                    "api_token": "test-token",
                    "verify_ssl": False,
                }
            },
        )
        return BulkImportConfirmView()

    @pytest.fixture
    def librenms_server(self, monkeypatch):
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
        with run_librenms_server() as server:
            yield server

    def test_no_permission_returns_error(self, settings, librenms_server):
        from dcim.models import Device
        from django.apps import apps
        from django.urls import get_script_prefix
        from virtualization.models import VirtualMachine

        server_key = "confirm-denied"
        view = self._make_view(settings, librenms_server, server_key)
        user = make_view_user("confirm-denied-user", [], plugin_write=False)
        settings_model = apps.get_model("netbox_librenms_plugin", "LibreNMSSettings")
        user = grant_view_permission(user, "view", settings_model)
        request = make_view_request(
            "post",
            {"server_key": server_key, "select": ["1"]},
            user=user,
            HTTP_HX_REQUEST="true",
        )
        device_count = Device.objects.count()
        vm_count = VirtualMachine.objects.count()

        response = post_view(view, request)

        assert response.status_code == 200
        assert response.content == b""
        assert response["HX-Redirect"] == get_script_prefix()
        assert view_message_texts(request, "error") == ["You do not have permission to perform this action."]
        assert Device.objects.count() == device_count
        assert VirtualMachine.objects.count() == vm_count

    def test_no_devices_selected_renders_alert(self, settings, librenms_server):
        # This is HTMX modal content (hx-target=#htmx-modal-content); htmx won't swap a
        # 4xx, so the alert must come back 200 to render in-place.
        server_key = "confirm-empty"
        view = self._make_view(settings, librenms_server, server_key)
        user = make_view_user("confirm-empty-user", [])
        request = make_view_request(
            "post",
            {"server_key": server_key},
            user=user,
            HTTP_HX_REQUEST="true",
        )

        result = post_view(view, request)

        assert result.status_code == 200
        assert b"Select at least one device" in result.content

    def test_invalid_device_id_renders_generic_alert(self, settings, librenms_server):
        server_key = "confirm-invalid-id"
        view = self._make_view(settings, librenms_server, server_key)
        user = make_view_user("confirm-invalid-id-user", [])
        # Invalid id never reaches the API; get_device_info would not be called.
        request = make_view_request(
            "post",
            {"server_key": server_key, "select": ["not-an-int"]},
            user=user,
            HTTP_HX_REQUEST="true",
        )

        result = post_view(view, request)

        # No valid devices → generic alert, rendered 200 in the modal.
        assert result.status_code == 200
        assert b"No valid devices selected" in result.content

    def test_devices_that_librenms_does_not_have_are_all_named(self, settings, librenms_server):
        server_key = "confirm-expired"
        view = self._make_view(settings, librenms_server, server_key)
        user = make_view_user("confirm-expired-user", [])
        request = make_view_request(
            "post",
            {"server_key": server_key, "select": ["1", "2"]},
            user=user,
            HTTP_HX_REQUEST="true",
        )

        result = post_view(view, request)

        assert result.status_code == 200
        for device_id in (1, 2):
            assert f"Device ID {device_id}: {ANOTHER_DEVICE_ROW}" in result.content.decode()

    @pytest.mark.parametrize("expired", [False, True], ids=["all-refused", "some-expired"])
    def test_a_response_without_importable_rows_lists_each_error_as_its_own_row(
        self, settings, librenms_server, expired
    ):
        """Each refused device has its own card, and nothing can be submitted."""
        server_key = "confirm-error-rows"
        importable, _role = _importable_row()
        for device_id in (1, 2):
            librenms_server.device_info_response(
                **importable, device_id=device_id, hostname=f"confirm-error-row-{device_id}", serial="-"
            )
        view = self._make_view(settings, librenms_server, server_key)
        request = make_view_request(
            "post",
            {
                "server_key": server_key,
                "role_1": "999999",
                "role_2": "999999",
                # LibreNMS no longer reports device 3, so its cached row is gone.
                "select": ["1", "2", "3"] if expired else ["1", "2"],
                "enable_vc_detection": "false",
            },
            user=_import_user(f"confirm-error-rows-{expired}"),
            HTTP_HX_REQUEST="true",
        )

        content = post_view(view, request).content.decode()

        errors = ["Device ID 1 has an unavailable role selection", "Device ID 2 has an unavailable role selection"]
        if expired:
            errors.append(f"Device ID 3: {ANOTHER_DEVICE_ROW}")
        for device_id, error in enumerate(errors, start=1):
            card = content[content.index(f'<div id="bulk-entry-{device_id}">') :]
            assert error in card[: card.index("</div>")]
        assert 'name="select"' not in content

    def test_valid_devices_renders_confirm_template(self, settings, librenms_server):
        server_key = "confirm-valid"
        importable, role = _importable_row()
        librenms_server.device_info_response(
            **importable,
            device_id=1,
            hostname="confirm-router-01",
            serial="CONFIRM-SERIAL-01",
            ip="198.18.0.1",
        )
        librenms_server.vc_inventory_callable(
            1,
            [{"entPhysicalClass": "stack", "entPhysicalIndex": 100}],
            {
                100: [
                    {
                        "entPhysicalClass": "chassis",
                        "entPhysicalIndex": 101,
                        "entPhysicalParentRelPos": 1,
                        "entPhysicalSerialNum": "CONFIRM-SERIAL-01",
                        "entPhysicalModelName": "Test chassis",
                        "entPhysicalName": "Member 1",
                        "entPhysicalDescr": "Test member 1",
                    },
                    {
                        "entPhysicalClass": "chassis",
                        "entPhysicalIndex": 102,
                        "entPhysicalParentRelPos": 2,
                        "entPhysicalSerialNum": "CONFIRM-SERIAL-02",
                        "entPhysicalModelName": "Test chassis",
                        "entPhysicalName": "Member 2",
                        "entPhysicalDescr": "Test member 2",
                    },
                ]
            },
        )
        view = self._make_view(settings, librenms_server, server_key)
        user = _import_user("confirm-valid-user")
        request = make_view_request(
            "post",
            {
                "server_key": server_key,
                "role_1": str(role.pk),
                "select": ["1"],
                "enable_vc_detection": "false",
            },
            user=user,
            HTTP_HX_REQUEST="true",
        )

        response = post_view(view, request)

        assert response.status_code == 200
        assert b"Confirm Import" in response.content
        assert b"confirm-router-01" in response.content
        assert b"CONFIRM-SERIAL-02" in response.content
        assert b'name="select" value="1"' in response.content
        assert f'name="server_key" value="{server_key}"'.encode() in response.content

    def test_uses_return_url_vc_flag_for_context_and_validation(self, settings, librenms_server, client):
        server_key = "confirm-return-url-vc"
        importable, role = _importable_row()
        librenms_server.device_info_response(
            **importable,
            device_id=1,
            hostname="confirm-return-url-router",
            serial="",
            ip="198.18.0.2",
        )
        librenms_server.vc_inventory_callable(1, [], {})
        configure_test_servers(
            settings,
            {
                server_key: {
                    "librenms_url": librenms_server.url,
                    "api_token": "test-token",
                    "verify_ssl": False,
                }
            },
        )
        user = _import_user("confirm-return-url-user")
        client.force_login(user)

        response = client.post(
            url_for("plugins:netbox_librenms_plugin:bulk_import_confirm"),
            {
                "server_key": server_key,
                "role_1": str(role.pk),
                "select": ["1"],
                "return_url": "/plugins/librenms_plugin/librenms-import/?enable_vc_detection=true",
            },
            HTTP_HX_REQUEST="true",
        )

        assert response.status_code == 200
        assert b"confirm-return-url-router" in response.content
        assert b'name="vc_detection_enabled" value="on"' in response.content
        assert b'name="enable_vc_detection" value="true"' in response.content
        assert response.context["vc_detection_enabled"] is True
        assert response.context["devices"][0]["validation"]["_vc_detection_enabled"] is True

    def test_confirm_template_displays_a_failed_chassis_read_without_stack_members(self):
        from django.template.loader import render_to_string

        html = render_to_string(
            "netbox_librenms_plugin/htmx/bulk_import_confirm.html",
            {
                "devices": [
                    {
                        "device_id": 9901,
                        "device_name": "failed-chassis-read",
                        "validation": {
                            "virtual_chassis": {
                                "is_stack": False,
                                "detection_failed": True,
                                "detection_error": "Inventory read failed",
                            }
                        },
                    }
                ],
                "server_key": "default",
            },
        )

        assert "Unable to display virtual chassis members: Inventory read failed" in html

    def test_confirm_template_displays_member_position_zero(self):
        """Junos numbers its first member 0; the confirm page must show that position."""
        from django.template.loader import render_to_string

        html = render_to_string(
            "netbox_librenms_plugin/htmx/bulk_import_confirm.html",
            {
                "devices": [
                    {
                        "device_id": 9902,
                        "device_name": "zero-based-stack",
                        "validation": {
                            "virtual_chassis": {
                                "is_stack": True,
                                "member_count": 2,
                                "members": [
                                    {"position": 0, "serial": "SN-0", "suggested_name": "zero-based-stack-M0"},
                                    {"position": 1, "serial": "SN-1", "suggested_name": "zero-based-stack-M1"},
                                ],
                            }
                        },
                    }
                ],
                "server_key": "default",
            },
        )

        assert "Pos 0" in html
        assert "Pos 1" in html

    @pytest.mark.parametrize("master_identified", [True, False])
    def test_confirm_template_says_a_stack_without_a_master_imports_standalone(self, master_identified):
        from django.template.loader import render_to_string

        from netbox_librenms_plugin.import_utils.virtual_chassis import prepare_virtual_chassis
        from netbox_librenms_plugin.serial_identity import SerialRules
        from netbox_librenms_plugin.tests.conftest import _shared_infra

        members = [
            {"index": 1001, "position": 1, "inventory_position": 1, "serial": "SN-1001"},
            {"index": 1002, "position": 2, "inventory_position": 2, "serial": "SN-1002"},
        ]
        html = render_to_string(
            "netbox_librenms_plugin/htmx/bulk_import_confirm.html",
            {
                "devices": [
                    {
                        "device_id": 9903,
                        "device_name": "unknown-master-stack",
                        "validation": {
                            "virtual_chassis": prepare_virtual_chassis(
                                {
                                    "is_stack": True,
                                    "member_count": 2,
                                    "members": members,
                                    "detection_failed": False,
                                    "detection_error": None,
                                },
                                device_type=_shared_infra()[2],
                                master_name="unknown-master-stack",
                                device_serial="SN-1001" if master_identified else "ROOT",
                                serial_rules=SerialRules.load(),
                            )
                        },
                    }
                ],
                "server_key": "default",
            },
        )

        notice = "The stack master could not be identified by serial"
        assert (notice in html) is (not master_identified)


@pytest.mark.django_db
class TestBulkImportConfirmViewIntegration:
    """BulkImportConfirmView.post integration paths for selections and collision checks."""

    @pytest.fixture(autouse=True)
    def _clear_django_cache(self):
        # fetch_device_with_cache reads/writes the real Django cache; isolate tests so a
        # device cached by one doesn't satisfy another's lookup.
        from django.core.cache import cache

        cache.clear()
        yield
        cache.clear()

    @staticmethod
    def _make_view(settings, server, server_key):
        from netbox_librenms_plugin.views.imports.actions import BulkImportConfirmView

        configure_test_servers(
            settings,
            {
                server_key: {
                    "librenms_url": server.url,
                    "api_token": "test-token",
                    "verify_ssl": False,
                }
            },
        )
        return BulkImportConfirmView()

    @staticmethod
    def _post_capturing_context(view, request):
        from django.test.signals import template_rendered

        rendered_contexts = []

        def capture_context(**kwargs):
            if kwargs["template"].name.endswith("bulk_import_confirm.html"):
                rendered_contexts.append(kwargs["context"])

        template_rendered.connect(capture_context)
        try:
            response = post_view(view, request)
        finally:
            template_rendered.disconnect(capture_context)

        assert len(rendered_contexts) == 1
        return response, rendered_contexts[0]

    @pytest.fixture
    def librenms_server(self, monkeypatch):
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
        with run_librenms_server() as server:
            yield server

    def test_duplicate_device_id_renders_one_device(self, settings, librenms_server):
        """A repeated LibreNMS ID produces one confirmation row and one selected device."""
        server_key = "confirm-integration-duplicate"
        importable, role = _importable_row()
        librenms_server.device_info_response(
            **importable,
            device_id=11,
            hostname="confirm-integration-duplicate-router",
            os="test-duplicate-os",
            serial="CONFIRM-INTEGRATION-DUPLICATE-SERIAL",
            ip="198.18.0.11",
        )
        librenms_server.vc_inventory_callable(11, [], {})
        view = self._make_view(settings, librenms_server, server_key)
        user = _import_user("confirm-integration-duplicate-user")
        request = make_view_request(
            "post",
            {
                "server_key": server_key,
                "role_11": str(role.pk),
                "select": ["11", "11"],
                "use_sysname": "true",
                "strip_domain": "false",
            },
            user=user,
            HTTP_HX_REQUEST="true",
        )

        response, context = self._post_capturing_context(view, request)

        assert response.status_code == 200
        assert context["device_count"] == 1
        assert response.content.count(b'<div class="border rounded-3 p-2 mb-2">') == 1
        assert response.content.count(b'name="select" value="11"') == 1
        assert b"Import 1 device" in response.content
        assert b"Import 2 devices" not in response.content
        assert view_message_texts(request, "error") == []

    def test_unknown_device_renders_its_error(self, settings, librenms_server):
        """One unknown LibreNMS ID renders the empty-result alert with the reason."""
        server_key = "confirm-integration-unknown"
        view = self._make_view(settings, librenms_server, server_key)
        user = make_view_user("confirm-integration-unknown-user", [])
        request = make_view_request(
            "post",
            {
                "server_key": server_key,
                "select": ["999"],
                "use_sysname": "true",
                "strip_domain": "false",
            },
            user=user,
            HTTP_HX_REQUEST="true",
        )

        response = post_view(view, request)

        assert response.status_code == 200
        assert b"No valid devices selected." in response.content
        assert f"Device ID 999: {ANOTHER_DEVICE_ROW}" in response.content.decode()
        assert view_message_texts(request, "error") == []

    def test_stack_members_use_resolved_device_name(self, settings, librenms_server):
        """Stack member suggestions use the resolved master name in the rendered confirmation row."""
        from django.apps import apps

        server_key = "confirm-integration-stack-names"
        settings_model = apps.get_model("netbox_librenms_plugin", "LibreNMSSettings")
        settings_row, _ = settings_model.objects.get_or_create(pk=1)
        settings_row.vc_member_name_pattern = "-M{position}"
        settings_row.save(update_fields=["vc_member_name_pattern"])
        importable, role = _importable_row()
        librenms_server.device_info_response(
            **importable,
            device_id=21,
            hostname="confirm-integration-stack.example.test",
            os="test-stack-os",
            serial="CONFIRM-INTEGRATION-STACK-SERIAL-1",
            ip="198.18.0.21",
        )
        librenms_server.vc_inventory_callable(
            21,
            [{"entPhysicalClass": "stack", "entPhysicalIndex": 2100}],
            {
                2100: [
                    {
                        "entPhysicalClass": "chassis",
                        "entPhysicalIndex": 2101,
                        "entPhysicalParentRelPos": 1,
                        "entPhysicalSerialNum": "CONFIRM-INTEGRATION-STACK-SERIAL-1",
                        "entPhysicalModelName": "Test stack chassis",
                        "entPhysicalName": "Stack member 1",
                        "entPhysicalDescr": "Test stack member 1",
                    },
                    {
                        "entPhysicalClass": "chassis",
                        "entPhysicalIndex": 2102,
                        "entPhysicalParentRelPos": 2,
                        "entPhysicalSerialNum": "CONFIRM-INTEGRATION-STACK-SERIAL-2",
                        "entPhysicalModelName": "Test stack chassis",
                        "entPhysicalName": "Stack member 2",
                        "entPhysicalDescr": "Test stack member 2",
                    },
                ]
            },
        )
        view = self._make_view(settings, librenms_server, server_key)
        user = _import_user("confirm-integration-stack-names-user")
        request = make_view_request(
            "post",
            {
                "server_key": server_key,
                "role_21": str(role.pk),
                "select": ["21"],
                "use_sysname": "true",
                "strip_domain": "true",
            },
            user=user,
            HTTP_HX_REQUEST="true",
        )

        response = post_view(view, request)

        assert response.status_code == 200
        assert b"confirm-integration-stack-M1" in response.content
        assert b"confirm-integration-stack-M2" in response.content
        assert b"confirm-integration-stack.example.test-M1" not in response.content
        assert view_message_texts(request, "error") == []

    def test_stack_members_use_the_device_id_name_when_stripping_empties_the_hostname(self, settings, librenms_server):
        """Stack member suggestions use the device ID name when domain stripping empties the LibreNMS hostname."""
        from django.apps import apps

        server_key = "confirm-integration-stack-fallback"
        settings_model = apps.get_model("netbox_librenms_plugin", "LibreNMSSettings")
        settings_row, _ = settings_model.objects.get_or_create(pk=1)
        settings_row.vc_member_name_pattern = "-F{position}"
        settings_row.save(update_fields=["vc_member_name_pattern"])
        importable, role = _importable_row()
        librenms_server.device_info_response(
            **importable,
            device_id=71,
            hostname=".confirm-integration-stack-fallback.example.test",
            os="test-fallback-stack-os",
            serial="CONFIRM-INTEGRATION-STACK-FALLBACK-SERIAL-1",
            ip="198.18.0.71",
        )
        librenms_server.vc_inventory_callable(
            71,
            [{"entPhysicalClass": "stack", "entPhysicalIndex": 7100}],
            {
                7100: [
                    {
                        "entPhysicalClass": "chassis",
                        "entPhysicalIndex": 7101,
                        "entPhysicalParentRelPos": 1,
                        "entPhysicalSerialNum": "CONFIRM-INTEGRATION-STACK-FALLBACK-SERIAL-1",
                        "entPhysicalModelName": "Test fallback stack chassis",
                        "entPhysicalName": "Fallback stack member 1",
                        "entPhysicalDescr": "Test fallback stack member 1",
                    },
                    {
                        "entPhysicalClass": "chassis",
                        "entPhysicalIndex": 7102,
                        "entPhysicalParentRelPos": 2,
                        "entPhysicalSerialNum": "CONFIRM-INTEGRATION-STACK-FALLBACK-SERIAL-2",
                        "entPhysicalModelName": "Test fallback stack chassis",
                        "entPhysicalName": "Fallback stack member 2",
                        "entPhysicalDescr": "Test fallback stack member 2",
                    },
                ]
            },
        )
        view = self._make_view(settings, librenms_server, server_key)
        user = _import_user("confirm-integration-stack-fallback-user")
        request = make_view_request(
            "post",
            {
                "server_key": server_key,
                "role_71": str(role.pk),
                "select": ["71"],
                "use_sysname": "true",
                "strip_domain": "true",
            },
            user=user,
            HTTP_HX_REQUEST="true",
        )

        response = post_view(view, request)

        assert response.status_code == 200
        assert b"device-71-F1" in response.content
        assert b"device-71-F2" in response.content
        assert view_message_texts(request, "error") == []

    def test_vm_row_shows_selected_cluster_and_role(self, settings, librenms_server):
        """A VM confirmation row shows its selected cluster and role in their own fields."""
        from dcim.models import DeviceRole
        from virtualization.models import Cluster, VirtualMachine

        placement_issue = "VM placement requires a matching site, selected cluster, or selected host device"
        server_key = "confirm-integration-vm-selections"
        role = DeviceRole.objects.create(
            name="Confirm Integration VM Selected Role",
            slug="confirm-integration-vm-selected-role",
            color="336699",
        )
        cluster = make_cluster("Confirm Integration VM Selected Cluster")
        librenms_server.device_info_response(
            device_id=31,
            hostname="confirm-integration-vm",
            hardware="Test VM hardware",
            os="test-vm-os",
            serial="CONFIRM-INTEGRATION-VM-SERIAL",
            ip="198.18.0.31",
        )
        view = self._make_view(settings, librenms_server, server_key)
        user = make_view_user("confirm-integration-vm-selections-user", [("view", Cluster), ("add", VirtualMachine)])
        user = grant_view_permission(user, "view", DeviceRole, constraints={"pk": role.pk})
        request = make_view_request(
            "post",
            {
                "server_key": server_key,
                "select": ["31"],
                "object_type_31": "virtualmachine",
                "vm_placement_31": "cluster",
                "cluster_31": str(cluster.pk),
                "role_31": str(role.pk),
                "use_sysname": "true",
                "strip_domain": "false",
            },
            user=user,
            HTTP_HX_REQUEST="true",
        )

        response, context = self._post_capturing_context(view, request)
        validation = context["devices"][0]["validation"]

        assert response.status_code == 200
        assert validation["cluster"]["cluster"] == cluster
        assert validation["cluster"]["found"] is True
        assert validation["device_role"]["role"] == role
        assert validation["device_role"]["found"] is True
        assert placement_issue not in validation["issues"]
        assert placement_issue.encode() not in response.content
        assert b"Virtual Machine" in response.content
        assert b"Confirm Integration VM Selected Role" in response.content
        assert b"<strong>Cluster:</strong> Confirm Integration VM Selected Cluster" in response.content
        assert b"<strong>Rack:</strong>" not in response.content
        assert f'name="cluster_31" value="{cluster.pk}"'.encode() in response.content
        assert f'name="role_31" value="{role.pk}"'.encode() in response.content
        assert view_message_texts(request, "error") == []

    def test_vm_confirmation_rejects_a_cluster_outside_the_user_view_scope(self, settings, librenms_server):
        """A forged hidden cluster must not appear in the confirmation modal."""
        from virtualization.models import Cluster

        server_key = "confirm-integration-hidden-cluster"
        visible = make_cluster("Visible confirmation cluster")
        hidden = make_cluster("Hidden confirmation cluster")
        librenms_server.device_info_response(
            device_id=32,
            hostname="confirm-integration-hidden-cluster",
            hardware="Test VM hardware",
            os="test-vm-os",
            serial="CONFIRM-INTEGRATION-HIDDEN-CLUSTER-SERIAL",
            ip="198.18.0.32",
        )
        view = self._make_view(settings, librenms_server, server_key)
        user = make_view_user("confirm-integration-hidden-cluster-user", [])
        user = grant_view_permission(user, "view", Cluster, constraints={"pk": visible.pk})
        request = make_view_request(
            "post",
            {
                "server_key": server_key,
                "select": ["32"],
                "object_type_32": "virtualmachine",
                "vm_placement_32": "cluster",
                "cluster_32": str(hidden.pk),
                "use_sysname": "true",
                "strip_domain": "false",
            },
            user=user,
            HTTP_HX_REQUEST="true",
        )

        response = post_view(view, request)

        assert response.status_code == 200
        assert b"unavailable cluster selection" in response.content
        assert hidden.name.encode() not in response.content

    def test_vm_confirmation_rejects_a_role_outside_the_user_view_scope(self, settings, librenms_server):
        """A forged hidden role must not appear in the confirmation modal."""
        from dcim.models import DeviceRole
        from virtualization.models import Cluster

        server_key = "confirm-integration-hidden-role"
        cluster = make_cluster("Hidden role confirmation cluster")
        visible = DeviceRole.objects.create(name="Visible confirmation role", slug="visible-confirmation-role")
        hidden = DeviceRole.objects.create(name="Hidden confirmation role", slug="hidden-confirmation-role")
        librenms_server.device_info_response(
            device_id=33,
            hostname="confirm-integration-hidden-role",
            hardware="Test VM hardware",
            os="test-vm-os",
            serial="CONFIRM-INTEGRATION-HIDDEN-ROLE-SERIAL",
            ip="198.18.0.33",
        )
        view = self._make_view(settings, librenms_server, server_key)
        user = make_view_user("confirm-integration-hidden-role-user", [("view", Cluster)])
        user = grant_view_permission(user, "view", DeviceRole, constraints={"pk": visible.pk})
        request = make_view_request(
            "post",
            {
                "server_key": server_key,
                "select": ["33"],
                "object_type_33": "virtualmachine",
                "vm_placement_33": "cluster",
                "cluster_33": str(cluster.pk),
                "role_33": str(hidden.pk),
                "use_sysname": "true",
                "strip_domain": "false",
            },
            user=user,
            HTTP_HX_REQUEST="true",
        )

        response = post_view(view, request)

        assert response.status_code == 200
        assert b"unavailable role selection" in response.content
        assert hidden.name.encode() not in response.content
        assert f'value="{hidden.pk}"'.encode() not in response.content

    def test_device_confirmation_rejects_a_rack_outside_the_user_view_scope(self, settings, librenms_server):
        """A forged hidden rack must not appear in the confirmation modal."""
        from dcim.models import Rack

        server_key = "confirm-integration-hidden-rack"
        source = make_device("confirm-integration-hidden-rack-source")
        visible = Rack.objects.create(name="Visible confirmation rack", site=source.site, status="active")
        hidden = Rack.objects.create(name="Hidden confirmation rack", site=source.site, status="active")
        librenms_server.device_info_response(
            device_id=34,
            hostname="confirm-integration-hidden-rack",
            hardware=source.device_type.model,
            os="test-device-os",
            serial="CONFIRM-INTEGRATION-HIDDEN-RACK-SERIAL",
            ip="198.18.0.34",
            location=source.site.name,
        )
        librenms_server.vc_inventory_callable(34, [], {})
        view = self._make_view(settings, librenms_server, server_key)
        user = make_view_user("confirm-integration-hidden-rack-user", [])
        user = grant_view_permission(user, "view", Rack, constraints={"pk": visible.pk})
        request = make_view_request(
            "post",
            {
                "server_key": server_key,
                "select": ["34"],
                "rack_34": str(hidden.pk),
                "use_sysname": "true",
                "strip_domain": "false",
            },
            user=user,
            HTTP_HX_REQUEST="true",
        )

        response = post_view(view, request)

        assert response.status_code == 200
        assert b"unavailable rack selection" in response.content
        assert hidden.name.encode() not in response.content
        assert f'value="{hidden.pk}"'.encode() not in response.content

    def test_device_row_shows_selected_role_and_rack(self, settings, librenms_server):
        """A device confirmation row shows its selected role and rack in their own fields."""
        from dcim.models import Device, DeviceRole, Rack, VirtualChassis

        role_issue = "Device role must be manually selected before import"
        server_key = "confirm-integration-device-selections"
        site_source = make_device("confirm-integration-device-site-source")
        role = DeviceRole.objects.create(
            name="Confirm Integration Device Selected Role",
            slug="confirm-integration-device-selected-role",
            color="663399",
        )
        rack = Rack.objects.create(
            name="Confirm Integration Device Selected Rack",
            site=site_source.site,
            status="active",
        )
        librenms_server.device_info_response(
            device_id=41,
            hostname="confirm-integration-device",
            hardware=site_source.device_type.model,
            os="test-device-os",
            serial="CONFIRM-INTEGRATION-DEVICE-SERIAL",
            ip="198.18.0.41",
            location=site_source.site.name,
        )
        librenms_server.vc_inventory_callable(41, [], {})
        view = self._make_view(settings, librenms_server, server_key)
        user = make_view_user(
            "confirm-integration-device-selections-user", [("add", Device), ("change", Device), ("add", VirtualChassis)]
        )
        user = grant_view_permission(user, "view", DeviceRole, constraints={"pk": role.pk})
        user = grant_view_permission(user, "view", Rack, constraints={"pk": rack.pk})
        request = make_view_request(
            "post",
            {
                "server_key": server_key,
                "select": ["41"],
                "role_41": str(role.pk),
                "rack_41": str(rack.pk),
                "use_sysname": "true",
                "strip_domain": "false",
            },
            user=user,
            HTTP_HX_REQUEST="true",
        )

        response, context = self._post_capturing_context(view, request)
        validation = context["devices"][0]["validation"]

        assert response.status_code == 200
        assert validation["device_role"]["role"] == role
        assert validation["device_role"]["found"] is True
        assert validation["rack"]["rack"] == rack
        assert validation["rack"]["found"] is True
        assert role_issue not in validation["issues"]
        assert role_issue.encode() not in response.content
        assert b"Virtual Machine" not in response.content
        assert b"Confirm Integration Device Selected Role" in response.content
        assert b"<strong>Rack:</strong>" in response.content
        assert b"Confirm Integration Device Selected Rack" in response.content
        assert b"<strong>Cluster:</strong>" not in response.content
        assert f'name="role_41" value="{role.pk}"'.encode() in response.content
        assert f'name="rack_41" value="{rack.pk}"'.encode() in response.content
        assert view_message_texts(request, "error") == []

    def test_one_unknown_device_renders_the_other_one_and_its_error(self, settings, librenms_server):
        """A valid row survives confirmation when LibreNMS does not have another selected row."""
        server_key = "confirm-integration-partial-expiry"
        importable, role = _importable_row()
        librenms_server.device_info_response(
            **importable,
            device_id=51,
            hostname="confirm-integration-partial-survivor",
            os="test-partial-expiry-os",
            serial="CONFIRM-INTEGRATION-PARTIAL-SERIAL",
            ip="198.18.0.51",
        )
        librenms_server.vc_inventory_callable(51, [], {})
        view = self._make_view(settings, librenms_server, server_key)
        user = _import_user("confirm-integration-partial-expiry-user")
        request = make_view_request(
            "post",
            {
                "server_key": server_key,
                "role_51": str(role.pk),
                "select": ["51", "52"],
                "use_sysname": "true",
                "strip_domain": "false",
            },
            user=user,
            HTTP_HX_REQUEST="true",
        )

        response = post_view(view, request)

        assert response.status_code == 200
        assert b"Confirm Import" in response.content
        assert b"confirm-integration-partial-survivor" in response.content
        assert f"Device ID 52: {ANOTHER_DEVICE_ROW}" in response.content.decode()
        assert response.content.count(b'<div class="border rounded-3 p-2 mb-2">') == 1
        assert b'name="select" value="51"' in response.content
        assert b'name="select" value="52"' not in response.content
        assert b"Import 1 device" in response.content
        assert view_message_texts(request, "error") == []

    def test_distinct_existing_devices_pass_the_collision_gate_and_are_not_submitted(self, settings, librenms_server):
        """Two LibreNMS rows targeting distinct NetBox devices pass the bulk collision gate; the writer refuses both."""
        server_key = "confirm-integration-distinct-targets"
        first_device = make_device("confirm-integration-distinct-target-a")
        second_device = make_device("confirm-integration-distinct-target-b")
        librenms_server.device_info_response(
            device_id=61,
            hostname=first_device.name,
            hardware="Test distinct target hardware A",
            os="test-distinct-target-os-a",
            serial="",
            ip="198.18.0.61",
        )
        librenms_server.vc_inventory_callable(61, [], {})
        librenms_server.device_info_response(
            device_id=62,
            hostname=second_device.name,
            hardware="Test distinct target hardware B",
            os="test-distinct-target-os-b",
            serial="",
            ip="198.18.0.62",
        )
        librenms_server.vc_inventory_callable(62, [], {})
        view = self._make_view(settings, librenms_server, server_key)
        user = make_view_user("confirm-integration-distinct-targets-user", [])
        request = make_view_request(
            "post",
            {
                "server_key": server_key,
                "select": ["61", "62"],
                "use_sysname": "true",
                "strip_domain": "false",
            },
            user=user,
            HTTP_HX_REQUEST="true",
        )

        response = post_view(view, request)

        assert response.status_code == 200
        assert b"Bulk import blocked" not in response.content
        for device_id in (61, 62):
            assert (
                f"Device ID {device_id} cannot be imported: Device {device_id} already exists in NetBox".encode()
                in (response.content)
            )
        assert b'name="select"' not in response.content
        assert b"data-bulk-confirm-submit disabled" in response.content
        assert view_message_texts(request, "error") == []

    @pytest.mark.parametrize(
        ("hx_target", "out_of_band"),
        [("htmx-modal-content", False), ("bulk-entry-71", True)],
        ids=["dialog", "update of one card"],
    )
    def test_colliding_rows_render_the_collision_block(self, settings, librenms_server, hx_target, out_of_band):
        """Two LibreNMS rows that resolve to one NetBox device are blocked by the collision gate."""
        server_key = "confirm-integration-collision"
        target = make_device("confirm-integration-collision-target")
        for device_id, ip in ((71, "198.18.0.71"), (72, "198.18.0.72")):
            librenms_server.device_info_response(
                device_id=device_id,
                hostname=target.name,
                hardware="Test collision hardware",
                os="test-collision-os",
                serial="",
                ip=ip,
            )
            librenms_server.vc_inventory_callable(device_id, [], {})
        view = self._make_view(settings, librenms_server, server_key)
        user = make_view_user("confirm-integration-collision-user", [])
        request = make_view_request(
            "post",
            {
                "server_key": server_key,
                "select": ["71", "72"],
                "use_sysname": "true",
                "strip_domain": "false",
            },
            user=user,
            HTTP_HX_REQUEST="true",
            HTTP_HX_TARGET=hx_target,
        )

        response = post_view(view, request)

        assert response.status_code == 200
        assert b"Bulk import blocked" in response.content
        assert target.name.encode() in response.content
        assert b"Confirm Import" not in response.content
        assert (b'id="htmx-modal-content" hx-swap-oob="innerHTML"' in response.content) is out_of_band

    def test_a_row_with_a_refused_match_blocks_no_other_row(self, settings, librenms_server):
        """The serial of row 71 names two other Devices, so nothing may trust that row's name match."""
        server_key = "confirm-integration-refused"
        target = make_device("confirm-integration-refused-target")
        for name in ("a", "b"):
            make_device(f"confirm-integration-refused-{name}", serial="CONFIRM-SHARED-SN")
        for device_id, serial in ((71, "CONFIRM-SHARED-SN"), (72, "")):
            librenms_server.device_info_response(
                device_id=device_id,
                hostname=target.name,
                hardware="Test collision hardware",
                os="test-collision-os",
                serial=serial,
                ip=f"198.18.0.{device_id}",
            )
            librenms_server.vc_inventory_callable(device_id, [], {})
        view = self._make_view(settings, librenms_server, server_key)
        request = make_view_request(
            "post",
            {"server_key": server_key, "select": ["71", "72"], "use_sysname": "true", "strip_domain": "false"},
            user=make_view_user("confirm-integration-refused-user", []),
            HTTP_HX_REQUEST="true",
        )

        response = post_view(view, request)

        assert response.status_code == 200
        assert b"Bulk import blocked" not in response.content

    def test_a_host_at_a_shared_primary_and_oob_address_blocks_no_row_of_the_link_owner(
        self, settings, librenms_server
    ):
        """The address of row 71 is also the primary one of a member, so the row is no controller of the chassis."""
        from netbox_librenms_plugin.tests.conftest import make_virtual_chassis

        server_key = "confirm-integration-shared"
        owner = make_device("confirm-integration-shared-owner", librenms_cf={server_key: {"id": 72}})
        member = make_device("confirm-integration-shared-member")
        member.oob_ip = member.primary_ip4 = make_ip("198.18.0.71/32", assigned_object=make_interface(member, "mgmt0"))
        member.save()
        make_virtual_chassis("confirm-integration-shared-chassis", owner, member)
        for device_id, hostname in ((71, "confirm-integration-shared-row"), (72, owner.name)):
            librenms_server.device_info_response(
                device_id=device_id,
                hostname=hostname,
                hardware="Test collision hardware",
                os="test-collision-os",
                serial="",
                ip=f"198.18.0.{device_id}",
            )
            librenms_server.vc_inventory_callable(device_id, [], {})
        view = self._make_view(settings, librenms_server, server_key)
        request = make_view_request(
            "post",
            {"server_key": server_key, "select": ["71", "72"], "use_sysname": "true", "strip_domain": "false"},
            user=make_view_user("confirm-integration-shared-user", []),
            HTTP_HX_REQUEST="true",
        )

        response = post_view(view, request)

        assert response.status_code == 200
        assert b"Bulk import blocked" not in response.content


@pytest.mark.django_db
class TestBulkImportDevicesViewPost:
    """Tests for BulkImportDevicesView.post."""

    @staticmethod
    def _make_view(settings, server, server_key):
        from netbox_librenms_plugin.views.imports.actions import BulkImportDevicesView

        configure_test_servers(
            settings,
            {
                server_key: {
                    "librenms_url": server.url,
                    "api_token": "test-token",
                    "verify_ssl": False,
                }
            },
        )
        return BulkImportDevicesView()

    @pytest.fixture
    def librenms_server(self, monkeypatch):
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
        with run_librenms_server() as server:
            yield server

    def test_no_permission_returns_error(self, settings, librenms_server):
        from dcim.models import Device
        from django.apps import apps
        from django.urls import get_script_prefix
        from virtualization.models import VirtualMachine

        server_key = "bulk-post-denied"
        view = self._make_view(settings, librenms_server, server_key)
        user = make_view_user(
            "bulk-post-denied-user",
            [("add", Device), ("change", Device)],
            plugin_write=False,
        )
        settings_model = apps.get_model("netbox_librenms_plugin", "LibreNMSSettings")
        user = grant_view_permission(user, "view", settings_model)
        request = make_view_request(
            "post",
            {"server_key": server_key, "select": ["1"]},
            user=user,
        )

        before = (Device.objects.count(), VirtualMachine.objects.count())
        response = post_view(view, request)

        assert response.status_code == 302
        assert response["Location"] == get_script_prefix()
        assert view_message_texts(request, "error") == ["You do not have permission to perform this action."]
        assert (Device.objects.count(), VirtualMachine.objects.count()) == before

    def test_no_devices_returns_400(self, settings, librenms_server):
        # HTMX path: bare 400 (non-HTMX redirects instead — covered elsewhere).
        server_key = "bulk-post-empty"
        view = self._make_view(settings, librenms_server, server_key)
        user = make_view_user("bulk-post-empty-user", [])
        request = make_view_request(
            "post",
            {"server_key": server_key},
            user=user,
            HTTP_HX_REQUEST="true",
        )

        result = post_view(view, request)

        assert result.status_code == 400
        assert result.content == b"No devices selected"
        assert view_message_texts(request, "error") == []

    def test_invalid_ids_returns_400(self, settings, librenms_server):
        # HTMX path: bare 400 (non-HTMX redirects instead — covered elsewhere).
        server_key = "bulk-post-invalid-id"
        view = self._make_view(settings, librenms_server, server_key)
        user = make_view_user("bulk-post-invalid-id-user", [])
        request = make_view_request(
            "post",
            {"server_key": server_key, "select": ["abc"]},
            user=user,
            HTTP_HX_REQUEST="true",
        )

        result = post_view(view, request)

        assert result.status_code == 400
        assert result.content == b"Invalid device identifier"
        assert view_message_texts(request, "error") == []

    def test_non_superuser_cannot_use_background_job(self):
        from netbox_librenms_plugin.views.imports.actions import BulkImportDevicesView

        view = BulkImportDevicesView()
        request = make_view_request(
            "post",
            {"select": ["1"], "use_background_job": "on"},
            user=make_view_user("bulk-post-foreground-user", []),
        )
        # should_use_background_job_for_import returns False for non-superuser
        result = view.should_use_background_job_for_import(request)
        assert result is False

    def test_superuser_can_use_background_job(self):
        from netbox_librenms_plugin.views.imports.actions import BulkImportDevicesView

        view = BulkImportDevicesView()
        request = make_view_request(
            "post",
            {"use_background_job": "on"},
            user=make_superuser("bulk-post-background-user"),
        )
        result = view.should_use_background_job_for_import(request)
        assert result is True

    def test_superuser_without_flag_returns_false(self):
        from netbox_librenms_plugin.views.imports.actions import BulkImportDevicesView

        view = BulkImportDevicesView()
        request = make_view_request(
            "post",
            {},
            user=make_superuser("bulk-post-no-background-user"),
        )
        result = view.should_use_background_job_for_import(request)
        assert result is False


@pytest.mark.django_db
class TestDeviceImportHelperMixin:
    """Exercise validation, row rendering, and fallback messages through real seams."""

    @pytest.fixture
    def librenms_server(self, monkeypatch):
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
        with run_librenms_server() as server:
            yield server

    @staticmethod
    def _view(settings, server, server_key):
        from netbox_librenms_plugin.librenms_api import LibreNMSAPI
        from netbox_librenms_plugin.views.imports.actions import DeviceImportPlanUpdateView

        configure_test_servers(
            settings,
            {
                server_key: {
                    "librenms_url": server.url,
                    "api_token": "test-token",
                    "verify_ssl": False,
                }
            },
        )
        view = DeviceImportPlanUpdateView()
        view._librenms_api = LibreNMSAPI(server_key=server_key)
        return view

    def test_real_device_is_validated_and_rendered(self, settings, librenms_server):
        server_key = "helper-real-device"
        device_id = 7
        make_device("helper-infrastructure")
        librenms_server.device_info_response(
            device_id=device_id,
            hostname="helper-new-device",
            hardware="TestDT",
            os="-",
            serial="",
            ip="198.18.0.7",
            location="TestSite",
        )
        librenms_server.vc_inventory_callable(device_id, [], {})
        view = self._view(settings, librenms_server, server_key)
        request = make_view_request("post", {"server_key": server_key})

        libre_device, validation, selections = view.get_validated_device_with_selections(device_id, request)
        response = view.render_device_row(request, libre_device, validation, selections)

        assert libre_device["device_id"] == device_id
        assert validation is not None
        assert selections.object_type.value == "device"
        assert selections.role_id is None
        assert selections.rack_id is None
        assert response.status_code == 200
        assert b"helper-new-device" in response.content
        assert any(item["path"] == f"/api/v0/devices/{device_id}" for item in librenms_server.requests)

    def test_post_commit_refresh_fallback_renders_real_messages(self):
        from django.contrib import messages
        from netbox_librenms_plugin.views.imports.actions import DeviceImportPlanUpdateView

        request = make_view_request("post")

        response = DeviceImportPlanUpdateView().post_commit_refresh_fallback(
            request,
            "closeModal",
            deferred_messages=[(messages.INFO, "OOB attached")],
        )

        assert response.status_code == 200
        assert response["HX-Trigger"] == "closeModal"
        assert response["HX-Reswap"] == "none"
        assert b"OOB attached" in response.content
        assert b"could not be reloaded" in response.content


@pytest.mark.django_db
class TestAttachMessagesOob:
    """Exercise the OOB message helper with Django's real message storage and template."""

    def test_returns_none_when_response_is_none(self):
        from netbox_librenms_plugin.views.imports.actions import _attach_messages_oob

        assert _attach_messages_oob(None, make_view_request("get")) is None

    def test_appends_the_real_messages_fragment(self):
        from django.contrib import messages
        from django.http import HttpResponse

        from netbox_librenms_plugin.views.imports.actions import _attach_messages_oob

        request = make_view_request("get")
        messages.info(request, "A queued action message")
        response = HttpResponse(b"<tr>row html</tr>")

        result = _attach_messages_oob(response, request)

        assert result.content.startswith(b"<tr>row html</tr>")
        assert b'<div id="django-messages"' in result.content
        assert b"A queued action message" in result.content

    def test_no_messages_leave_the_response_unchanged(self):
        from django.http import HttpResponse

        from netbox_librenms_plugin.views.imports.actions import _attach_messages_oob

        request = make_view_request("get")
        response = HttpResponse(b"<tr>row html</tr>")
        original = response.content

        result = _attach_messages_oob(response, request)

        assert result.content == original


@pytest.mark.django_db
class TestDeviceValidationDetailsView:
    """Exercise validation details through real server binding, validation, and rendering."""

    @pytest.fixture(autouse=True)
    def _configure_librenms_servers(self, settings, monkeypatch):
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
        with run_librenms_server() as primary, run_librenms_server() as secondary:
            configure_test_servers(
                settings,
                {
                    "default": {
                        "librenms_url": primary.url,
                        "api_token": "test-token",
                        "verify_ssl": False,
                    },
                    "secondary": {
                        "librenms_url": secondary.url,
                        "api_token": "test-token",
                        "verify_ssl": False,
                    },
                },
            )
            self.primary_server = primary
            self.secondary_server = secondary
            yield

    @staticmethod
    def _get(server_key, device_id=1):
        from netbox_librenms_plugin.views.imports.actions import DeviceValidationDetailsView

        request = make_view_request(
            "get",
            {"server_key": server_key},
            user=make_superuser(),
            HTTP_HX_REQUEST="true",
        )
        view = DeviceValidationDetailsView()
        response = get_view(view, request, device_id=device_id)
        return view, response

    def test_get_device_not_found_returns_200_html_fragment(self):
        _view, response = self._get("default")

        assert response.status_code == 200
        assert "Device not found in LibreNMS." in response.content.decode()
        assert [request["path"] for request in self.primary_server.requests] == ["/api/v0/devices/1"]

    def test_get_with_existing_device_renders_sync_info(self):
        existing = make_device(
            "validation-details-existing",
            serial="SN001",
            librenms_cf={"default": {"id": 1}},
        )
        self.primary_server.device_info_response(
            device_id=1,
            hostname=existing.name,
            hardware=existing.device_type.model,
            os="ios",
            serial=existing.serial,
            ip="198.18.0.1",
        )
        self.primary_server.vc_inventory_callable(1, [], {})

        _view, response = self._get("default")

        assert response.status_code == 200
        assert existing.name.encode() in response.content
        assert response.content.count(existing.serial.encode()) >= 2
        assert b"mdi-check-circle" in response.content

    @pytest.mark.parametrize("status", [404, 503], ids=["absent", "unavailable"])
    def test_a_cold_cache_tells_an_unavailable_librenms_from_an_absent_device(self, status):
        """The dialog says "not found" only for a 404; a 503 is reported as unavailable."""
        self.primary_server.register("/api/v0/devices/1", {"status": "error"}, status=status)

        _view, response = self._get("default")

        content = response.content.decode()
        assert response.status_code == 200
        assert ("not found in LibreNMS" in content) is (status == 404)
        assert ("Try again" in content) is (status == 503)

    def test_a_cached_row_of_another_device_is_not_shown(self):
        """The import cache of device 1 holds the row of device 2, so the dialog reads device 1 live."""
        from django.core.cache import cache

        from netbox_librenms_plugin.import_utils.cache import device_row, fetch_time, get_import_device_cache_key

        cache.set(
            get_import_device_cache_key(1, "default"),
            device_row(
                {"device_id": 2, "hostname": "details-cached-other-row", "sysName": "details-cached-other-row"},
                fetch_time(),
            ),
        )
        self.primary_server.device_info_response(
            device_id=1, hostname="details-live-row", hardware="Test chassis", os="ios", serial="", ip=""
        )
        self.primary_server.vc_inventory_callable(1, [], {})

        _view, response = self._get("default")

        content = response.content.decode()
        assert "details-live-row" in content
        assert "details-cached-other-row" not in content

    def test_a_rejected_cache_entry_with_an_unavailable_librenms_reports_unavailable(self):
        """The import cache of device 1 holds the row of device 2, and LibreNMS answers 503 for device 1."""
        from django.core.cache import cache

        from netbox_librenms_plugin.import_utils.cache import get_import_device_cache_key

        cache.set(get_import_device_cache_key(1, "default"), {"device_id": 2, "hostname": "details-stale-other"})
        self.primary_server.register("/api/v0/devices/1", {"status": "error", "message": "busy"}, status=503)

        _view, response = self._get("default")

        content = response.content.decode()
        assert response.status_code == 200
        assert "HTTP 503" in content
        assert "not found in LibreNMS" not in content

    @pytest.mark.parametrize(
        ("serial", "ambiguous"),
        [("DETAILS-SHARED", True), ("DETAILS-UNMATCHED", False), ("", False)],
        ids=["ambiguous", "no-match", "absent"],
    )
    def test_an_ambiguous_serial_prevents_ip_matching(self, client, serial, ambiguous):
        from netbox_librenms_plugin.tests.conftest import ip_on

        make_device("details-serial-exact", serial="DETAILS-SHARED")
        make_device("details-serial-padded", serial="  DETAILS-SHARED  ")
        host = make_device("details-ip-owner")
        host.oob_ip = ip_on(host, "198.18.31.2/32", "mgmt0")
        host.save(update_fields=["oob_ip"])
        self.primary_server.device_info_response(
            device_id=1, hostname="details-controller", hardware="iDRAC9", os="idrac", serial=serial, ip="198.18.31.2"
        )
        self.primary_server.vc_inventory_callable(1, [], {})
        client.force_login(make_superuser())

        response = client.get(
            url_for("plugins:netbox_librenms_plugin:device_validation_details", kwargs={"device_id": 1}),
            {"server_key": "default"},
            headers={"HX-Request": "true"},
        )

        assert response.status_code == 200
        validation = response.context["validation"]
        assert validation["serial_duplicate"] is ambiguous
        if ambiguous:
            assert validation["existing_device"] is None
            assert validation["existing_match_type"] is None
            assert validation["oob_candidate"] is None
            assert validation["can_import"] is False
            assert validation["is_ready"] is False
            assert len(validation["issues"]) == 1
        else:
            assert validation["existing_device"] == host
            assert validation["existing_match_type"] == "primary_ip"
            assert validation["oob_candidate"]["device"] == host

    def test_a_controller_row_offers_no_platform_control(self):
        """Create Platform refuses the row of an OOB controller, so the dialog and the window do not offer it."""
        host = make_device("details-controller-platform-host")
        self.primary_server.device_info_response(
            device_id=1, hostname=host.name, hardware="iDRAC9", os="idrac", serial="", ip="198.18.31.8"
        )
        self.primary_server.vc_inventory_callable(1, [], {})

        _view, response = self._get("default")

        content = response.content.decode()
        assert url_for("plugins:netbox_librenms_plugin:device_add_as_oob", kwargs={"device_id": 1}) in content
        window = url_for("plugins:netbox_librenms_plugin:create_platform_from_import", kwargs={"device_id": 1})
        assert window not in content

    @pytest.mark.parametrize("match", ["address", "name"])
    def test_the_hardware_of_a_controller_row_is_not_compared_with_the_host_type(self, match):
        """The controller's hardware matches another DeviceType, which says nothing about the match or the host."""
        from dcim.models import DeviceType

        host = make_device("validation-details-oob-type-host", serial="HOST-SN-OOB-TYPE")
        if match == "address":
            host.oob_ip = make_ip("198.18.37.1/32")
            host.save()
        DeviceType.objects.create(
            manufacturer=host.device_type.manufacturer,
            model="iDRAC9 controller",
            slug="idrac9-controller",
            part_number="IDRAC9-CTRL",
        )
        self.primary_server.device_info_response(
            device_id=1,
            hostname=f"{host.name}-idrac" if match == "address" else host.name,
            hardware="IDRAC9-CTRL",
            os="idrac",
            serial="-",
            ip="198.18.37.1",
        )
        self.primary_server.vc_inventory_callable(1, [], {})

        _view, response = self._get("default")

        content = response.content.decode()
        assert response.status_code == 200
        assert "Device type mismatch" not in content
        assert url_for("plugins:netbox_librenms_plugin:add_device_type_mapping", kwargs={"device_id": 1}) not in content

    @pytest.mark.parametrize("chassis", [True, False])
    def test_a_serial_match_whose_link_owner_is_linked_elsewhere_gets_the_oob_offer(self, chassis):
        """The serial names member B, which holds no link; the chassis owner holds host ID 7321, the row is ID 1."""
        from netbox_librenms_plugin.import_utils.device_operations import validate_device_for_import
        from netbox_librenms_plugin.librenms_api import LibreNMSAPI
        from netbox_librenms_plugin.tests.conftest import make_virtual_chassis

        owner = make_device("details-owner-linked-a-owner")
        member = make_device("details-owner-linked-b-member", serial="DETAILS-OWNER-LINKED-SN")
        if chassis:
            make_virtual_chassis("details-owner-linked-chassis", owner, member)
        seed_mapping(owner if chassis else member, "default", own=7321)
        self.primary_server.device_info_response(
            device_id=1,
            hostname="details-owner-linked-row",
            hardware="Test chassis",
            os="ios",
            serial=member.serial,
            ip="198.18.31.9",
        )
        self.primary_server.vc_inventory_callable(1, [], {})

        _view, response = self._get("default")

        content = response.content.decode()
        api = LibreNMSAPI(server_key="default")
        validation = validate_device_for_import(api.get_device_info(1)[1], api=api, server_key="default")
        assert validation["existing_device"] == member
        assert validation["oob_candidate"]["device"] == (owner if chassis else member)
        assert url_for("plugins:netbox_librenms_plugin:device_add_as_oob", kwargs={"device_id": 1}) in content
        assert url_for("plugins:netbox_librenms_plugin:device_conflict_action", kwargs={"device_id": 1}) not in content

    def test_an_unverified_match_offers_no_write_action(self):
        """A broken serial rule stops the validation after the hostname match, so the match is not certain."""
        from netbox_librenms_plugin.models import NormalizationRule

        host = make_device("details-unverified-host", serial="UNVERIFIED-NETBOX")
        rule = NormalizationRule.objects.create(
            scope="serial", match_pattern=r"^S/N (.+)$", replacement=r"\1", manufacturer=host.device_type.manufacturer
        )
        # A legacy row: clean() refuses this replacement today.
        NormalizationRule.objects.filter(pk=rule.pk).update(replacement=r"X\1")
        self.primary_server.device_info_response(
            device_id=1, hostname=host.name, hardware="Test chassis", os="linux", serial="UNVERIFIED-LIBRENMS", ip=""
        )
        self.primary_server.vc_inventory_callable(1, [], {})

        _view, response = self._get("default")

        content = response.content.decode()
        assert host.name in content
        assert 'name="action" value="link"' not in content
        assert (
            url_for("plugins:netbox_librenms_plugin:create_platform_from_import", kwargs={"device_id": 1})
            not in content
        )

    def test_a_serial_that_cannot_be_compared_shows_the_reason_not_a_match(self):
        from dcim.models import Device, VirtualChassis
        from django.utils.html import escape

        from netbox_librenms_plugin.serial_identity import UNAVAILABLE_MASTER_LINK
        from netbox_librenms_plugin.tests.conftest import make_virtual_chassis

        existing = make_device("details-stray-member", serial="STRAY-NETBOX", librenms_cf={"default": {"id": 1}})
        chassis = make_virtual_chassis("details-stray-chassis", existing)
        master = make_device("details-stray-master")
        other = VirtualChassis.objects.create(name="details-stray-other")
        # The master link names a device of another chassis, so no member serial can be compared.
        Device.objects.filter(pk=master.pk).update(virtual_chassis=other, vc_position=1)
        VirtualChassis.objects.filter(pk=chassis.pk).update(master=master)
        self.primary_server.device_info_response(
            device_id=1,
            hostname=existing.name,
            hardware=existing.device_type.model,
            os="ios",
            serial="STRAY-LIBRENMS",
            ip="198.18.0.2",
        )
        self.primary_server.vc_inventory_callable(1, [], {})

        _view, response = self._get("default")

        assert response.status_code == 200
        content = response.content.decode()
        start = content.index('<td style="padding-left: 0.75rem;">Serial</td>')
        serial_row = content[start : content.index("</tr>", start)]
        assert "mdi-check-circle" not in serial_row
        assert "sync_serial" not in serial_row
        assert "data-serial-unavailable" in serial_row
        # The reason is visible text, not only a hover title.
        assert escape(UNAVAILABLE_MASTER_LINK) in re.sub(r"<[^>]*>", "", serial_row)

    def test_update_and_link_stays_for_a_long_serial_without_an_identity(self):
        """A value without three letters or digits in a row writes no serial, so its length refuses nothing."""
        from dcim.models import Device

        from netbox_librenms_plugin.tests.conftest import ip_on

        existing = make_device("details-ip-no-identity", serial="OLD-SERIAL-1")
        ip = ip_on(existing, "198.18.21.19/24", "management")
        Device.objects.filter(pk=existing.pk).update(primary_ip4=ip)
        self.primary_server.device_info_response(
            device_id=1,
            hostname="reported-no-identity",
            hardware=existing.device_type.model,
            os="ios",
            serial="A-" * 26,
            ip=str(ip.address.ip),
        )
        self.primary_server.vc_inventory_callable(1, [], {})

        _view, response = self._get("default")

        assert response.status_code == 200
        content = response.content.decode()
        assert "IP match" in content
        assert 'name="action" value="update"' in content
        assert "data-serial-fit-refusal" not in content

    @pytest.mark.parametrize("match", ["primary_ip", "serial"])
    @pytest.mark.parametrize("fits", [True, False])
    def test_update_and_link_is_offered_only_for_a_serial_that_fits(self, match, fits):
        """The update action writes the LibreNMS serial, and the field holds 50 characters."""
        from dcim.models import Device
        from django.utils.html import escape

        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.tests.conftest import ip_on

        length = 50 if fits else 51
        if match == "primary_ip":
            existing = make_device(f"details-ip-fit-{fits}", serial="OLD-SERIAL-1")
            serial = "N" * length
        else:
            NormalizationRule.objects.get_or_create(
                scope="serial", match_pattern=r"^S/N\s+(.+)$", manufacturer=None, defaults={"replacement": r"\1"}
            )
            existing = make_device(f"details-serial-fit-{fits}", serial="N" * (length - 4))
            serial = f"S/N {'N' * (length - 4)}"
        ip = ip_on(existing, "198.18.21.9/24", "management")
        Device.objects.filter(pk=existing.pk).update(primary_ip4=ip)
        self.primary_server.device_info_response(
            device_id=1,
            hostname=f"reported-{match}-{fits}",
            hardware=existing.device_type.model,
            os="ios",
            serial=serial,
            ip=str(ip.address.ip),
        )
        self.primary_server.vc_inventory_callable(1, [], {})

        _view, response = self._get("default")

        assert response.status_code == 200
        content = response.content.decode()
        assert ("IP match" if match == "primary_ip" else "Name differs") in content
        assert ('name="action" value="update"' in content) is fits
        reason = "The LibreNMS serial has 51 characters; the field holds at most 50."
        assert (escape(reason) in content) is (not fits)

    @pytest.mark.parametrize("retyped", [False, True])
    def test_update_and_link_checks_the_serial_fit_under_the_type_that_it_saves(self, retyped):
        """The current maker's rule keeps "AB" of a 51-character serial; the reported type keeps it whole."""
        from html import unescape

        from dcim.models import Device, DeviceType, Manufacturer

        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.serial_identity import stored_form_refusal
        from netbox_librenms_plugin.tests.conftest import ip_on

        existing = make_device(f"details-retype-fit-{retyped}", serial="OLD-SERIAL-1")
        NormalizationRule.objects.create(
            scope="serial", match_pattern=r"^(AB)C+$", replacement=r"\1", manufacturer=existing.device_type.manufacturer
        )
        reported_type = DeviceType.objects.create(
            manufacturer=Manufacturer.objects.create(name=f"Retype fit {retyped}", slug=f"retype-fit-{retyped}"),
            model=f"Retype fit {retyped}",
            slug=f"retype-fit-type-{retyped}",
            part_number=f"RETYPE-FIT-{retyped}".upper(),
        )
        ip = ip_on(existing, "198.18.21.29/24", "management")
        Device.objects.filter(pk=existing.pk).update(primary_ip4=ip)
        serial = "AB" + "C" * 49
        self.primary_server.device_info_response(
            device_id=1,
            hostname=f"reported-retype-fit-{retyped}",
            hardware=reported_type.part_number if retyped else existing.device_type.model,
            os="ios",
            serial=serial,
            ip=str(ip.address.ip),
        )
        self.primary_server.vc_inventory_callable(1, [], {})

        _view, response = self._get("default")

        content = unescape(response.content.decode())
        # Update & Link needs force on a type mismatch, and force saves the reported type first.
        assert ('name="action" value="update"' in content) is (not retyped)
        assert (stored_form_refusal(serial, Device) in content) is retyped
        # The refusal replaces the action, so no force checkbox is left without a button.
        assert 'id="force-primary-ip-1"' not in content

    @pytest.mark.parametrize("fits", [True, False])
    def test_a_serial_match_shows_the_force_checkbox_only_with_its_update_action(self, fits):
        """On a type mismatch, a serial that does not fit replaces Update & Link, so no force checkbox stays."""
        from dcim.models import DeviceType, Manufacturer

        from netbox_librenms_plugin.models import NormalizationRule

        NormalizationRule.objects.get_or_create(
            scope="serial", match_pattern=r"^S/N\s+(.+)$", manufacturer=None, defaults={"replacement": r"\1"}
        )
        length = 50 if fits else 51
        make_device(f"details-serial-force-{fits}", serial="N" * (length - 4))
        reported_type = DeviceType.objects.create(
            manufacturer=Manufacturer.objects.create(name=f"Serial force {fits}", slug=f"serial-force-{fits}"),
            model=f"Serial force {fits}",
            slug=f"serial-force-type-{fits}",
            part_number=f"SERIAL-FORCE-{fits}".upper(),
        )
        self.primary_server.device_info_response(
            device_id=1,
            hostname=f"reported-serial-force-{fits}",
            hardware=reported_type.part_number,
            os="ios",
            serial=f"S/N {'N' * (length - 4)}",
            ip="198.18.0.10",
        )
        self.primary_server.vc_inventory_callable(1, [], {})

        _view, response = self._get("default")

        content = response.content.decode()
        assert "Name differs" in content
        assert ('name="action" value="update"' in content) is fits
        assert ('id="force-host-action-1"' in content) is fits

    @pytest.mark.parametrize("match", ["primary_ip", "serial"])
    def test_a_chassis_member_link_keeps_its_force_checkbox_when_the_serial_does_not_fit(self, match):
        """Link writes no serial, so a serial of 51 characters leaves Link and its force checkbox on a type mismatch."""
        from dcim.models import Device, DeviceType, Manufacturer

        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.tests._html_helpers import open_tags
        from netbox_librenms_plugin.tests.conftest import ip_on, make_virtual_chassis
        from netbox_librenms_plugin.tests.mapping_fixtures import stored_mapping_for_test
        from netbox_librenms_plugin.views.imports.actions import DeviceConflictActionView

        if match == "serial":
            NormalizationRule.objects.get_or_create(
                scope="serial", match_pattern=r"^S/N\s+(.+)$", manufacturer=None, defaults={"replacement": r"\1"}
            )
            existing = make_device(f"details-member-force-{match}", serial="N" * 47)
            serial = f"S/N {'N' * 47}"
        else:
            existing = make_device(f"details-member-force-{match}", serial="OLD-SERIAL-1")
            serial = "N" * 51
        make_virtual_chassis(f"details-member-force-chassis-{match}", existing)
        ip = ip_on(existing, "198.18.21.39/24", "management")
        Device.objects.filter(pk=existing.pk).update(primary_ip4=ip)
        reported_type = DeviceType.objects.create(
            manufacturer=Manufacturer.objects.create(name=f"Member force {match}", slug=f"member-force-{match}"),
            model=f"Member force {match}",
            slug=f"member-force-type-{match}",
            part_number=f"MEMBER-FORCE-{match}".upper(),
        )
        self.primary_server.device_info_response(
            device_id=1,
            hostname=f"reported-member-force-{match}",
            hardware=reported_type.part_number,
            os="ios",
            serial=serial,
            ip=str(ip.address.ip),
        )
        self.primary_server.vc_inventory_callable(1, [], {})

        _view, response = self._get("default")

        (form,) = [
            form
            for form in re.findall(r"<form\b.*?</form>", response.content.decode(), re.S)
            if "force-host-action-1" in form
        ]
        controls = [tag for tag in open_tags(form, "input") + open_tags(form, "button") if "name" in tag]
        data = {tag["name"]: tag["value"] for tag in controls if tag.get("type") in {"hidden", "submit"}}
        assert data["action"] == "link"
        # The user can only post the checkbox that the form renders.
        (checkbox,) = [tag for tag in controls if tag.get("type") == "checkbox"]
        data[checkbox["name"]] = checkbox.get("value", "on")
        request = make_view_request("post", data, user=make_superuser(), HTTP_HX_REQUEST="true")
        response = post_view(DeviceConflictActionView(), request, device_id=1)

        assert response.status_code == 200
        assert stored_mapping_for_test(Device.objects.get(pk=existing.pk)) is not None

    @pytest.mark.parametrize("identity", [True, False])
    def test_update_serial_and_link_checks_the_serial_identity_under_the_type_that_it_saves(self, client, identity):
        """Under the reported maker's rule "TAG-AB" keeps only "AB", which has no identity, so the update has no serial."""
        from html import unescape

        from dcim.models import DeviceType, Manufacturer
        from django.urls import reverse

        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.views.imports.serials import FORCED_TYPE_SERIAL_NO_IDENTITY

        existing = make_device(f"details-retype-identity-{identity}", serial="OLD-SERIAL-1")
        maker = Manufacturer.objects.create(name=f"Retype identity {identity}", slug=f"retype-identity-{identity}")
        reported_type = DeviceType.objects.create(
            manufacturer=maker,
            model=f"Retype identity {identity}",
            slug=f"retype-identity-type-{identity}",
            part_number=f"RETYPE-IDENTITY-{identity}".upper(),
        )
        NormalizationRule.objects.create(
            scope="serial", match_pattern=r"^TAG-(.+)$", replacement=r"\1", manufacturer=maker
        )
        serial = "TAG-ABC" if identity else "TAG-AB"
        self.primary_server.device_info_response(
            device_id=1,
            hostname=existing.name,
            hardware=reported_type.part_number,
            os="ios",
            serial=serial,
            ip="198.18.0.9",
        )
        self.primary_server.vc_inventory_callable(1, [], {})

        _view, response = self._get("default")

        content = unescape(response.content.decode())
        assert ('name="action" value="update_serial"' in content) is identity
        assert ('id="force-host-action-1"' in content) is identity
        assert (FORCED_TYPE_SERIAL_NO_IDENTITY in content) is (not identity)
        # The forced writer agrees: it stores the serial only when the reported type gives it an identity.
        client.force_login(make_superuser())
        client.post(
            reverse("plugins:netbox_librenms_plugin:device_conflict_action", args=[1]),
            with_shown(
                client,
                1,
                {
                    "server_key": "default",
                    "action": "update_serial",
                    "existing_device_id": str(existing.pk),
                    "force": "on",
                },
            ),
            HTTP_HX_REQUEST="true",
        )
        existing.refresh_from_db()
        assert (existing.serial, existing.device_type_id == reported_type.pk) == (
            (serial, True) if identity else ("OLD-SERIAL-1", False)
        )

    def test_the_forced_type_offer_decides_both_types_under_one_rules_read(self):
        """A global rule added between two reads would refuse the forced type for a serial that both types admit."""
        from dcim.models import DeviceType, Manufacturer

        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.views.imports.actions import DeviceValidationDetailsView
        from netbox_librenms_plugin.views.imports.offers import Action, Step, import_offers

        existing = make_device("details-retype-one-rules-read", serial="OLD-SERIAL-2")
        maker = Manufacturer.objects.create(name="Retype one rules read", slug="retype-one-rules-read")
        reported_type = DeviceType.objects.create(
            manufacturer=maker, model="Retype one rules read", slug="retype-one-read", part_number="RETYPE-ONE-READ"
        )
        self.primary_server.device_info_response(
            device_id=1,
            hostname=existing.name,
            hardware=reported_type.part_number,
            os="ios",
            serial="SN-AB123",
            ip="198.18.0.11",
        )
        self.primary_server.vc_inventory_callable(1, [], {})
        request = make_view_request("get", {"server_key": "default"}, user=make_superuser())
        view = DeviceValidationDetailsView()
        view.setup(request, device_id=1)
        assert view.rebind_api_for_server("default") is not None
        row, _refusal = view.read_live_row(1)
        validation, _intent = view.validate_and_apply_selections(1, request, row)
        added = []

        def add_a_rule_after_the_first_rules_read(execute, sql, params, many, context):
            result = execute(sql, params, many, context)
            if not added and 'FROM "netbox_librenms_plugin_normalizationrule"' in sql:
                added.append(True)
                NormalizationRule.objects.create(scope="serial", match_pattern=r"^SN-(..)\d+$", replacement=r"\1")
            return result

        with connection.execute_wrapper(add_a_rule_after_the_first_rules_read):
            offer = import_offers(view, validation, row, declared=None)[Action.UPDATE_SERIAL]

        assert added
        assert (offer.step, offer.force_required, offer.plan.serial) == (Step.WRITE, True, "SN-AB123")

    @pytest.mark.parametrize(("serial", "fits"), [("N" * 50, True), ("N" * 51, False)])
    def test_update_serial_and_link_is_offered_only_for_a_serial_that_fits(self, serial, fits):
        """A hostname match with another serial offers the update, but the field holds 50 characters."""
        from django.utils.html import escape

        existing = make_device(f"details-link-fit-{fits}", serial="OLD-SERIAL-1")
        self.primary_server.device_info_response(
            device_id=1,
            hostname=existing.name,
            hardware=existing.device_type.model,
            os="ios",
            serial=serial,
            ip="198.18.0.8",
        )
        self.primary_server.vc_inventory_callable(1, [], {})

        _view, response = self._get("default")

        assert response.status_code == 200
        content = response.content.decode()
        assert "Serial differs" in content
        assert ('name="action" value="update_serial"' in content) is fits
        reason = "The LibreNMS serial has 51 characters; the field holds at most 50."
        assert (escape(reason) in content) is (not fits)

    @pytest.mark.parametrize(("stored", "fits"), [("L" * 46, True), ("L" * 47, False)])
    def test_the_stored_form_sync_is_offered_only_for_a_serial_that_fits(self, stored, fits):
        """The rule matches "S/N " and the stored serial, but the field holds 50 characters, so 51 cannot be stored."""
        from django.utils.html import escape

        from netbox_librenms_plugin.models import NormalizationRule

        NormalizationRule.objects.get_or_create(
            scope="serial", match_pattern=r"^S/N\s+(.+)$", manufacturer=None, defaults={"replacement": r"\1"}
        )
        existing = make_device(f"details-fit-{len(stored)}", serial=stored, librenms_cf={"default": {"id": 1}})
        self.primary_server.device_info_response(
            device_id=1,
            hostname=existing.name,
            hardware=existing.device_type.model,
            os="ios",
            serial=f"S/N {stored}",
            ip="198.18.0.7",
        )
        self.primary_server.vc_inventory_callable(1, [], {})

        _view, response = self._get("default")

        assert response.status_code == 200
        content = response.content.decode()
        start = content.index('<td style="padding-left: 0.75rem;">Serial</td>')
        serial_row = content[start : content.index("</tr>", start)]
        assert ('value="sync_serial"' in serial_row) is fits
        assert f"S/N {stored}" in serial_row
        reason = "The LibreNMS serial has 51 characters; the field holds at most 50."
        assert (escape(reason) in serial_row) is (not fits)

    @pytest.mark.parametrize("holder", ["unavailable", "duplicate"])
    def test_a_hostname_match_tells_a_duplicate_holder_from_an_unavailable_lookup(self, holder):
        from django.utils.html import escape

        from netbox_librenms_plugin.serial_identity import UNAVAILABLE_MASTER_LINK
        from netbox_librenms_plugin.tests.test_coverage_device_operations import _stray_chassis_member

        existing = make_device(f"details-held-{holder}", serial="HELD-NETBOX")
        if holder == "unavailable":
            _stray_chassis_member("details-held", "HELD-LIBRENMS")
        else:
            make_device("details-held-owner", serial="HELD-LIBRENMS")
        self.primary_server.device_info_response(
            device_id=1,
            hostname=existing.name,
            hardware=existing.device_type.model,
            os="ios",
            serial="HELD-LIBRENMS",
            ip="198.18.0.5",
        )
        self.primary_server.vc_inventory_callable(1, [], {})

        _view, response = self._get("default")

        assert response.status_code == 200
        content = response.content.decode()
        assert 'name="action" value="link"' not in content
        assert 'name="action" value="update_serial"' not in content
        start = content.index("data-offer-refusal", content.index("Hostname match"))
        reason = content[start : content.index("</div>", start)]
        assert (escape(UNAVAILABLE_MASTER_LINK) in reason) is (holder == "unavailable")
        assert ("is already assigned to device" in reason) is (holder == "duplicate")

    def test_a_linked_device_does_not_report_a_duplicate_when_the_lookup_is_unavailable(self):
        from django.utils.html import escape

        from netbox_librenms_plugin.serial_identity import UNAVAILABLE_MASTER_LINK
        from netbox_librenms_plugin.tests.test_coverage_device_operations import _stray_chassis_member

        existing = make_device("details-linked-held", serial="LINKED-NETBOX", librenms_cf={"default": {"id": 1}})
        _stray_chassis_member("details-linked-held", "LINKED-LIBRENMS")
        self.primary_server.device_info_response(
            device_id=1,
            hostname=existing.name,
            hardware=existing.device_type.model,
            os="ios",
            serial="LINKED-LIBRENMS",
            ip="198.18.0.6",
        )
        self.primary_server.vc_inventory_callable(1, [], {})

        _view, response = self._get("default")

        assert response.status_code == 200
        content = response.content.decode()
        start = content.index('<td style="padding-left: 0.75rem;">Serial</td>')
        serial_row = content[start : content.index("</tr>", start)]
        assert 'value="sync_serial"' not in serial_row
        assert "is already assigned to device" not in serial_row
        assert escape(UNAVAILABLE_MASTER_LINK) in serial_row

    def test_a_broken_serial_rule_of_the_device_shows_the_reason_and_keeps_the_dialog(self):
        from django.utils.html import escape

        from netbox_librenms_plugin.models import NormalizationRule, RuleConfigurationError

        existing = make_device("details-broken-rule", serial="RULE-NETBOX", librenms_cf={"default": {"id": 1}})
        rule = NormalizationRule.objects.create(
            scope="serial",
            match_pattern=r"^S/N (.+)$",
            replacement=r"\1",
            manufacturer=existing.device_type.manufacturer,
        )
        # A legacy row: clean() refuses this replacement today.
        NormalizationRule.objects.filter(pk=rule.pk).update(replacement=r"X\1")
        rule.refresh_from_db()
        self.primary_server.device_info_response(
            device_id=1,
            hostname=existing.name,
            hardware=existing.device_type.model,
            os="ios",
            serial="RULE-LIBRENMS",
            ip="198.18.0.4",
        )
        self.primary_server.vc_inventory_callable(1, [], {})

        _view, response = self._get("default")

        assert response.status_code == 200
        content = response.content.decode()
        start = content.index('<td style="padding-left: 0.75rem;">Serial</td>')
        serial_row = content[start : content.index("</tr>", start)]
        assert "mdi-check-circle" not in serial_row
        assert "sync_serial" not in serial_row
        reason = RuleConfigurationError(rule, "replacement").public_message
        assert escape(reason) in re.sub(r"<[^>]*>", "", serial_row)

    @pytest.mark.parametrize(
        "holders", ["sole", "shared", "unavailable", "broken-rule", "query-error", "changed", "moved"]
    )
    def test_the_legacy_id_conversion_offers_the_force_checkbox_unless_the_device_holds_the_serial_alone(self, holders):
        """The conversion POST needs the one holder of the serial; a second or an unreadable holder needs force."""
        from dcim.models import Manufacturer
        from django.db import OperationalError

        from netbox_librenms_plugin.import_utils.device_operations import VALIDATION_ERROR_ISSUE_PREFIX
        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.tests.test_coverage_device_operations import _stray_chassis_member

        existing = make_device("details-legacy-holder", serial="LEGACY-HOLDER-SN", librenms_cf=1)
        if holders == "shared":
            make_device("details-legacy-twin", serial="LEGACY-HOLDER-SN")
        elif holders == "unavailable":
            _stray_chassis_member("details-legacy-stray", "LEGACY-HOLDER-SN")
        elif holders == "broken-rule":
            # Another maker's rule: the device's own comparison works, the lookup over every maker raises.
            other = Manufacturer.objects.create(name="Details broken maker", slug="details-broken-maker")
            rule = NormalizationRule.objects.create(
                scope="serial", manufacturer=other, match_pattern=r"^OTHER-(.+)$", replacement=r"\1"
            )
            NormalizationRule.objects.filter(pk=rule.pk).update(replacement=r"KEY-\1")
        elif holders == "moved":
            new_holder = make_device("details-legacy-new-holder", serial="OTHER-SN")
        shared = holders != "sole"
        self.primary_server.device_info_response(
            device_id=1,
            hostname=existing.name,
            hardware=existing.device_type.model,
            os="ios",
            serial=existing.serial,
            ip="198.18.0.5",
        )
        self.primary_server.vc_inventory_callable(1, [], {})

        changed = []

        def holder_query_fails(execute, sql, params, many, context):
            # Error injection at the database: the holder lookup times out after the pairwise comparison.
            if holders == "query-error" and "BTRIM" in sql and '"dcim_device"' in sql:
                raise OperationalError("canceling statement due to statement timeout")
            # Another request changes the serial between the pairwise comparison and the holder lookup.
            if holders in ("changed", "moved") and not changed and "BTRIM" in sql and '"dcim_device"' in sql:
                changed.append(sql)
                execute(
                    'UPDATE "dcim_device" SET "serial" = %s WHERE "id" = %s', ["NEW-SN", existing.pk], False, context
                )
                # The serial moves to one other Device: the lookup finds one holder, and it is not the target.
                if holders == "moved":
                    update = 'UPDATE "dcim_device" SET "serial" = %s WHERE "id" = %s'
                    execute(update, ["LEGACY-HOLDER-SN", new_holder.pk], False, context)
            return execute(sql, params, many, context)

        with connection.execute_wrapper(holder_query_fails):
            _view, response = self._get("default")

        assert response.status_code == 200
        content = response.content.decode()
        if holders == "query-error":
            # The error stops the validation, so the match is not certain.
            assert VALIDATION_ERROR_ISSUE_PREFIX in content
            assert 'value="migrate_librenms_id"' not in content
            return
        start = content.index('value="migrate_librenms_id"')
        form = content[start : content.index("</form>", start)]
        assert ('name="force"' in form) is shared
        button = re.search(r"<button[^>]*migrate-btn[^>]*>", form).group(0)
        assert (" disabled" in button) is shared
        # One serial badge, and it names the state of the other holders.
        badge = {"sole": "confirmed", "shared": "shared", "changed": "unconfirmed", "moved": "unconfirmed"}.get(
            holders, "unavailable"
        )
        assert re.findall(r'data-serial-state="([a-z]+)"', content) == [badge]
        assert re.findall(r'data-force-reason="([a-z]+)"', form) == ([] if holders == "sole" else [badge])

    def test_a_json_boolean_serial_confirms_no_legacy_id_conversion(self):
        """The device stores "True" and LibreNMS sends `serial: true`: the text matches, but the value is no serial."""
        existing = make_device("details-legacy-boolean", serial="True", librenms_cf=1)
        self.primary_server.device_info_response(
            device_id=1,
            hostname=existing.name,
            hardware=existing.device_type.model,
            os="ios",
            serial=True,
            ip="198.18.0.6",
        )
        self.primary_server.vc_inventory_callable(1, [], {})

        _view, response = self._get("default")

        assert response.status_code == 200
        content = response.content.decode()
        start = content.index('value="migrate_librenms_id"')
        form = content[start : content.index("</form>", start)]
        assert 'name="force"' in form
        assert " disabled" in re.search(r"<button[^>]*migrate-btn[^>]*>", form).group(0)
        assert "confirmed" not in re.findall(r'data-serial-state="([a-z]+)"', content)

    def test_a_serial_without_identity_shows_no_match_and_no_sync_action(self):
        existing = make_device("details-no-identity", serial="ABC123", librenms_cf={"default": {"id": 1}})
        self.primary_server.device_info_response(
            device_id=1,
            hostname=existing.name,
            hardware=existing.device_type.model,
            os="ios",
            serial="A-7",
            ip="198.18.0.3",
        )
        self.primary_server.vc_inventory_callable(1, [], {})

        _view, response = self._get("default")

        assert response.status_code == 200
        content = response.content.decode()
        start = content.index('<td style="padding-left: 0.75rem;">Serial</td>')
        serial_row = content[start : content.index("</tr>", start)]
        assert "A-7" in serial_row
        assert "mdi-check-circle" not in serial_row
        assert "sync_serial" not in serial_row

    def test_a_chassis_member_offers_no_direct_serial_sync(self):
        from netbox_librenms_plugin.tests.conftest import make_virtual_chassis_members

        _chassis, (member, _sibling) = make_virtual_chassis_members("import-details-serial-chassis")
        member.serial = "MEMBER-OLD"
        member.save()
        seed_mapping(member, "default", own=1)
        self.primary_server.device_info_response(device_id=1, hostname=member.name, serial="SIBLING-SERIAL")
        self.primary_server.vc_inventory_callable(1, [], {})

        _view, response = self._get("default")

        assert response.status_code == 200
        assert b'value="sync_serial"' not in response.content

    @pytest.mark.parametrize(
        ("match_type", "reported"),
        [
            ("hostname", "CHASSIS-SERIAL"),
            ("hostname", "C" * 51),
            ("serial", None),
            ("serial", f"S/N {'N' * 47}"),
            ("primary_ip", "CHASSIS-SERIAL"),
            ("primary_ip", "C" * 51),
        ],
        ids=["hostname", "hostname-too-long", "serial", "serial-too-long", "primary_ip", "primary_ip-too-long"],
    )
    def test_linking_a_chassis_member_preserves_its_name_and_serial(self, match_type, reported):
        """A link writes no serial, so a LibreNMS serial that does not fit the field hides no link."""
        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.tests.conftest import make_virtual_chassis_members
        from netbox_librenms_plugin.views.imports.actions import DeviceConflictActionView

        _chassis, (member, _sibling) = make_virtual_chassis_members("import-details-chassis-link")
        member.name = "SW01"
        if match_type == "serial" and reported:
            # The seeded rule keys the 51-character "S/N " serial to the 47-character stored serial.
            NormalizationRule.objects.get_or_create(
                scope="serial", match_pattern=r"^S/N\s+(.+)$", manufacturer=None, defaults={"replacement": r"\1"}
            )
            member.serial = "N" * 47
        else:
            member.serial = "MEMBER-OLD"
        stored = member.serial
        hostname = "sw01" if match_type == "hostname" else "test-switch"
        serial = (reported or member.serial) if match_type == "serial" else reported
        ip = "198.18.0.8"
        if match_type == "primary_ip":
            member.primary_ip4 = make_ip(f"{ip}/24", assigned_object=make_interface(member, "eth0"))
        member.save()
        self.primary_server.device_info_response(device_id=1, hostname=hostname, serial=serial, ip=ip)
        self.primary_server.vc_inventory_callable(1, [], {})

        _view, response = self._get("default")

        assert response.status_code == 200
        link_forms = self._link_forms(response)
        assert [form["action"] for form in link_forms] == ["link"]

        request = make_view_request("post", link_forms[0], user=make_superuser(), HTTP_HX_REQUEST="true")
        response = post_view(DeviceConflictActionView(), request, device_id=1)

        assert response.status_code == 200
        member.refresh_from_db()
        assert stored_mapping_for_test(member) == {"default": 1}
        assert member.serial == stored
        assert member.name == "SW01"

    @pytest.mark.parametrize("match_type", ["serial", "hostname"])
    def test_a_write_peer_of_another_maker_hides_no_link_of_a_chassis_member(self, match_type):
        """The member's maker strips "X-" and "Y-"; a plain Device stores "Y-ABC123", and a link writes no serial."""
        from dcim.models import Device, DeviceType, Manufacturer

        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.tests.conftest import make_virtual_chassis_members
        from netbox_librenms_plugin.views.imports.actions import DeviceConflictActionView

        _chassis, (member, _sibling) = make_virtual_chassis_members("import-details-chassis-peer")
        # By serial the member holds the identity of "X-ABC123"; by hostname its own serial differs.
        member.serial = "ABC123" if match_type == "serial" else "MEMBER-OLD"
        member.save()
        NormalizationRule.objects.create(
            scope="serial",
            match_pattern=r"^[XY]-(.+)$",
            replacement=r"\1",
            manufacturer=member.device_type.manufacturer,
        )
        peer = make_device("import-details-chassis-peer-plain", serial="Y-ABC123")
        plain_maker = Manufacturer.objects.create(name="Chassis peer plain maker", slug="chassis-peer-plain-maker")
        Device.objects.filter(pk=peer.pk).update(
            device_type=DeviceType.objects.create(manufacturer=plain_maker, model="Peer plain", slug="peer-plain")
        )
        hostname = member.name if match_type == "hostname" else "chassis-peer-reported"
        self.primary_server.device_info_response(device_id=1, hostname=hostname, serial="X-ABC123")
        self.primary_server.vc_inventory_callable(1, [], {})

        _view, response = self._get("default")

        assert response.status_code == 200
        link_forms = self._link_forms(response)
        assert [(form["action"], form["existing_device_id"]) for form in link_forms] == [("link", str(member.pk))]

        request = make_view_request("post", link_forms[0], user=make_superuser(), HTTP_HX_REQUEST="true")
        response = post_view(DeviceConflictActionView(), request, device_id=1)

        assert response.status_code == 200
        member.refresh_from_db()
        assert stored_mapping_for_test(member) == {"default": 1}
        assert member.serial == ("ABC123" if match_type == "serial" else "MEMBER-OLD")

    @pytest.mark.parametrize(
        ("serial", "shown"), [("ABC\ud800DEF", "ABC\ufffdDEF"), (0, "0")], ids=["surrogate", "zero"]
    )
    def test_the_dialog_shows_the_text_of_the_librenms_serial(self, serial, shown):
        """UTF-8 cannot encode an unpaired surrogate from a JSON escape; a JSON 0 is the serial "0", not a gap."""
        infrastructure = make_device("details-serial-text-infrastructure")
        self.primary_server.device_info_response(
            device_id=1,
            hostname="details-serial-text",
            hardware=infrastructure.device_type.model,
            serial=serial,
            ip="198.18.0.11",
        )
        self.primary_server.vc_inventory_callable(1, [], {})

        _view, response = self._get("default")

        assert response.status_code == 200
        content = response.content.decode()
        assert "Cannot Import" in content
        start = content.index('<td style="padding-left: 0.75rem;">Serial</td>')
        serial_row = content[start : content.index("</tr>", start)]
        assert re.search(rf'<td class="text-break">\s*{re.escape(shown)}\s*</td>', serial_row)

    def test_an_unavailable_serial_comparison_quotes_a_serial_with_an_unpaired_surrogate(self):
        """The member's chassis names a master outside it, so the hostname match and its link cannot compare serials."""
        from django.utils.html import escape

        from netbox_librenms_plugin.tests.test_coverage_device_operations import _stray_chassis_member
        from netbox_librenms_plugin.views.imports.actions import DeviceConflictActionView

        member = _stray_chassis_member("details-unavailable-surrogate", "STRAY-MEMBER-SERIAL")
        self.primary_server.device_info_response(device_id=1, hostname=member.name, serial="ABC\ud800DEF")
        self.primary_server.vc_inventory_callable(1, [], {})

        _view, response = self._get("default")

        assert response.status_code == 200
        assert escape("Serial conflict: incoming serial 'ABC\ufffdDEF' cannot be matched.") in response.content.decode()

        request = make_view_request(
            "post",
            {"server_key": "default", "action": "link", "existing_device_id": str(member.pk)},
            user=make_superuser(),
            HTTP_HX_REQUEST="true",
        )
        response = post_view(DeviceConflictActionView(), request, device_id=1)

        assert response.status_code == 200
        assert escape("Serial 'ABC\ufffdDEF' cannot be matched.") in response.content.decode()
        assert stored_mapping_for_test(member) is None

    @staticmethod
    def _link_forms(response):
        """Return the submitted values of each Link, Update or Update Serial form in the dialog."""
        from netbox_librenms_plugin.tests._html_helpers import open_tags

        action_url = url_for("plugins:netbox_librenms_plugin:device_conflict_action", kwargs={"device_id": 1})
        link_forms = []
        for form in re.findall(r"<form\b.*?</form>", response.content.decode(), re.DOTALL):
            if open_tags(form, "form")[0].get("hx-post") != action_url:
                continue
            controls = open_tags(form, "input") + open_tags(form, "button")
            data = {
                tag["name"]: tag["value"]
                for tag in controls
                if tag.get("type") in {"hidden", "submit"} and "name" in tag and "disabled" not in tag
            }
            if data.get("action") in {"link", "update", "update_serial"}:
                link_forms.append(data)
        return link_forms

    def test_a_viewer_who_cannot_view_platforms_sees_no_platform_name(self):
        from dcim.models import Platform

        from netbox_librenms_plugin.models import LibreNMSSettings, PlatformMapping
        from netbox_librenms_plugin.platform_versions import HIDDEN_PLATFORM
        from netbox_librenms_plugin.views.imports.actions import DeviceValidationDetailsView

        LibreNMSSettings.objects.update_or_create(pk=1, defaults={"platform_version_tracking": True})
        os_platform = Platform.objects.create(name="Secret Junos", slug="secret-junos")
        PlatformMapping.objects.create(librenms_os="junos", netbox_platform=os_platform)
        Platform.objects.create(name="Secret Junos 21.2R1", slug="secret-junos-elsewhere")
        self.primary_server.device_info_response(
            device_id=1, hostname="details-hidden", os="junos", version="21.2R1", serial="-", ip="198.18.0.9"
        )
        self.primary_server.vc_inventory_callable(1, [], {})
        request = make_view_request(
            "get",
            {"server_key": "default"},
            user=make_view_user("details-platform-blind", []),
            HTTP_HX_REQUEST="true",
        )

        response = get_view(DeviceValidationDetailsView(), request, device_id=1)

        assert response.status_code == 200
        assert b"Secret" not in response.content
        assert HIDDEN_PLATFORM.encode() in response.content

    def test_get_rebinds_to_request_server_key(self):
        view, response = self._get("secondary")

        assert response.status_code == 200
        assert view.librenms_api.server_key == "secondary"
        assert self.primary_server.requests == []
        assert [request["path"] for request in self.secondary_server.requests] == ["/api/v0/devices/1"]

    def test_get_unresolved_server_key_fails_closed(self):
        _view, response = self._get("ghost")

        assert response.status_code == 200
        assert b"no longer configured" in response.content
        assert self.primary_server.requests == []
        assert self.secondary_server.requests == []


@pytest.mark.django_db
class TestBuildSyncInfo:
    """Tests for _build_sync_info (lines 828-886)."""

    def _get_method(self):
        from netbox_librenms_plugin.views.imports.actions import DeviceValidationDetailsView

        return DeviceValidationDetailsView._build_sync_info

    def test_serial_matches(self):
        build_sync_info = self._get_method()
        libre_device = {"serial": "SN001", "os": "-", "hardware": "-"}
        existing = make_device("sync-info-serial-match", serial="SN001")

        result = build_sync_info(libre_device, existing, None)

        assert result["serial_synced"] is True

    def test_serial_mismatch(self):
        build_sync_info = self._get_method()
        libre_device = {"serial": "SN_LIBRENMS", "os": "-", "hardware": "-"}
        existing = make_device("sync-info-serial-mismatch", serial="SN_NETBOX")

        result = build_sync_info(libre_device, existing, None)
        assert result["serial_synced"] is False

    @pytest.mark.parametrize(
        ("incoming", "synced", "same"),
        [("SN-SAME-1", True, True), ("SN-OTHER-1", False, False), ("A-7", True, False), ("-", True, False)],
    )
    def test_only_a_confirmed_match_is_the_same_serial(self, incoming, synced, same):
        existing = make_device(f"sync-info-same-{incoming}", serial="SN-SAME-1")

        result = self._get_method()({"serial": incoming, "os": "-", "hardware": "-"}, existing, None)

        assert (result["serial_synced"], result["serial_same"]) == (synced, same)

    def test_padded_incoming_serial_counts_as_synced(self):
        """A whitespace-padded LibreNMS serial equal to the stored trimmed value must not report drift."""
        build_sync_info = self._get_method()
        libre_device = {"serial": " SN001 ", "os": "-", "hardware": "-"}
        existing = make_device("sync-info-padded-incoming", serial="SN001")

        result = build_sync_info(libre_device, existing, None)

        assert result["serial_synced"] is True

    def test_padded_stored_serial_is_the_same_hardware_and_offers_the_sync(self):
        """A legacy-padded stored serial names the same hardware, but the writer stores the trimmed text."""
        build_sync_info = self._get_method()
        existing = make_device("sync-info-padded-serial", serial=" SN-STORED-1 ")
        libre_device = {"serial": "SN-STORED-1", "os": "-", "hardware": "-"}

        result = build_sync_info(libre_device, existing, None)

        assert result["serial_same"] is True, "padded stored serial reported as drift"
        assert result["serial_synced"] is False

    @pytest.mark.parametrize(("incoming", "unavailable"), [("STRAY-LIBRENMS", True), ("-", False), ("", False)])
    def test_an_unavailable_context_marks_only_a_reported_serial(self, incoming, unavailable):
        from dcim.models import Device, VirtualChassis

        from netbox_librenms_plugin.serial_identity import UNAVAILABLE_MASTER_LINK
        from netbox_librenms_plugin.tests.conftest import make_virtual_chassis

        existing = make_device(f"sync-info-stray-{incoming or 'blank'}", serial="STRAY-NETBOX")
        chassis = make_virtual_chassis(f"sync-info-stray-chassis-{incoming or 'blank'}", existing)
        master = make_device(f"sync-info-stray-master-{incoming or 'blank'}")
        other = VirtualChassis.objects.create(name=f"sync-info-stray-other-{incoming or 'blank'}")
        Device.objects.filter(pk=master.pk).update(virtual_chassis=other, vc_position=1)
        VirtualChassis.objects.filter(pk=chassis.pk).update(master=master)
        existing.refresh_from_db()

        result = self._get_method()({"serial": incoming, "os": "-", "hardware": "-"}, existing, None)

        # A LibreNMS serial that is absent stays non-actionable, as for any other device.
        assert result["serial_unavailable"] == (UNAVAILABLE_MASTER_LINK if unavailable else "")
        assert result["serial_synced"] is (not unavailable)

    def test_platform_synced_when_matching(self):
        from dcim.models import Platform

        build_sync_info = self._get_method()
        platform = Platform.objects.create(name="sync-info-ios", slug="sync-info-ios")
        existing = make_device("sync-info-platform")
        existing.platform = platform
        existing.save(update_fields=["platform"])
        libre_device = {"serial": "-", "os": platform.name, "hardware": "-"}

        result = build_sync_info(libre_device, existing, None)

        assert result["platform_synced"] is True
        assert result["platform_info"]["assessment"].target == platform

    def test_device_type_synced_when_matched(self):
        build_sync_info = self._get_method()
        existing = make_device("sync-info-type-match")
        libre_device = {"serial": "-", "os": "-", "hardware": existing.device_type.model}

        result = build_sync_info(libre_device, existing, None)

        assert result["device_type_synced"] is True
        assert result["librenms_device_type"] == existing.device_type

    def test_device_type_not_synced_when_mismatch(self):
        from dcim.models import DeviceType

        build_sync_info = self._get_method()
        existing = make_device("sync-info-type-mismatch")
        librenms_type = DeviceType.objects.create(
            manufacturer=existing.device_type.manufacturer,
            model="SyncInfoOtherType",
            slug="sync-info-other-type",
        )
        libre_device = {"serial": "-", "os": "-", "hardware": librenms_type.model}

        result = build_sync_info(libre_device, existing, None)

        assert result["device_type_synced"] is False
        assert result["librenms_device_type"] == librenms_type

    def test_missing_platform_and_hardware_are_already_synced(self):
        build_sync_info = self._get_method()
        existing = make_device("sync-info-no-platform")

        result = build_sync_info(
            {"serial": "-", "os": "-", "hardware": "-"},
            existing,
            None,
        )

        assert result["platform_synced"] is True
        assert result["device_type_synced"] is True
        assert result["all_synced"] is True


@pytest.mark.django_db
class TestBuildIdServerInfo:
    """Tests for _build_id_server_info on real Device rows."""

    def _get_method(self):
        from netbox_librenms_plugin.views.imports.actions import DeviceValidationDetailsView

        return DeviceValidationDetailsView._build_id_server_info

    @staticmethod
    def _object(mapping):
        return make_device("build-id-server-info", librenms_cf=mapping)

    @staticmethod
    def _configure(settings, plugin_config):
        settings.PLUGINS_CONFIG = {"netbox_librenms_plugin": plugin_config}

    def test_legacy_int_returns_none(self):
        method = self._get_method()

        assert method(self._object(42)) is None

    def test_none_cf_returns_none(self):
        method = self._get_method()

        assert method(make_device("build-id-server-info-unmapped")) is None

    def test_dict_cf_returns_list(self, settings):
        method = self._get_method()
        self._configure(settings, {"servers": {"default": {"display_name": "Default Server"}}})

        result = method(self._object({"default": 42}))

        assert result is not None
        assert result[0]["server_key"] == "default"
        assert result[0]["device_id"] == 42

    def test_bool_value_skipped(self, settings):
        method = self._get_method()
        self._configure(settings, {"servers": {"other": {"display_name": "Other"}}})

        result = method(self._object({"default": True, "other": 99}))

        assert result is not None
        assert len(result) == 1
        assert result[0]["server_key"] == "other"

    def test_dict_entry_uses_host_id(self, settings):
        """New dict form {server_key: {"id": N, "oob": {...}}} renders the host id, not None."""
        method = self._get_method()
        self._configure(settings, {"servers": {"default": {"display_name": "Default Server"}}})

        result = method(self._object({"default": {"id": 42, "oob": {"id": 17, "type": "idrac"}}}))

        assert result is not None
        assert result[0]["device_id"] == 42

    def test_oob_only_dict_entry_surfaced_with_controller_id(self, settings):
        """An OOB-only entry is still a real link → surfaced with the OOB controller's id."""
        method = self._get_method()
        self._configure(settings, {"servers": {"default": {"display_name": "Default Server"}}})

        result = method(self._object({"default": {"oob": {"id": 17, "type": "idrac"}}}))

        # Mirrors the device-sync modal (_build_all_server_mappings): the OOB-only link is shown
        # using the OOB controller's id rather than dropped (which would risk a duplicate re-import).
        assert result == [{"server_key": "default", "display_name": "Default Server", "device_id": 17}]

    def test_default_key_fallback_display_name(self, settings):
        """'default' with no servers config uses root display_name."""
        method = self._get_method()
        self._configure(settings, {"display_name": "My LibreNMS", "servers": {}})

        result = method(self._object({"default": 55}))

        assert result is not None
        assert result[0]["display_name"] == "My LibreNMS"

    @pytest.mark.parametrize("stored_id", ["77", " 77 "])
    def test_string_device_id_converted(self, settings, stored_id):
        method = self._get_method()
        self._configure(settings, {"servers": {"default": {"display_name": "D"}}})

        result = method(self._object({"default": stored_id}))

        assert result[0]["device_id"] == 77

    def test_non_dict_servers_config_is_treated_as_empty(self, settings):
        method = self._get_method()
        self._configure(settings, {"servers": "not-a-dict"})

        result = method(self._object({"default": 42}))

        assert result == [{"server_key": "default", "display_name": "default", "device_id": 42}]

    def test_non_numeric_id_is_skipped(self, settings):
        method = self._get_method()
        self._configure(settings, {"servers": {}})

        result = method(self._object({"default": "not-a-number", "main": 42}))

        assert result == [{"server_key": "main", "display_name": "main", "device_id": 42}]


@pytest.mark.django_db
class TestImportPlanUpdateView:
    """Exercise the import-row refresh through real server rebinding."""

    @pytest.fixture
    def librenms_server(self, monkeypatch):
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
        with run_librenms_server() as server:
            yield server

    @staticmethod
    def _view():
        from netbox_librenms_plugin.views.imports.actions import DeviceImportPlanUpdateView

        return DeviceImportPlanUpdateView()

    @staticmethod
    def _configure(settings, server, server_key):
        configure_test_servers(
            settings,
            {
                server_key: {
                    "librenms_url": server.url,
                    "api_token": "test-token",
                    "verify_ssl": False,
                }
            },
        )

    def test_stale_server_key_fails_closed_without_http(self, settings, librenms_server):
        self._configure(settings, librenms_server, "row-active")
        request = make_view_request("post", {"server_key": "ghost"})

        result = post_view(self._view(), request, device_id=42)

        assert result.headers.get("HX-Reswap") == "none"
        assert b"no longer configured" in result.content
        assert librenms_server.requests == []

    def test_rebinds_before_real_missing_device_lookup(self, settings, librenms_server):
        server_key = "row-plan-update"
        self._configure(settings, librenms_server, server_key)
        view = self._view()
        request = make_view_request("post", {"server_key": server_key})

        result = post_view(view, request, device_id=42)

        assert result.status_code == 200
        assert result.headers.get("HX-Reswap") == "none"
        assert ANOTHER_DEVICE_ROW in result.content.decode()
        assert view.librenms_api.server_key == server_key
        assert [(item["method"], item["path"]) for item in librenms_server.requests] == [("GET", "/api/v0/devices/42")]


@pytest.mark.django_db
class TestDeviceConflictActionView:
    """DeviceConflictActionView.post — input guards + real-DB lookup paths."""

    @pytest.fixture(autouse=True)
    def _configure_librenms_server(self, request, settings, monkeypatch):
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
        self.server_key = f"conflict-{request.node.name}".replace("_", "-").replace("[", "-").replace("]", "")
        with run_librenms_server() as server:
            configure_test_servers(
                settings,
                {
                    self.server_key: {
                        "librenms_url": server.url,
                        "api_token": "test-token",
                        "verify_ssl": False,
                    }
                },
            )
            self.librenms_server = server
            yield

    def _make_view(self):
        from netbox_librenms_plugin.librenms_api import LibreNMSAPI
        from netbox_librenms_plugin.views.imports.actions import DeviceConflictActionView

        view = DeviceConflictActionView()
        view._librenms_api = LibreNMSAPI(server_key=self.server_key)
        return view

    def _register_device(self, device_id, hostname, *, serial=""):
        self.librenms_server.device_info_response(
            device_id=device_id,
            hostname=hostname,
            hardware="Test chassis",
            os="ios",
            serial=serial,
            ip=ROW_ADDRESS,
        )
        self.librenms_server.vc_inventory_callable(device_id, [], {})

    @pytest.mark.parametrize("htmx", [False, True], ids=["regular", "htmx"])
    def test_no_permission_returns_error(self, htmx):
        from dcim.models import Device
        from django.urls import get_script_prefix

        view = self._make_view()
        existing_device = make_device(
            "conflict-denied",
            librenms_cf={self.server_key: {"id": 10}},
        )
        self._register_device(17, existing_device.name)
        user = make_view_user(
            f"conflict-denied-{'htmx' if htmx else 'regular'}-user",
            [("change", Device)],
            plugin_write=False,
        )
        factory_kwargs = {"HTTP_HX_REQUEST": "true"} if htmx else {}
        request = make_view_request(
            "post",
            {
                "server_key": self.server_key,
                "action": "link",
                "existing_device_id": str(existing_device.pk),
            },
            user=user,
            **factory_kwargs,
        )
        device_count = Device.objects.count()

        response = post_view(view, request, device_id=17)

        if htmx:
            assert response.status_code == 200
            assert response.content == b""
            assert response["HX-Redirect"] == get_script_prefix()
        else:
            assert response.status_code == 302
            assert response["Location"] == get_script_prefix()
        assert view_message_texts(request, "error") == ["You do not have permission to perform this action."]
        assert Device.objects.count() == device_count
        reloaded = Device.objects.get(pk=existing_device.pk)
        assert stored_mapping_for_test(reloaded)[self.server_key] == {"id": 10}

    def test_missing_action_renders_htmx_error_toast(self):
        view = self._make_view()
        request = make_view_request(
            "post",
            {"server_key": self.server_key, "existing_device_id": "1"},
            user=make_view_user("conflict-missing-action-user", []),
            HTTP_HX_REQUEST="true",
        )
        result = post_view(view, request, device_id=1)
        assert result.status_code == 200
        assert result.headers.get("HX-Reswap") == "none"
        assert b"Missing action or existing_device_id" in result.content

    def test_missing_existing_device_id_renders_htmx_error_toast(self):
        view = self._make_view()
        request = make_view_request(
            "post",
            {"server_key": self.server_key, "action": "link"},
            user=make_view_user("conflict-missing-device-user", []),
            HTTP_HX_REQUEST="true",
        )
        result = post_view(view, request, device_id=1)
        assert result.status_code == 200
        assert result.headers.get("HX-Reswap") == "none"
        assert b"Missing action or existing_device_id" in result.content

    def test_existing_device_not_found_renders_htmx_error_toast(self):
        from dcim.models import Device

        # A pk that isn't in the DB → a real Device.objects.get miss, not a stubbed raise.
        view = self._make_view()
        request = make_view_request(
            "post",
            {
                "server_key": self.server_key,
                "action": "link",
                "existing_device_id": "987654321",
            },
            user=make_view_user("conflict-missing-row-user", [("change", Device)]),
            HTTP_HX_REQUEST="true",
        )
        result = post_view(view, request, device_id=1)
        assert result.status_code == 200
        assert result.headers.get("HX-Reswap") == "none"
        assert b"Existing device not found" in result.content

    def test_unknown_action_renders_htmx_error_toast(self):
        from dcim.models import Device

        view = self._make_view()
        existing_device = make_device("conflict-unknown-action")
        self._register_device(1, existing_device.name)
        request = make_view_request(
            "post",
            {
                "server_key": self.server_key,
                "action": "unknown_action",
                "existing_device_id": str(existing_device.pk),
            },
            user=make_view_user("conflict-unknown-action-user", [("change", Device)]),
            HTTP_HX_REQUEST="true",
        )
        result = post_view(view, request, device_id=1)

        assert result.status_code == 200
        assert result.headers.get("HX-Reswap") == "none"
        assert b"Unknown action: unknown_action" in result.content


@pytest.mark.django_db
class TestSaveUserPrefView:
    """Exercise the preference endpoint through URL dispatch and a real user config."""

    @staticmethod
    def _post(client, user, body):
        client.force_login(user)
        return client.post(
            url_for("plugins:netbox_librenms_plugin:save_user_pref"),
            data=body,
            content_type="application/json",
        )

    @pytest.mark.parametrize(
        "body",
        [
            b"not-json",
            b'{"key":"disallowed_key","value":true}',
            b"[1,2,3]",
            b'"hello"',
            b"42",
        ],
    )
    def test_invalid_payload_returns_400(self, client, body):
        user = make_view_user("pref-invalid-user", [])

        response = self._post(client, user, body)

        assert response.status_code == 400

    def test_valid_pref_is_persisted(self, client, django_user_model):
        user = make_view_user("pref-valid-user", [])

        response = self._post(client, user, b'{"key":"use_sysname","value":true}')

        assert response.status_code == 200
        stored_user = django_user_model.objects.get(pk=user.pk)
        assert stored_user.config.get("plugins.netbox_librenms_plugin.use_sysname") is True

    def test_import_columns_preference_is_validated_and_persisted(self, client, django_user_model):
        user = make_view_user("pref-import-columns-user", [])

        response = self._post(
            client,
            user,
            b'{"key":"import_columns","value":["hardware","hostname"]}',
        )

        assert response.status_code == 200
        stored_user = django_user_model.objects.get(pk=user.pk)
        assert stored_user.config.get("plugins.netbox_librenms_plugin.import_columns") == ["hardware", "hostname"]

    @pytest.mark.parametrize(
        "value",
        ["hostname", ["hostname", "actions"], ["hostname", "hostname"], [1], [[]]],
    )
    def test_import_columns_preference_rejects_invalid_shapes(self, client, value):
        user = make_view_user("pref-invalid-import-columns-user", [])

        response = self._post(
            client,
            user,
            json.dumps({"key": "import_columns", "value": value}),
        )

        assert response.status_code == 400


@pytest.mark.django_db
class TestDeviceVCDetailsView:
    """Render VC details through the real client, inventory detector, and template."""

    @pytest.fixture
    def librenms_server(self, monkeypatch):
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
        with run_librenms_server() as server:
            yield server

    @staticmethod
    def _view(settings, server, server_key):
        from netbox_librenms_plugin.views.imports.actions import DeviceVCDetailsView

        configure_test_servers(
            settings,
            {
                server_key: {
                    "librenms_url": server.url,
                    "api_token": "test-token",
                    "verify_ssl": False,
                }
            },
        )
        return DeviceVCDetailsView()

    def test_device_not_found_returns_200_html_fragment(self, settings, librenms_server):
        server_key = "vc-details-missing"
        view = self._view(settings, librenms_server, server_key)
        request = make_view_request("get", {"server_key": server_key})

        result = get_view(view, request, device_id=1)

        assert result.status_code == 200
        assert ANOTHER_DEVICE_ROW in result.content.decode()
        assert [(item["method"], item["path"]) for item in librenms_server.requests] == [("GET", "/api/v0/devices/1")]

    def test_stack_response_renders_real_vc_details(self, settings, librenms_server):
        server_key = "vc-details-stack"
        device_id = 42
        view = self._view(settings, librenms_server, server_key)
        librenms_server.device_info_response(
            device_id=device_id, hostname="stack-master", serial="MEMBER-1", hardware=_shared_infra()[2].model
        )
        librenms_server.vc_inventory_callable(
            device_id,
            [{"entPhysicalClass": "stack", "entPhysicalIndex": 100}],
            {
                100: [
                    {
                        "entPhysicalClass": "chassis",
                        "entPhysicalIndex": 201,
                        "entPhysicalParentRelPos": 2,
                        "entPhysicalSerialNum": "MEMBER-2",
                        "entPhysicalModelName": "Model 2",
                    },
                    {
                        "entPhysicalClass": "chassis",
                        "entPhysicalIndex": 200,
                        "entPhysicalParentRelPos": 1,
                        "entPhysicalSerialNum": "MEMBER-1",
                        "entPhysicalModelName": "Model 1",
                    },
                ]
            },
        )
        request = make_view_request("get", {"server_key": server_key})

        result = get_view(view, request, device_id=device_id)

        assert result.status_code == 200
        assert b"Virtual Chassis: stack-master" in result.content
        assert b"2-member" in result.content
        assert b"stack-master-M1" in result.content
        assert b"stack-master-M2" in result.content

    @pytest.mark.parametrize(
        ("serial", "shown"), [("ABC\ud800DEF", "ABC\ufffdDEF"), (0, "0")], ids=["surrogate", "zero"]
    )
    def test_the_dialog_shows_the_text_of_a_member_serial(self, settings, librenms_server, serial, shown):
        """UTF-8 cannot encode an unpaired surrogate from a JSON escape; a JSON 0 is the serial "0", not a gap."""
        server_key = "vc-details-serial-text"
        view = self._view(settings, librenms_server, server_key)
        librenms_server.device_info_response(
            device_id=43, hostname="stack-surrogate", serial="MEMBER-1", hardware=_shared_infra()[2].model
        )
        rows = [
            {"entPhysicalClass": "chassis", "entPhysicalIndex": 200 + position, "entPhysicalParentRelPos": position}
            for position in (1, 2)
        ]
        rows[0]["entPhysicalSerialNum"] = "MEMBER-1"
        rows[1]["entPhysicalSerialNum"] = serial
        librenms_server.vc_inventory_callable(43, [{"entPhysicalClass": "stack", "entPhysicalIndex": 100}], {100: rows})

        result = get_view(view, make_view_request("get", {"server_key": server_key}), device_id=43)

        assert result.status_code == 200
        assert f"<strong>Serial:</strong> <code>{shown}</code>" in result.content.decode()

    def test_rule_read_failure_renders_detection_failure(self, client, live_librenms):
        from django.urls import reverse

        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.tests.lock_conflict_helpers import aborting_statement

        device = make_device("vc-details-rule-failure")
        live_librenms.server.device_info_response(
            device_id=44, hostname=device.name, hardware=device.device_type.model, serial="VC-RULE-SN"
        )
        client.force_login(make_superuser("vc-details-rule-failure-user"))

        def rule_select(sql, params):
            return (
                sql.startswith("SELECT")
                and '"netbox_librenms_plugin_normalizationrule"' in sql
                and NormalizationRule.SCOPE_SERIAL in params
            )

        with aborting_statement(rule_select) as failed, aborting_statement(rule_select) as repeated:
            response = client.get(
                reverse("plugins:netbox_librenms_plugin:device_vc_details", kwargs={"device_id": 44}),
                {"server_key": "default"},
                HTTP_HX_REQUEST="true",
            )

        assert failed and not repeated
        assert response.status_code == 200
        assert response.context["vc_data"]["detection_failed"] is True

    def test_a_standalone_device_renders_with_a_broken_manufacturer_serial_rule(self, client, live_librenms):
        from django.urls import reverse

        from netbox_librenms_plugin.models import NormalizationRule

        device = make_device("vc-details-standalone")
        rule = NormalizationRule.objects.create(
            scope=NormalizationRule.SCOPE_SERIAL,
            manufacturer=device.device_type.manufacturer,
            match_pattern=r"^PREFIX:(.+)$",
            replacement=r"\1",
        )
        NormalizationRule.objects.filter(pk=rule.pk).update(match_pattern="(")
        device_id = 45
        server = live_librenms.server
        server.device_info_response(
            device_id=device_id, hostname=device.name, hardware=device.device_type.model, serial="PREFIX:STANDALONE-1"
        )
        server.vc_inventory_callable(
            device_id,
            [{"entPhysicalClass": "chassis", "entPhysicalIndex": 100}],
            {100: [{"entPhysicalClass": "module", "entPhysicalIndex": 101}]},
        )
        client.force_login(make_superuser("vc-details-standalone-user"))

        response = client.get(
            reverse("plugins:netbox_librenms_plugin:device_vc_details", kwargs={"device_id": device_id}),
            {"server_key": "default"},
            HTTP_HX_REQUEST="true",
        )

        assert response.status_code == 200
        assert response.context is not None
        vc_data = response.context["vc_data"]
        assert vc_data["is_stack"] is False
        assert vc_data["detection_failed"] is False
        assert vc_data["detection_error"] is None

    def test_zero_based_stack_renders_member_zero(self, settings, librenms_server):
        server_key = "vc-details-zero"
        device_id = 43
        view = self._view(settings, librenms_server, server_key)
        librenms_server.device_info_response(
            device_id=device_id, hostname="zero-master", serial="ZERO-0", hardware=_shared_infra()[2].model
        )
        librenms_server.vc_inventory_callable(
            device_id,
            [{"entPhysicalClass": "stack", "entPhysicalIndex": 100, "entPhysicalContainedIn": 0}],
            {
                100: [
                    {
                        "entPhysicalClass": "chassis",
                        "entPhysicalIndex": index,
                        "entPhysicalParentRelPos": position,
                        "entPhysicalSerialNum": f"ZERO-{position}",
                        "entPhysicalContainedIn": 100,
                    }
                    for index, position in ((200, 0), (201, 1))
                ]
            },
        )
        request = make_view_request("get", {"server_key": server_key})

        result = get_view(view, request, device_id=device_id)

        assert result.status_code == 200
        html = " ".join(result.content.decode().split())
        assert "Pos 0" in html
        assert "zero-master-M0" in html
        assert "zero-master-M1" in html

    def test_a_stack_without_a_master_says_the_import_creates_no_chassis(self, settings, librenms_server):
        server_key = "vc-details-no-master"
        device_id = 44
        view = self._view(settings, librenms_server, server_key)
        librenms_server.device_info_response(
            device_id=device_id, hostname="no-master", serial="ROOT", hardware=_shared_infra()[2].model
        )
        librenms_server.vc_inventory_callable(
            device_id,
            [{"entPhysicalClass": "stack", "entPhysicalIndex": 100}],
            {
                100: [
                    {"entPhysicalClass": "chassis", "entPhysicalIndex": 200, "entPhysicalParentRelPos": 1},
                    {"entPhysicalClass": "chassis", "entPhysicalIndex": 201, "entPhysicalParentRelPos": 2},
                ]
            },
        )
        request = make_view_request("get", {"server_key": server_key})

        result = get_view(view, request, device_id=device_id)

        html = " ".join(result.content.decode().split())
        assert "the stack master could not be identified" in html
        assert "without a virtual chassis" in html

    def test_the_chassis_matched_device_types_serial_rule_names_the_master(self, settings, librenms_server):
        """Unmatched hardware falls back to the chassis model, exactly as the import resolves the DeviceType."""
        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.tests.conftest import make_device

        server_key = "vc-details-chassis-rule"
        device_id = 46
        device_type = make_device("vc-details-chassis-type").device_type
        NormalizationRule.objects.create(
            scope="serial", manufacturer=device_type.manufacturer, match_pattern=r"^PREFIX:(.+)$", replacement=r"\1"
        )
        view = self._view(settings, librenms_server, server_key)
        librenms_server.device_info_response(
            device_id=device_id, hostname="chassis-master", serial="SN1", hardware="NO-SUCH-HW"
        )
        member = {"entPhysicalClass": "chassis", "entPhysicalModelName": device_type.model}
        librenms_server.vc_inventory_callable(
            device_id,
            [{"entPhysicalClass": "stack", "entPhysicalIndex": 100}],
            {
                100: [
                    {
                        **member,
                        "entPhysicalIndex": 200,
                        "entPhysicalParentRelPos": 1,
                        "entPhysicalSerialNum": "PREFIX:SN1",
                    },
                    {
                        **member,
                        "entPhysicalIndex": 201,
                        "entPhysicalParentRelPos": 2,
                        "entPhysicalSerialNum": "PREFIX:SN2",
                    },
                ]
            },
        )
        request = make_view_request("get", {"server_key": server_key})

        result = get_view(view, request, device_id=device_id)

        html = " ".join(result.content.decode().split())
        assert html.count('<span class="badge bg-success text-white">Master</span>') == 1
        assert "the stack master could not be identified" not in html

    def test_the_matched_device_types_serial_rule_names_the_master(self, settings, librenms_server):
        """The dialog previews the master with the rules of the DeviceType that import will use."""
        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.tests.conftest import make_device

        server_key = "vc-details-mfg-rule"
        device_id = 45
        device_type = make_device("vc-details-mfg-type").device_type
        NormalizationRule.objects.create(
            scope="serial", manufacturer=device_type.manufacturer, match_pattern=r"^PREFIX:(.+)$", replacement=r"\1"
        )
        view = self._view(settings, librenms_server, server_key)
        librenms_server.device_info_response(
            device_id=device_id, hostname="mfg-master", serial="SN1", hardware=device_type.model
        )
        librenms_server.vc_inventory_callable(
            device_id,
            [{"entPhysicalClass": "stack", "entPhysicalIndex": 100}],
            {
                100: [
                    {
                        "entPhysicalClass": "chassis",
                        "entPhysicalIndex": 200,
                        "entPhysicalParentRelPos": 1,
                        "entPhysicalSerialNum": "PREFIX:SN1",
                    },
                    {
                        "entPhysicalClass": "chassis",
                        "entPhysicalIndex": 201,
                        "entPhysicalParentRelPos": 2,
                        "entPhysicalSerialNum": "PREFIX:SN2",
                    },
                ]
            },
        )
        request = make_view_request("get", {"server_key": server_key})

        result = get_view(view, request, device_id=device_id)

        html = " ".join(result.content.decode().split())
        assert html.count('<span class="badge bg-success text-white">Master</span>') == 1
        assert "the stack master could not be identified" not in html


class TestBulkImportDevicesViewSyncExecution:
    """Tests for BulkImportDevicesView methods."""

    def _make_view(self):
        from netbox_librenms_plugin.views.imports.actions import BulkImportDevicesView

        view = object.__new__(BulkImportDevicesView)
        view._librenms_api = _make_api()
        return view

    def test_should_use_background_job_superuser_with_flag(self):
        """should_use_background_job_for_import returns True for superuser with flag."""
        view = self._make_view()
        request = _make_request(post={"use_background_job": "on"})
        request.user.is_superuser = True

        result = view.should_use_background_job_for_import(request)
        assert result is True

    def test_should_use_background_job_non_superuser(self):
        """Non-superuser always gets False."""
        view = self._make_view()
        request = _make_request(post={"use_background_job": "on"})
        request.user.is_superuser = False

        result = view.should_use_background_job_for_import(request)
        assert result is False

    def test_should_use_background_job_superuser_without_flag(self):
        """Superuser without flag gets False."""
        view = self._make_view()
        request = _make_request(post={})
        request.user.is_superuser = True

        result = view.should_use_background_job_for_import(request)
        assert result is False


@pytest.mark.django_db
class TestBulkImportDevicesViewErrorPaths:
    """Tests for BulkImportDevicesView.post() early-exit paths."""

    @staticmethod
    def _make_view(settings, server, server_key):
        from netbox_librenms_plugin.views.imports.actions import BulkImportDevicesView

        configure_test_servers(
            settings,
            {
                server_key: {
                    "librenms_url": server.url,
                    "api_token": "test-token",
                    "verify_ssl": False,
                }
            },
        )
        return BulkImportDevicesView()

    @pytest.fixture
    def librenms_server(self, monkeypatch):
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
        with run_librenms_server() as server:
            yield server

    def test_post_no_devices_selected_htmx_returns_400(self, settings, librenms_server):
        """Empty device_ids on the HTMX path returns a raw 400 (surfaced as a toast client-side)."""
        server_key = "bulk-errors-empty-htmx"
        view = self._make_view(settings, librenms_server, server_key)
        request = make_view_request(
            "post",
            {"server_key": server_key},
            user=make_view_user("bulk-errors-empty-htmx-user", []),
            HTTP_HX_REQUEST="true",
        )

        response = post_view(view, request)

        assert response.status_code == 400
        assert response.content == b"No devices selected"
        assert view_message_texts(request, "error") == []

    def test_post_no_devices_selected_full_page_redirects_with_message(self, settings, librenms_server):
        """Empty device_ids on a non-HTMX POST queues an error message and redirects to the import page, rather than serving a bare 400 body as a full page."""
        server_key = "bulk-errors-empty-page"
        view = self._make_view(settings, librenms_server, server_key)
        request = make_view_request(
            "post",
            {"server_key": server_key},
            user=make_view_user("bulk-errors-empty-page-user", []),
        )  # no HX-Request header

        result = post_view(view, request)

        assert result.status_code == 302
        assert (
            result["Location"] == f"{url_for('plugins:netbox_librenms_plugin:librenms_import')}?server_key={server_key}"
        )
        assert view_message_texts(request, "error") == ["No devices selected for import"]

    def test_post_invalid_device_id_htmx_returns_400(self, settings, librenms_server):
        """A non-int device_id on the HTMX path returns a raw 400."""
        server_key = "bulk-errors-invalid-htmx"
        view = self._make_view(settings, librenms_server, server_key)
        request = make_view_request(
            "post",
            {"server_key": server_key, "select": ["not-an-int"]},
            user=make_view_user("bulk-errors-invalid-htmx-user", []),
            HTTP_HX_REQUEST="true",
        )

        response = post_view(view, request)

        assert response.status_code == 400
        assert response.content == b"Invalid device identifier"
        assert view_message_texts(request, "error") == []

    def test_post_invalid_device_id_full_page_redirects_with_message(self, settings, librenms_server):
        """A non-int device_id on a non-HTMX POST queues an error and redirects to the import page."""
        server_key = "bulk-errors-invalid-page"
        view = self._make_view(settings, librenms_server, server_key)
        request = make_view_request(
            "post",
            {"server_key": server_key, "select": ["not-an-int"]},
            user=make_view_user("bulk-errors-invalid-page-user", []),
        )  # no HX-Request header

        response = post_view(view, request)

        assert response.status_code == 302
        assert (
            response["Location"]
            == f"{url_for('plugins:netbox_librenms_plugin:librenms_import')}?server_key={server_key}"
        )
        assert view_message_texts(request, "error") == ["Invalid device identifier supplied"]

    def test_invalid_import_detail_is_not_returned(self, settings, librenms_server):
        """A rejected import plan must not expose its internal reason in the HTMX response."""
        server_key = "bulk-errors-private-intent"
        view = self._make_view(settings, librenms_server, server_key)
        request = make_view_request(
            "post",
            {"server_key": server_key, "select": ["1"], "object_type_1": "unsupported-object-type"},
            user=make_view_user("bulk-errors-private-intent-user", []),
            HTTP_HX_REQUEST="true",
        )

        response = post_view(view, request)

        assert response.status_code == 400
        assert response.content == b"Invalid import selection"
        assert b"Invalid selection for object_type_1" not in response.content


@pytest.mark.django_db
class TestApplyImportIntentToValidation:
    """Apply selected real NetBox rows and recalculate the validation state."""

    def test_vm_with_cluster_and_role(self):
        from netbox_librenms_plugin.import_plan import ImportObjectType, ImportRowIntent, VMPlacementMethod
        from netbox_librenms_plugin.import_validation_helpers import ROLE_SELECTION_ISSUE
        from netbox_librenms_plugin.views.imports.actions import _apply_import_intent_to_validation

        cluster = make_cluster("selection-cluster")
        role = make_device("selection-vm-role-source").role
        validation = {
            "cluster": {"found": False, "cluster": None},
            "vm_placement": {"method": "site", "found": False, "host_device": None},
            "device_role": {"found": False, "role": None},
            "issues": ["VM placement requires a selected cluster", ROLE_SELECTION_ISSUE],
        }
        intent = ImportRowIntent(
            source_device_id=1,
            object_type=ImportObjectType.VIRTUAL_MACHINE,
            role_id=role.pk,
            vm_placement_method=VMPlacementMethod.CLUSTER,
            cluster_id=cluster.pk,
        )

        _apply_import_intent_to_validation(validation, intent, is_vm=True, user=make_superuser())

        assert validation["cluster"] == {"found": True, "cluster": cluster}
        assert validation["device_role"] == {"found": True, "role": role}
        assert validation["issues"] == []
        assert validation["can_import"] is True
        assert validation["is_ready"] is True

    @pytest.mark.parametrize("placement_found", [True, False], ids=["site-found", "cluster-missing"])
    def test_vm_placement_keeps_an_issue_that_quotes_the_placement_text(self, placement_found):
        """Another issue can quote LibreNMS text with "VM placement"; a placement change removes only its own issue."""
        from netbox_librenms_plugin.import_plan import ImportObjectType, ImportRowIntent, VMPlacementMethod
        from netbox_librenms_plugin.import_validation_helpers import VM_PLACEMENT_ISSUE
        from netbox_librenms_plugin.views.imports.actions import _apply_import_intent_to_validation

        quoted = "Stack member 2: Cannot check VC member serial 'VM placement requires a matching site'"
        validation = {
            "site": {"found": placement_found},
            "cluster": {"found": False, "cluster": None},
            "vm_placement": {"method": "site", "found": False, "host_device": None},
            "issues": [VM_PLACEMENT_ISSUE, quoted],
        }
        method = VMPlacementMethod.SITE if placement_found else VMPlacementMethod.CLUSTER
        intent = ImportRowIntent(
            source_device_id=1, object_type=ImportObjectType.VIRTUAL_MACHINE, vm_placement_method=method
        )

        _apply_import_intent_to_validation(validation, intent, is_vm=True, user=make_superuser())

        assert VM_PLACEMENT_ISSUE not in validation["issues"]
        assert quoted in validation["issues"]

    def test_a_selected_cluster_removes_the_clustered_host_refusal(self):
        """A standalone host refused the VM; a cluster selection then places it, so that refusal goes."""
        from netbox_librenms_plugin.import_plan import ImportObjectType, ImportRowIntent, VMPlacementMethod
        from netbox_librenms_plugin.import_validation_helpers import VM_HOST_CLUSTER_ISSUE
        from netbox_librenms_plugin.views.imports.actions import _apply_import_intent_to_validation

        cluster = make_cluster("selection-cluster-after-host")
        validation = {
            "cluster": {"found": False, "cluster": None},
            "vm_placement": {"method": "host", "found": False, "host_device": None},
            "device_role": {"found": True, "role": make_device("selection-host-refusal-role").role},
            "issues": [VM_HOST_CLUSTER_ISSUE],
        }
        intent = ImportRowIntent(
            source_device_id=1,
            object_type=ImportObjectType.VIRTUAL_MACHINE,
            vm_placement_method=VMPlacementMethod.CLUSTER,
            cluster_id=cluster.pk,
        )

        _apply_import_intent_to_validation(validation, intent, is_vm=True, user=make_superuser())

        assert validation["issues"] == []
        assert validation["can_import"] is True

    def test_vm_rejects_a_cluster_outside_the_user_view_scope(self):
        """A forged cluster selection must stay unavailable during row validation."""
        from virtualization.models import Cluster

        from netbox_librenms_plugin.import_plan import ImportObjectType, ImportRowIntent, VMPlacementMethod
        from netbox_librenms_plugin.views.imports.actions import _apply_import_intent_to_validation

        visible = make_cluster("Visible row validation cluster")
        hidden = make_cluster("Hidden row validation cluster")
        user = make_view_user("cluster-scoped-row-validation-user", [])
        user = grant_view_permission(user, "view", Cluster, constraints={"pk": visible.pk})
        validation = {
            "cluster": {"found": False, "cluster": None},
            "vm_placement": {"method": "site", "found": False, "host_device": None},
            "issues": ["VM placement requires a selected cluster"],
        }
        intent = ImportRowIntent(
            source_device_id=1,
            object_type=ImportObjectType.VIRTUAL_MACHINE,
            vm_placement_method=VMPlacementMethod.CLUSTER,
            cluster_id=hidden.pk,
        )

        _apply_import_intent_to_validation(validation, intent, is_vm=True, user=user)

        assert validation["cluster"]["found"] is False
        assert validation["cluster"]["cluster"] is None
        assert hidden not in validation["cluster"].get("available_clusters", [])
        assert validation["vm_placement"] == {
            "method": "cluster",
            "found": False,
            "host_device": None,
        }
        assert validation["can_import"] is False

    def test_vm_rejects_a_role_outside_the_user_view_scope(self):
        """A forged role selection must stay unavailable during row validation."""
        from dcim.models import DeviceRole

        from netbox_librenms_plugin.import_plan import ImportObjectType, ImportRowIntent, VMPlacementMethod
        from netbox_librenms_plugin.views.imports.actions import _apply_import_intent_to_validation

        cluster = make_cluster("Hidden role row validation cluster")
        visible = DeviceRole.objects.create(name="Visible row validation role", slug="visible-row-validation-role")
        hidden = DeviceRole.objects.create(name="Hidden row validation role", slug="hidden-row-validation-role")
        user = make_view_user("role-scoped-row-validation-user", [])
        user = grant_view_permission(user, "view", DeviceRole, constraints={"pk": visible.pk})
        validation = {
            "cluster": {"found": False, "cluster": None},
            "vm_placement": {"method": "site", "found": False, "host_device": None},
            "device_role": {"found": True, "role": None},
            "issues": ["VM placement requires a selected cluster"],
        }
        intent = ImportRowIntent(
            source_device_id=1,
            object_type=ImportObjectType.VIRTUAL_MACHINE,
            role_id=hidden.pk,
            vm_placement_method=VMPlacementMethod.CLUSTER,
            cluster_id=cluster.pk,
        )

        _apply_import_intent_to_validation(validation, intent, is_vm=True, user=user)

        assert validation["device_role"] == {"found": True, "role": None}
        assert hidden.name not in str(validation)

    def test_standalone_host_placement_clears_a_stale_cluster(self, monkeypatch):
        from netbox_librenms_plugin.import_validation_helpers import apply_host_to_validation

        stale_cluster = make_cluster("selection-stale-host-cluster")
        host = make_device("selection-standalone-host")
        monkeypatch.setattr(
            "netbox_librenms_plugin.utils.netbox_allows_standalone_vm_host",
            lambda: True,
        )
        validation = {
            "cluster": {
                "found": True,
                "cluster": stale_cluster,
                "available_clusters": [stale_cluster],
            },
            "vm_placement": {"method": "cluster", "found": True, "host_device": None},
            "issues": [],
        }

        apply_host_to_validation(validation, host)

        assert validation["cluster"] == {
            "found": False,
            "cluster": None,
            "available_clusters": [stale_cluster],
        }
        assert validation["vm_placement"] == {"method": "host", "found": True, "host_device": host}

    @pytest.mark.parametrize(
        ("method", "site_found"),
        [("site", True), ("site", False), ("cluster", False), ("host", False)],
        ids=["matched-site", "missing-site", "missing-cluster", "missing-host"],
    )
    def test_non_cluster_or_missing_placement_clears_a_stale_cluster(self, method, site_found):
        from netbox_librenms_plugin.import_plan import ImportObjectType, ImportRowIntent, VMPlacementMethod
        from netbox_librenms_plugin.views.imports.actions import _apply_import_intent_to_validation

        stale_cluster = make_cluster(f"selection-stale-{method}-{site_found}")
        validation = {
            "site": {"found": site_found},
            "cluster": {
                "found": True,
                "cluster": stale_cluster,
                "available_clusters": [stale_cluster],
            },
            "vm_placement": {"method": "cluster", "found": True, "host_device": None},
            "issues": [],
        }
        intent = ImportRowIntent(
            source_device_id=1,
            object_type=ImportObjectType.VIRTUAL_MACHINE,
            vm_placement_method=VMPlacementMethod(method),
        )

        _apply_import_intent_to_validation(validation, intent, is_vm=True, user=make_superuser())

        assert validation["cluster"] == {
            "found": False,
            "cluster": None,
            "available_clusters": [stale_cluster],
        }

    def test_device_with_role_and_rack(self):
        from dcim.models import Rack

        from netbox_librenms_plugin.import_plan import ImportObjectType, ImportRowIntent
        from netbox_librenms_plugin.import_validation_helpers import ROLE_SELECTION_ISSUE
        from netbox_librenms_plugin.views.imports.actions import _apply_import_intent_to_validation

        source = make_device("selection-device-role-source")
        rack = Rack.objects.create(name="Selection Rack", site=source.site, status="active")
        validation = {
            "site": {"found": True},
            "device_type": {"found": True},
            "device_role": {"found": False, "role": None},
            "issues": [ROLE_SELECTION_ISSUE],
        }
        intent = ImportRowIntent(
            source_device_id=1,
            object_type=ImportObjectType.DEVICE,
            role_id=source.role.pk,
            rack_id=rack.pk,
        )

        _apply_import_intent_to_validation(validation, intent, is_vm=False, user=make_superuser())

        assert validation["device_role"] == {"found": True, "role": source.role}
        assert validation["rack"] == {"found": True, "rack": rack}
        assert validation["issues"] == []
        assert validation["can_import"] is True
        assert validation["is_ready"] is True

    def test_device_rejects_a_rack_outside_the_user_view_scope(self):
        """A forged rack selection must stay unavailable during row validation."""
        from dcim.models import Rack

        from netbox_librenms_plugin.import_plan import ImportObjectType, ImportRowIntent
        from netbox_librenms_plugin.views.imports.actions import _apply_import_intent_to_validation

        source = make_device("selection-hidden-rack-source")
        visible = Rack.objects.create(name="Visible row validation rack", site=source.site, status="active")
        hidden = Rack.objects.create(name="Hidden row validation rack", site=source.site, status="active")
        user = make_view_user("rack-scoped-row-validation-user", [])
        user = grant_view_permission(user, "view", Rack, constraints={"pk": visible.pk})
        validation = {
            "site": {"found": True},
            "device_type": {"found": True},
            "device_role": {"found": True, "role": source.role},
            "rack": {"found": False, "rack": None},
            "issues": [],
        }
        intent = ImportRowIntent(
            source_device_id=1,
            object_type=ImportObjectType.DEVICE,
            rack_id=hidden.pk,
        )

        _apply_import_intent_to_validation(validation, intent, is_vm=False, user=user)

        assert validation["rack"] == {"found": False, "rack": None}
        assert hidden.name not in str(validation)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("view_name", "method"),
    [
        ("DeviceValidationDetailsView", "get"),
        ("DeviceConflictActionView", "post"),
        ("AddAsOOBView", "post"),
        ("PromoteToHostView", "post"),
        ("MergeNetBoxDevicesView", "post"),
        ("AddDeviceTypeMappingView", "post"),
        ("AddPlatformMappingView", "post"),
        ("CreatePlatformFromImportView", "get"),
        ("CreatePlatformFromImportView", "post"),
    ],
)
def test_import_action_boundaries_reject_malformed_row_intent(view_name, method):
    """Every import fragment boundary must reject malformed intent before a lookup or mutation."""
    from netbox_librenms_plugin.views.imports import actions

    device_id = 8100
    request = make_view_request(
        method,
        {
            "server_key": "default",
            f"object_type_{device_id}": "not-a-netbox-object",
        },
        user=make_superuser(),
        HTTP_HX_REQUEST="true",
    )

    response = (get_view if method == "get" else post_view)(
        getattr(actions, view_name)(),
        request,
        device_id=device_id,
    )

    assert response.status_code == 200
    assert response["HX-Reswap"] == "none"
    assert f"Invalid selection for object_type_{device_id}.".encode() in response.content


def _seed_decorated_serial_rule():
    """Create the global rule that migration 0017 seeds: strip Juniper's "S/N " mark."""
    from netbox_librenms_plugin.models import NormalizationRule

    NormalizationRule.objects.get_or_create(
        scope="serial", match_pattern=r"^S/N\s+(.+)$", manufacturer=None, defaults={"replacement": r"\1"}
    )


def _serial_rule_reads(view_class, send):
    """Return the response of *send()*, its serial-rule reads in the whole request, and its validation count."""
    from unittest.mock import patch

    validate = view_class.get_validated_device_with_selections
    validations = []

    def counted(self, *args, **kwargs):
        validations.append(1)
        return validate(self, *args, **kwargs)

    with (
        patch.object(view_class, "get_validated_device_with_selections", counted),
        CaptureQueriesContext(connection) as queries,
    ):
        response = send()
    return response, len(_serial_rule_queries(query["sql"] for query in queries.captured_queries)), len(validations)


def _serial_rule_queries(statements):
    """Return each read of the rule table, except a read whose filter names one other scope and not the serial scope."""
    import re

    from netbox_librenms_plugin.models import NormalizationRule

    table = f'"{NormalizationRule._meta.db_table}"'
    serial = f"'{NormalizationRule.SCOPE_SERIAL}'"
    other_scope = re.compile(rf"{re.escape(table)}\.\"scope\" = '(?!{NormalizationRule.SCOPE_SERIAL}')")
    return [sql for sql in statements if table in sql and (serial in sql or not other_scope.search(sql))]


def _hidden_twin_scope(change, *devices):
    """Return Device grant constraints that hide a later twin from the requester in the ``hidden-duplicate`` case."""
    return {"pk__in": [device.pk for device in devices]} if change == "hidden-duplicate" else None


def _serial_match_lost(device, change, requester):
    """Return a write that, after validation, makes *device* no longer the one holder of its serial; it runs once."""
    done = []

    def lose():
        from dcim.models import Device

        if done:
            return
        done.append(change)
        if change == "hidden-duplicate":
            twin = make_device(f"{device.name}-twin", serial=f"S/N {device.serial}")
            # A recheck that searches only the requester's Devices must miss the twin.
            for action in ("view", "change"):
                assert not Device.objects.restrict(requester, action).filter(pk=twin.pk).exists()
        else:
            Device.objects.filter(pk=device.pk).update(serial="REPLACED-SERIAL-9")

    return lose


@pytest.mark.django_db
class TestDeviceConflictActionMigrateLibreNMSId:
    """DeviceConflictActionView migrate_librenms_id action through real integration seams."""

    @pytest.fixture(autouse=True)
    def _configure_librenms_server(self, request, settings, monkeypatch):
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
        self.server_key = f"migrate-{request.node.name}".replace("_", "-").replace("[", "-").replace("]", "")
        with run_librenms_server() as server:
            configure_test_servers(
                settings,
                {
                    self.server_key: {
                        "librenms_url": server.url,
                        "api_token": "test-token",
                        "verify_ssl": False,
                    }
                },
            )
            self.librenms_server = server
            yield

    def _make_view(self):
        from netbox_librenms_plugin.librenms_api import LibreNMSAPI
        from netbox_librenms_plugin.views.imports.actions import DeviceConflictActionView

        view = DeviceConflictActionView()
        view._librenms_api = LibreNMSAPI(server_key=self.server_key)
        return view

    def _register_device(self, device_id, hostname, *, serial=""):
        self.librenms_server.device_info_response(
            device_id=device_id,
            hostname=hostname,
            hardware="Test chassis",
            os="ios",
            serial=serial,
            ip=ROW_ADDRESS,
        )
        self.librenms_server.vc_inventory_callable(device_id, [], {})

    def test_rejects_a_mapping_that_is_already_json(self):
        """Reject a mapping that already uses the multi-server dictionary format."""
        from dcim.models import Device

        view = self._make_view()
        device = make_device(
            "migrate-json-device",
            serial="MIGRATE-SERIAL",
            librenms_cf={self.server_key: 42},
        )
        self._register_device(42, "migrate-json-device", serial="MIGRATE-SERIAL")
        request = make_view_request(
            "post",
            {
                "server_key": self.server_key,
                "action": "migrate_librenms_id",
                "existing_device_id": str(device.pk),
            },
            user=make_view_user("migrate-json-device-user", [("change", Device)]),
            HTTP_HX_REQUEST="true",
        )

        response = post_view(view, request, device_id=42)

        assert response.status_code == 200
        assert response.headers.get("HX-Reswap") == "none"
        assert NOT_OFFERED in response.content.decode()
        assert stored_mapping_for_test(Device.objects.get(pk=device.pk)) == {self.server_key: 42}

    def test_rejects_a_legacy_id_that_is_not_the_active_device_id(self):
        """Reject a signed legacy ID that differs from the active LibreNMS device ID."""
        from dcim.models import Device

        view = self._make_view()
        device = make_device(
            "migrate-hostname-device",
            serial="MIGRATE-SERIAL",
            librenms_cf="+99",
        )
        self._register_device(42, "migrate-hostname-device", serial="MIGRATE-SERIAL")
        request = make_view_request(
            "post",
            {
                "server_key": self.server_key,
                "action": "migrate_librenms_id",
                "existing_device_id": str(device.pk),
            },
            user=make_view_user("migrate-hostname-device-user", [("change", Device)]),
            HTTP_HX_REQUEST="true",
        )

        response = post_view(view, request, device_id=42)

        assert response.status_code == 200
        assert response.headers.get("HX-Reswap") == "none"
        assert NOT_OFFERED in response.content.decode()
        assert stored_mapping_for_test(Device.objects.get(pk=device.pk)) == "+99"

    def test_rejects_a_vm_migration_without_force_because_no_vm_confirms_a_serial(self):
        """VMs need force: only Device ID matches set serial_confirmed (import_utils/device_operations.py:802)."""
        from virtualization.models import VirtualMachine

        view = self._make_view()
        vm = make_vm("migrate-force-vm")
        seed_stored_mapping(vm, 42, save=True)
        self.librenms_server.device_info_response(
            device_id=42,
            hostname="migrate-force-vm",
            hardware="Test VM",
            os="linux",
            serial="",
            ip=ROW_ADDRESS,
        )
        self.librenms_server.vc_inventory_callable(42, [], {})
        request = make_view_request(
            "post",
            {
                "server_key": self.server_key,
                "action": "migrate_librenms_id",
                "existing_device_id": str(vm.pk),
                "existing_device_type": "virtualmachine",
                "cluster_42": str(vm.cluster_id),
            },
            user=make_view_user("migrate-force-vm-user", [("change", VirtualMachine)]),
            HTTP_HX_REQUEST="true",
        )

        response = post_view(view, request, device_id=42)

        assert response.status_code == 200
        assert response.headers.get("HX-Reswap") == "none"
        assert FORCE_REQUIRED in response.content.decode()
        assert stored_mapping_for_test(VirtualMachine.objects.get(pk=vm.pk)) == 42

    def test_migrates_a_device_and_persists_the_dict_format(self):
        """Migrate a confirmed Device mapping and render the updated import row."""
        from dcim.models import Device

        view = self._make_view()
        device = make_device("migrate-success-device", serial="MIGRATE-SERIAL", librenms_cf=42)
        self._register_device(42, "migrate-success-device", serial="MIGRATE-SERIAL")
        request = make_view_request(
            "post",
            {
                "server_key": self.server_key,
                "action": "migrate_librenms_id",
                "existing_device_id": str(device.pk),
            },
            user=make_view_user("migrate-success-device-user", [("change", Device)]),
            HTTP_HX_REQUEST="true",
        )

        with CaptureQueriesContext(connection) as queries:
            response = post_view(view, request, device_id=42)

        assert response.status_code == 200
        assert response["HX-Trigger"] == "closeModal"
        # The serial identity lock comes before the row lock.
        statements = [query["sql"] for query in queries.captured_queries]
        identity_lock = first_serial_lock(statements, Device, "MIGRATE-SERIAL")
        assert identity_lock < first_row_lock(statements, Device, device.pk)
        # A lock by another predicate counts too.
        assert identity_lock < first_table_lock(statements, Device)
        assert response.content.strip()
        assert stored_mapping_for_test(Device.objects.get(pk=device.pk)) == {self.server_key: 42}

    def test_a_replaced_serial_read_live_confirms_no_migration(self):
        """LibreNMS reports new hardware under the legacy ID after the search; the cached serial must not waive force."""
        from dcim.models import Device

        from netbox_librenms_plugin.import_utils.device_operations import fetch_device_with_cache

        view = self._make_view()
        device = make_device("migrate-replaced-serial", serial="MIGRATE-OLD-HW", librenms_cf=42)
        self._register_device(42, "migrate-replaced-serial", serial="MIGRATE-OLD-HW")
        # The import search cached the row with the serial of the old hardware.
        assert fetch_device_with_cache(42, view.librenms_api)["serial"] == "MIGRATE-OLD-HW"
        self._register_device(42, "migrate-replaced-serial", serial="MIGRATE-NEW-HW")
        request = make_view_request(
            "post",
            {"server_key": self.server_key, "action": "migrate_librenms_id", "existing_device_id": str(device.pk)},
            user=make_view_user("migrate-replaced-serial-user", [("change", Device)]),
            HTTP_HX_REQUEST="true",
        )

        response = post_view(view, request, device_id=42)

        assert response.headers.get("HX-Reswap") == "none"
        assert stored_mapping_for_test(Device.objects.get(pk=device.pk)) == 42

    def test_a_json_boolean_serial_confirms_no_device_that_stores_its_text(self):
        """LibreNMS sends `serial: true` and the device stores "True": the text matches, but the value is no serial."""
        from dcim.models import Device

        device = make_device("migrate-boolean-serial", serial="True", librenms_cf=42)
        self._register_device(42, "migrate-boolean-serial", serial=True)
        request = make_view_request(
            "post",
            {"server_key": self.server_key, "action": "migrate_librenms_id", "existing_device_id": str(device.pk)},
            user=make_view_user("migrate-boolean-serial-user", [("change", Device)]),
            HTTP_HX_REQUEST="true",
        )

        response = post_view(self._make_view(), request, device_id=42)

        assert response.headers.get("HX-Reswap") == "none"
        assert FORCE_REQUIRED in response.content.decode()
        assert stored_mapping_for_test(Device.objects.get(pk=device.pk)) == 42

    def test_migrates_a_vm_when_force_is_supplied(self):
        """Migrate a VM mapping when the request explicitly supplies force."""
        from virtualization.models import VirtualMachine

        view = self._make_view()
        vm = make_vm("migrate-forced-vm")
        seed_stored_mapping(vm, 42, save=True)
        self.librenms_server.device_info_response(
            device_id=42,
            hostname="migrate-forced-vm",
            hardware="Test VM",
            os="linux",
            serial="",
            ip=ROW_ADDRESS,
        )
        self.librenms_server.vc_inventory_callable(42, [], {})
        request = make_view_request(
            "post",
            {
                "server_key": self.server_key,
                "action": "migrate_librenms_id",
                "existing_device_id": str(vm.pk),
                "existing_device_type": "virtualmachine",
                "cluster_42": str(vm.cluster_id),
                "force": "on",
            },
            user=make_view_user("migrate-forced-vm-user", [("change", VirtualMachine)]),
            HTTP_HX_REQUEST="true",
        )

        response = post_view(view, request, device_id=42)

        assert response.status_code == 200
        assert response["HX-Trigger"] == "closeModal"
        assert stored_mapping_for_test(VirtualMachine.objects.get(pk=vm.pk)) == {self.server_key: 42}

    def test_vm_migration_rejects_a_device_claim_created_after_validation(self):
        """Reject a Device claim that appears after validation and keep the VM mapping unchanged."""
        from dcim.models import Device
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from virtualization.models import VirtualMachine

        view = self._make_view()
        device = make_device(
            "migrate-cross-model-owner",
            librenms_cf={self.server_key: 99},
        )
        vm = make_vm("migrate-cross-model-vm")
        seed_stored_mapping(vm, 42, save=True)
        self.librenms_server.device_info_response(
            device_id=42,
            hostname="migrate-cross-model-vm",
            hardware="Test VM",
            os="linux",
            serial="",
            ip=ROW_ADDRESS,
        )
        self.librenms_server.vc_inventory_callable(42, [], {})
        request = make_view_request(
            "post",
            {
                "server_key": self.server_key,
                "action": "migrate_librenms_id",
                "existing_device_id": str(vm.pk),
                "existing_device_type": "virtualmachine",
                "cluster_42": str(vm.cluster_id),
                "force": "on",
            },
            user=make_view_user("migrate-cross-model-user", [("change", VirtualMachine), ("view", Device)]),
            HTTP_HX_REQUEST="true",
        )

        with CaptureQueriesContext(connection) as queries:
            response = _post_after_step(
                view,
                request,
                42,
                lambda: seed_stored_mapping_row(device, {self.server_key: 42}),
            )

        assert response.status_code == 200
        assert response.headers.get("HX-Reswap") == "none"
        assert b"already assigned to device" in response.content
        # The device-identity claim takes its lock without a wait.
        assert any("pg_try_advisory_xact_lock" in query["sql"] for query in queries.captured_queries)
        assert stored_mapping_for_test(VirtualMachine.objects.get(pk=vm.pk)) == 42
        assert stored_mapping_for_test(Device.objects.get(pk=device.pk)) == {self.server_key: 42}

    def test_refuses_a_serial_that_a_hidden_device_holds_in_another_form(self):
        """A serial-verified migration needs the target to be the one Device that holds the serial."""
        from dcim.models import Device

        from netbox_librenms_plugin.models import NormalizationRule

        NormalizationRule.objects.get_or_create(
            scope="serial", match_pattern=r"^S/N\s+(.+)$", manufacturer=None, defaults={"replacement": r"\1"}
        )
        view = self._make_view()
        device = make_device("migrate-twin-target", serial="TWIN-MIGRATE", librenms_cf=42)
        make_device("migrate-twin-hidden", serial="S/N TWIN-MIGRATE")
        self._register_device(42, "migrate-twin-target", serial="TWIN-MIGRATE")
        request = make_view_request(
            "post",
            {
                "server_key": self.server_key,
                "action": "migrate_librenms_id",
                "existing_device_id": str(device.pk),
            },
            user=make_view_user(
                "migrate-twin-user", [("view", Device), ("change", Device)], constraints={"name": device.name}
            ),
            HTTP_HX_REQUEST="true",
        )

        response = post_view(view, request, device_id=42)

        assert response.status_code == 200
        assert response.headers.get("HX-Reswap") == "none"
        assert stored_mapping_for_test(Device.objects.get(pk=device.pk)) == 42

    def test_refuses_under_the_lock_a_hidden_holder_created_after_validation(self):
        """Validation confirms the one holder; the locked holder check refuses a twin that appears after it."""
        from html import unescape

        from dcim.models import Device

        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.views.imports.actions import MIGRATION_SERIAL_NOT_SOLE_HOLDER

        NormalizationRule.objects.get_or_create(
            scope="serial", match_pattern=r"^S/N\s+(.+)$", manufacturer=None, defaults={"replacement": r"\1"}
        )
        view = self._make_view()
        device = make_device("migrate-late-twin-target", serial="LATE-TWIN-MIGRATE", librenms_cf=42)
        self._register_device(42, "migrate-late-twin-target", serial="LATE-TWIN-MIGRATE")
        request = make_view_request(
            "post",
            {
                "server_key": self.server_key,
                "action": "migrate_librenms_id",
                "existing_device_id": str(device.pk),
            },
            user=make_view_user(
                "migrate-late-twin-user", [("view", Device), ("change", Device)], constraints={"name": device.name}
            ),
            HTTP_HX_REQUEST="true",
        )

        def add_the_hidden_twin_once():
            if not Device.objects.filter(name="migrate-late-twin-hidden").exists():
                make_device("migrate-late-twin-hidden", serial="S/N LATE-TWIN-MIGRATE")

        response = _post_at_the_first_lock(view, request, 42, add_the_hidden_twin_once)

        assert response.status_code == 200
        assert response.headers.get("HX-Reswap") == "none"
        assert MIGRATION_SERIAL_NOT_SOLE_HOLDER in unescape(response.content.decode())
        assert stored_mapping_for_test(Device.objects.get(pk=device.pk)) == 42

    def test_fails_closed_when_the_row_is_deleted_between_validation_and_the_lock(self):
        """Fail closed when the validated Device is deleted before the locked re-read."""
        from dcim.models import Device

        view = self._make_view()
        device = make_device("migrate-deleted-device", serial="MIGRATE-SERIAL", librenms_cf=42)
        device_pk = device.pk
        self._register_device(42, "migrate-deleted-device", serial="MIGRATE-SERIAL")
        request = make_view_request(
            "post",
            {
                "server_key": self.server_key,
                "action": "migrate_librenms_id",
                "existing_device_id": str(device_pk),
            },
            user=make_view_user("migrate-deleted-device-user", [("change", Device)]),
            HTTP_HX_REQUEST="true",
        )

        response = _post_after_step(
            view,
            request,
            42,
            lambda: Device.objects.filter(pk=device_pk).delete(),
        )

        assert response.status_code == 200
        assert response.headers.get("HX-Reswap") == "none"
        assert b"no longer exists" in response.content
        assert not Device.objects.filter(pk=device_pk).exists()

    def test_fails_closed_when_another_request_migrates_first(self):
        """Preserve a concurrent dictionary migration found by the locked re-read."""
        from dcim.models import Device

        view = self._make_view()
        device = make_device("migrate-concurrent-json-device", serial="MIGRATE-SERIAL", librenms_cf=42)
        self._register_device(42, "migrate-concurrent-json-device", serial="MIGRATE-SERIAL")
        request = make_view_request(
            "post",
            {
                "server_key": self.server_key,
                "action": "migrate_librenms_id",
                "existing_device_id": str(device.pk),
            },
            user=make_view_user("migrate-concurrent-json-device-user", [("change", Device)]),
            HTTP_HX_REQUEST="true",
        )

        response = _post_after_step(
            view,
            request,
            42,
            lambda: seed_stored_mapping_row(device, {self.server_key: 42}),
        )

        assert response.status_code == 200
        assert response.headers.get("HX-Reswap") == "none"
        assert REFUSALS[Reason.IDENTITY_CHANGED] in response.content.decode()
        assert stored_mapping_for_test(Device.objects.get(pk=device.pk)) == {self.server_key: 42}

    def test_fails_closed_when_the_legacy_id_changes_under_the_lock(self):
        """Preserve a concurrent legacy ID change found by the locked re-read."""
        from dcim.models import Device

        view = self._make_view()
        device = make_device("migrate-changed-id-device", serial="MIGRATE-SERIAL", librenms_cf=42)
        self._register_device(42, "migrate-changed-id-device", serial="MIGRATE-SERIAL")
        request = make_view_request(
            "post",
            {
                "server_key": self.server_key,
                "action": "migrate_librenms_id",
                "existing_device_id": str(device.pk),
            },
            user=make_view_user("migrate-changed-id-device-user", [("change", Device)]),
            HTTP_HX_REQUEST="true",
        )

        response = _post_after_step(
            view,
            request,
            42,
            lambda: seed_stored_mapping_row(device, 99),
        )

        assert response.status_code == 200
        assert response.headers.get("HX-Reswap") == "none"
        assert REFUSALS[Reason.IDENTITY_CHANGED] in response.content.decode()
        assert stored_mapping_for_test(Device.objects.get(pk=device.pk)) == 99

    def test_fails_closed_when_a_rival_claims_the_id_under_the_lock(self):
        """Preserve both mappings when a concurrent rival makes the ID ambiguous."""
        from dcim.models import Device

        view = self._make_view()
        device = make_device("migrate-ambiguity-target", serial="MIGRATE-SERIAL", librenms_cf=42)
        rival = make_device(
            "migrate-ambiguity-rival",
            serial="RIVAL-SERIAL",
            librenms_cf={self.server_key: 99},
        )
        self._register_device(42, "migrate-ambiguity-target", serial="MIGRATE-SERIAL")
        request = make_view_request(
            "post",
            {
                "server_key": self.server_key,
                "action": "migrate_librenms_id",
                "existing_device_id": str(device.pk),
            },
            user=make_view_user("migrate-ambiguity-target-user", [("change", Device)]),
            HTTP_HX_REQUEST="true",
        )

        response = _post_after_step(
            view,
            request,
            42,
            lambda: seed_stored_mapping_row(rival, {self.server_key: 42}),
        )

        assert response.status_code == 200
        assert response.headers.get("HX-Reswap") == "none"
        assert b"ambiguous" in response.content
        assert stored_mapping_for_test(Device.objects.get(pk=device.pk)) == 42
        assert stored_mapping_for_test(Device.objects.get(pk=rival.pk)) == {self.server_key: 42}


@pytest.mark.django_db
class TestDeviceConflictActionBranches:
    """DeviceConflictActionView guard and action branches through real integration seams."""

    @pytest.fixture(autouse=True)
    def _configure_librenms_server(self, request, settings, monkeypatch):
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
        self.server_key = f"branches-{request.node.name}".replace("_", "-").replace("[", "-").replace("]", "")
        with run_librenms_server() as server:
            configure_test_servers(
                settings,
                {
                    self.server_key: {
                        "librenms_url": server.url,
                        "api_token": "test-token",
                        "verify_ssl": False,
                    }
                },
            )
            self.librenms_server = server
            yield

    def _make_view(self):
        from netbox_librenms_plugin.librenms_api import LibreNMSAPI
        from netbox_librenms_plugin.views.imports.actions import DeviceConflictActionView

        view = DeviceConflictActionView()
        view._librenms_api = LibreNMSAPI(server_key=self.server_key)
        return view

    def _register_device(self, device_id, hostname, *, serial="", hardware="Branches unmatched chassis", os=""):
        self.librenms_server.device_info_response(
            device_id=device_id,
            hostname=hostname,
            hardware=hardware,
            os=os,
            serial=serial,
            ip=ROW_ADDRESS,
        )
        self.librenms_server.vc_inventory_callable(device_id, [], {})

    def _request(self, action, device, username, perms=None, **extra_post):
        from dcim.models import Device

        return make_view_request(
            "post",
            {
                "server_key": self.server_key,
                "action": action,
                "existing_device_id": str(device.pk),
                **extra_post,
            },
            user=make_view_user(username, perms if perms is not None else [("change", Device)]),
            HTTP_HX_REQUEST="true",
        )

    @staticmethod
    def _post_before_revalidation(view, request, device_id, mutation):
        """Inject one state change immediately before the post-action re-validation."""
        validate = view.get_validated_device_with_selections
        validation_calls = 0

        def mutate_before_the_second_call(*args, **kwargs):
            nonlocal validation_calls
            validation_calls += 1
            if validation_calls == 2:
                mutation()
            return validate(*args, **kwargs)

        view.get_validated_device_with_selections = mutate_before_the_second_call
        return post_view(view, request, device_id=device_id)

    @staticmethod
    def _assert_htmx_error(response, message):
        from html import unescape

        assert response.status_code == 200
        assert response.headers.get("HX-Reswap") == "none"
        assert message in unescape(response.content.decode())

    @staticmethod
    def _assert_success(response):
        assert response.status_code == 200
        assert response["HX-Trigger"] == "closeModal"
        assert response.content.strip()

    def test_rejects_a_missing_validated_conflict_target(self):
        from dcim.models import Device

        view = self._make_view()
        target = make_device("branches-missing-validation-target")
        self._register_device(42, "branches-missing-validation-source")
        request = self._request(
            "link",
            target,
            "branches-missing-validation-user",
        )

        response = post_view(view, request, device_id=42)

        self._assert_htmx_error(response, "Missing validated conflict target")
        reloaded = Device.objects.get(pk=target.pk)
        assert reloaded.name == "branches-missing-validation-target"
        assert stored_mapping_for_test(reloaded) is None

    def test_rejects_a_posted_device_that_differs_from_the_validated_target(self):
        from dcim.models import Device

        view = self._make_view()
        target = make_device("branches-mismatch-posted-target")
        validated_target = make_device("branches-mismatch-validated-target")
        self._register_device(42, validated_target.name)
        request = self._request(
            "link",
            target,
            "branches-mismatch-user",
        )

        response = post_view(view, request, device_id=42)

        self._assert_htmx_error(
            response,
            "Device ID mismatch: existing_device_id does not match validated device",
        )
        reloaded = Device.objects.get(pk=target.pk)
        assert reloaded.name == "branches-mismatch-posted-target"
        assert stored_mapping_for_test(reloaded) is None

    def test_rejects_a_validated_vm_with_the_same_pk_as_the_posted_device(self):
        from dcim.models import Device
        from virtualization.models import VirtualMachine

        view = self._make_view()
        target = make_device("branches-type-mismatch-device-target")
        assert not VirtualMachine.objects.filter(pk=target.pk).exists()
        validated_target = VirtualMachine.objects.create(
            pk=target.pk,
            name="branches-type-mismatch-vm-target",
            cluster=make_cluster("branches-type-mismatch-cluster"),
            status="active",
        )
        self._register_device(42, validated_target.name)
        # The VM is in the caller's view scope, so the disclosure gate keeps it bound and the
        # cross-model pk check below is the thing that refuses.
        request = self._request(
            "sync_name",
            target,
            "branches-type-mismatch-user",
            perms=[("change", Device), ("view", VirtualMachine)],
        )

        response = post_view(view, request, device_id=42)

        self._assert_htmx_error(
            response,
            "Device ID mismatch: existing_device_id does not match validated device",
        )
        assert Device.objects.get(pk=target.pk).name == "branches-type-mismatch-device-target"
        assert VirtualMachine.objects.get(pk=validated_target.pk).name == "branches-type-mismatch-vm-target"

    def test_requires_force_for_an_action_that_uses_a_mismatched_device_type(self):
        from dcim.models import Device, DeviceType

        view = self._make_view()
        target = make_device("branches-force-required-target")
        reported_type = DeviceType.objects.create(
            manufacturer=target.device_type.manufacturer,
            model="Branches Force Required Type",
            slug="branches-force-required-type",
            part_number="BRANCHES-FORCE-HARDWARE",
        )
        self._register_device(
            42,
            target.name,
            hardware=reported_type.part_number,
        )
        request = self._request(
            "link",
            target,
            "branches-force-required-user",
        )

        response = post_view(view, request, device_id=42)

        self._assert_htmx_error(
            response,
            FORCE_REQUIRED,
        )
        reloaded = Device.objects.get(pk=target.pk)
        assert reloaded.device_type_id != reported_type.pk
        assert stored_mapping_for_test(reloaded) is None

    def test_a_failed_read_after_a_committed_link_reports_the_link(self):
        """LibreNMS fails after the link commits; the row renders from the live read of the request, not from a new read."""
        from dcim.models import Device

        view = self._make_view()
        target = make_device("branches-refresh-fail-target")
        self._register_device(42, target.name)
        path = "/api/v0/devices/42"
        status, body = self.librenms_server.routes[path]
        reads = []

        def fail_after_the_first_read(**_request):
            reads.append(1)
            return (status, body) if len(reads) == 1 else (500, {"status": "error"})

        request = self._request("link", target, "branches-refresh-fail-user")
        open_dialog(request, 42)
        self.librenms_server.register(path, fail_after_the_first_read)

        response = post_view(view, request, device_id=42)

        self._assert_success(response)
        assert stored_mapping_for_test(Device.objects.get(pk=target.pk)) == {self.server_key: 42}
        assert len(reads) == 1

    def test_rejects_an_invalid_device_id_from_the_live_payload(self):
        from dcim.models import Device

        view = self._make_view()
        target = make_device("branches-invalid-payload-id-target")
        invalid_payload_id = "invalid-device-id"
        self.librenms_server.register(
            "/api/v0/devices/42",
            {
                "status": "ok",
                "devices": [
                    {
                        "device_id": invalid_payload_id,
                        "hostname": target.name,
                        "hardware": "Branches invalid ID chassis",
                        "os": "",
                        "serial": "",
                        "sysName": target.name,
                        "ip": "",
                        "version": "",
                        "features": "-",
                        "location": "-",
                    }
                ],
            },
        )
        # The action reads the device live and refuses an answer that does not carry the requested ID.
        self.librenms_server.vc_inventory_callable(invalid_payload_id, [], {})
        request = self._request(
            "link",
            target,
            "branches-invalid-payload-id-user",
        )

        response = post_view(view, request, device_id=42)

        self._assert_htmx_error(response, ANOTHER_DEVICE_ROW)
        reloaded = Device.objects.get(pk=target.pk)
        assert reloaded.name == "branches-invalid-payload-id-target"
        assert stored_mapping_for_test(reloaded) is None

    def test_rejects_a_legacy_id_of_another_librenms_device(self):
        """The hostname matches; the ID is legacy, so the import cannot tell which server it is from."""
        from dcim.models import Device

        view = self._make_view()
        target = make_device("branches-legacy-link-target", librenms_cf=41)
        self._register_device(42, target.name)
        request = self._request(
            "link",
            target,
            "branches-legacy-link-user",
        )

        response = post_view(view, request, device_id=42)

        self._assert_htmx_error(response, CONVERT_FIRST)
        reloaded = Device.objects.get(pk=target.pk)
        assert reloaded.name == "branches-legacy-link-target"
        assert stored_mapping_for_test(reloaded) == 41

    def test_link_sets_the_mapping_and_device_type_then_renders_the_row(self):
        from dcim.models import Device, DeviceType

        view = self._make_view()
        target = make_device("branches-link-target", serial="BRANCHES-LINK-SERIAL")
        reported_type = DeviceType.objects.create(
            manufacturer=target.device_type.manufacturer,
            model="Branches Link Type",
            slug="branches-link-type",
            part_number="BRANCHES-LINK-HARDWARE",
        )
        self._register_device(
            42,
            target.name,
            serial="BRANCHES-LINK-SERIAL",
            hardware=reported_type.part_number,
        )
        request = self._request(
            "link",
            target,
            "branches-link-user",
            force="on",
        )

        response = post_view(view, request, device_id=42)

        self._assert_success(response)
        reloaded = Device.objects.get(pk=target.pk)
        assert reloaded.name == target.name
        assert reloaded.device_type_id == reported_type.pk
        assert stored_mapping_for_test(reloaded) == {self.server_key: 42}

    def test_update_sets_the_name_mapping_and_device_type_then_renders_the_row(self):
        from dcim.models import Device, DeviceType

        view = self._make_view()
        target = make_device("branches-update-target", serial="BRANCHES-UPDATE-SERIAL")
        reported_type = DeviceType.objects.create(
            manufacturer=target.device_type.manufacturer,
            model="Branches Update Type",
            slug="branches-update-type",
            part_number="BRANCHES-UPDATE-HARDWARE",
        )
        self._register_device(
            42,
            "branches-update-source-name",
            serial=target.serial,
            hardware=reported_type.part_number,
        )
        request = self._request(
            "update",
            target,
            "branches-update-user",
            force="on",
        )

        response = post_view(view, request, device_id=42)

        self._assert_success(response)
        reloaded = Device.objects.get(pk=target.pk)
        assert reloaded.name == "branches-update-source-name"
        assert reloaded.device_type_id == reported_type.pk
        assert stored_mapping_for_test(reloaded) == {self.server_key: 42}

    @pytest.mark.parametrize("state", ["other-holder", "other-holder-other-form", "sole-holder", "serial-differs"])
    def test_a_hostname_match_is_refused_only_when_another_device_holds_the_incoming_serial(self, client, state):
        from django.urls import reverse

        _seed_decorated_serial_rule()
        stored = {"other-holder-other-form": "S/N LINK-SN-1", "serial-differs": "LINK-OLD-1"}.get(state, "LINK-SN-1")
        target = make_device(f"branches-hostname-link-{state}", serial=stored)
        if state != "sole-holder":
            make_device(f"{target.name}-other", serial="LINK-SN-1")
        self._register_device(42, target.name, serial="LINK-SN-1")
        client.force_login(make_superuser(f"{target.name}-user"))
        server = {"server_key": self.server_key}
        details = client.get(
            reverse("plugins:netbox_librenms_plugin:device_validation_details", kwargs={"device_id": 42}),
            server,
            HTTP_HX_REQUEST="true",
        )
        validation = details.context["validation"]
        assert (validation["existing_device"], validation["existing_match_type"]) == (target, "hostname")
        # Another holder of the incoming serial blocks the offer; a differing serial is blocked by it already.
        offers_link = state == "sole-holder"
        assert validation["serial_action"] == (None if offers_link else "conflict")
        assert (b'name="action" value="link"' in details.content) is offers_link
        # A withheld offer shows its reason; the form of the other action is not in the dialog.
        action = "link" if offers_link else "update_serial"

        response = client.post(
            reverse("plugins:netbox_librenms_plugin:device_conflict_action", kwargs={"device_id": 42}),
            with_shown(client, 42, {**server, "action": action, "existing_device_id": target.pk}),
            HTTP_HX_REQUEST="true",
        )

        target.refresh_from_db()
        assert target.serial == stored
        if not offers_link:
            self._assert_htmx_error(response, "Serial conflict: 'LINK-SN-1' is already assigned to device")
            assert stored_mapping_for_test(target) is None
        else:
            self._assert_success(response)
            assert stored_mapping_for_test(target) == {self.server_key: 42}

    def test_a_hostname_action_refuses_a_peer_that_holds_the_incoming_serial_under_its_own_rule(self):
        """The peer's ``ZXABC123`` keys to the incoming ``XABC123``, but not to the target's stored ``ABC123``."""
        from dcim.models import Device, DeviceType, Manufacturer

        from netbox_librenms_plugin.models import NormalizationRule

        tag = "branches-incoming-peer"
        target = make_device(tag, serial="ABC123")
        NormalizationRule.objects.create(
            scope="serial", match_pattern=r"^X(.+)$", replacement=r"\1", manufacturer=target.device_type.manufacturer
        )
        peer_maker = Manufacturer.objects.create(name=f"{tag} peer maker", slug=f"{tag}-peer-maker")
        NormalizationRule.objects.create(
            scope="serial", match_pattern=r"^Z(.+)$", replacement=r"\1", manufacturer=peer_maker
        )
        peer_type = DeviceType.objects.create(manufacturer=peer_maker, model=f"{tag} peer", slug=f"{tag}-peer")
        peer = make_device(f"{tag}-peer", serial="ZXABC123")
        Device.objects.filter(pk=peer.pk).update(device_type=peer_type)
        self._register_device(42, target.name, serial="XABC123")
        request = self._request("update_serial", target, f"{tag}-user")
        view = self._make_view()
        _libre_device, validation, _selections = view.get_validated_device_with_selections(42, request)
        assert (validation["existing_match_type"], validation["serial_action"]) == ("hostname", "conflict")

        response = post_view(view, request, device_id=42)

        self._assert_htmx_error(response, f"Serial conflict: 'XABC123' is already assigned to device '{peer.name}'")
        reloaded = Device.objects.get(pk=target.pk)
        assert (reloaded.serial, stored_mapping_for_test(reloaded)) == ("ABC123", None)

    def test_a_serial_match_action_ignores_a_row_whose_own_rules_give_it_no_identity(self, client):
        """The rejected row stores the incoming text, but its own rule gives it no identity; validation binds the match."""
        from dcim.models import Device, DeviceType, Manufacturer
        from django.urls import reverse

        from netbox_librenms_plugin.models import NormalizationRule

        tag = "branches-rejected-peer"
        rejected = make_device(f"{tag}-rejected", serial="REJECTED-PEER-1")
        vendor = Manufacturer.objects.create(name=f"{tag} vendor", slug=f"{tag}-vendor")
        vendor_type = DeviceType.objects.create(manufacturer=vendor, model=f"{tag} model", slug=f"{tag}-model")
        Device.objects.filter(pk=rejected.pk).update(device_type=vendor_type)
        NormalizationRule.objects.create(
            scope="serial", manufacturer=vendor, match_pattern=r"^REJECTED-PEER-1(X)?$", replacement=r"\1"
        )
        target = make_device(tag, serial="REJECTED-PEER-1")
        self._register_device(42, f"{tag}-source", serial="REJECTED-PEER-1")
        client.force_login(make_superuser(f"{tag}-user"))
        server = {"server_key": self.server_key}
        details = client.get(
            reverse("plugins:netbox_librenms_plugin:device_validation_details", kwargs={"device_id": 42}),
            server,
            HTTP_HX_REQUEST="true",
        )
        validation = details.context["validation"]
        assert (validation["existing_device"], validation["existing_match_type"]) == (target, "serial")

        response = client.post(
            reverse("plugins:netbox_librenms_plugin:device_conflict_action", kwargs={"device_id": 42}),
            with_shown(client, 42, {**server, "action": "update", "existing_device_id": target.pk}),
            HTTP_HX_REQUEST="true",
        )

        assert response.headers.get("HX-Trigger") == "closeModal"
        target.refresh_from_db()
        assert stored_mapping_for_test(target) == {self.server_key: 42}

    @pytest.mark.parametrize("with_peer", [True, False], ids=["peer", "no-peer"])
    def test_a_serial_match_offers_update_and_link_only_when_the_serial_write_has_no_peer(self, client, with_peer):
        """The peer's ``XABC123`` keys to the incoming ``ABC123`` only under the target's rule, so the write refuses it."""
        from dcim.models import Device, DeviceType, Manufacturer
        from django.urls import reverse

        from netbox_librenms_plugin.models import NormalizationRule

        tag = f"branches-write-peer-{'peer' if with_peer else 'none'}"
        target = make_device(tag, serial="XABC123")
        NormalizationRule.objects.create(
            scope="serial", match_pattern=r"^X(.+)$", replacement=r"\1", manufacturer=target.device_type.manufacturer
        )
        if with_peer:
            peer_maker = Manufacturer.objects.create(name=f"{tag} peer maker", slug=f"{tag}-peer-maker")
            peer_type = DeviceType.objects.create(manufacturer=peer_maker, model=f"{tag} peer", slug=f"{tag}-peer")
            peer = make_device(f"{tag}-peer", serial="XABC123")
            Device.objects.filter(pk=peer.pk).update(device_type=peer_type)
        self._register_device(42, f"{tag}-source", serial="ABC123")
        client.force_login(make_superuser(f"{tag}-user"))
        server = {"server_key": self.server_key}

        details = client.get(
            reverse("plugins:netbox_librenms_plugin:device_validation_details", kwargs={"device_id": 42}),
            server,
            HTTP_HX_REQUEST="true",
        )

        validation = details.context["validation"]
        blocked = [issue for issue in validation["issues"] if "ABC123" in issue and "duplicate serial" in issue]
        assert (b'name="action" value="update"' in details.content) is (not with_peer)
        assert bool(blocked) is with_peer
        assert bool(validation.get("serial_duplicate")) is with_peer
        if not with_peer:
            assert (validation["existing_device"], validation["serial_action"]) == (target, "hostname_differs")
            response = client.post(
                reverse("plugins:netbox_librenms_plugin:device_conflict_action", kwargs={"device_id": 42}),
                with_shown(client, 42, {**server, "action": "update", "existing_device_id": target.pk}),
                HTTP_HX_REQUEST="true",
            )
            assert response.headers.get("HX-Trigger") == "closeModal"
            target.refresh_from_db()
            assert (target.serial, stored_mapping_for_test(target)) == ("ABC123", {self.server_key: 42})

    @pytest.mark.parametrize("shape", ["write-peer", "duplicate"])
    def test_a_refused_serial_match_binds_no_vm_by_management_ip(self, client, shape):
        from dcim.models import Device, DeviceType, Manufacturer
        from django.urls import reverse
        from virtualization.models import VMInterface

        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.tests.conftest import make_ip, make_vm

        tag = f"branches-refused-serial-vm-{shape}"
        target = make_device(tag, serial="XABC123" if shape == "write-peer" else "ABC123")
        if shape == "write-peer":
            NormalizationRule.objects.create(
                scope="serial",
                match_pattern=r"^X(.+)$",
                replacement=r"\1",
                manufacturer=target.device_type.manufacturer,
            )
        peer_maker = Manufacturer.objects.create(name=f"{tag} peer maker", slug=f"{tag}-peer-maker")
        peer_type = DeviceType.objects.create(manufacturer=peer_maker, model=f"{tag} peer", slug=f"{tag}-peer")
        peer = make_device(f"{tag}-peer", serial=target.serial)
        Device.objects.filter(pk=peer.pk).update(device_type=peer_type)
        vm = make_vm(f"{tag}-vm")
        make_ip("198.18.30.5/24", assigned_object=VMInterface.objects.create(virtual_machine=vm, name="eth0"))
        self.librenms_server.device_info_response(
            device_id=42,
            hostname=f"{tag}-source",
            hardware="Branches unmatched chassis",
            os="",
            serial="ABC123",
            ip="198.18.30.5",
        )
        self.librenms_server.vc_inventory_callable(42, [], {})
        client.force_login(make_superuser(f"{tag}-user"))

        details = client.get(
            reverse("plugins:netbox_librenms_plugin:device_validation_details", kwargs={"device_id": 42}),
            {"server_key": self.server_key},
            HTTP_HX_REQUEST="true",
        )

        validation = details.context["validation"]
        assert (validation["existing_device"], validation["serial_duplicate"]) == (None, True)
        assert validation["existing_match_type"] != "primary_ip"
        assert any("ABC123" in issue and "duplicate serial" in issue for issue in validation["issues"])
        assert b'name="action" value="update"' not in details.content
        assert vm.name.encode() not in details.content

    def test_a_hostname_link_refuses_a_serial_that_a_broken_master_link_cannot_compare(self, client, caplog):
        from html import unescape

        from django.urls import reverse

        from netbox_librenms_plugin.serial_identity import UNAVAILABLE_MASTER_LINK
        from netbox_librenms_plugin.tests.test_coverage_device_operations import _stray_chassis_member

        target = _stray_chassis_member("branches-unavailable-link", "UNAVAILABLE-SN-1")
        make_device(f"{target.name}-other", serial="UNAVAILABLE-SN-1")
        self._register_device(42, target.name, serial="UNAVAILABLE-SN-1")
        client.force_login(make_superuser(f"{target.name}-user"))
        server = {"server_key": self.server_key}
        details = client.get(
            reverse("plugins:netbox_librenms_plugin:device_validation_details", kwargs={"device_id": 42}),
            server,
            HTTP_HX_REQUEST="true",
        )
        validation = details.context["validation"]
        assert (validation["existing_device"], validation["existing_match_type"]) == (target, "hostname")
        assert (validation["serial_action"], validation["serial_conflict"]["unavailable"]) == (
            "conflict",
            UNAVAILABLE_MASTER_LINK,
        )
        assert b'name="action" value="link"' not in details.content
        assert UNAVAILABLE_MASTER_LINK in unescape(details.content.decode())

        response = client.post(
            reverse("plugins:netbox_librenms_plugin:device_conflict_action", kwargs={"device_id": 42}),
            with_shown(client, 42, {**server, "action": "link", "existing_device_id": target.pk}),
            HTTP_HX_REQUEST="true",
        )

        self._assert_htmx_error(response, f"Serial 'UNAVAILABLE-SN-1' cannot be matched. {UNAVAILABLE_MASTER_LINK}")
        # The lookup found no owner, so the log names none.
        logged = [record.getMessage() for record in caplog.records if "UNAVAILABLE-SN-1" in record.getMessage()]
        assert logged
        assert not [message for message in logged if "assigned to another device" in message]
        target.refresh_from_db()
        assert stored_mapping_for_test(target) is None

    def test_a_hostname_link_without_an_incoming_serial_reads_no_serial_rule(self, client):
        from django.urls import reverse

        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.views.imports.actions import DeviceConflictActionView

        target = make_device("branches-blank-serial-link", serial="STORED-SN-1")
        rule = NormalizationRule.objects.create(
            scope="serial", match_pattern=r"^(.+)$", replacement=r"\1", manufacturer=target.device_type.manufacturer
        )
        # A QuerySet.update() skips clean(), as an upgrade from an older release can leave the rule.
        NormalizationRule.objects.filter(pk=rule.pk).update(replacement=r"X\1")
        self._register_device(42, target.name, serial="")
        client.force_login(make_superuser(f"{target.name}-user"))
        server = {"server_key": self.server_key}
        details = client.get(
            reverse("plugins:netbox_librenms_plugin:device_validation_details", kwargs={"device_id": 42}),
            server,
            HTTP_HX_REQUEST="true",
        )
        assert details.context["validation"]["existing_device"] == target
        assert b'name="action" value="link"' in details.content

        def link(existing):
            data = {**server, "action": "link", "existing_device_id": existing.pk}
            return lambda: client.post(
                reverse("plugins:netbox_librenms_plugin:device_conflict_action", kwargs={"device_id": 42}),
                data | shown,
                HTTP_HX_REQUEST="true",
            )

        # The dialog opens before the counted requests.
        shown = with_shown(client, 42, server)
        # The control stops right after one validation, so its reads are the reads of validation alone.
        control, validation_reads, once = _serial_rule_reads(
            DeviceConflictActionView, link(make_device(f"{target.name}-decoy"))
        )
        self._assert_htmx_error(control, "Device ID mismatch")
        # Validation reads the serial rules once, for the VC detection key.
        assert validation_reads == 1
        response, reads, validations = _serial_rule_reads(DeviceConflictActionView, link(target))

        assert response.headers.get("HX-Trigger") == "closeModal"
        target.refresh_from_db()
        assert (target.serial, stored_mapping_for_test(target)) == ("STORED-SN-1", {self.server_key: 42})
        # Each validation reads what the control read, and the action branch adds no read.
        assert (once, reads) == (1, validations * validation_reads)

    @pytest.mark.parametrize("action", ["update_serial", "sync_serial"])
    def test_a_serial_action_without_an_incoming_serial_refuses_before_it_reads_a_serial_rule(self, action):
        from dcim.models import Device

        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.views.imports.actions import DeviceConflictActionView

        target = make_device(f"branches-blank-{action}".replace("_", "-"), serial="STORED-SN-2")
        rule = NormalizationRule.objects.create(
            scope="serial", match_pattern=r"^(.+)$", replacement=r"\1", manufacturer=target.device_type.manufacturer
        )
        # A QuerySet.update() skips clean(), as an upgrade from an older release can leave the rule.
        NormalizationRule.objects.filter(pk=rule.pk).update(replacement=r"X\1")
        self._register_device(42, target.name, serial="")

        user = make_superuser(f"{target.name}-user")
        # The dialog opens before the counted requests.
        shown = shown_values(user, 42, {"server_key": self.server_key})
        decoy = make_device(f"{target.name}-decoy")
        # The control stops right after one validation, so its reads are the reads of validation alone.
        control_request = self._request(action, decoy, f"{target.name}-control", **shown)
        control_request.user = user
        control, validation_reads, once = _serial_rule_reads(
            DeviceConflictActionView, lambda: post_view(self._make_view(), control_request, device_id=42)
        )
        self._assert_htmx_error(control, "Device ID mismatch")
        # Validation reads the serial rules once, for the VC detection key.
        assert validation_reads == 1
        request = self._request(action, target, f"{target.name}-writer", **shown)
        request.user = user
        response, reads, validations = _serial_rule_reads(
            DeviceConflictActionView, lambda: post_view(self._make_view(), request, device_id=42)
        )

        self._assert_htmx_error(response, NOT_OFFERED)
        reloaded = Device.objects.get(pk=target.pk)
        assert (reloaded.serial, stored_mapping_for_test(reloaded)) == ("STORED-SN-2", None)
        # Each validation reads what the control read, and the action branch adds no read.
        assert (once, reads) == (1, validations * validation_reads)

    def test_update_serial_sets_the_serial_mapping_and_device_type_then_renders_the_row(self):
        from dcim.models import Device, DeviceType

        view = self._make_view()
        target = make_device(
            "branches-update-serial-target",
            serial="BRANCHES-UPDATE-SERIAL-OLD",
        )
        reported_type = DeviceType.objects.create(
            manufacturer=target.device_type.manufacturer,
            model="Branches Update Serial Type",
            slug="branches-update-serial-type",
            part_number="BRANCHES-UPDATE-SERIAL-HARDWARE",
        )
        self._register_device(
            42,
            target.name,
            serial="BRANCHES-UPDATE-SERIAL-NEW",
            hardware=reported_type.part_number,
        )
        request = self._request(
            "update_serial",
            target,
            "branches-update-serial-user",
            force="on",
        )

        response = post_view(view, request, device_id=42)

        self._assert_success(response)
        reloaded = Device.objects.get(pk=target.pk)
        assert reloaded.name == "branches-update-serial-target"
        assert reloaded.serial == "BRANCHES-UPDATE-SERIAL-NEW"
        assert reloaded.device_type_id == reported_type.pk
        assert stored_mapping_for_test(reloaded) == {self.server_key: 42}

    def test_update_serial_refuses_an_id_match_whose_validation_stopped_at_an_error(self, monkeypatch):
        """The LibreNMS ID proves the match, but an error stops validation before its DeviceType check."""
        from dcim.models import Device, DeviceType
        from django.db import DatabaseError

        from netbox_librenms_plugin.import_utils import device_operations
        from netbox_librenms_plugin.import_utils.device_operations import VALIDATION_ERROR_ISSUE_PREFIX

        target = make_device(
            "branches-stopped-serial-target", serial="BRANCHES-STOPPED-OLD", librenms_cf={self.server_key: 42}
        )
        reported_type = DeviceType.objects.create(
            manufacturer=target.device_type.manufacturer,
            model="Branches Stopped Type",
            slug="branches-stopped-type",
            part_number="BRANCHES-STOPPED-HARDWARE",
        )
        self._register_device(
            42, "branches-stopped-serial-source", serial="BRANCHES-STOPPED-NEW", hardware=reported_type.part_number
        )

        def failing_platform_assessment(*args, **kwargs):
            raise DatabaseError("platform read failed")

        monkeypatch.setattr(device_operations, "assess_platform", failing_platform_assessment)
        request = self._request("update_serial", target, "branches-stopped-serial-user")

        response = post_view(self._make_view(), request, device_id=42)

        self._assert_htmx_error(response, VALIDATION_ERROR_ISSUE_PREFIX)
        reloaded = Device.objects.get(pk=target.pk)
        assert (reloaded.serial, reloaded.device_type_id) == ("BRANCHES-STOPPED-OLD", target.device_type_id)

    @pytest.mark.parametrize("serial", ["", "-"])
    def test_link_of_a_chassis_member_by_primary_ip_without_a_serial_keeps_its_name_and_serial(self, serial):
        from dcim.models import Device

        from netbox_librenms_plugin.tests.conftest import ip_on
        from netbox_librenms_plugin.tests.test_coverage_device_operations import _stray_chassis_member

        target = _stray_chassis_member("update-primary-ip", "STORED-SERIAL")
        ip = ip_on(target, "198.18.20.15/24", "management")
        Device.objects.filter(pk=target.pk).update(primary_ip4=ip)
        hostname = "primary-ip-reported-name"
        self.librenms_server.device_info_response(
            device_id=42, hostname=hostname, hardware=target.device_type.model, serial=serial, ip=str(ip.address.ip)
        )
        self.librenms_server.vc_inventory_callable(42, [], {})
        name = target.name
        request = self._request("link", target, "update-primary-ip-user")

        post_view(self._make_view(), request, device_id=42)

        target.refresh_from_db()
        assert target.name == name
        assert target.serial == "STORED-SERIAL"
        assert stored_mapping_for_test(target) == {self.server_key: 42}

    def test_update_by_primary_ip_stores_no_json_boolean_serial(self):
        """LibreNMS sends `serial: true`; the value names no hardware, so Update & Link keeps the stored serial."""
        from dcim.models import Device

        from netbox_librenms_plugin.tests.conftest import ip_on

        target = make_device("update-boolean-serial", serial="STORED-SERIAL")
        ip = ip_on(target, "198.18.20.16/24", "management")
        Device.objects.filter(pk=target.pk).update(primary_ip4=ip)
        hostname = "boolean-serial-reported-name"
        self.librenms_server.device_info_response(
            device_id=42, hostname=hostname, hardware=target.device_type.model, serial=True, ip=str(ip.address.ip)
        )
        self.librenms_server.vc_inventory_callable(42, [], {})
        request = self._request("update", target, "update-boolean-serial-user")

        post_view(self._make_view(), request, device_id=42)

        target.refresh_from_db()
        assert target.name == hostname
        assert target.serial == "STORED-SERIAL"
        assert stored_mapping_for_test(target) == {self.server_key: 42}

    @pytest.mark.parametrize(
        ("outcome", "action"), [("absent", "update_serial"), ("exact", "link"), ("new", "update_serial")]
    )
    def test_a_forced_serial_and_link_action_requires_an_admitted_serial(self, client, action, outcome):
        from dcim.models import DeviceType, Manufacturer
        from django.urls import reverse

        from netbox_librenms_plugin.models import NormalizationRule

        serial = "TAG-AB" if outcome == "absent" else "TAG-ABC"
        old_serial = serial if outcome == "exact" else "OLD123"
        target = make_device("forced-serial-target", serial=old_serial)
        old_type_id = target.device_type_id
        manufacturer = Manufacturer.objects.create(name="Forced serial maker", slug="forced-serial-maker")
        reported_type = DeviceType.objects.create(
            manufacturer=manufacturer,
            model="Forced serial type",
            slug="forced-serial-type",
            part_number="FORCED-SERIAL-TYPE",
        )
        NormalizationRule.objects.create(
            scope="serial", match_pattern=r"^TAG-(.+)$", replacement=r"\1", manufacturer=manufacturer
        )
        self._register_device(42, target.name, serial=serial, hardware=reported_type.part_number)
        client.force_login(make_superuser("forced-serial-user"))
        server = {"server_key": self.server_key}
        route = {"device_id": 42}
        details = client.get(
            reverse("plugins:netbox_librenms_plugin:device_validation_details", kwargs=route),
            server,
            HTTP_HX_REQUEST="true",
        )
        assert details.status_code == 200
        validation = details.context["validation"]
        assert validation["existing_device"] == target
        assert validation["device_type_mismatch"]
        if outcome != "exact":
            assert validation["serial_action"] == "update_serial"

        response = client.post(
            reverse("plugins:netbox_librenms_plugin:device_conflict_action", kwargs=route),
            with_shown(client, 42, {**server, "action": action, "existing_device_id": target.pk, "force": "on"}),
            HTTP_HX_REQUEST="true",
        )

        target.refresh_from_db()
        if outcome == "absent":
            assert response.headers.get("HX-Reswap") == "none"
            assert response.headers.get("HX-Trigger") != "closeModal"
            assert (target.serial, target.device_type_id, stored_mapping_for_test(target)) == (
                old_serial,
                old_type_id,
                None,
            )
        else:
            assert response.headers.get("HX-Trigger") == "closeModal"
            assert (target.serial, target.device_type_id, stored_mapping_for_test(target)) == (
                serial,
                reported_type.pk,
                {self.server_key: 42},
            )

    @pytest.mark.parametrize("change", ["hidden-duplicate", "target-serial-changed"])
    def test_a_serial_match_that_no_longer_holds_under_the_lock_refuses_the_action(self, change):
        """The target came from a serial match; a write after validation leaves it no longer the one holder."""
        from dcim.models import Device

        from netbox_librenms_plugin.views.imports.serials import SERIAL_MATCH_LOST

        _seed_decorated_serial_rule()
        view = self._make_view()
        target = make_device(f"branches-serial-{change}", serial="SERIAL-MATCH-1")
        self._register_device(42, f"{target.name}-source", serial="SERIAL-MATCH-1")
        user = make_view_user(
            f"{target.name}-user", [("change", Device)], constraints=_hidden_twin_scope(change, target)
        )
        request = make_view_request(
            "post",
            {"server_key": self.server_key, "action": "update", "existing_device_id": str(target.pk)},
            user=user,
            HTTP_HX_REQUEST="true",
        )

        response = _post_at_the_first_lock(view, request, 42, _serial_match_lost(target, change, user))

        assert response.headers.get("HX-Reswap") == "none"
        assert SERIAL_MATCH_LOST.encode() in response.content
        assert f"{target.name}-twin".encode() not in response.content
        assert stored_mapping_for_test(Device.objects.get(pk=target.pk)) is None

    def test_a_serial_match_that_still_holds_links_the_device(self):
        from dcim.models import Device

        _seed_decorated_serial_rule()
        view = self._make_view()
        target = make_device("branches-serial-link-holds", serial="SERIAL-MATCH-2")
        self._register_device(42, f"{target.name}-source", serial="S/N SERIAL-MATCH-2")

        response = post_view(view, self._request("update", target, f"{target.name}-user"), device_id=42)

        self._assert_success(response)
        assert stored_mapping_for_test(Device.objects.get(pk=target.pk)) == {self.server_key: 42}

    def test_a_serial_match_reads_a_replaced_serial_live_and_links_no_device(self):
        """LibreNMS reports new hardware under the same ID after the dialog opened; the old Device gets no link."""
        from dcim.models import Device

        view = self._make_view()
        target = make_device("branches-serial-replaced", serial="SERIAL-REPLACED-1")
        self._register_device(42, f"{target.name}-source", serial="SERIAL-REPLACED-1")
        request = self._request("update", target, f"{target.name}-user")
        open_dialog(request, 42)
        self._register_device(42, f"{target.name}-source", serial="SERIAL-REPLACED-2")

        response = post_view(view, request, device_id=42)

        self._assert_htmx_error(response, SHOWN_CHANGED)
        assert stored_mapping_for_test(Device.objects.get(pk=target.pk)) is None

    def test_a_live_read_that_fails_is_no_absence(self):
        """LibreNMS answers HTTP 500: the action refuses, but it does not report the device as absent."""
        from html import unescape

        from dcim.models import Device

        view = self._make_view()
        target = make_device("branches-live-unavailable", serial="SERIAL-LIVE-UNAVAILABLE")
        self.librenms_server.register("/api/v0/devices/42", {"status": "error"}, status=500)

        response = post_view(view, self._request("link", target, f"{target.name}-user"), device_id=42)

        assert response.headers.get("HX-Reswap") == "none"
        assert "not found" not in unescape(response.content.decode()).lower()
        assert self.server_key not in (stored_mapping_for_test(Device.objects.get(pk=target.pk)) or {})

    def test_an_unverified_hostname_match_is_not_linked(self):
        """Two Devices share the name; a broken serial rule stops validation before its duplicate check."""
        from dcim.models import Device, Site

        from netbox_librenms_plugin.import_utils.device_operations import VALIDATION_ERROR_ISSUE_PREFIX
        from netbox_librenms_plugin.tests.test_coverage_device_operations import _member_of_a_broken_rule_vendor

        first = make_device("branches-unverified-node", serial="FIRST-A206")
        other_site = Site.objects.create(name="branches-unverified-site", slug="branches-unverified-site")
        Device.objects.create(
            name=first.name, device_type=first.device_type, role=first.role, site=other_site, status="active"
        )
        for device in Device.objects.filter(name=first.name):
            _member_of_a_broken_rule_vendor(device, f"branches-unverified-{device.pk}")
        self._register_device(66, first.name, serial="REAL-A206")

        response = post_view(self._make_view(), self._request("link", first, "unverified-user"), device_id=66)

        assert VALIDATION_ERROR_ISSUE_PREFIX in response.content.decode()
        assert not any(stored_mapping_for_test(device) for device in Device.objects.filter(name=first.name))

    @pytest.mark.parametrize("answer", ["html-page", "json-error", "error-empty-list"])
    def test_a_live_answer_that_is_not_json_is_no_absence(self, answer):
        """An HTTP 200 HTML page or JSON error body says nothing about the device, so Link refuses with that reason."""
        from html import unescape

        from dcim.models import Device
        from django.core.cache import cache

        from netbox_librenms_plugin.import_utils.cache import get_import_device_cache_key
        from netbox_librenms_plugin.import_utils.device_operations import fetch_device_with_cache

        view = self._make_view()
        target = make_device("branches-live-not-json", serial="SERIAL-LIVE-NOT-JSON")
        self._register_device(42, f"{target.name}-source", serial=target.serial)
        # The import search cached the row.
        assert fetch_device_with_cache(42, view.librenms_api) is not None
        if answer == "html-page":
            self.librenms_server.register_raw("/api/v0/devices/42", "<html>gateway</html>", content_type="text/html")
        elif answer == "json-error":
            self.librenms_server.register("/api/v0/devices/42", {"status": "error", "message": "database unavailable"})
        else:
            self.librenms_server.register(
                "/api/v0/devices/42", {"status": "error", "message": "database unavailable", "devices": []}
            )

        response = post_view(view, self._request("link", target, f"{target.name}-user"), device_id=42)

        assert response.headers.get("HX-Reswap") == "none"
        assert "not found" not in unescape(response.content.decode())
        # A write request always drops the row, so the next dialog reads LibreNMS.
        assert cache.get(get_import_device_cache_key(42, self.server_key)) is None
        assert self.server_key not in (stored_mapping_for_test(Device.objects.get(pk=target.pk)) or {})

    def test_a_live_serial_with_a_second_holder_links_no_device(self):
        """Only the target's maker strips "TAG-": the live "TAG-ABC" names the target and a Device that stores it."""
        from dcim.models import Device, DeviceType, Manufacturer

        from netbox_librenms_plugin.import_utils.device_operations import fetch_device_with_cache
        from netbox_librenms_plugin.models import NormalizationRule

        view = self._make_view()
        target = make_device("branches-serial-two-holders", serial="ABC-TWO-HOLDERS")
        NormalizationRule.objects.create(
            scope="serial", match_pattern=r"^TAG-(.+)$", replacement=r"\1", manufacturer=target.device_type.manufacturer
        )
        other = make_device("branches-serial-two-holders-other", serial="TAG-ABC-TWO-HOLDERS")
        plain_maker = Manufacturer.objects.create(name="Two holders plain maker", slug="two-holders-plain-maker")
        Device.objects.filter(pk=other.pk).update(
            device_type=DeviceType.objects.create(manufacturer=plain_maker, model="Two holders", slug="two-holders")
        )
        self._register_device(42, f"{target.name}-source", serial="ABC-TWO-HOLDERS")
        assert fetch_device_with_cache(42, view.librenms_api)["serial"] == "ABC-TWO-HOLDERS"
        self._register_device(42, f"{target.name}-source", serial="TAG-ABC-TWO-HOLDERS")

        response = post_view(view, self._request("update", target, f"{target.name}-user"), device_id=42)

        assert response.headers.get("HX-Reswap") == "none"
        assert self.server_key not in (stored_mapping_for_test(Device.objects.get(pk=target.pk)) or {})

    def test_a_live_read_that_describes_another_device_id_links_no_device(self):
        """The LibreNMS answer for ID 42 carries ID 43, so it confirms nothing about 42 and is not cached."""
        from dcim.models import Device
        from django.core.cache import cache

        from netbox_librenms_plugin.import_utils.cache import get_import_device_cache_key
        from netbox_librenms_plugin.import_utils.device_operations import fetch_device_with_cache

        view = self._make_view()
        target = make_device("branches-serial-other-id", serial="SERIAL-OTHER-ID")
        self._register_device(42, f"{target.name}-source", serial="SERIAL-OTHER-ID")
        cached = fetch_device_with_cache(42, view.librenms_api)
        self.librenms_server.register("/api/v0/devices/42", {"status": "ok", "devices": [{**cached, "device_id": 43}]})

        response = post_view(view, self._request("update", target, f"{target.name}-user"), device_id=42)

        assert response.headers.get("HX-Reswap") == "none"
        assert self.server_key not in (stored_mapping_for_test(Device.objects.get(pk=target.pk)) or {})
        assert cache.get(get_import_device_cache_key(42, self.server_key)) is None
        # A cached read serves the earlier row of 42 without a request; a cached ID 43 row would be fetched again.
        requests = len(self.librenms_server.requests)
        found, row = view.librenms_api.get_device_info(42)
        assert (found, row["device_id"]) == (True, 42)
        assert len(self.librenms_server.requests) == requests

    @pytest.mark.parametrize("action", ["link", "update_type"])
    def test_a_forced_type_change_refuses_when_another_device_then_holds_the_stored_serial(self, action):
        """Under the old manufacturer's rule "XABC" has no identity; under the new type it is the holder's serial."""
        from dcim.models import Device, DeviceType, Manufacturer

        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.serial_identity import RETYPE_HELD

        view = self._make_view()
        tag = f"branches-retype-{action}".replace("_", "-")
        target = make_device(tag, serial="XABC", librenms_cf={self.server_key: 42} if action == "update_type" else None)
        NormalizationRule.objects.create(
            scope="serial", match_pattern=r"^X(AB)C$", replacement=r"\1", manufacturer=target.device_type.manufacturer
        )
        new_type = DeviceType.objects.create(
            manufacturer=Manufacturer.objects.create(name=f"Retype {action}", slug=f"{tag}-maker"),
            model=f"Retype {action}",
            slug=f"{tag}-type",
            part_number=f"{tag}-hw".upper(),
        )
        holder = make_device(f"{tag}-holder", serial="XABC")
        Device.objects.filter(pk=holder.pk).update(device_type=new_type)
        old_type_id = target.device_type_id
        self._register_device(42, target.name, serial="XABC", hardware=new_type.part_number)
        request = self._request(action, target, f"{tag}-user", force="on")

        response = post_view(view, request, device_id=42)

        assert response.headers.get("HX-Reswap") == "none"
        if action == "link":
            # The serial check runs first under the new type and names the holder that this user can see.
            self._assert_htmx_error(response, f"Serial conflict: 'XABC' is already assigned to device '{holder.name}'")
        else:
            self._assert_htmx_error(response, RETYPE_HELD)
            assert holder.name.encode() not in response.content
        assert Device.objects.get(pk=target.pk).device_type_id == old_type_id

    @pytest.mark.parametrize("action", ["link", "update_type"])
    def test_a_forced_type_change_compares_the_serial_of_the_row_under_the_new_type(self, action):
        """
        Under one manufacturer's rule "XABC" keeps only "AB", which has no identity.

        A name match gets that rule removed and then meets the holder of "XABC"; a serial match gets it added
        and then loses the serial that found it.
        """
        from dcim.models import Device, DeviceType, Manufacturer

        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.views.imports.serials import SERIAL_MATCH_LOST

        view = self._make_view()
        tag = f"branches-retype-row-{action}".replace("_", "-")
        by_name = action == "link"
        target = make_device(tag, serial="BEFORE123" if by_name else "XABC")
        new_type = DeviceType.objects.create(
            manufacturer=Manufacturer.objects.create(name=tag, slug=f"{tag}-maker"),
            model=tag,
            slug=f"{tag}-type",
            part_number=f"{tag}-hw".upper(),
        )
        ruled = target.device_type.manufacturer if by_name else new_type.manufacturer
        NormalizationRule.objects.create(
            scope="serial", match_pattern=r"^X(AB)C$", replacement=r"\1", manufacturer=ruled
        )
        expected = SERIAL_MATCH_LOST
        if by_name:
            holder = make_device(f"{tag}-holder", serial="XABC")
            Device.objects.filter(pk=holder.pk).update(device_type=new_type)
            expected = f"Serial conflict: 'XABC' is already assigned to device '{holder.name}'"
        old_type_id = target.device_type_id
        self._register_device(
            42, target.name if by_name else f"{tag}-source", serial="XABC", hardware=new_type.part_number
        )

        response = post_view(view, self._request(action, target, f"{tag}-user", force="on"), device_id=42)

        self._assert_htmx_error(response, expected)
        target.refresh_from_db()
        assert (target.device_type_id, stored_mapping_for_test(target)) == (old_type_id, None)

    def test_a_type_update_refuses_when_the_reported_type_gets_a_rule_that_loses_the_matched_serial(self):
        """The reported type moves to the ruled manufacturer after the offer and before the locks."""
        from dcim.models import DeviceType, Manufacturer

        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.views.imports.serials import SERIAL_MATCH_LOST

        view = self._make_view()
        target = make_device("branches-retype-moved", serial="XABC")
        plain, ruled = (
            Manufacturer.objects.create(name=f"Retype moved {n}", slug=f"retype-moved-{n}") for n in ("plain", "ruled")
        )
        NormalizationRule.objects.create(
            scope="serial", match_pattern=r"^X(AB)C$", replacement=r"\1", manufacturer=ruled
        )
        new_type = DeviceType.objects.create(
            manufacturer=plain, model="Retype moved", slug="retype-moved", part_number="RETYPE-MOVED-HW"
        )
        old_type_id = target.device_type_id
        self._register_device(42, "branches-retype-moved-source", serial="XABC", hardware=new_type.part_number)
        request = self._request("update_type", target, "branches-retype-moved-user", force="on")

        response = _post_at_the_first_lock(
            view, request, 42, lambda: DeviceType.objects.filter(pk=new_type.pk).update(manufacturer=ruled)
        )

        self._assert_htmx_error(response, SERIAL_MATCH_LOST)
        target.refresh_from_db()
        assert target.device_type_id == old_type_id

    def test_a_type_update_keeps_a_serial_that_two_devices_share_when_the_rules_stay(self):
        """The update writes no serial, so a duplicate from before is no reason to refuse the type."""
        from dcim.models import DeviceType

        view = self._make_view()
        target = make_device("branches-retype-shared", serial="SHARED-SN-1", librenms_cf={self.server_key: 42})
        make_device("branches-retype-shared-other", serial="SHARED-SN-1")
        new_type = DeviceType.objects.create(
            manufacturer=target.device_type.manufacturer,
            model="Retype shared",
            slug="retype-shared",
            part_number="RETYPE-SHARED-HW",
        )
        self._register_device(42, target.name, serial="SHARED-SN-1", hardware=new_type.part_number)

        response = post_view(
            view, self._request("update_type", target, f"{target.name}-user", force="on"), device_id=42
        )

        self._assert_success(response)
        target.refresh_from_db()
        assert target.device_type_id == new_type.pk

    def test_a_type_update_of_a_chassis_master_writes_no_serial(self):
        """The chassis refuses a serial write from this page, but this update writes only the type."""
        from dcim.models import DeviceType

        from netbox_librenms_plugin.tests.conftest import make_virtual_chassis

        view = self._make_view()
        target = make_device("branches-retype-master", serial="MASTER-SN-1", librenms_cf={self.server_key: 42})
        make_virtual_chassis("branches-retype-master-chassis", target, make_device("branches-retype-member"))
        new_type = DeviceType.objects.create(
            manufacturer=target.device_type.manufacturer,
            model="Retype master",
            slug="retype-master",
            part_number="RETYPE-MASTER-HW",
        )
        self._register_device(42, target.name, serial="MASTER-SN-1", hardware=new_type.part_number)

        response = post_view(
            view, self._request("update_type", target, f"{target.name}-user", force="on"), device_id=42
        )

        self._assert_success(response)
        target.refresh_from_db()
        assert (target.device_type_id, target.serial) == (new_type.pk, "MASTER-SN-1")

    def test_a_name_link_ignores_a_serial_that_has_no_identity_for_the_device(self):
        """The rule of the Device's own manufacturer keeps only "AB"; the type does not change."""
        from dcim.models import Device, DeviceType, Manufacturer

        from netbox_librenms_plugin.models import NormalizationRule

        view = self._make_view()
        target = make_device("branches-link-no-identity")
        NormalizationRule.objects.create(
            scope="serial", match_pattern=r"^X(AB)C$", replacement=r"\1", manufacturer=target.device_type.manufacturer
        )
        other_type = DeviceType.objects.create(
            manufacturer=Manufacturer.objects.create(name="Link other maker", slug="link-other-maker"),
            model="Link other",
            slug="link-other",
        )
        other = make_device("branches-link-no-identity-other", serial="XABC")
        Device.objects.filter(pk=other.pk).update(device_type=other_type)
        self._register_device(42, target.name, serial="XABC")

        response = post_view(view, self._request("link", target, f"{target.name}-user"), device_id=42)

        self._assert_success(response)
        assert stored_mapping_for_test(Device.objects.get(pk=target.pk)) == {self.server_key: 42}

    @pytest.mark.parametrize(
        ("match_type", "new_prefix", "refused"),
        [("serial", "Y", True), ("serial", "X", False), ("hostname", "Y", False)],
    )
    def test_a_forced_chassis_link_keeps_its_serial_match(self, match_type, new_prefix, refused):
        from dcim.models import DeviceType, Manufacturer

        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.tests.conftest import make_virtual_chassis_members

        _chassis, (master, sibling) = make_virtual_chassis_members("branches-chassis-retype")
        master.serial = "XABC123"
        master.save()
        sibling.serial = "YABC123"
        sibling.save()
        old_type_id = master.device_type_id
        new_maker = Manufacturer.objects.create(name="Chassis retype maker", slug="chassis-retype-maker")
        new_type = DeviceType.objects.create(
            manufacturer=new_maker, model="Chassis retype", slug="chassis-retype", part_number="CHASSIS-RETYPE"
        )
        NormalizationRule.objects.create(
            scope="serial", match_pattern=r"^X(.+)$", replacement=r"\1", manufacturer=master.device_type.manufacturer
        )
        NormalizationRule.objects.create(
            scope="serial", match_pattern=rf"^{new_prefix}(.+)$", replacement=r"\1", manufacturer=new_maker
        )
        hostname = master.name if match_type == "hostname" else "branches-chassis-retype-source"
        self._register_device(42, hostname, serial="ABC123", hardware=new_type.part_number)
        request = self._request("link", master, "branches-chassis-retype-user", force="on")

        response = post_view(self._make_view(), request, device_id=42)

        master.refresh_from_db()
        sibling.refresh_from_db()
        if refused:
            assert response.headers.get("HX-Reswap") == "none"
            assert master.device_type_id == old_type_id
            assert stored_mapping_for_test(master) is None
        else:
            self._assert_success(response)
            assert master.device_type_id == new_type.pk
            assert stored_mapping_for_test(master) == {self.server_key: 42}
        assert stored_mapping_for_test(sibling) is None
        assert (master.serial, sibling.serial) == ("XABC123", "YABC123")

    @pytest.mark.parametrize("shape", ["chassis-members", "device-modules"])
    def test_a_forced_type_change_refuses_two_serials_that_the_new_rules_key_to_one(self, shape):
        from dcim.models import Device, DeviceType, Manufacturer

        from netbox_librenms_plugin.serial_identity import RETYPE_HELD

        view = self._make_view()
        tag = f"branches-retype-{shape}"
        target = make_device(tag, librenms_cf={self.server_key: 42})
        new_maker = Manufacturer.objects.create(name=f"Retype {shape}", slug=f"{tag}-maker")
        retype_shape(target, shape, new_maker)
        new_type = DeviceType.objects.create(
            manufacturer=new_maker, model=f"Retype {shape}", slug=f"{tag}-type", part_number=f"{tag}-hw".upper()
        )
        old_type_id = target.device_type_id
        self._register_device(42, target.name, hardware=new_type.part_number)
        request = self._request("update_type", target, f"{tag}-user", force="on")

        response = post_view(view, request, device_id=42)

        self._assert_htmx_error(response, RETYPE_HELD)
        assert Device.objects.get(pk=target.pk).device_type_id == old_type_id

    @pytest.mark.parametrize("action", ["link", "update_type"])
    def test_a_type_deleted_before_the_locked_type_read_refuses_with_no_write(self, client, action):
        """Another request deletes the new type after validation; the action refuses and writes nothing."""
        from dcim.models import Device, DeviceType

        from netbox_librenms_plugin.serial_identity import DEVICE_TYPE_GONE

        tag = f"branches-type-gone-{action}".replace("_", "-")
        target = make_device(tag, serial="GONE-SERIAL")
        new_type = DeviceType.objects.create(
            manufacturer=target.device_type.manufacturer, model=tag, slug=f"{tag}-type", part_number=tag.upper()
        )
        old_type_id = target.device_type_id
        self._register_device(42, target.name, hardware=new_type.part_number)
        client.force_login(make_view_user(f"{tag}-user", [("change", Device)]))
        data = {"server_key": self.server_key, "action": action, "existing_device_id": target.pk, "force": "on"}
        data = with_shown(client, 42, data)

        with _type_deleted_at_its_lock(new_type):
            response = client.post(
                url_for("plugins:netbox_librenms_plugin:device_conflict_action", kwargs={"device_id": 42}),
                data,
                HTTP_HX_REQUEST="true",
            )

        self._assert_htmx_error(response, DEVICE_TYPE_GONE)
        reloaded = Device.objects.get(pk=target.pk)
        assert (reloaded.serial, reloaded.device_type_id) == ("GONE-SERIAL", old_type_id)
        assert stored_mapping_for_test(reloaded) is None

    def test_a_forced_type_change_decides_the_serial_under_the_new_manufacturer(self):
        """Under the old manufacturer's rule "OLD-0" has no identity; under the new type it does, so it is written."""
        from dcim.models import Device, DeviceType, Manufacturer

        from netbox_librenms_plugin.models import NormalizationRule

        view = self._make_view()
        target = make_device(
            "branches-type-serial",
            serial="BEFORE123",
        )
        # The address matches the Device, and its name differs.
        target.primary_ip4 = ip_on(target, f"{ROW_ADDRESS}/32", "mgmt0")
        target.save()
        NormalizationRule.objects.create(
            scope="serial",
            match_pattern=r"^OLD-(.+)$",
            replacement=r"\1",
            manufacturer=target.device_type.manufacturer,
        )
        new_manufacturer = Manufacturer.objects.create(name="New type maker", slug="new-type-maker")
        reported_type = DeviceType.objects.create(
            manufacturer=new_manufacturer,
            model="Branches Type Serial",
            slug="branches-type-serial",
            part_number="BRANCHES-TYPE-SERIAL",
        )
        self._register_device(42, f"{target.name}-renamed", serial="OLD-0", hardware=reported_type.part_number)
        request = self._request("update", target, "branches-type-serial-user", force="on")

        response = post_view(view, request, device_id=42)

        self._assert_success(response)
        reloaded = Device.objects.get(pk=target.pk)
        assert reloaded.device_type_id == reported_type.pk
        assert reloaded.serial == "OLD-0"

    def test_a_serial_rule_that_changes_under_an_open_dialog_refuses_its_forced_type_change(self, client):
        """The dialog showed no serial change; without the rule of the reported maker the update would write one."""
        from dcim.models import Device, DeviceType, Manufacturer

        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.views.imports.shown import SHOWN_CHANGED

        target = make_device("branches-rule-edit", serial="BEFORE123")
        target.primary_ip4 = ip_on(target, f"{ROW_ADDRESS}/32", "mgmt0")
        target.save()
        new_maker = Manufacturer.objects.create(name="Rule edit maker", slug="rule-edit-maker")
        for maker in (target.device_type.manufacturer, new_maker):
            rule = NormalizationRule.objects.create(
                scope="serial", match_pattern=r"^OLD-(.+)$", replacement=r"\1", manufacturer=maker
            )
        reported_type = DeviceType.objects.create(
            manufacturer=new_maker, model="Rule edit", slug="rule-edit", part_number="RULE-EDIT"
        )
        self._register_device(42, f"{target.name}-renamed", serial="OLD-0", hardware=reported_type.part_number)
        client.force_login(make_view_user("branches-rule-edit-user", [("change", Device)]))
        data = {"server_key": self.server_key, "action": "update", "existing_device_id": target.pk, "force": "on"}
        data = with_shown(client, 42, data)
        rule.delete()

        response = client.post(
            url_for("plugins:netbox_librenms_plugin:device_conflict_action", kwargs={"device_id": 42}),
            data,
            HTTP_HX_REQUEST="true",
        )

        self._assert_htmx_error(response, SHOWN_CHANGED)
        reloaded = Device.objects.get(pk=target.pk)
        assert (reloaded.serial, reloaded.device_type_id) == ("BEFORE123", target.device_type_id)

    def test_a_chassis_that_loses_its_master_under_an_open_dialog_refuses_the_forced_type_change(self, client):
        """Without a master, the new type of the member decides its serial, and the dialog showed no serial change."""
        from dcim.models import Device, DeviceType, Manufacturer, VirtualChassis

        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.tests.conftest import make_virtual_chassis
        from netbox_librenms_plugin.views.imports.shown import SHOWN_CHANGED

        master = make_device("branches-lost-master", serial="LOST-MASTER-1")
        target = make_device("branches-lost-member", serial="BEFORE123")
        chassis = make_virtual_chassis("branches-lost-chassis", master, target)
        VirtualChassis.objects.filter(pk=chassis.pk).update(master=master)
        target = Device.objects.get(pk=target.pk)
        target.primary_ip4 = ip_on(target, f"{ROW_ADDRESS}/32", "mgmt0")
        target.save()
        NormalizationRule.objects.create(
            scope="serial",
            match_pattern=r"^OLD-(.+)$",
            replacement=r"\1",
            manufacturer=target.device_type.manufacturer,
        )
        reported_type = DeviceType.objects.create(
            manufacturer=Manufacturer.objects.create(name="Lost master maker", slug="lost-master-maker"),
            model="Lost master",
            slug="lost-master",
            part_number="LOST-MASTER",
        )
        self._register_device(42, f"{target.name}-renamed", serial="OLD-0", hardware=reported_type.part_number)
        client.force_login(make_view_user("branches-lost-master-user", [("change", Device)]))
        data = {"server_key": self.server_key, "action": "update", "existing_device_id": target.pk, "force": "on"}
        data = with_shown(client, 42, data)
        VirtualChassis.objects.filter(pk=chassis.pk).update(master=None)

        response = client.post(
            url_for("plugins:netbox_librenms_plugin:device_conflict_action", kwargs={"device_id": 42}),
            data,
            HTTP_HX_REQUEST="true",
        )

        self._assert_htmx_error(response, SHOWN_CHANGED)
        reloaded = Device.objects.get(pk=target.pk)
        assert (reloaded.serial, reloaded.device_type_id) == ("BEFORE123", target.device_type_id)

    def test_a_link_is_withheld_when_a_broken_serial_rule_stops_its_lock(self, client):
        """The lock of a link reads the rules of every manufacturer, so the dialog reads them too."""
        from dcim.models import Device, Manufacturer

        from netbox_librenms_plugin.models import NormalizationRule

        target = make_device("branches-broken-link", serial="ABC123")
        other = Manufacturer.objects.create(name="Broken link other", slug="broken-link-other")
        NormalizationRule.objects.create(
            scope="serial",
            match_pattern=r"^OLD-(.+)$",
            replacement=r"\1",
            manufacturer=target.device_type.manufacturer,
        )
        rule = NormalizationRule.objects.create(
            scope="serial", match_pattern=r"^X-(.+)$", replacement=r"\1", manufacturer=other
        )
        # A QuerySet.update() skips clean(), as an upgrade from an older release can leave the rule.
        NormalizationRule.objects.filter(pk=rule.pk).update(match_pattern="(")
        self._register_device(42, target.name, serial="OLD-0")
        client.force_login(make_view_user("branches-broken-link-user", [("change", Device)]))

        details = client.get(
            url_for("plugins:netbox_librenms_plugin:device_validation_details", kwargs={"device_id": 42}),
            {"server_key": self.server_key},
            HTTP_HX_REQUEST="true",
        )

        assert details.status_code == 200
        assert details.context["offers"][Action.LINK].withheld
        assert b'name="action" value="link"' not in details.content

    def test_a_reported_type_that_changes_its_maker_before_the_lock_writes_no_unshown_serial(self):
        """The offer planned no serial change; under the new maker of the type the locked write would make one."""
        from dcim.models import Device, DeviceType, Manufacturer

        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.views.imports.serials import SERIAL_PLAN_CHANGED

        view = self._make_view()
        target = make_device("branches-type-maker", serial="BEFORE123")
        target.primary_ip4 = ip_on(target, f"{ROW_ADDRESS}/32", "mgmt0")
        target.save()
        new_maker = Manufacturer.objects.create(name="Type maker", slug="type-maker")
        plain_maker = Manufacturer.objects.create(name="Type maker plain", slug="type-maker-plain")
        for maker in (target.device_type.manufacturer, new_maker):
            NormalizationRule.objects.create(
                scope="serial", match_pattern=r"^OLD-(.+)$", replacement=r"\1", manufacturer=maker
            )
        reported_type = DeviceType.objects.create(
            manufacturer=new_maker, model="Type maker", slug="type-maker", part_number="TYPE-MAKER"
        )
        self._register_device(42, f"{target.name}-renamed", serial="OLD-0", hardware=reported_type.part_number)
        request = self._request("update", target, "branches-type-maker-user", force="on")

        def change_the_maker():
            DeviceType.objects.filter(pk=reported_type.pk).update(manufacturer=plain_maker)

        response = _post_at_the_first_lock(view, request, 42, change_the_maker)

        self._assert_htmx_error(response, SERIAL_PLAN_CHANGED)
        reloaded = Device.objects.get(pk=target.pk)
        assert (reloaded.serial, reloaded.device_type_id) == ("BEFORE123", target.device_type_id)
        assert stored_mapping_for_test(reloaded) is None

    def test_a_serial_match_as_the_controller_offers_no_write_on_the_host(self, client):
        """The controller reports the serial of its host in another form, and another hardware."""
        from dcim.models import Device, DeviceType

        _seed_decorated_serial_rule()
        target = make_device("branches-controller-fields", serial="CONTROLLER-SN-1")
        DeviceType.objects.create(
            manufacturer=target.device_type.manufacturer,
            model="Controller fields",
            slug="controller-fields",
            part_number="CONTROLLER-FIELDS",
        )
        self._register_device(42, f"{target.name}-oob", serial="S/N CONTROLLER-SN-1", hardware="CONTROLLER-FIELDS")
        client.force_login(make_view_user("branches-controller-fields-user", [("change", Device)]))
        details = client.get(
            url_for("plugins:netbox_librenms_plugin:device_validation_details", kwargs={"device_id": 42}),
            {"server_key": self.server_key},
            HTTP_HX_REQUEST="true",
        )
        validation = details.context["validation"]
        assert (validation["existing_match_type"], validation["serial_action"]) == ("serial", "oob_candidate")

        offers = details.context["offers"]

        assert offers[Action.ATTACH_OOB] is not None
        assert [action for action, offer in offers.items() if offer is not None and action != Action.ATTACH_OOB] == []

    def test_a_type_update_is_withheld_when_a_broken_serial_rule_stops_its_locks(self, client):
        """The locks of a type change read the rules of every manufacturer, so the dialog reads them too."""
        from dcim.models import Device, DeviceType, Manufacturer

        from netbox_librenms_plugin.models import NormalizationRule

        target = make_device("branches-broken-retype", serial="ABC123", librenms_cf={self.server_key: 42})
        reported_type = DeviceType.objects.create(
            manufacturer=target.device_type.manufacturer,
            model="Broken retype",
            slug="broken-retype",
            part_number="BROKEN-RETYPE",
        )
        other = Manufacturer.objects.create(name="Broken retype other", slug="broken-retype-other")
        rule = NormalizationRule.objects.create(
            scope="serial", match_pattern=r"^X-(.+)$", replacement=r"\1", manufacturer=other
        )
        # A QuerySet.update() skips clean(), as an upgrade from an older release can leave the rule.
        NormalizationRule.objects.filter(pk=rule.pk).update(match_pattern="(")
        self._register_device(42, target.name, serial="", hardware=reported_type.part_number)
        client.force_login(make_view_user("branches-broken-retype-user", [("change", Device)]))

        details = client.get(
            url_for("plugins:netbox_librenms_plugin:device_validation_details", kwargs={"device_id": 42}),
            {"server_key": self.server_key},
            HTTP_HX_REQUEST="true",
        )

        assert details.status_code == 200
        assert details.context["offers"][Action.UPDATE_TYPE].withheld
        assert b'name="action" value="update_type"' not in details.content

    def test_a_forced_link_reads_a_sibling_under_the_new_master_type(self):
        """Only the old rule gives the sibling "XABC123" the reported serial; the link saves the new master type."""
        from dcim.models import Device, DeviceType, Manufacturer, VirtualChassis

        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.tests.conftest import make_virtual_chassis

        view = self._make_view()
        target = make_device("branches-sibling-rules", serial="YABC123")
        sibling = make_device("branches-sibling-rules-member", serial="XABC123")
        chassis = make_virtual_chassis("branches-sibling-rules-chassis", target, sibling)
        VirtualChassis.objects.filter(pk=chassis.pk).update(master=target)
        new_maker = Manufacturer.objects.create(name="Sibling rules maker", slug="sibling-rules-maker")
        reported_type = DeviceType.objects.create(
            manufacturer=new_maker, model="Sibling rules", slug="sibling-rules", part_number="SIBLING-RULES"
        )
        for maker, prefix in ((target.device_type.manufacturer, "X"), (new_maker, "Y")):
            NormalizationRule.objects.create(
                scope="serial", match_pattern=rf"^{prefix}(.+)$", replacement=r"\1", manufacturer=maker
            )
        self._register_device(42, target.name, serial="ABC123", hardware=reported_type.part_number)
        request = self._request("link", target, "branches-sibling-rules-user", force="on")

        response = post_view(view, request, device_id=42)

        self._assert_success(response)
        reloaded = Device.objects.get(pk=target.pk)
        assert (reloaded.serial, reloaded.device_type_id) == ("YABC123", reported_type.pk)
        assert stored_mapping_for_test(reloaded) == {self.server_key: 42}

    @pytest.mark.parametrize(("member_serial", "linked"), [("PREFIX-OTHER123", True), ("PREFIX-ABC123", False)])
    def test_a_forced_link_checks_member_serials_under_the_new_master_type(self, member_serial, linked):
        from dcim.models import Device, DeviceType, Manufacturer, VirtualChassis

        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.tests.conftest import make_virtual_chassis

        view = self._make_view()
        tag = f"branches-projected-{member_serial}".lower()
        target = make_device(tag, serial="ABC123")
        member = make_device(f"{tag}-member", serial=member_serial)
        chassis = make_virtual_chassis(f"{tag}-chassis", target, member)
        VirtualChassis.objects.filter(pk=chassis.pk).update(master=target)
        reported_type = DeviceType.objects.create(
            manufacturer=Manufacturer.objects.create(name=f"Projected {member_serial}", slug=f"{tag}-maker"),
            model=f"Projected {member_serial}",
            slug=f"{tag}-type",
            part_number=f"{tag}-hw".upper(),
        )
        NormalizationRule.objects.create(
            scope="serial", match_pattern=r"^PREFIX-(.+)$", replacement=r"\1", manufacturer=reported_type.manufacturer
        )
        self._register_device(42, target.name, serial="CHASSIS-SERIAL", hardware=reported_type.part_number)
        request = self._request("link", target, f"{tag}-user", force="on")

        response = post_view(view, request, device_id=42)

        reloaded = Device.objects.get(pk=target.pk)
        assert reloaded.serial == "ABC123"
        if linked:
            self._assert_success(response)
            assert reloaded.device_type_id == reported_type.pk
            assert stored_mapping_for_test(reloaded) == {self.server_key: 42}
        else:
            assert response.headers.get("HX-Reswap") == "none"
            assert reloaded.device_type_id == target.device_type_id
            assert stored_mapping_for_test(reloaded) is None

    def test_update_serial_refuses_a_serial_that_another_device_got_before_the_lock(self):
        from dcim.models import Device
        from django.db import connection

        view = self._make_view()
        serial = "BRANCHES-UPDATE-SERIAL-CONFLICT"
        target = make_device("branches-update-serial-conflict-target", serial="BRANCHES-OLD")
        self._register_device(42, target.name, serial=serial)
        request = self._request("update_serial", target, "branches-update-serial-conflict-user")
        owners = []

        def assign_at_the_row_lock(execute, sql, params, many, context):
            if not owners and 'FROM "dcim_device"' in sql and "FOR UPDATE" in sql:
                owners.append("branches-update-serial-conflict-owner")
                make_device(owners[0], serial=serial)
            return execute(sql, params, many, context)

        with connection.execute_wrapper(assign_at_the_row_lock):
            response = post_view(view, request, device_id=42)

        self._assert_htmx_error(response, f"Serial conflict: '{serial}' is already assigned to device '{owners[0]}'")
        reloaded = Device.objects.get(pk=target.pk)
        assert reloaded.serial == "BRANCHES-OLD"
        assert stored_mapping_for_test(reloaded) is None

    def test_sync_name_sets_the_name_then_renders_the_row(self):
        from dcim.models import Device

        view = self._make_view()
        target = make_device(
            "branches-sync-name-target",
            librenms_cf={self.server_key: 42},
        )
        self._register_device(42, "branches-sync-name-source")
        request = self._request(
            "sync_name",
            target,
            "branches-sync-name-user",
        )

        response = post_view(view, request, device_id=42)

        self._assert_success(response)
        reloaded = Device.objects.get(pk=target.pk)
        assert reloaded.name == "branches-sync-name-source"
        assert stored_mapping_for_test(reloaded) == {self.server_key: 42}

    @pytest.mark.django_db(transaction=True)
    def test_sync_name_reports_a_real_database_name_collision(self):
        from dcim.models import Device

        view = self._make_view()
        target = make_device(
            "branches-sync-name-collision-target",
            librenms_cf={self.server_key: 42},
        )
        conflict = make_device("branches-sync-name-collision-owner")
        self._register_device(42, conflict.name)
        request = self._request(
            "sync_name",
            target,
            "branches-sync-name-collision-user",
        )

        # NetBox has a database UniqueConstraint on Lower("name") plus site and tenant,
        # with a second site/name constraint for tenant-less devices. Because sync_name
        # uses update_fields, it skips full_clean and the real UPDATE raises IntegrityError.
        response = post_view(view, request, device_id=42)

        self._assert_htmx_error(
            response,
            "Could not save: a database integrity constraint was violated.",
        )
        reloaded = Device.objects.get(pk=target.pk)
        assert reloaded.name == "branches-sync-name-collision-target"
        assert Device.objects.get(pk=conflict.pk).name == "branches-sync-name-collision-owner"

    def test_update_type_reports_when_validation_has_no_librenms_device_type(self):
        from dcim.models import Device

        view = self._make_view()
        target = make_device("branches-update-type-missing-target")
        original_type_id = target.device_type_id
        self._register_device(42, target.name)
        request = self._request(
            "update_type",
            target,
            "branches-update-type-missing-user",
        )

        response = post_view(view, request, device_id=42)

        self._assert_htmx_error(response, NOT_OFFERED)
        assert Device.objects.get(pk=target.pk).device_type_id == original_type_id

    def test_sync_serial_sets_the_serial_then_renders_the_row(self):
        from dcim.models import Device

        view = self._make_view()
        target = make_device(
            "branches-sync-serial-target",
            serial="BRANCHES-SYNC-SERIAL-OLD",
        )
        self._register_device(
            42,
            target.name,
            serial="BRANCHES-SYNC-SERIAL-NEW",
        )
        request = self._request(
            "sync_serial",
            target,
            "branches-sync-serial-user",
        )

        response = post_view(view, request, device_id=42)

        self._assert_success(response)
        assert Device.objects.get(pk=target.pk).serial == "BRANCHES-SYNC-SERIAL-NEW"

    def test_sync_serial_refuses_a_device_level_serial_for_a_chassis_member(self):
        from netbox_librenms_plugin.serial_identity import direct_serial_sync_refusal
        from netbox_librenms_plugin.tests.conftest import make_virtual_chassis_members

        _chassis, (target, sibling) = make_virtual_chassis_members("import-sync-serial-chassis")
        target.serial = "MEMBER-OLD"
        target.save()
        seed_mapping(target, self.server_key, own=42)
        self._register_device(42, target.name, serial="SIBLING-SERIAL")
        request = self._request("sync_serial", target, "import-sync-serial-chassis-user")

        response = post_view(self._make_view(), request, device_id=42)

        target.refresh_from_db()
        sibling.refresh_from_db()
        assert (target.serial, sibling.serial) == ("MEMBER-OLD", "")
        self._assert_htmx_error(response, direct_serial_sync_refusal(target))

    @pytest.mark.parametrize("action", ["update_serial", "update"])
    def test_a_link_update_refuses_a_device_level_serial_for_a_chassis_member(self, action):
        from netbox_librenms_plugin.tests.conftest import make_virtual_chassis_members

        _chassis, (target, sibling) = make_virtual_chassis_members("import-chassis-link-update")
        target.serial = "MEMBER-OLD"
        target.save()
        self._register_device(42, target.name, serial="CHASSIS-SERIAL")
        request = self._request(action, target, "import-chassis-link-update-user")

        response = post_view(self._make_view(), request, device_id=42)

        target.refresh_from_db()
        sibling.refresh_from_db()
        assert (target.serial, sibling.serial) == ("MEMBER-OLD", "")
        assert stored_mapping_for_test(target) is None
        assert response.status_code == 200
        assert response.headers.get("HX-Reswap") == "none"

    def test_sync_serial_refuses_a_serial_that_is_too_long(self):
        from dcim.models import Device

        view = self._make_view()
        target = make_device(
            "branches-sync-serial-save-error-target",
            serial="BRANCHES-SYNC-SERIAL-KEEP",
        )
        serial_limit = Device._meta.get_field("serial").max_length
        self._register_device(42, target.name, serial="S" * (serial_limit + 1))
        request = self._request(
            "sync_serial",
            target,
            "branches-sync-serial-save-error-user",
        )

        response = post_view(view, request, device_id=42)

        # The writer refuses a serial longer than the field rather than cut it.
        self._assert_htmx_error(response, "Validation error")
        assert Device.objects.get(pk=target.pk).serial == "BRANCHES-SYNC-SERIAL-KEEP"

    def test_sync_serial_reports_when_librenms_has_no_valid_serial(self):
        from dcim.models import Device

        view = self._make_view()
        target = make_device(
            "branches-sync-serial-empty-target",
            serial="BRANCHES-SYNC-SERIAL-KEEP",
        )
        self._register_device(42, target.name, serial="-")
        request = self._request(
            "sync_serial",
            target,
            "branches-sync-serial-empty-user",
        )

        response = post_view(view, request, device_id=42)

        self._assert_htmx_error(response, NOT_OFFERED)
        assert Device.objects.get(pk=target.pk).serial == "BRANCHES-SYNC-SERIAL-KEEP"

    @pytest.mark.parametrize("action", ["sync_serial", "update_serial"])
    def test_a_serial_write_stores_no_json_boolean_serial(self, action):
        """A JSON boolean has no serial identity, so these actions refuse it before a write."""
        from dcim.models import Device

        target = make_device(f"branches-boolean-serial-{action}".replace("_", "-"))
        self._register_device(42, target.name, serial=True)

        response = post_view(self._make_view(), self._request(action, target, f"boolean-serial-{action}"), device_id=42)

        self._assert_htmx_error(response, NOT_OFFERED)
        reloaded = Device.objects.get(pk=target.pk)
        assert reloaded.serial == ""
        assert stored_mapping_for_test(reloaded) is None

    def test_a_json_boolean_serial_finds_no_target_for_a_field_sync(self):
        """A device stores the text "True"; LibreNMS sends `serial: true` and no other key matches that device."""
        from dcim.models import Device

        holder = make_device("branches-boolean-holder", serial="True")
        self._register_device(42, "branches-boolean-librenms-name", serial=True)

        response = post_view(
            self._make_view(), self._request("sync_name", holder, "boolean-serial-sync-name"), device_id=42
        )

        self._assert_htmx_error(response, "Missing validated conflict target")
        assert Device.objects.get(pk=holder.pk).name == "branches-boolean-holder"

    def test_sync_serial_reports_when_the_row_is_deleted_before_the_lock(self):
        from dcim.models import Device

        view = self._make_view()
        target = make_device("branches-sync-serial-deleted-target")
        target_pk = target.pk
        self._register_device(
            42,
            target.name,
            serial="BRANCHES-SYNC-SERIAL-DELETED",
        )
        request = self._request(
            "sync_serial",
            target,
            "branches-sync-serial-deleted-user",
        )

        response = _post_after_step(
            view,
            request,
            42,
            lambda: Device.objects.filter(pk=target_pk).delete(),
        )

        self._assert_htmx_error(
            response,
            "Device no longer exists; it may have been deleted concurrently.",
        )
        assert not Device.objects.filter(pk=target_pk).exists()

    def test_sync_platform_sets_the_platform_then_renders_the_row(self):
        from dcim.models import Device, Platform

        view = self._make_view()
        target = make_device("branches-sync-platform-target")
        platform = Platform.objects.create(
            name="branches-sync-platform-os",
            slug="branches-sync-platform-os",
        )
        self._register_device(
            42,
            target.name,
            os=platform.name,
        )
        request = self._request(
            "sync_platform",
            target,
            "branches-sync-platform-user",
        )

        response = post_view(view, request, device_id=42)

        self._assert_success(response)
        assert Device.objects.get(pk=target.pk).platform_id == platform.pk

    @pytest.mark.parametrize("may_add_platforms", [True, False], ids=["add-platform", "no-add-platform"])
    def test_sync_platform_follows_platform_version_tracking(self, may_add_platforms):
        from dcim.models import Device, Platform

        from netbox_librenms_plugin.models import LibreNMSSettings

        LibreNMSSettings.objects.update_or_create(pk=1, defaults={"platform_version_tracking": True})
        view = self._make_view()
        target = make_device(f"branches-sync-version-{may_add_platforms}")
        os_platform = Platform.objects.create(name="branches-version-os", slug="branches-version-os")
        Device.objects.filter(pk=target.pk).update(platform=os_platform)
        self.librenms_server.device_info_response(
            device_id=42,
            hostname=target.name,
            hardware="Branches unmatched chassis",
            os=os_platform.name,
            version="9.9",
            serial="",
            ip=ROW_ADDRESS,
        )
        self.librenms_server.vc_inventory_callable(42, [], {})
        perms = [("change", Device)] + ([("add", Platform)] if may_add_platforms else [])
        request = self._request("sync_platform", target, f"branches-sync-version-user-{may_add_platforms}", perms)

        response = post_view(view, request, device_id=42)

        target.refresh_from_db()
        if may_add_platforms:
            self._assert_success(response)
            assert (target.platform.name, target.platform.parent) == ("branches-version-os 9.9", os_platform)
        else:
            self._assert_htmx_error(
                response,
                "You do not have permission to add platforms, so a new version platform for version '9.9' "
                "cannot be created.",
            )
            assert target.platform == os_platform

    def test_sync_platform_reports_when_no_platform_matches(self):
        from dcim.models import Device

        view = self._make_view()
        target = make_device("branches-sync-platform-missing-target")
        librenms_os = "branches-sync-platform-missing-os"
        self._register_device(
            42,
            target.name,
            os=librenms_os,
        )
        request = self._request(
            "sync_platform",
            target,
            "branches-sync-platform-missing-user",
        )

        response = post_view(view, request, device_id=42)

        self._assert_htmx_error(response, NOT_OFFERED)
        assert Device.objects.get(pk=target.pk).platform_id is None

    def test_sync_platform_reports_real_case_insensitive_platform_ambiguity(self):
        from dcim.models import Device, Platform

        view = self._make_view()
        target = make_device("branches-sync-platform-ambiguous-target")
        librenms_os = "branches-sync-platform-ambiguous-os"
        Platform.objects.create(
            name=librenms_os,
            slug="branches-sync-platform-ambiguous-lower",
        )
        Platform.objects.create(
            name=librenms_os.upper(),
            slug="branches-sync-platform-ambiguous-upper",
        )
        # Platform names are unique case-sensitively. Both real rows therefore exist, while
        # the OS platform rule matches names case-insensitively and reports the pair as ambiguous.
        self._register_device(
            42,
            target.name,
            os=librenms_os,
        )
        request = self._request(
            "sync_platform",
            target,
            "branches-sync-platform-ambiguous-user",
        )

        response = post_view(view, request, device_id=42)

        self._assert_htmx_error(
            response,
            f"Multiple platforms match '{librenms_os}'. Resolve the ambiguity with a Platform Mapping.",
        )
        assert Device.objects.get(pk=target.pk).platform_id is None

    def test_sync_platform_reports_a_refused_assignment_like_the_sync_page(self):
        from dcim.models import Device, Manufacturer, Platform

        view = self._make_view()
        target = make_device("branches-sync-platform-refused-target")
        other = Manufacturer.objects.create(name="Branches other vendor", slug="branches-other-vendor")
        platform = Platform.objects.create(
            name="branches-sync-platform-refused-os", slug="branches-sync-platform-refused-os", manufacturer=other
        )
        self._register_device(42, target.name, os=platform.name)
        request = self._request(
            "sync_platform", target, "branches-sync-platform-refused-user", [("change", Device), ("view", Platform)]
        )

        response = post_view(view, request, device_id=42)

        self._assert_htmx_error(response, f"Failed to assign platform '{platform.name}' to the device: ")
        assert Device.objects.get(pk=target.pk).platform_id is None

    def test_a_device_that_librenms_deletes_after_the_action_keeps_the_saved_change(self):
        """The change committed, so the row renders from the live read of the request and the action succeeds."""
        from dcim.models import Device

        view = self._make_view()
        target = make_device(
            "branches-post-action-missing-target",
            librenms_cf={self.server_key: 42},
        )
        self._register_device(42, "branches-post-action-missing-source")
        request = self._request(
            "sync_name",
            target,
            "branches-post-action-missing-user",
        )

        # LibreNMS removes the device after sync_name saved and before the row renders again.
        response = self._post_before_revalidation(
            view,
            request,
            42,
            lambda: self.librenms_server.register(
                "/api/v0/devices/42",
                {"status": "error", "message": "Device not found"},
                status=404,
            ),
        )

        self._assert_success(response)
        reloaded = Device.objects.get(pk=target.pk)
        assert reloaded.name == "branches-post-action-missing-source"
        assert stored_mapping_for_test(reloaded) == {self.server_key: 42}


@pytest.mark.django_db
class TestBulkImportDevicesViewBasicPaths:
    """Tests for BulkImportDevicesView early paths (lines 498-763)."""

    @staticmethod
    def _make_view(settings, server_key, server_url="https://librenms.example.test"):
        from netbox_librenms_plugin.views.imports.actions import BulkImportDevicesView

        configure_test_servers(
            settings,
            {
                server_key: {
                    "librenms_url": server_url,
                    "api_token": "test-token",
                    "verify_ssl": False,
                }
            },
        )
        return BulkImportDevicesView()

    @staticmethod
    def _device_import_user(username):
        from dcim.models import Device

        return make_view_user(username, [("add", Device), ("change", Device)])

    def test_no_devices_selected_returns_400(self, settings):
        """No device IDs on the HTMX path → bare 400 (non-HTMX redirects instead)."""
        server_key = "bulk-basic-empty"
        view = self._make_view(settings, server_key)
        user = make_view_user("bulk-basic-empty-user", [])
        request = make_view_request(
            "post",
            {"server_key": server_key},
            user=user,
            HTTP_HX_REQUEST="true",
        )

        response = post_view(view, request)

        assert response.status_code == 400
        assert response.content == b"No devices selected"
        assert view_message_texts(request, "error") == []

    def test_invalid_device_id_returns_400(self, settings):
        """Non-integer device_id on the HTMX path → bare 400 (non-HTMX redirects instead)."""
        server_key = "bulk-basic-invalid-id"
        view = self._make_view(settings, server_key)
        user = make_view_user("bulk-basic-invalid-id-user", [])
        request = make_view_request(
            "post",
            {"server_key": server_key, "select": ["not-an-int"]},
            user=user,
            HTTP_HX_REQUEST="true",
        )

        response = post_view(view, request)

        assert response.status_code == 400
        assert response.content == b"Invalid device identifier"
        assert view_message_texts(request, "error") == []

    def test_sync_mode_import_runs(self, settings, monkeypatch):
        """The synchronous path fetches LibreNMS data and persists the imported device."""
        from dcim.models import Device, DeviceRole

        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
        server_key = "bulk-basic-sync"
        mapping_source = make_device("bulk-basic-sync-mapping-source")
        user = self._device_import_user("bulk-basic-sync-user")
        user = grant_view_permission(user, "view", DeviceRole, constraints={"pk": mapping_source.role_id})
        with run_librenms_server() as server:
            server.device_info_response(
                device_id=1,
                hostname="bulk-basic-sync-imported",
                hardware=mapping_source.device_type.model,
                serial="",
                ip="198.18.0.1",
                location=mapping_source.site.name,
            )
            server.vc_inventory_callable(1, [], {})
            view = self._make_view(settings, server_key, server.url)
            request = make_view_request(
                "post",
                {
                    "server_key": server_key,
                    "select": ["1"],
                    "role_1": str(mapping_source.role_id),
                },
                user=user,  # A non-superuser forces sync mode.
            )
            response = post_view(view, request)

        imported = Device.objects.get(name="bulk-basic-sync-imported")
        assert imported.site_id == mapping_source.site_id
        assert imported.device_type_id == mapping_source.device_type_id
        assert imported.role_id == mapping_source.role_id
        assert response.status_code == 302
        assert (
            response["Location"]
            == f"{url_for('plugins:netbox_librenms_plugin:librenms_import')}?server_key={server_key}"
        )

    def test_background_mode_returns_job_json(self):
        """Background mode: should_use_background_job returns True for superuser."""
        from netbox_librenms_plugin.views.imports.actions import BulkImportDevicesView

        view = BulkImportDevicesView()
        # Just test the should_use_background_job_for_import helper
        request = make_view_request(
            "post",
            {"use_background_job": "on"},
            user=make_superuser("bulk-basic-background-user"),
        )
        result = view.should_use_background_job_for_import(request)
        assert result is True


@pytest.mark.django_db
class TestBulkImportDevicesMorePaths:
    """Additional paths in BulkImportDevicesView (lines 516-693, 701-758)."""

    @staticmethod
    def _make_view(settings, server_key, server_url="https://librenms.example.test"):
        from netbox_librenms_plugin.views.imports.actions import BulkImportDevicesView

        configure_test_servers(
            settings,
            {
                server_key: {
                    "librenms_url": server_url,
                    "api_token": "test-token",
                    "verify_ssl": False,
                }
            },
        )
        return BulkImportDevicesView()

    @staticmethod
    def _device_import_user(username):
        from dcim.models import Device

        return make_view_user(username, [("add", Device), ("change", Device)])

    @staticmethod
    def _vm_import_user(username):
        from virtualization.models import Cluster, VirtualMachine

        return make_view_user(username, [("add", VirtualMachine), ("view", Cluster)])

    def _make_base_request(
        self,
        settings,
        device_ids,
        user,
        extra_post=None,
        *,
        server_key,
        server_url="https://librenms.example.test",
        htmx=False,
    ):
        view = self._make_view(settings, server_key, server_url)
        data = {**(extra_post or {}), "server_key": server_key, "select": device_ids}
        factory_kwargs = {"HTTP_HX_REQUEST": "true"} if htmx else {}
        request = make_view_request("post", data, user=user, **factory_kwargs)
        return view, request

    @pytest.mark.parametrize(
        ("cluster_value", "case"),
        [("not-int", "text"), ("0", "zero"), ("-1", "negative"), (None, "overflow")],
    )
    def test_invalid_cluster_value_fails_closed_on_the_htmx_path(self, settings, monkeypatch, cluster_value, case):
        """The HTMX path rejects malformed and out-of-range cluster ids without creating a VM."""
        from virtualization.models import VirtualMachine

        from netbox_librenms_plugin.utils import _POSTGRES_BIGINT_MAX

        if case == "overflow":
            cluster_value = str(_POSTGRES_BIGINT_MAX + 1)
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
        user = self._vm_import_user(f"bulk-more-invalid-cluster-{case}-user")
        before = set(VirtualMachine.objects.values_list("pk", flat=True))
        with run_librenms_server() as server:
            server.device_info_response(
                device_id=1,
                hostname=f"bulk-more-invalid-cluster-{case}",
                serial="",
                ip="198.18.0.1",
            )
            view, request = self._make_base_request(
                settings,
                ["1"],
                user,
                {
                    "object_type_1": "virtualmachine",
                    "vm_placement_1": "cluster",
                    "cluster_1": cluster_value,
                },
                server_key=f"bulk-more-invalid-cluster-{case}",
                server_url=server.url,
                htmx=True,
            )
            response = post_view(view, request)

        assert response.status_code == 400
        assert response.content == b"Invalid import selection"
        assert set(VirtualMachine.objects.values_list("pk", flat=True)) == before

    @pytest.mark.parametrize(
        ("role_value", "case"),
        [("not-int", "text"), ("0", "zero"), ("-1", "negative"), (None, "overflow")],
    )
    def test_invalid_role_on_a_valid_cluster_fails_closed(self, settings, monkeypatch, role_value, case):
        """A malformed optional role blocks the submitted VM plan."""
        from virtualization.models import VirtualMachine

        from netbox_librenms_plugin.utils import _POSTGRES_BIGINT_MAX

        if case == "overflow":
            role_value = str(_POSTGRES_BIGINT_MAX + 1)
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
        user = self._vm_import_user(f"bulk-more-invalid-role-{case}-user")
        cluster = make_cluster(f"bulk-more-invalid-role-{case}-cluster")
        with run_librenms_server() as server:
            server.device_info_response(
                device_id=1,
                hostname=f"bulk-more-invalid-role-{case}-imported",
                serial="",
                ip="198.18.0.2",
            )
            view, request = self._make_base_request(
                settings,
                ["1"],
                user,
                {
                    "object_type_1": "virtualmachine",
                    "vm_placement_1": "cluster",
                    "cluster_1": str(cluster.pk),
                    "role_1": role_value,
                },
                server_key=f"bulk-more-invalid-role-{case}",
                server_url=server.url,
            )
            response = post_view(view, request)

        assert not VirtualMachine.objects.filter(name=f"bulk-more-invalid-role-{case}-imported").exists()
        assert response.status_code == 302

    def test_invalid_device_role_and_rack_ids_reject_the_batch(self, settings, monkeypatch):
        """Malformed Device selections reject the batch before any row is imported."""
        from dcim.models import Device

        from netbox_librenms_plugin.utils import _POSTGRES_BIGINT_MAX

        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
        invalid_id = str(_POSTGRES_BIGINT_MAX + 1)
        mapping_source = make_device("bulk-more-invalid-device-mapping-source")
        user = self._device_import_user("bulk-more-invalid-device-mapping-user")

        with run_librenms_server() as server:
            for device_id in (1, 2):
                server.device_info_response(
                    device_id=device_id,
                    hostname=f"bulk-more-invalid-device-mapping-{device_id}",
                    hardware=mapping_source.device_type.model,
                    serial="",
                    ip=f"198.18.0.{device_id}",
                    location=mapping_source.site.name,
                )
                server.vc_inventory_callable(device_id, [], {})
            view, request = self._make_base_request(
                settings,
                ["1", "2"],
                user,
                {
                    "role_1": invalid_id,
                    "role_2": str(mapping_source.role_id),
                    "rack_2": invalid_id,
                },
                server_key="bulk-more-invalid-device-mapping",
                server_url=server.url,
            )
            response = post_view(view, request)

        assert not Device.objects.filter(name="bulk-more-invalid-device-mapping-1").exists()
        assert not Device.objects.filter(name="bulk-more-invalid-device-mapping-2").exists()
        assert response.status_code == 302
        assert (
            response["Location"]
            == f"{url_for('plugins:netbox_librenms_plugin:librenms_import')}?server_key=bulk-more-invalid-device-mapping"
        )

    def test_valid_role_and_rack_values_applied(self, settings, monkeypatch):
        """The importer persists the selected role and rack on the new device."""
        from dcim.models import Device, DeviceRole, Rack

        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
        mapped_device = make_device("bulk-more-mapping-source")
        rack = Rack.objects.create(name="Bulk More Rack", site=mapped_device.site, status="active")
        user = self._device_import_user("bulk-more-valid-mapping-user")
        user = grant_view_permission(user, "view", DeviceRole, constraints={"pk": mapped_device.role_id})
        user = grant_view_permission(user, "view", Rack, constraints={"pk": rack.pk})

        with run_librenms_server() as server:
            server.device_info_response(
                device_id=1,
                hostname="bulk-more-valid-mapping-imported",
                hardware=mapped_device.device_type.model,
                serial="",
                ip="198.18.0.3",
                location=mapped_device.site.name,
            )
            server.vc_inventory_callable(1, [], {})
            view, request = self._make_base_request(
                settings,
                ["1"],
                user,
                {"role_1": str(mapped_device.role_id), "rack_1": str(rack.pk)},
                server_key="bulk-more-valid-mapping",
                server_url=server.url,
            )
            response = post_view(view, request)

        imported = Device.objects.get(name="bulk-more-valid-mapping-imported")
        assert imported.role_id == mapped_device.role_id
        assert imported.rack_id == rack.pk
        assert response.status_code == 302
        assert (
            response["Location"]
            == f"{url_for('plugins:netbox_librenms_plugin:librenms_import')}?server_key=bulk-more-valid-mapping"
        )


@pytest.mark.django_db
class TestBulkImportEdgePaths:
    """Tests for remaining BulkImportDevicesView edge paths."""

    @staticmethod
    def _make_view(settings, server_key, server_url="https://librenms.example.test"):
        from netbox_librenms_plugin.views.imports.actions import BulkImportDevicesView

        configure_test_servers(
            settings,
            {
                server_key: {
                    "librenms_url": server_url,
                    "api_token": "test-token",
                    "verify_ssl": False,
                }
            },
        )
        return BulkImportDevicesView()

    @staticmethod
    def _device_import_user(username):
        from dcim.models import Device

        return make_view_user(username, [("add", Device), ("change", Device)])

    @staticmethod
    def _vm_import_user(username):
        from virtualization.models import Cluster, VirtualMachine

        return make_view_user(username, [("add", VirtualMachine), ("view", Cluster)])

    def test_cluster_with_role_applies_role_to_vm(self, settings, monkeypatch):
        """The VM importer persists both selected mappings."""
        from dcim.models import DeviceRole
        from virtualization.models import VirtualMachine

        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
        server_key = "bulk-edge-vm-role"
        existing_vm = make_vm("bulk-edge-vm-seed")
        role_source = make_device("bulk-edge-role-source")
        user = self._vm_import_user("bulk-edge-vm-role-user")
        user = grant_view_permission(user, "view", DeviceRole, constraints={"pk": role_source.role_id})
        with run_librenms_server() as server:
            server.device_info_response(
                device_id=1,
                hostname="bulk-edge-vm-role-imported",
                serial="",
                ip="198.18.0.4",
            )
            view = self._make_view(settings, server_key, server.url)
            request = make_view_request(
                "post",
                {
                    "server_key": server_key,
                    "select": ["1"],
                    "object_type_1": "virtualmachine",
                    "vm_placement_1": "cluster",
                    "cluster_1": str(existing_vm.cluster_id),
                    "role_1": str(role_source.role_id),
                },
                user=user,
            )
            response = post_view(view, request)

        imported = VirtualMachine.objects.get(name="bulk-edge-vm-role-imported")
        assert imported.cluster_id == existing_vm.cluster_id
        assert imported.role_id == role_source.role_id
        assert response.status_code == 302
        assert (
            response["Location"]
            == f"{url_for('plugins:netbox_librenms_plugin:librenms_import')}?server_key={server_key}"
        )

    def test_device_import_rejects_a_role_outside_the_user_view_scope(self, settings, monkeypatch):
        """A forged hidden role ID must not be assigned to a new Device."""
        from dcim.models import DeviceRole

        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
        server_key = "bulk-edge-hidden-device-role"
        source = make_device("bulk-edge-hidden-role-source")
        visible = DeviceRole.objects.create(name="Visible device import role", slug="visible-device-import-role")
        hidden = DeviceRole.objects.create(name="Hidden device import role", slug="hidden-device-import-role")
        user = self._device_import_user("bulk-edge-hidden-device-role-user")
        user = grant_view_permission(user, "view", DeviceRole, constraints={"pk": visible.pk})
        with run_librenms_server() as server:
            server.device_info_response(
                device_id=2,
                hostname="bulk-edge-hidden-role-imported",
                hardware=source.device_type.model,
                serial="",
                ip="198.18.0.5",
                location=source.site.name,
            )
            server.vc_inventory_callable(2, [], {})
            view = self._make_view(settings, server_key, server.url)
            request = make_view_request(
                "post",
                {
                    "server_key": server_key,
                    "select": ["2"],
                    "role_2": str(hidden.pk),
                },
                user=user,
            )
            response = post_view(view, request)

        assert response.status_code == 302
        assert not type(source).objects.filter(name="bulk-edge-hidden-role-imported").exists()
        assert hidden.name not in " ".join(view_message_texts(request))


@pytest.mark.django_db
class TestAddDeviceTypeMappingIntegration:
    """Exercise device-type mapping writes through real cache, HTTP, ORM, and render paths."""

    @pytest.fixture(autouse=True)
    def _configure_librenms_server(self, request, settings, monkeypatch):
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
        self.server_key = f"device-type-mapping-{request.node.name}".replace("_", "-")
        with run_librenms_server() as server:
            configure_test_servers(
                settings,
                {
                    self.server_key: {
                        "librenms_url": server.url,
                        "api_token": "test-token",
                        "verify_ssl": False,
                    }
                },
            )
            self.librenms_server = server
            yield

    def _make_device_type(self):
        from dcim.models import DeviceType, Manufacturer

        mfr = Manufacturer.objects.create(name="Cisco-66", slug="cisco-66")
        return DeviceType.objects.create(manufacturer=mfr, model="C9300-66", slug="c9300-66")

    def _seed_device(self, device_id, hardware, *, timeout=300):
        from django.core.cache import cache

        from netbox_librenms_plugin.import_utils.cache import get_import_device_cache_key

        hostname = f"mapping-device-{device_id}"
        make_device(hostname, librenms_cf={self.server_key: {"id": device_id}})
        libre_device = {
            "device_id": device_id,
            "hardware": hardware,
            "sysName": hostname,
            "hostname": hostname,
            "os": "ios",
            "serial": "",
            "ip": "198.18.0.66",
        }
        cache_key = get_import_device_cache_key(device_id, self.server_key)
        cache.set(cache_key, libre_device, timeout=timeout)
        self.librenms_server.device_info_response(
            device_id=device_id,
            hostname=hostname,
            hardware=hardware,
            os="ios",
            serial="",
            ip="198.18.0.66",
        )
        self.librenms_server.vc_inventory_callable(device_id, [], {})
        return cache_key

    def _post(self, device_id, device_type):
        from netbox_librenms_plugin.views.imports.actions import AddDeviceTypeMappingView

        request = make_view_request(
            "post",
            {"device_type_id": str(device_type.pk), "server_key": self.server_key},
            user=make_superuser(),
            HTTP_HX_REQUEST="true",
        )
        return post_view(AddDeviceTypeMappingView(), request, device_id=device_id)

    def test_the_mapping_uses_the_live_hardware(self):
        """The dialog that offers the mapping shows the live row, so the cached one does not decide."""
        from django.core.cache import cache

        from netbox_librenms_plugin.models import DeviceTypeMapping

        device_type = self._make_device_type()
        cache_key = self._seed_device(4242, "WS-C9300-66")
        cache.set(cache_key, {**cache.get(cache_key), "hardware": "OLD-HARDWARE"}, 300)

        response = self._post(4242, device_type)

        assert response.status_code == 200
        assert list(DeviceTypeMapping.objects.values_list("librenms_hardware", flat=True)) == ["ws-c9300-66"]

    def test_mapping_persisted_under_normalised_hardware_key(self):
        """The mapping must use the normalised hardware string."""
        from netbox_librenms_plugin.models import DeviceTypeMapping, NormalizationRule

        device_id = 4343
        device_type = self._make_device_type()

        NormalizationRule.objects.create(
            scope="device_type", match_pattern=r"^WS-(.+)$", replacement=r"\1", priority=10
        )
        self._seed_device(device_id, "WS-C9300-66")

        self._post(device_id, device_type)

        assert DeviceTypeMapping.objects.filter(librenms_hardware="c9300-66").exists()
        assert not DeviceTypeMapping.objects.filter(librenms_hardware="ws-c9300-66").exists()

    def test_normalised_hardware_is_trimmed_before_lookup(self):
        """The normalised key must be trimmed."""
        from dcim.models import DeviceType, Manufacturer
        from netbox_librenms_plugin.models import DeviceTypeMapping, NormalizationRule

        device_id = 4444
        mfr = Manufacturer.objects.create(name="Cisco-trim", slug="cisco-trim")
        dt_old = DeviceType.objects.create(manufacturer=mfr, model="C9300-old", slug="c9300-old")
        dt_new = DeviceType.objects.create(manufacturer=mfr, model="C9300-new", slug="c9300-new")

        existing = DeviceTypeMapping.objects.create(librenms_hardware="c9300-44", netbox_device_type=dt_old)
        NormalizationRule.objects.create(
            scope="device_type", match_pattern=r"^WS-(.+)$", replacement=r" \1 ", priority=10
        )
        self._seed_device(device_id, "WS-C9300-44")

        self._post(device_id, dt_new)

        assert DeviceTypeMapping.objects.filter(librenms_hardware="c9300-44").count() == 1
        existing.refresh_from_db()
        assert existing.netbox_device_type_id == dt_new.pk


@pytest.mark.django_db
class TestCreatePlatformAssignmentIndependence:
    """Exercise platform creation and assignment through real HTTP, ORM, and permission seams."""

    @pytest.fixture(autouse=True)
    def _configure_librenms_server(self, request, settings, monkeypatch):
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
        self.server_key = f"platform-{request.node.name}".replace("_", "-")
        with run_librenms_server() as server:
            configure_test_servers(
                settings,
                {
                    self.server_key: {
                        "librenms_url": server.url,
                        "api_token": "test-token",
                        "verify_ssl": False,
                    }
                },
            )
            self.librenms_server = server
            yield

    def _mapped_device(self, name, device_id=42):
        device = make_device(name, librenms_cf={self.server_key: {"id": device_id}})
        self.librenms_server.device_info_response(
            device_id=device_id,
            hostname=name,
            hardware=device.device_type.model,
            os="test-os",
            serial=device.serial,
            ip="198.18.0.42",
        )
        self.librenms_server.vc_inventory_callable(device_id, [], {})
        return device

    def _post(self, device, platform_name, manufacturer_id, *, after_dialog=None, **extra):
        """Open the dialog, call *after_dialog*, and post the dialog."""
        from netbox_librenms_plugin.views.imports.actions import CreatePlatformFromImportView

        request = make_view_request(
            "post",
            {
                "server_key": self.server_key,
                "platform_name": platform_name,
                "librenms_os": "test-os",
                "manufacturer": str(manufacturer_id),
                "device_pk": str(device.pk),
                **extra,
            },
            user=make_superuser(),
            HTTP_HX_REQUEST="true",
        )
        open_dialog(request, 42)
        if after_dialog is not None:
            after_dialog()
        with change_logging(request):
            return post_view(CreatePlatformFromImportView(), request, device_id=42)

    def _modal_form(self):
        """Return the fields that the Create Platform form of the import modal posts now."""
        from netbox_librenms_plugin.tests.view_test_helpers import module_tab_forms
        from netbox_librenms_plugin.views.imports.actions import CreatePlatformFromImportView

        user, data = make_superuser(), {"server_key": self.server_key}
        data |= shown_values(user, 42, data)
        request = make_view_request("get", data, user=user, HTTP_HX_REQUEST="true")
        html = get_view(CreatePlatformFromImportView(), request, device_id=42).content.decode()
        (form,) = [form for form in module_tab_forms(html).forms if "platform_name" in form["fields"]]
        return form["fields"]

    def _post_form(self, fields, platform_name, manufacturer_id):
        from netbox_librenms_plugin.views.imports.actions import CreatePlatformFromImportView

        data = {**fields, "platform_name": platform_name, "manufacturer": str(manufacturer_id)}
        request = make_view_request("post", data, user=make_superuser(), HTTP_HX_REQUEST="true")
        with change_logging(request):
            return post_view(CreatePlatformFromImportView(), request, device_id=42)

    def test_the_modal_form_assigns_the_platform_to_the_device_that_it_shows(self):
        from dcim.models import Platform

        target = self._mapped_device("platform-form-target")

        self._post_form(self._modal_form(), "Form Target OS", target.device_type.manufacturer_id)

        target.refresh_from_db()
        assert target.platform == Platform.objects.get(name="Form Target OS")

    @staticmethod
    def _assert_shown_changed(response):
        from html import unescape

        from netbox_librenms_plugin.views.imports.shown import SHOWN_CHANGED

        assert response.headers.get("HX-Reswap") == "none"
        assert SHOWN_CHANGED in unescape(response.content.decode())

    def test_a_form_that_shows_no_target_assigns_no_platform_to_a_later_match(self):
        """The modal showed no object, so a Device that the live read matches later refuses the form."""
        from dcim.models import Manufacturer, Platform

        self.librenms_server.device_info_response(device_id=42, hostname="platform-late-match", os="test-os", ip="")
        self.librenms_server.vc_inventory_callable(42, [], {})
        fields = self._modal_form()
        late = make_device("platform-late-match")
        manufacturer = Manufacturer.objects.get(pk=late.device_type.manufacturer_id)

        self._assert_shown_changed(self._post_form(fields, "Late Match OS", manufacturer.pk))

        late.refresh_from_db()
        assert not Platform.objects.filter(name="Late Match OS").exists()
        assert late.platform is None

    def test_a_virtual_machine_with_the_pk_of_the_shown_device_gets_no_platform(self):
        """The modal showed a Device; the live read now matches a VirtualMachine that has the same pk."""
        from dcim.models import Platform
        from virtualization.models import Cluster, ClusterType, VirtualMachine

        target = self._mapped_device("platform-pk-device")
        fields = self._modal_form()
        seed_stored_mapping_row(target, None)
        cluster_type, _ = ClusterType.objects.get_or_create(name="Platform pk type", slug="platform-pk-type")
        cluster = Cluster.objects.create(name="Platform pk cluster", type=cluster_type)
        vm = VirtualMachine.objects.create(pk=target.pk, name="platform-pk-vm", cluster=cluster, status="active")
        seed_mapping(vm, self.server_key, own=42)

        self._assert_shown_changed(self._post_form(fields, "Shared Pk OS", target.device_type.manufacturer_id))

        vm.refresh_from_db()
        target.refresh_from_db()
        assert not Platform.objects.filter(name="Shared Pk OS").exists()
        assert (vm.platform, target.platform) == (None, None)

    def test_an_invalid_legacy_target_rolls_back_the_platform_and_reports_the_refusal(self):
        """A refused assignment rolls the new platform back with it and returns an error instead of a success swap."""
        from html import unescape

        from dcim.models import Device, Platform

        target = self._mapped_device("platform-legacy-target")
        manufacturer = target.device_type.manufacturer
        Device.objects.filter(pk=target.pk).update(rack=None, position=1, face="front")

        response = self._post(target, "Legacy Target OS", manufacturer.pk)

        assert not Platform.objects.filter(name="Legacy Target OS").exists()
        target.refresh_from_db()
        assert target.platform is None
        assert "assign platform 'Legacy Target OS' to the device" in unescape(response.content.decode())
        assert b"htmx-modal-content" not in response.content

    def test_invalid_manufacturer_id_is_rejected(self):
        from dcim.models import Manufacturer, Platform

        target = self._mapped_device("platform-missing-manufacturer-target")
        missing_pk = (Manufacturer.objects.order_by("-pk").values_list("pk", flat=True).first() or 0) + 1000

        response = self._post(target, "Missing Manufacturer OS", missing_pk)

        assert b"Selected manufacturer not found" in response.content
        assert not Platform.objects.filter(name="Missing Manufacturer OS").exists()

    @pytest.mark.parametrize("live_serial", ["PLATFORM-NEW-SERIAL", None, "missing"], ids=["other", "null", "missing"])
    def test_replaced_hardware_behind_the_librenms_id_gets_no_platform_on_the_old_serial_holder(self, live_serial):
        """The dialog matched the target by its serial; the live read that decides the target reports another or none."""
        target = make_device("platform-serial-target", serial="PLATFORM-OLD-SERIAL")

        def register(serial):
            self.librenms_server.device_info_response(
                device_id=42, hostname="platform-serial-source", os="test-os", serial=serial, ip="198.18.0.42"
            )

        def replace_hardware():
            register(None if live_serial == "missing" else live_serial)
            if live_serial == "missing":
                _status, body = self.librenms_server.routes["/api/v0/devices/42"]
                del body["devices"][0]["serial"]

        register(target.serial)
        self.librenms_server.vc_inventory_callable(42, [], {})

        response = self._post(
            target, "Replacement OS", target.device_type.manufacturer_id, after_dialog=replace_hardware
        )

        assert SHOWN_CHANGED in response.content.decode()
        target.refresh_from_db()
        assert target.platform is None

    @pytest.mark.parametrize("status", [404, 500], ids=["absent", "unavailable"])
    def test_a_failed_live_read_assigns_nothing_and_says_why(self, status):
        """A confirmed absence is reported as such; a LibreNMS failure is no absence. Both drop the cached row."""
        from html import unescape

        from django.core.cache import cache

        from netbox_librenms_plugin.import_utils.cache import get_import_device_cache_key
        from netbox_librenms_plugin.import_utils.device_operations import fetch_device_with_cache
        from netbox_librenms_plugin.librenms_api import LibreNMSAPI

        target = self._mapped_device(f"platform-live-{status}")
        # The import search cached the row.
        assert fetch_device_with_cache(42, LibreNMSAPI(server_key=self.server_key)) is not None
        self.librenms_server.register("/api/v0/devices/42", {"status": "error"}, status=status)

        response = self._post(target, f"Live {status} OS", target.device_type.manufacturer_id)

        target.refresh_from_db()
        assert target.platform is None
        assert response.headers.get("HX-Reswap") == "none"
        text = unescape(response.content.decode())
        assert ("Device not found in LibreNMS." in text, "HTTP 500" in text) == (status == 404, status == 500)
        assert cache.get(get_import_device_cache_key(42, self.server_key)) is None

    def test_an_unverified_hostname_match_gets_no_platform(self):
        """Two Devices share the name; a broken serial rule stops validation before its duplicate check."""
        from dcim.models import Device, Site

        from netbox_librenms_plugin.tests.test_coverage_device_operations import _member_of_a_broken_rule_vendor

        first = make_device("platform-unverified-node", serial="FIRST-PLATFORM")
        other_site = Site.objects.create(name="platform-unverified-site", slug="platform-unverified-site")
        Device.objects.create(
            name=first.name, device_type=first.device_type, role=first.role, site=other_site, status="active"
        )
        for device in Device.objects.filter(name=first.name):
            _member_of_a_broken_rule_vendor(device, f"platform-unverified-{device.pk}")
        self.librenms_server.device_info_response(
            device_id=42, hostname=first.name, os="test-os", serial="REAL-PLATFORM", ip=""
        )
        self.librenms_server.vc_inventory_callable(42, [], {})

        first.refresh_from_db()

        # The platform has the manufacturer of the device's type, so only the unverified match can refuse it.
        self._post(first, "Unverified OS", first.device_type.manufacturer_id)

        assert not Device.objects.filter(name=first.name, platform__isnull=False).exists()

    @pytest.mark.parametrize(
        ("refusal", "text"),
        [
            ("unavailable-serial", "PLATFORM-UNAVAILABLE-SERIAL-SN"),
            ("shared-serial", "Multiple NetBox devices share serial"),
            ("shared-id", "matches more than one existing NetBox record"),
        ],
    )
    def test_a_row_whose_validation_refuses_every_match_creates_no_platform(self, refusal, text):
        """No match is certain, so the validation cannot name the assignment target; the platform is not created."""
        from html import unescape

        from dcim.models import Platform

        from netbox_librenms_plugin.tests.test_coverage_device_operations import _stray_chassis_member

        serial = f"PLATFORM-{refusal.upper()}-SN"
        if refusal == "unavailable-serial":
            # The serial is on a member whose chassis names a master outside it.
            holder = _stray_chassis_member("platform-unavailable", serial)
        elif refusal == "shared-serial":
            holder = make_device("platform-shared-serial-a", serial=serial)
            make_device("platform-shared-serial-b", serial=serial)
        else:
            holder = make_device("platform-shared-id-a", librenms_cf={self.server_key: {"id": 42}})
            make_device("platform-shared-id-b", librenms_cf={self.server_key: {"id": 42}})
        self.librenms_server.device_info_response(
            device_id=42, hostname=f"platform-{refusal}-row", os="test-os", serial=serial, ip=""
        )
        self.librenms_server.vc_inventory_callable(42, [], {})

        response = self._post(holder, f"Refused {refusal} OS", holder.device_type.manufacturer_id, device_pk="")

        assert text in unescape(response.content.decode())
        assert response.headers.get("HX-Reswap") == "none"
        assert not Platform.objects.filter(name=f"Refused {refusal} OS").exists()

    def test_an_id_match_whose_validation_stopped_at_an_error_creates_no_platform(self, monkeypatch):
        """The LibreNMS ID proves the match, but an error stops validation before the assignment is checked."""
        from html import unescape

        from dcim.models import Platform
        from django.db import DatabaseError

        from netbox_librenms_plugin.import_utils import device_operations

        target = self._mapped_device("platform-stopped-target")

        def failing_platform_assessment(*args, **kwargs):
            raise DatabaseError("platform read failed")

        monkeypatch.setattr(device_operations, "assess_platform", failing_platform_assessment)

        response = self._post(target, "Stopped OS", target.device_type.manufacturer_id)

        assert device_operations.VALIDATION_ERROR_ISSUE_PREFIX in unescape(response.content.decode())
        assert response.headers.get("HX-Reswap") == "none"
        assert not Platform.objects.filter(name="Stopped OS").exists()
        target.refresh_from_db()
        assert target.platform is None

    def test_a_live_row_that_names_another_device_gets_no_platform_on_the_shown_target(self):
        """The dialog matched one Device by the hostname; the live row for the same LibreNMS ID now names another."""
        shown_target = make_device("platform-host-shown")
        live_target = make_device("platform-host-live")

        def register(hostname):
            self.librenms_server.device_info_response(device_id=42, hostname=hostname, os="test-os", ip="198.18.0.42")

        register(shown_target.name)
        self.librenms_server.vc_inventory_callable(42, [], {})

        response = self._post(
            shown_target,
            "Renamed Host OS",
            shown_target.device_type.manufacturer_id,
            after_dialog=lambda: register(live_target.name),
        )

        assert SHOWN_CHANGED in response.content.decode()
        shown_target.refresh_from_db()
        live_target.refresh_from_db()
        assert (shown_target.platform, live_target.platform) == (None, None)

    def test_device_platform_manufacturer_match_assigns_and_renders_updates(self):
        from dcim.models import Platform

        target = self._mapped_device("platform-manufacturer-match-target")

        response = self._post(target, "Matching OS", target.device_type.manufacturer_id)

        platform = Platform.objects.get(name="Matching OS")
        target.refresh_from_db()
        assert target.platform_id == platform.pk
        assert_update_logged(target, "platform", None, platform.pk)
        assert response.status_code == 200
        assert b' id="htmx-modal-content"' in response.content
        assert b"hx-swap-oob" in response.content

    def test_tracking_also_creates_the_version_platform_and_assigns_it(self):
        from dcim.models import Platform

        from netbox_librenms_plugin.models import LibreNMSSettings

        LibreNMSSettings.objects.update_or_create(pk=1, defaults={"platform_version_tracking": True})
        target = self._mapped_device("platform-tracked-target")
        self.librenms_server.device_info_response(
            device_id=42,
            hostname=target.name,
            hardware=target.device_type.model,
            os="test-os",
            serial=target.serial,
            ip="198.18.0.42",
            version="17.3.1",
        )

        self._post(target, "Tracked OS", target.device_type.manufacturer_id, librenms_version="17.3.1")

        os_platform = Platform.objects.get(name="Tracked OS")
        target.refresh_from_db()
        assert target.platform.name == "Tracked OS 17.3.1"
        assert target.platform.parent == os_platform
        assert target.platform.manufacturer == os_platform.manufacturer

    def test_the_assignment_change_record_keeps_the_previous_platform(self, client):
        from core.models import ObjectChange
        from dcim.models import Device, Platform
        from django.contrib.contenttypes.models import ContentType

        target = self._mapped_device("platform-change-record-target")
        previous = Platform.objects.create(
            name="Previous OS", slug="previous-os", manufacturer=target.device_type.manufacturer
        )
        Device.objects.filter(pk=target.pk).update(platform=previous)

        response = self._client_post(client, target, "Replacement OS")

        assert response.status_code == 200
        replacement = Platform.objects.get(name="Replacement OS")
        change = ObjectChange.objects.get(
            changed_object_type=ContentType.objects.get_for_model(Device), changed_object_id=target.pk
        )
        assert change.prechange_data is not None
        assert (change.prechange_data["platform"], change.postchange_data["platform"]) == (
            previous.pk,
            replacement.pk,
        )

    def _client_post(self, client, device, platform_name):
        """Post the modal form through the whole request stack, the lock-conflict middleware included."""
        client.force_login(make_superuser("platform-lock-user"))
        return client.post(
            url_for("plugins:netbox_librenms_plugin:create_platform_from_import", kwargs={"device_id": 42}),
            with_shown(
                client,
                42,
                {
                    "server_key": self.server_key,
                    "platform_name": platform_name,
                    "manufacturer": str(device.device_type.manufacturer_id),
                },
            ),
            HTTP_HX_REQUEST="true",
        )

    @transactional_db_with_all_apps()
    def test_a_lock_conflict_on_the_assignment_retries_and_assigns_the_platform(self, client):
        """The first attempt meets the subject's row lock; the second attempt creates the platform and assigns it."""
        from dcim.models import Device, Platform
        from django.db import connection

        target = self._mapped_device("platform-lock-retry-target")
        locks = []
        with second_connection() as other:
            lock_row(other, Device, target.pk)

            def release_before_the_second_lock(execute, sql, params, many, context):
                is_lock = sql.startswith("SELECT") and '"dcim_device"' in sql and "FOR UPDATE" in sql
                if is_lock and params and target.pk in params:
                    locks.append(sql)
                    if len(locks) == 2:
                        other.rollback()
                return execute(sql, params, many, context)

            with connection.execute_wrapper(release_before_the_second_lock), lock_timeout(200):
                response = self._client_post(client, target, "Retried OS")

        assert len(locks) == 2
        platform = Platform.objects.get(name="Retried OS")
        target.refresh_from_db()
        assert target.platform_id == platform.pk
        assert b' id="htmx-modal-content"' in response.content

    @transactional_db_with_all_apps()
    def test_lock_conflicts_on_both_attempts_commit_no_platform_so_a_retry_works(self, client):
        from dcim.models import Device, Platform

        target = self._mapped_device("platform-lock-exhausted-target")
        with second_connection() as other:
            lock_row(other, Device, target.pk)
            with lock_timeout(200):
                response = self._client_post(client, target, "Busy OS")

        assert response.status_code == 200
        assert TRY_AGAIN_MESSAGE in response.content.decode()
        assert not Platform.objects.filter(name="Busy OS").exists()

        self._client_post(client, target, "Busy OS")

        target.refresh_from_db()
        assert target.platform_id == Platform.objects.get(name="Busy OS").pk


@pytest.mark.django_db
class TestBulkImportRunsInlineWithoutWorkers:
    """
    A background import with no RQ worker runs inline and says so as information.

    The wording matters: this notice sits beside the per-row success toast, so a warning-level
    "no workers available" reads as a failed import when the rows actually imported.
    """

    @staticmethod
    def _view(settings, server_key, server_url):
        from netbox_librenms_plugin.views.imports.actions import BulkImportDevicesView

        configure_test_servers(
            settings,
            {server_key: {"librenms_url": server_url, "api_token": "test-token", "verify_ssl": False}},
        )
        return BulkImportDevicesView()

    def test_the_fallback_is_reported_as_information(self, settings, monkeypatch):
        """Only the RQ worker registry is faked; the view, the import and the DB are real."""
        from unittest.mock import patch

        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
        server_key = "bulk-no-workers"
        existing = make_device("fallback-existing")
        user = make_superuser("bulk-no-workers-user")

        with run_librenms_server() as server:
            server.device_info_response(
                device_id=1,
                hostname=existing.name,
                serial="fallback-serial",
                ip="198.18.4.1",
            )
            view = self._view(settings, server_key, server.url)
            request = make_view_request(
                "post",
                {"server_key": server_key, "select": ["1"], "use_background_job": "on"},
                user=user,
            )
            with patch("utilities.rqworker.get_workers_for_queue", return_value=0):
                response = post_view(view, request)

        assert response.status_code == 302
        infos = view_message_texts(request, "info")
        # Precondition: the request really took the synchronous path, not the job path.
        assert not any("Import job started" in message for message in infos)
        assert any("directly instead of in the background" in message for message in infos)
        # The notice must not arrive as a warning, and must not use the old failure-sounding wording.
        every_message = infos + view_message_texts(request, "warning") + view_message_texts(request, "error")
        assert not any("no workers" in message.lower() for message in every_message)


@pytest.mark.django_db
class TestBulkImportDevicesViewCollisionGate:
    """The direct-import view re-runs the collision check the confirm preview can be bypassed on."""

    @staticmethod
    def _make_view(settings, server_key, server_url="https://librenms.example.test"):
        from netbox_librenms_plugin.views.imports.actions import BulkImportDevicesView

        configure_test_servers(
            settings,
            {
                server_key: {
                    "librenms_url": server_url,
                    "api_token": "test-token",
                    "verify_ssl": False,
                }
            },
        )
        return BulkImportDevicesView()

    @staticmethod
    def _device_import_user(username):
        from dcim.models import Device

        return make_view_user(
            username,
            [("view", Device), ("add", Device), ("change", Device)],
        )

    def test_clean_batch_passes_gate_and_imports(self, settings, monkeypatch):
        """Two rows resolving to distinct real devices clear the gate and reach the importer."""
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
        server_key = "bulk-collision-clean"
        clean_a = make_device("gate-clean-a")
        clean_b = make_device("gate-clean-b")
        user = self._device_import_user("bulk-collision-clean-user")
        with run_librenms_server() as server:
            server.device_info_response(
                device_id=1,
                hostname=clean_a.name,
                serial="gate-clean-serial-a",
                ip="198.18.1.1",
            )
            server.device_info_response(
                device_id=2,
                hostname=clean_b.name,
                serial="gate-clean-serial-b",
                ip="198.18.1.2",
            )
            view = self._make_view(settings, server_key, server.url)
            request = make_view_request(
                "post",
                {"server_key": server_key, "select": ["1", "2"]},
                user=user,
            )
            response = post_view(view, request)

        assert view_message_texts(request, "warning") == ["Skipped 2 existing devices"]
        assert response.status_code == 302
        assert (
            response["Location"]
            == f"{url_for('plugins:netbox_librenms_plugin:librenms_import')}?server_key={server_key}"
        )

    def test_colliding_batch_non_htmx_message_is_object_neutral(self, settings, monkeypatch):
        """The non-HTMX collision message uses ``NetBox object`` for batches that can contain VMs."""
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
        server_key = "bulk-collision-neutral-message"
        colliding_device = make_device("gate-collide-plain")
        user = self._device_import_user("bulk-collision-neutral-message-user")
        # No HX-Request header → the messages.error + redirect branch.
        with run_librenms_server() as server:
            server.device_info_response(
                device_id=1,
                hostname=colliding_device.name,
                serial="",
                ip="198.18.1.10",
            )
            server.device_info_response(
                device_id=2,
                hostname=colliding_device.name,
                serial="",
                ip="198.18.1.11",
            )
            view = self._make_view(settings, server_key, server.url)
            request = make_view_request(
                "post",
                {"server_key": server_key, "select": ["1", "2"]},
                user=user,
            )
            before = type(colliding_device).objects.count()
            response = post_view(view, request)

        assert type(colliding_device).objects.count() == before
        errors = view_message_texts(request, "error")
        assert len(errors) == 1
        toast = errors[0]
        assert "NetBox object" in toast
        assert "NetBox device" not in toast
        assert "colliding device" not in toast
        assert response.status_code == 302
        assert (
            response["Location"]
            == f"{url_for('plugins:netbox_librenms_plugin:librenms_import')}?server_key={server_key}"
        )


# ---------------------------------------------------------------------------
# AddAsOOBView / PromoteToHostView — generic "oob" sentinel regression tests
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestAddAsOOBViewGenericSentinel:
    """AddAsOOBView must not return HTTP 400 when oob_candidate.type == "oob"."""

    def test_generic_oob_sentinel_accepted_by_attach_oob(self):
        """attach_oob must not raise ValueError for oob_type='oob'."""
        from netbox_librenms_plugin.tests.mapping_fixtures import oob_change

        obj = make_device("generic-oob-storage", librenms_cf={"default": {"id": 10}})

        # Previously this raised ValueError("does not match any known OOB type")
        # → AddAsOOBView returned HTTP 400 "Invalid OOB data: ..."
        entry = oob_change(obj, "default", 55, oob_type="oob").after.server("default")
        assert entry.oob_recorded
        assert entry.oob_type == "oob"

    def test_a_legacy_id_is_refused_on_oob_attach(self):
        """A bare ID is valid on every server, so the attach does not scope it to one: the user converts it first."""
        from netbox_librenms_plugin.tests.mapping_fixtures import oob_change

        obj = make_device("legacy-oob-storage", librenms_cf=42)

        with pytest.raises(ValueError, match="convert the legacy"):
            oob_change(obj, "default", 55, oob_type="idrac")
        assert stored_mapping_for_test(obj) == 42

    def test_generic_sentinel_from_detection_layer_flows_to_storage(self):
        """The generic 'oob' sentinel that _detect_serial_match_role produces (see TestDetectSerialMatchRole) is accepted by attach_oob and stored."""
        from netbox_librenms_plugin.tests.mapping_fixtures import oob_change

        # The 'oob' sentinel is REAL production output (verified against _detect_serial_match_role
        # in test_coverage_device_operations.py); here we only assert storage accepts it — no
        # inline reimplementation of the production fallback chain to drift against.
        obj = make_device("detected-oob-storage", librenms_cf={"default": {"id": 99}})

        entry = oob_change(obj, "default", 42, oob_type="oob").after.server("default")  # must not raise
        assert (entry.oob_id, entry.oob_type) == (42, "oob")


@pytest.mark.django_db
class TestAttachOOBGenericSentinel:
    """attach_oob must accept the generic "oob" sentinel oob_type."""

    def test_promote_generic_oob_sentinel_accepted_by_attach_oob(self):
        """The generic 'oob' sentinel from the promote path's existing_oob_type fallback must not raise in attach_oob."""
        from netbox_librenms_plugin.tests.mapping_fixtures import oob_change

        obj = make_device("promoted-oob-storage", librenms_cf={"default": {"id": 10}})

        # 'oob' is the promote path's real `existing_oob_from_name or "oob"` fallback (production
        # output); this asserts only that storage accepts it. Previously the setter raised
        # ValueError("oob_type 'oob' does not match any known OOB type") here.
        assert oob_change(obj, "default", 7, oob_type="oob").after.server("default").oob_type == "oob"


@pytest.mark.django_db
class TestAddAsOOBViewPost:
    """View-level tests for AddAsOOBView.post() — HTTP interface + OOB sentinel regression."""

    @pytest.fixture(autouse=True)
    def _configure_librenms_server(self, request, settings, monkeypatch):
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
        self.server_key = f"add-oob-{request.node.name}".replace("_", "-").replace("[", "-").replace("]", "")
        with run_librenms_server() as server:
            configure_test_servers(
                settings,
                {
                    self.server_key: {
                        "librenms_url": server.url,
                        "api_token": "test-token",
                        "verify_ssl": False,
                    }
                },
            )
            self.librenms_server = server
            yield

    def _make_view(self):
        from netbox_librenms_plugin.librenms_api import LibreNMSAPI
        from netbox_librenms_plugin.views.imports.actions import AddAsOOBView

        view = AddAsOOBView()
        view._librenms_api = LibreNMSAPI(server_key=self.server_key)
        return view

    def _register_oob_device(self, device_id, hostname, *, serial, ip=ROW_ADDRESS, generic=False):
        self.librenms_server.device_info_response(
            device_id=device_id,
            hostname=hostname,
            hardware="Test chassis" if generic else "Test OOB controller",
            os="ios" if generic else "idrac",
            serial=serial,
            ip=ip,
        )
        self.librenms_server.vc_inventory_callable(device_id, [], {})

    @staticmethod
    def _device_writer(username, extra_perms=()):
        from dcim.models import Device

        return make_view_user(username, [("change", Device), *extra_perms])

    def test_missing_existing_device_id_returns_htmx_error(self):
        """POST without existing_device_id returns HTMX error."""
        view = self._make_view()
        request = make_view_request(
            "post",
            {"server_key": self.server_key},
            user=make_view_user("oob-missing-device-user", []),
            HTTP_HX_REQUEST="true",
        )

        response = post_view(view, request, device_id=1)

        assert response.status_code == 200
        assert b"Missing existing_device_id" in response.content
        assert response["HX-Reswap"] == "none"

    @pytest.mark.parametrize("htmx", [False, True], ids=["regular", "htmx"])
    def test_write_permission_denied_returns_error(self, htmx):
        """When write permission is denied, view returns that error immediately."""
        from dcim.models import Device
        from django.urls import get_script_prefix

        view = self._make_view()
        existing_device = make_device(
            "oob-denied-host",
            serial="OOB-DENIED-SERIAL",
            librenms_cf={self.server_key: {"id": 10}},
        )
        self._register_oob_device(17, "oob-denied-controller", serial=existing_device.serial)
        user = make_view_user(
            f"oob-denied-{'htmx' if htmx else 'regular'}-user",
            [("change", Device)],
            plugin_write=False,
        )
        factory_kwargs = {"HTTP_HX_REQUEST": "true"} if htmx else {}
        request = make_view_request(
            "post",
            {"server_key": self.server_key, "existing_device_id": str(existing_device.pk)},
            user=user,
            **factory_kwargs,
        )
        device_count = Device.objects.count()

        response = post_view(view, request, device_id=17)

        if htmx:
            assert response.status_code == 200
            assert response.content == b""
            assert response["HX-Redirect"] == get_script_prefix()
        else:
            assert response.status_code == 302
            assert response["Location"] == get_script_prefix()
        assert view_message_texts(request, "error") == ["You do not have permission to perform this action."]
        assert Device.objects.count() == device_count
        reloaded = Device.objects.get(pk=existing_device.pk)
        assert stored_mapping_for_test(reloaded)[self.server_key] == {"id": 10}

    def test_invalid_existing_device_id_returns_htmx_error(self):
        """POST with a non-integer existing_device_id returns HTMX error — the failure is the int() conversion, which raises before any ORM lookup, so the manager is never hit."""
        view = self._make_view()
        request = make_view_request(
            "post",
            {"server_key": self.server_key, "existing_device_id": "not-a-number"},
            user=self._device_writer("oob-invalid-device-user"),
            HTTP_HX_REQUEST="true",
        )

        # int("not-a-number") fails before the real restricted queryset can fetch a row.
        response = post_view(view, request, device_id=1)

        assert response.status_code == 200
        assert b"Existing device not found" in response.content
        assert response["HX-Reswap"] == "none"

    def test_device_does_not_exist_returns_htmx_error(self):
        """POST with an existing_device_id that isn't in the DB returns HTMX error — driven by a real ORM miss on an absent pk, not a stubbed manager raising DoesNotExist."""
        view = self._make_view()
        request = make_view_request(
            "post",
            {"server_key": self.server_key, "existing_device_id": "987654321"},
            user=self._device_writer("oob-missing-row-user"),
            HTTP_HX_REQUEST="true",
        )

        response = post_view(view, request, device_id=1)

        assert response.status_code == 200
        assert b"Existing device not found" in response.content
        assert response["HX-Reswap"] == "none"

    def test_no_oob_candidate_in_validation_returns_htmx_error(self):
        """When validation has no oob_candidate, view returns an HTMX error."""
        view = self._make_view()
        existing_device = make_device("oob-nocand")
        self.librenms_server.device_info_response(
            device_id=99,
            hostname=existing_device.name,
            hardware="Test chassis",
            os="ios",
            serial="",
            ip=ROW_ADDRESS,
        )
        self.librenms_server.vc_inventory_callable(99, [], {})
        request = make_view_request(
            "post",
            {"server_key": self.server_key, "existing_device_id": str(existing_device.pk)},
            user=self._device_writer("oob-no-candidate-user"),
            HTTP_HX_REQUEST="true",
        )

        response = post_view(view, request, device_id=99)

        assert response.status_code == 200
        assert NOT_OFFERED in response.content.decode()
        assert response["HX-Reswap"] == "none"

    def test_device_id_mismatch_returns_htmx_error(self):
        """When oob_candidate device pk does not match existing_device_id, returns HTMX error."""
        view = self._make_view()
        existing_device = make_device(
            "oob-existing",
            librenms_cf={self.server_key: {"id": 10}},
        )
        # The real serial match resolves the OOB candidate to a different device.
        other_device = make_device("oob-other", serial="OOB-MISMATCH-SERIAL")
        self._register_oob_device(50, "oob-other-controller", serial=other_device.serial)
        request = make_view_request(
            "post",
            {"server_key": self.server_key, "existing_device_id": str(existing_device.pk)},
            user=self._device_writer("oob-device-mismatch-user"),
            HTTP_HX_REQUEST="true",
        )

        response = post_view(view, request, device_id=50)

        assert response.status_code == 200
        assert b"mismatch" in response.content.lower() or b"Device ID mismatch" in response.content
        assert response["HX-Reswap"] == "none"

    def test_legacy_librenms_id_returns_htmx_error(self):
        """Device with legacy bare-int librenms_id is rejected with convert-first message."""
        view = self._make_view()
        # Legacy bare-int librenms_id (not the expected per-server dict structure).
        existing_device = make_device("oob-legacy", serial="OOB-LEGACY-SERIAL", librenms_cf=42)
        self._register_oob_device(77, "oob-legacy-controller", serial=existing_device.serial)
        request = make_view_request(
            "post",
            {"server_key": self.server_key, "existing_device_id": str(existing_device.pk)},
            user=self._device_writer("oob-legacy-user"),
            HTTP_HX_REQUEST="true",
        )

        response = post_view(view, request, device_id=77)

        assert response.status_code == 200
        assert b"legacy" in response.content.lower()
        assert response["HX-Reswap"] == "none"

    def test_a_failed_merge_peer_lookup_attaches_nothing(self, monkeypatch):
        """The hostname names A and the serial names B; a failed lookup of B leaves the match unverified."""
        from dcim.models import Device
        from django.db import DatabaseError

        from netbox_librenms_plugin.import_utils import device_operations

        view = self._make_view()
        host = make_device("merge-peer-fail-host", librenms_cf={self.server_key: {"id": 10}})
        make_device("merge-peer-fail-peer", serial="MERGE-PEER-FAIL-SN")
        self._register_oob_device(96, host.name, serial="MERGE-PEER-FAIL-SN")
        resolve_device = device_operations.resolve_device

        def failing_peer_lookup(serial, **kwargs):
            if kwargs.get("exclude_pks"):
                raise DatabaseError("peer lookup failed")
            return resolve_device(serial, **kwargs)

        monkeypatch.setattr(device_operations, "resolve_device", failing_peer_lookup)
        request = make_view_request(
            "post",
            {"server_key": self.server_key, "existing_device_id": str(host.pk)},
            user=self._device_writer("merge-peer-fail-user"),
            HTTP_HX_REQUEST="true",
        )

        response = post_view(view, request, device_id=96)

        assert device_operations.VALIDATION_ERROR_ISSUE_PREFIX in response.content.decode()
        assert response["HX-Reswap"] == "none"
        assert read_mapping(Device.objects.get(pk=host.pk)).oob_id(self.server_key) is None

    def test_an_unavailable_merge_peer_lookup_attaches_nothing(self):
        """The hostname names A; the serial is on a member whose chassis names a master outside it."""
        from dcim.models import Device

        from netbox_librenms_plugin.import_utils.device_operations import (
            serial_unavailable_issue,
            validate_device_for_import,
        )
        from netbox_librenms_plugin.serial_identity import UNAVAILABLE_MASTER_LINK
        from netbox_librenms_plugin.tests.test_coverage_device_operations import _stray_chassis_member

        view = self._make_view()
        host = make_device("merge-peer-unavailable-host", librenms_cf={self.server_key: {"id": 10}})
        _stray_chassis_member("merge-peer-unavailable", "MERGE-PEER-UNAVAILABLE-SN")
        self._register_oob_device(97, host.name, serial="MERGE-PEER-UNAVAILABLE-SN")
        request = make_view_request(
            "post",
            {"server_key": self.server_key, "existing_device_id": str(host.pk)},
            user=self._device_writer("merge-peer-unavailable-user"),
            HTTP_HX_REQUEST="true",
        )

        response = post_view(view, request, device_id=97)

        assert "MERGE-PEER-UNAVAILABLE-SN" in response.content.decode()
        assert response["HX-Reswap"] == "none"
        assert read_mapping(Device.objects.get(pk=host.pk)).oob_id(self.server_key) is None
        validation = validate_device_for_import(
            view.librenms_api.get_device_info(97)[1], api=view.librenms_api, server_key=self.server_key
        )
        assert validation["existing_device"] == host
        assert serial_unavailable_issue("MERGE-PEER-UNAVAILABLE-SN", UNAVAILABLE_MASTER_LINK) in validation["issues"]

    def test_a_link_on_a_sibling_of_the_serial_peer_gives_an_attach_and_no_merge(self):
        """The hostname names unlinked A; the serial names member B, whose chassis master holds the host link."""
        from dcim.models import Device

        from netbox_librenms_plugin.import_utils.device_operations import validate_device_for_import
        from netbox_librenms_plugin.tests.conftest import make_virtual_chassis

        view = self._make_view()
        host = make_device("merge-owner-link-host")
        master = make_device("merge-owner-link-master", librenms_cf={self.server_key: {"id": 10}})
        member = make_device("merge-owner-link-member", serial="MERGE-OWNER-LINK-SN")
        make_virtual_chassis("merge-owner-link-chassis", master, member)
        self._register_oob_device(98, host.name, serial="MERGE-OWNER-LINK-SN")
        request = make_view_request(
            "post",
            {"server_key": self.server_key, "existing_device_id": str(host.pk)},
            user=self._device_writer("merge-owner-link-user"),
            HTTP_HX_REQUEST="true",
        )

        validation = validate_device_for_import(
            view.librenms_api.get_device_info(98)[1], api=view.librenms_api, server_key=self.server_key
        )
        assert validation["existing_device"] == host
        assert validation["merge_candidates"] is None

        post_view(view, request, device_id=98)

        assert read_mapping(Device.objects.get(pk=host.pk)).oob_id(self.server_key) == 98

    def test_libre_device_not_found_returns_htmx_error(self):
        """When get_validated_device_with_selections returns no libre_device, returns HTMX error."""
        view = self._make_view()
        existing_device = make_device("oob-nolibre")
        request = make_view_request(
            "post",
            {"server_key": self.server_key, "existing_device_id": str(existing_device.pk)},
            user=self._device_writer("oob-libre-missing-user"),
            HTTP_HX_REQUEST="true",
        )

        # The stub has no route for device 1, so the real API returns no LibreNMS device.
        response = post_view(view, request, device_id=1)

        assert response.status_code == 200
        assert "Device not found in LibreNMS." in response.content.decode()
        assert response["HX-Reswap"] == "none"

    def test_happy_path_oob_sentinel_links_and_refreshes(self):
        """End-to-end happy path with type=='oob': the real concurrency guards and ``attach_oob`` run, the link is persisted via the real ``_save_device`` / ``transaction.atomic`` + ``select_for_update`` path, and a non-error validationRefresh response is returned."""
        from dcim.models import Device

        view = self._make_view()

        # Host id 10 is already linked under this test's server key. The OOB-IP sub-flow is skipped because
        # the candidate carries no ip below.
        existing_device = make_device(
            "oob-happy",
            serial="OOB-HAPPY-SERIAL",
            librenms_cf={self.server_key: {"id": 10}},
        )

        # Distinct host id (10) vs incoming OOB controller id (17): pins that the *incoming*
        # id lands in oob.id, not a reused host id.
        self._register_oob_device(17, "controller-node", serial=existing_device.serial, generic=True)
        request = make_view_request(
            "post",
            {"server_key": self.server_key, "existing_device_id": str(existing_device.pk)},
            user=self._device_writer("oob-happy-user"),
            HTTP_HX_REQUEST="true",
        )

        response = post_view(view, request, device_id=17)

        # Non-error response on the success path.
        assert response.status_code == 200
        assert "validationRefresh" in response.get("HX-Trigger", "")
        assert b"controller-node" in response.content

        # The real attach_oob + _save_device persisted under the active key: reload from
        # the DB and confirm the incoming controller id (17) landed in oob with the generic
        # sentinel type, while the host id (10) is preserved.
        entry = stored_mapping_for_test(Device.objects.get(pk=existing_device.pk))[self.server_key]
        assert entry["id"] == 10
        assert entry["oob"] == {"id": 17, "type": "oob"}

    def test_oob_link_written_to_vc_sync_device_not_selected_member(self):
        """An OOB link matched through a non-sync virtual-chassis member is stored on the resolved sync device."""
        from dcim.models import Device, VirtualChassis

        from netbox_librenms_plugin.server_selection import get_librenms_sync_device

        view = self._make_view()

        vc = VirtualChassis.objects.create(name="vc-oob-sync")
        # Sync member: the ONLY member with a host librenms_id for this server key. It is priority 1 of
        # get_librenms_sync_device. Position 1 so it also iterates first.
        sync_member = make_device("vc-oob-sync-a", librenms_cf={self.server_key: {"id": 10}})
        sync_member.virtual_chassis = vc
        sync_member.vc_position = 1
        sync_member.save()

        # The user-selected member the modal matched as the OOB candidate: no host librenms_id
        # of its own, so it is NOT the sync device.
        selected_member = make_device("vc-oob-sync-b", serial="VC-OOB-SELECTED-SERIAL")
        selected_member.virtual_chassis = vc
        selected_member.vc_position = 2
        selected_member.save()

        # Ground truth: resolution really points from the selected member to the sync member.
        assert get_librenms_sync_device(selected_member, server_key=self.server_key).pk == sync_member.pk

        # Incoming OOB controller id 17 is distinct from host id 10.
        self._register_oob_device(17, "controller-node", serial=selected_member.serial, generic=True)
        request = make_view_request(
            "post",
            {"server_key": self.server_key, "existing_device_id": str(selected_member.pk)},
            user=self._device_writer("vc-oob-sync-user"),
            HTTP_HX_REQUEST="true",
        )
        # ip=None keeps the OOB-IP sub-flow out of scope; this test pins the linkage target only.
        response = post_view(view, request, device_id=17)

        assert response.status_code == 200
        assert "validationRefresh" in response.get("HX-Trigger", "")

        # The link landed on the SYNC member, nested under its existing host id, so readers
        # (which resolve the sync device) can see it.
        sync_reloaded = Device.objects.get(pk=sync_member.pk)
        sync_entry = read_mapping(sync_reloaded).server(self.server_key)
        assert (sync_entry.oob_id, sync_entry.oob_type) == (17, "oob")
        assert stored_mapping_for_test(sync_reloaded)[self.server_key]["id"] == 10  # host id kept
        # The selected non-sync member got NO orphan OOB link written to it.
        assert not read_mapping(Device.objects.get(pk=selected_member.pk)).has_oob(self.server_key)

    @transactional_db_with_all_apps()
    @pytest.mark.parametrize("selected_is_master", [False, True], ids=["member", "master"])
    def test_a_serial_matched_vc_member_is_held_until_the_oob_link_commits(self, client, selected_is_master):
        """A concurrent writer that holds the serial-matched member row makes the attach wait, then try again."""
        from dcim.models import Device, VirtualChassis

        tag = "master" if selected_is_master else "member"
        vc = VirtualChassis.objects.create(name=f"vc-oob-hold-{tag}")
        sync_member = make_device(f"vc-oob-hold-sync-{tag}", librenms_cf={self.server_key: {"id": 10}})
        selected = make_device(f"vc-oob-hold-selected-{tag}", serial=f"VC-OOB-HOLD-{tag}")
        Device.objects.filter(pk=sync_member.pk).update(virtual_chassis=vc, vc_position=1)
        Device.objects.filter(pk=selected.pk).update(virtual_chassis=vc, vc_position=2)
        if selected_is_master:
            VirtualChassis.objects.filter(pk=vc.pk).update(master=selected)
        self._register_oob_device(17, "controller-node", serial=selected.serial, generic=True)
        client.force_login(make_superuser(f"vc-oob-hold-user-{tag}"))
        url = url_for("plugins:netbox_librenms_plugin:device_add_as_oob", kwargs={"device_id": 17})
        data = with_shown(client, 17, {"server_key": self.server_key, "existing_device_id": str(selected.pk)})

        with second_connection() as other:
            lock_row(other, Device, selected.pk)
            with lock_timeout(200):
                response = client.post(
                    url,
                    data,
                    HTTP_HX_REQUEST="true",
                )

        assert TRY_AGAIN_MESSAGE in response.content.decode()
        assert not read_mapping(Device.objects.get(pk=sync_member.pk)).has_oob(self.server_key)

    def test_legacy_id_written_in_race_window_is_rejected_post_lock(self):
        """The locked-row check rejects a legacy ID written during the race window before OOB link promotion."""
        from dcim.models import Device

        view = self._make_view()
        existing_device = make_device(
            "oob-legacy-race",
            serial="OOB-LEGACY-RACE-SERIAL",
            librenms_cf={self.server_key: {"id": 10}},
        )
        self._register_oob_device(17, "controller-node", serial=existing_device.serial, generic=True)
        request = make_view_request(
            "post",
            {"server_key": self.server_key, "existing_device_id": str(existing_device.pk)},
            user=self._device_writer("oob-legacy-race-user"),
            HTTP_HX_REQUEST="true",
        )

        def write_legacy_mapping():
            # This lands after the real unlocked validation and before the select_for_update
            # re-fetch. The unlocked in-memory instance still carries the dict form.
            seed_stored_mapping_row(existing_device, 42)

        response = _post_after_step(view, request, 17, write_legacy_mapping)

        assert response.status_code == 200
        assert b"legacy" in response.content.lower()
        assert response["HX-Reswap"] == "none"
        # The universal-fallback id was NOT silently namespaced under one server.
        assert stored_mapping_for_test(Device.objects.get(pk=existing_device.pk)) == 42

    @pytest.mark.parametrize("change", ["hidden-duplicate", "target-serial-changed"])
    def test_a_serial_match_that_no_longer_holds_under_the_lock_refuses_the_attach(self, change):
        from dcim.models import Device

        from netbox_librenms_plugin.views.imports.offers import ATTACH_BASIS_LOST

        _seed_decorated_serial_rule()
        view = self._make_view()
        existing_device = make_device(
            f"oob-serial-lost-{change}", serial="OOB-SERIAL-LOST", librenms_cf={self.server_key: {"id": 10}}
        )
        self._register_oob_device(17, "controller-node", serial=existing_device.serial, generic=True)
        user = make_view_user(
            f"oob-serial-lost-{change}-user",
            [("change", Device)],
            constraints=_hidden_twin_scope(change, existing_device),
        )
        request = make_view_request(
            "post",
            {"server_key": self.server_key, "existing_device_id": str(existing_device.pk)},
            user=user,
            HTTP_HX_REQUEST="true",
        )

        response = _post_at_the_first_lock(view, request, 17, _serial_match_lost(existing_device, change, user))

        assert response["HX-Reswap"] == "none"
        assert ATTACH_BASIS_LOST.encode() in response.content
        assert f"{existing_device.name}-twin".encode() not in response.content
        assert stored_mapping_for_test(Device.objects.get(pk=existing_device.pk)) == {self.server_key: {"id": 10}}

    def test_existing_different_oob_ip_kept_but_user_warned(self):
        """A different existing oob_ip is kept, but a deferred WARNING tells the user it was not changed."""
        from dcim.models import Device

        view = self._make_view()
        # Real device already carrying an OOB IP (10.50.50.50) on one of its interfaces.
        existing_device = make_device(
            "oob-haship",
            serial="OOB-HAS-IP-SERIAL",
            librenms_cf={self.server_key: {"id": 10}},
        )
        iface = make_interface(existing_device, "mgmt0")
        existing_ip = make_ip("10.50.50.50/24", assigned_object=iface)
        existing_device.oob_ip = existing_ip
        existing_device.save()
        assert existing_device.oob_ip_id is not None

        # Incoming OOB controller carries a DIFFERENT ip (10.99.99.9).
        self._register_oob_device(
            17,
            "controller-node",
            serial=existing_device.serial,
            ip="10.99.99.9",
            generic=True,
        )
        request = make_view_request(
            "post",
            {"server_key": self.server_key, "existing_device_id": str(existing_device.pk)},
            user=self._device_writer("oob-existing-ip-user"),
            HTTP_HX_REQUEST="true",
        )

        response = post_view(view, request, device_id=17)

        assert response.status_code == 200
        # The OOB link still committed (the attach itself succeeds)…
        entry = stored_mapping_for_test(Device.objects.get(pk=existing_device.pk))[self.server_key]
        assert entry["oob"] == {"id": 17, "type": "oob"}
        # …the existing oob_ip was NOT overwritten…
        assert Device.objects.get(pk=existing_device.pk).oob_ip_id == existing_ip.pk
        # …and a deferred WARNING naming both the un-applied controller IP and the kept one
        # was surfaced through the real messages framework.
        warnings = view_message_texts(request, "warning")
        assert len(warnings) == 1
        assert "10.99.99.9" in warnings[0] and "10.50.50.50" in warnings[0]

    def test_existing_oob_ip_equal_in_different_textual_form_no_warning(self):
        """An existing OOB IP equal to the controller's — just a different IPv6 textual form — must NOT warn."""
        from dcim.models import Device

        view = self._make_view()
        # Existing OOB IP stored in COMPRESSED IPv6 form.
        existing_device = make_device(
            "oob-samehost-v6",
            serial="OOB-SAME-HOST-V6-SERIAL",
            librenms_cf={self.server_key: {"id": 10}},
        )
        iface = make_interface(existing_device, "mgmt0")
        existing_ip = make_ip("2001:db8::1/64", assigned_object=iface)
        existing_device.oob_ip = existing_ip
        existing_device.save()

        # Controller reports the SAME address in fully-EXPANDED form (textually different, same host).
        self._register_oob_device(
            17,
            "controller-node",
            serial=existing_device.serial,
            ip="2001:0db8:0000:0000:0000:0000:0000:0001",
            generic=True,
        )
        request = make_view_request(
            "post",
            {"server_key": self.server_key, "existing_device_id": str(existing_device.pk)},
            user=self._device_writer("oob-same-host-v6-user"),
            HTTP_HX_REQUEST="true",
        )

        response = post_view(view, request, device_id=17)

        assert response.status_code == 200
        # The OOB link still committed, the existing oob_ip kept…
        assert Device.objects.get(pk=existing_device.pk).oob_ip_id == existing_ip.pk
        # …and NO "different OOB IP" warning was surfaced (the addresses are the same host).
        warnings = view_message_texts(request, "warning")
        assert not any("different OOB IP" in body for body in warnings), warnings

    @pytest.mark.parametrize("superuser", [True, False], ids=["superuser", "writer"])
    def test_an_oob_ip_that_fails_validation_is_reported_and_left_unchanged(self, superuser):
        """NetBox refuses a broadcast address on an interface; the link commits and the address stays as it was."""
        from dcim.models import Device, Interface
        from ipam.models import IPAddress

        view = self._make_view()
        existing_device = make_device(
            f"oob-invalid-ip-{superuser}",
            serial=f"OOB-INVALID-IP-{superuser}",
            librenms_cf={self.server_key: {"id": 10}},
        )
        iface = make_interface(existing_device, "idrac0")
        broadcast = make_ip("198.18.9.255/24")
        self._register_oob_device(17, "controller-node", serial=existing_device.serial, ip="198.18.9.255", generic=True)
        user = (
            make_superuser(f"oob-invalid-ip-{superuser}-user")
            if superuser
            else self._device_writer("oob-invalid-ip-writer", [("view", Interface), ("change", IPAddress)])
        )
        request = make_view_request(
            "post",
            {
                "server_key": self.server_key,
                "existing_device_id": str(existing_device.pk),
                "oob_interface_id": str(iface.pk),
            },
            user=user,
            HTTP_HX_REQUEST="true",
        )

        response = post_view(view, request, device_id=17)

        assert response.status_code == 200
        entry = stored_mapping_for_test(Device.objects.get(pk=existing_device.pk))[self.server_key]
        assert entry["oob"] == {"id": 17, "type": "oob"}
        assert Device.objects.get(pk=existing_device.pk).oob_ip_id is None
        broadcast.refresh_from_db()
        assert broadcast.assigned_object is None
        detail = (
            "__all__: 198.18.9.255 is a broadcast address, which may not be assigned to an interface."
            if superuser
            else "NetBox refuses the IP address (only a superuser sees the message)"
        )
        assert view_message_texts(request, "warning") == [f"OOB linked, but OOB IP 198.18.9.255 not set: {detail}"]

    def test_aborts_when_librenms_id_owned_by_another_device(self):
        """The incoming OOB controller id must not already belong to another NetBox device."""
        from dcim.models import Device

        view = self._make_view()
        existing_device = make_device(
            "host-a",
            serial="OOB-OWNER-RACE-SERIAL",
            librenms_cf={self.server_key: {"id": 10}},
        )
        # A different real device gains LibreNMS id 17 after validation.
        conflicting_device = make_device("<script>the-idrac</script>")
        self._register_oob_device(17, "controller-node", serial=existing_device.serial, generic=True)
        request = make_view_request(
            "post",
            {"server_key": self.server_key, "existing_device_id": str(existing_device.pk)},
            user=grant_view_permission(
                self._device_writer("oob-owner-race-user"), "view", Device, constraints={"pk": conflicting_device.pk}
            ),
            HTTP_HX_REQUEST="true",
        )

        def claim_incoming_id():
            seed_stored_mapping_row(conflicting_device, {self.server_key: {"id": 17}})

        response = _post_after_step(view, request, 17, claim_incoming_id)

        # HTMX error toast (200 + HX-Reswap:none) naming the conflicting device.
        assert response.status_code == 200
        assert response["HX-Reswap"] == "none"
        assert b"already assigned to device &#x27;&lt;script&gt;the-idrac&lt;/script&gt;&#x27;" in response.content
        assert b"&amp;lt;script&amp;gt;" not in response.content
        # Nothing attached: the host device's entry gained no oob sub-block.
        entry = stored_mapping_for_test(Device.objects.get(pk=existing_device.pk))[self.server_key]
        assert entry == {"id": 10}
        conflict_entry = stored_mapping_for_test(Device.objects.get(pk=conflicting_device.pk))[self.server_key]
        assert conflict_entry == {"id": 17}

    def test_aborts_when_librenms_id_is_owned_by_a_vm(self):
        """An incoming OOB ID owned by a VM must not be attached to a Device."""
        from dcim.models import Device

        view = self._make_view()
        existing_device = make_device(
            "oob-vm-owner-target",
            serial="OOB-VM-OWNER-SERIAL",
            librenms_cf={self.server_key: {"id": 10}},
        )
        conflicting_vm = make_vm("oob-vm-owner")
        self._register_oob_device(17, "controller-node", serial=existing_device.serial, generic=True)
        request = make_view_request(
            "post",
            {"server_key": self.server_key, "existing_device_id": str(existing_device.pk)},
            user=grant_view_permission(
                self._device_writer("oob-vm-owner-user"),
                "view",
                type(conflicting_vm),
                constraints={"pk": conflicting_vm.pk},
            ),
            HTTP_HX_REQUEST="true",
        )

        def claim_incoming_id():
            seed_stored_mapping_row(conflicting_vm, {self.server_key: {"id": 17}})

        response = _post_after_step(view, request, 17, claim_incoming_id)

        assert response.status_code == 200
        assert response["HX-Reswap"] == "none"
        assert b"already assigned to VM" in response.content
        entry = stored_mapping_for_test(Device.objects.get(pk=existing_device.pk))[self.server_key]
        assert entry == {"id": 10}

    @pytest.mark.parametrize("lost", ["serial", "second holder", "address", "name"])
    def test_aborts_when_the_match_of_the_controller_is_lost_before_the_lock(self, lost):
        """The attach decides under the lock that the row still identifies the Device as its controller."""
        from dcim.models import Device
        from ipam.models import IPAddress

        view = self._make_view()
        by_serial = lost in ("serial", "second holder")
        target = make_device("oob-match-lost", serial="OOB-MATCH-LOST" if by_serial else "")
        if lost == "address":
            target.oob_ip = make_ip(f"{ROW_ADDRESS}/32", assigned_object=make_interface(target, "mgmt0"))
            target.save()
        self._register_oob_device(17, target.name if lost == "name" else "oob-match-lost-bmc", serial=target.serial)
        request = make_view_request(
            "post",
            {"server_key": self.server_key, "existing_device_id": str(target.pk)},
            user=self._device_writer("oob-match-lost-user"),
            HTTP_HX_REQUEST="true",
        )

        def lose_the_match():
            if lost == "serial":
                Device.objects.filter(pk=target.pk).update(serial="REPLACED")
            elif lost == "second holder":
                make_device("oob-match-lost-second", serial=target.serial)
            elif lost == "name":
                Device.objects.filter(pk=target.pk).update(name="oob-match-renamed")
            else:
                IPAddress.objects.filter(pk=target.oob_ip_id).update(address="192.0.2.201/32")

        response = _post_after_step(view, request, 17, lose_the_match)

        assert "does not match the NetBox device as its out-of-band controller" in response.content.decode()
        assert not stored_mapping_for_test(Device.objects.get(pk=target.pk))

    def test_aborts_when_incoming_id_is_own_host_id(self):
        """A concurrent re-link could make this device's host id equal the incoming OOB id; attaching it as OOB would store the same id in both slots (self host/OOB conflict)."""
        from dcim.models import Device

        view = self._make_view()
        existing_device = make_device(
            "host-a",
            serial="OOB-SELF-RACE-SERIAL",
            librenms_cf={self.server_key: {"id": 10}},
        )
        self._register_oob_device(17, "controller-node", serial=existing_device.serial, generic=True)
        request = make_view_request(
            "post",
            {"server_key": self.server_key, "existing_device_id": str(existing_device.pk)},
            user=self._device_writer("oob-self-race-user"),
            HTTP_HX_REQUEST="true",
        )

        def relink_host_to_incoming_id():
            seed_stored_mapping_row(existing_device, {self.server_key: {"id": 17}})

        response = _post_after_step(view, request, 17, relink_host_to_incoming_id)

        assert response.status_code == 200
        assert response["HX-Reswap"] == "none"
        assert REFUSALS[Reason.IDENTITY_CHANGED] in response.content.decode()
        # No oob sub-block was written, and the host id is untouched.
        entry = stored_mapping_for_test(Device.objects.get(pk=existing_device.pk))[self.server_key]
        assert entry == {"id": 17}

    def test_aborts_when_locked_oob_type_changed_concurrently(self):
        """Another request attached the same controller with a different type to the link holder of the chassis."""
        from dcim.models import Device

        view = self._make_view()
        _vc, holder, existing_device = _two_member_vc("oob-type-race", m1_cf={self.server_key: {"id": 10}})
        Device.objects.filter(pk=existing_device.pk).update(serial="OOB-TYPE-RACE-SERIAL")
        self._register_oob_device(17, "controller-node", serial="OOB-TYPE-RACE-SERIAL", generic=True)
        request = make_view_request(
            "post",
            {"server_key": self.server_key, "existing_device_id": str(existing_device.pk)},
            user=self._device_writer("oob-type-race-user"),
            HTTP_HX_REQUEST="true",
        )

        def change_oob_type():
            seed_stored_mapping_row(holder, {self.server_key: {"id": 10, "oob": {"id": 17, "type": "ilo"}}})

        response = _post_after_step(view, request, 17, change_oob_type, step="get_live_validated_device")

        assert response.status_code == 200
        assert response["HX-Reswap"] == "none"
        assert b"modified concurrently" in response.content
        # The stored type is preserved (not overwritten with the stale modal's "oob").
        oob = stored_mapping_for_test(Device.objects.get(pk=holder.pk))[self.server_key]["oob"]
        assert oob == {"id": 17, "type": "ilo"}


@pytest.mark.django_db
class TestPromoteToHostViewPost:
    """View-level tests for PromoteToHostView.post() — HTTP interface + OOB sentinel regression."""

    @pytest.fixture(autouse=True)
    def _configure_librenms_server(self, request, settings, monkeypatch):
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
        self.server_key = f"promote-{request.node.name}".replace("_", "-").replace("[", "-").replace("]", "")
        with run_librenms_server() as server:
            configure_test_servers(
                settings,
                {
                    self.server_key: {
                        "librenms_url": server.url,
                        "api_token": "test-token",
                        "verify_ssl": False,
                    }
                },
            )
            self.librenms_server = server
            yield

    def _make_view(self):
        from netbox_librenms_plugin.librenms_api import LibreNMSAPI
        from netbox_librenms_plugin.views.imports.actions import PromoteToHostView

        view = PromoteToHostView()
        view._librenms_api = LibreNMSAPI(server_key=self.server_key)
        return view

    def _register_host_device(self, device_id, hostname, *, serial, os="ios", hardware="Test chassis"):
        from dcim.models import Device

        self.librenms_server.device_info_response(
            device_id=device_id,
            hostname=hostname,
            hardware=hardware,
            os=os,
            serial=serial,
            ip=ROW_ADDRESS,
        )
        self.librenms_server.vc_inventory_callable(device_id, [], {})
        # The promotion also reads the row of the present host.
        _serve_linked_rows(self.librenms_server, self.server_key, *Device.objects.filter(serial=serial))

    @staticmethod
    def _device_writer(username, extra_perms=()):
        from dcim.models import Device

        return make_view_user(username, [("change", Device), *extra_perms])

    def test_missing_existing_device_id_returns_htmx_error(self):
        """POST without existing_device_id returns an HTMX error before any ORM lookup."""
        view = self._make_view()
        request = make_view_request(
            "post",
            {"server_key": self.server_key},
            user=make_view_user("promote-missing-device-user", []),
            HTTP_HX_REQUEST="true",
        )

        response = post_view(view, request, device_id=1)

        assert response.status_code == 200
        assert b"Missing existing_device_id" in response.content
        assert response["HX-Reswap"] == "none"

    @pytest.mark.parametrize("htmx", [False, True], ids=["regular", "htmx"])
    def test_write_permission_denied_returns_error(self, htmx):
        """When write permission is denied, the view returns that error immediately."""
        from dcim.models import Device
        from django.urls import get_script_prefix

        view = self._make_view()
        existing_device = make_device(
            "promote-denied-controller",
            serial="PROMOTE-DENIED-SERIAL",
            librenms_cf={self.server_key: {"id": 10}},
        )
        self._register_host_device(17, "promote-denied-host", serial=existing_device.serial)
        user = make_view_user(
            f"promote-denied-{'htmx' if htmx else 'regular'}-user",
            [("change", Device)],
            plugin_write=False,
        )
        factory_kwargs = {"HTTP_HX_REQUEST": "true"} if htmx else {}
        request = make_view_request(
            "post",
            {"server_key": self.server_key, "existing_device_id": str(existing_device.pk)},
            user=user,
            **factory_kwargs,
        )
        device_count = Device.objects.count()

        response = post_view(view, request, device_id=17)

        if htmx:
            assert response.status_code == 200
            assert response.content == b""
            assert response["HX-Redirect"] == get_script_prefix()
        else:
            assert response.status_code == 302
            assert response["Location"] == get_script_prefix()
        assert view_message_texts(request, "error") == ["You do not have permission to perform this action."]
        assert Device.objects.count() == device_count
        reloaded = Device.objects.get(pk=existing_device.pk)
        assert stored_mapping_for_test(reloaded)[self.server_key] == {"id": 10}

    def test_no_promote_candidate_returns_htmx_error(self):
        """When validation has no promote_to_host, the endpoint reports promotion N/A."""
        view = self._make_view()
        existing_device = make_device("promote-nocand")
        self._register_host_device(17, existing_device.name, serial="")
        request = make_view_request(
            "post",
            {"server_key": self.server_key, "existing_device_id": str(existing_device.pk)},
            user=self._device_writer("promote-no-candidate-user"),
            HTTP_HX_REQUEST="true",
        )

        response = post_view(view, request, device_id=17)

        assert response.status_code == 200
        assert NOT_OFFERED in response.content.decode()
        assert response["HX-Reswap"] == "none"

    def test_device_id_mismatch_returns_htmx_error(self):
        """When the validation's existing_device pk does not match the posted existing_device_id, the view rejects the stale modal."""
        view = self._make_view()
        existing_device = make_device(
            "promote-existing",
            librenms_cf={self.server_key: {"id": 20}},
        )
        other_device = make_device(
            "promote-other-controller",
            serial="PROMOTE-MISMATCH-SERIAL",
            librenms_cf={self.server_key: {"id": 10}},
        )
        self._register_host_device(17, "promote-other-host", serial=other_device.serial)
        request = make_view_request(
            "post",
            {"server_key": self.server_key, "existing_device_id": str(existing_device.pk)},
            user=self._device_writer("promote-device-mismatch-user"),
            HTTP_HX_REQUEST="true",
        )

        response = post_view(view, request, device_id=17)

        assert response.status_code == 200
        assert b"mismatch" in response.content.lower()
        assert response["HX-Reswap"] == "none"

    def test_legacy_librenms_id_returns_htmx_error(self):
        """A device with a legacy bare-int librenms_id is rejected with a convert-first message."""
        view = self._make_view()
        existing_device = make_device("promote-legacy", serial="PROMOTE-LEGACY-SERIAL", librenms_cf=42)
        self._register_host_device(17, "promote-legacy-host", serial=existing_device.serial)
        request = make_view_request(
            "post",
            {"server_key": self.server_key, "existing_device_id": str(existing_device.pk)},
            user=self._device_writer("promote-legacy-user"),
            HTTP_HX_REQUEST="true",
        )

        # existing_libre_id matches the legacy host id (42) so earlier guards pass and the
        # legacy-form check is the failure point.
        response = post_view(view, request, device_id=17)

        assert response.status_code == 200
        assert b"legacy" in response.content.lower()
        assert response["HX-Reswap"] == "none"

    def test_promote_rejected_when_new_host_id_already_linked_elsewhere(self):
        """When another device already owns the incoming host id, promotion aborts (exercises the deterministic-order conflict lock)."""
        from dcim.models import Device

        view = self._make_view()
        existing_device = make_device(
            "promote-src-controller",
            serial="PROMOTE-CONFLICT-RACE-SERIAL",
            librenms_cf={self.server_key: {"id": 10}},
        )
        conflicting_device = make_device("<script>promote-conflict</script>")
        self._register_host_device(17, "promote-src-host", serial=existing_device.serial)
        request = make_view_request(
            "post",
            {"server_key": self.server_key, "existing_device_id": str(existing_device.pk)},
            user=self._device_writer("promote-conflict-race-user", (("view", Device),)),
            HTTP_HX_REQUEST="true",
        )

        def claim_incoming_id():
            seed_stored_mapping_row(conflicting_device, {self.server_key: {"id": 17}})

        response = _post_after_step(view, request, 17, claim_incoming_id)

        assert response.status_code == 200
        assert b"already assigned to device" in response.content
        assert b"&lt;script&gt;promote-conflict&lt;/script&gt;" in response.content
        assert b"&amp;lt;script&amp;gt;" not in response.content
        # The source device must be left unchanged (still host id 10, no OOB).
        existing_device.refresh_from_db()
        assert stored_mapping_for_test(existing_device)[self.server_key] == {"id": 10}
        conflicting_device.refresh_from_db()
        assert stored_mapping_for_test(conflicting_device)[self.server_key] == {"id": 17}

    def test_promote_rejected_when_a_vm_claimed_the_host_id_after_validation(self):
        """A VM claim created after validation must block the Device promotion."""
        view = self._make_view()
        existing_device = make_device(
            "promote-vm-conflict-controller",
            serial="PROMOTE-VM-CONFLICT-SERIAL",
            librenms_cf={self.server_key: {"id": 10}},
        )
        conflicting_vm = make_vm("promote-vm-conflict-owner")
        self._register_host_device(17, "promote-vm-conflict-host", serial=existing_device.serial)
        request = make_view_request(
            "post",
            {"server_key": self.server_key, "existing_device_id": str(existing_device.pk)},
            user=self._device_writer("promote-vm-conflict-user", (("view", type(conflicting_vm)),)),
            HTTP_HX_REQUEST="true",
        )

        def claim_incoming_id():
            seed_stored_mapping_row(conflicting_vm, {self.server_key: {"id": 17}})

        response = _post_after_step(view, request, 17, claim_incoming_id)

        assert response.status_code == 200
        assert response["HX-Reswap"] == "none"
        assert b"already assigned to VM" in response.content
        existing_device.refresh_from_db()
        assert stored_mapping_for_test(existing_device)[self.server_key] == {"id": 10}

    def test_happy_path_generic_oob_sentinel_promotes_and_demotes_link(self):
        """End-to-end VIEW-level regression for issue #89: POST to PromoteToHostView with the generic 'oob' sentinel as the existing controller type."""
        from dcim.models import Device

        view = self._make_view()
        # Existing device is currently linked to LibreNMS id 10 (the controller, occupying the
        # host slot pre-promote); the incoming real host is id 17.
        existing_device = make_device(
            "promote-happy",
            serial="PROMOTE-HAPPY-SERIAL",
            librenms_cf={self.server_key: {"id": 10}},
        )
        self._register_host_device(17, "promote-happy-host", serial=existing_device.serial)
        request = make_view_request(
            "post",
            {"server_key": self.server_key, "existing_device_id": str(existing_device.pk)},
            user=self._device_writer("promote-happy-user"),
            HTTP_HX_REQUEST="true",
        )

        response = post_view(view, request, device_id=17)

        # Success path: validation modal refresh, no error swap.
        assert response.status_code == 200
        assert "validationRefresh" in response.get("HX-Trigger", "")
        assert b"promote-happy-host" in response.content

        # Reload from the DB: host id swapped to 17, previous link (10) demoted to the OOB
        # slot with the generic sentinel type.
        entry = stored_mapping_for_test(Device.objects.get(pk=existing_device.pk))[self.server_key]
        assert entry["id"] == 17
        assert entry["oob"] == {"id": 10, "type": "oob"}

    @pytest.mark.parametrize("change", ["hidden-duplicate", "target-serial-changed"])
    def test_a_serial_match_that_no_longer_holds_under_the_lock_refuses_the_promotion(self, change):
        from dcim.models import Device

        from netbox_librenms_plugin.views.imports.serials import SERIAL_MATCH_LOST

        _seed_decorated_serial_rule()
        view = self._make_view()
        existing_device = make_device(
            f"promote-serial-lost-{change}", serial="PROMOTE-SERIAL-LOST", librenms_cf={self.server_key: {"id": 10}}
        )
        self._register_host_device(17, f"promote-serial-lost-{change}-host", serial=existing_device.serial)
        user = make_view_user(
            f"promote-serial-lost-{change}-user",
            [("change", Device)],
            constraints=_hidden_twin_scope(change, existing_device),
        )
        request = make_view_request(
            "post",
            {"server_key": self.server_key, "existing_device_id": str(existing_device.pk)},
            user=user,
            HTTP_HX_REQUEST="true",
        )

        response = _post_at_the_first_lock(view, request, 17, _serial_match_lost(existing_device, change, user))

        assert response["HX-Reswap"] == "none"
        assert SERIAL_MATCH_LOST.encode() in response.content
        assert f"{existing_device.name}-twin".encode() not in response.content
        assert stored_mapping_for_test(Device.objects.get(pk=existing_device.pk)) == {self.server_key: {"id": 10}}

    @pytest.mark.parametrize("keeps_match", [False, True], ids=["other-maker", "same-maker"])
    def test_a_type_override_promotes_only_when_the_new_type_keeps_the_serial_match(self, keeps_match):
        from dcim.models import Device, DeviceType, Manufacturer

        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.views.imports.serials import SERIAL_MATCH_LOST

        tag = f"promote-retype-{'same' if keeps_match else 'other'}"
        view = self._make_view()
        existing_device = make_device(tag, serial="X-ABC123", librenms_cf={self.server_key: {"id": 10}})
        maker = existing_device.device_type.manufacturer
        NormalizationRule.objects.create(
            scope="serial", match_pattern=r"^X-(.+)$", replacement=r"\1", manufacturer=maker
        )
        if not keeps_match:
            maker = Manufacturer.objects.create(name=f"{tag} maker", slug=f"{tag}-maker")
        new_type = DeviceType.objects.create(
            manufacturer=maker, model=f"{tag} type", slug=f"{tag}-type", part_number=f"{tag}-hw".upper()
        )
        old_type_id = existing_device.device_type_id
        self._register_host_device(17, f"{tag}-host", serial="ABC123", hardware=new_type.part_number)
        # The stored serial has another form, so the row of the present host is served here.
        _serve_linked_rows(self.librenms_server, self.server_key, existing_device)
        request = make_view_request(
            "post",
            {
                "server_key": self.server_key,
                "existing_device_id": str(existing_device.pk),
                "override_device_type_id": str(new_type.pk),
            },
            user=self._device_writer(f"{tag}-user", (("view", DeviceType),)),
            HTTP_HX_REQUEST="true",
        )

        response = post_view(view, request, device_id=17)

        reloaded = Device.objects.get(pk=existing_device.pk)
        if keeps_match:
            assert "validationRefresh" in response.get("HX-Trigger", "")
            assert reloaded.device_type_id == new_type.pk
            assert stored_mapping_for_test(reloaded)[self.server_key] == {"id": 17, "oob": {"id": 10, "type": "oob"}}
        else:
            assert response["HX-Reswap"] == "none"
            assert SERIAL_MATCH_LOST.encode() in response.content
            assert reloaded.device_type_id == old_type_id
            assert stored_mapping_for_test(reloaded) == {self.server_key: {"id": 10}}

    def test_a_type_override_decides_the_serial_match_with_the_maker_its_locked_row_holds(self):
        from dcim.models import Device, DeviceType, Manufacturer

        from netbox_librenms_plugin.models import NormalizationRule
        from netbox_librenms_plugin.views.imports.serials import SERIAL_MATCH_LOST

        tag = "promote-retype-moved-maker"
        view = self._make_view()
        existing_device = make_device(tag, serial="X-ABC123", librenms_cf={self.server_key: {"id": 10}})
        maker = existing_device.device_type.manufacturer
        NormalizationRule.objects.create(
            scope="serial", match_pattern=r"^X-(.+)$", replacement=r"\1", manufacturer=maker
        )
        new_type = DeviceType.objects.create(
            manufacturer=maker, model=f"{tag} type", slug=f"{tag}-type", part_number=f"{tag}-hw".upper()
        )
        other_maker = Manufacturer.objects.create(name=f"{tag} other", slug=f"{tag}-other")
        old_type_id = existing_device.device_type_id
        self._register_host_device(17, f"{tag}-host", serial="ABC123", hardware=new_type.part_number)
        # The stored serial has another form, so the row of the present host is served here.
        _serve_linked_rows(self.librenms_server, self.server_key, existing_device)
        request = make_view_request(
            "post",
            {
                "server_key": self.server_key,
                "existing_device_id": str(existing_device.pk),
                "override_device_type_id": str(new_type.pk),
            },
            user=self._device_writer(f"{tag}-user", (("view", DeviceType),)),
            HTTP_HX_REQUEST="true",
        )

        def move_the_type_to_a_maker_without_the_rule():
            DeviceType.objects.filter(pk=new_type.pk).update(manufacturer=other_maker)

        response = _post_at_the_first_lock(view, request, 17, move_the_type_to_a_maker_without_the_rule)

        reloaded = Device.objects.get(pk=existing_device.pk)
        assert response["HX-Reswap"] == "none"
        assert SERIAL_MATCH_LOST.encode() in response.content
        assert reloaded.device_type_id == old_type_id
        assert stored_mapping_for_test(reloaded) == {self.server_key: {"id": 10}}

    def test_a_type_override_deleted_before_the_locked_type_read_refuses_with_no_write(self, client):
        """Another request deletes the override type after its lookup; the promotion refuses and writes nothing."""
        from dcim.models import Device, DeviceType

        from netbox_librenms_plugin.serial_identity import DEVICE_TYPE_GONE

        tag = "promote-type-gone"
        existing_device = make_device(tag, serial="ABC123", librenms_cf={self.server_key: {"id": 10}})
        new_type = DeviceType.objects.create(
            manufacturer=existing_device.device_type.manufacturer,
            model=f"{tag} type",
            slug=f"{tag}-type",
            part_number=f"{tag}-hw".upper(),
        )
        old_type_id = existing_device.device_type_id
        self._register_host_device(17, f"{tag}-host", serial="ABC123", hardware=new_type.part_number)
        client.force_login(self._device_writer(f"{tag}-user", (("view", DeviceType),)))
        data = {
            "server_key": self.server_key,
            "existing_device_id": str(existing_device.pk),
            "override_device_type_id": str(new_type.pk),
        }
        data = with_shown(client, 17, data)

        with _type_deleted_at_its_lock(new_type):
            response = client.post(
                url_for("plugins:netbox_librenms_plugin:device_promote_to_host", kwargs={"device_id": 17}),
                data,
                HTTP_HX_REQUEST="true",
            )

        assert response.status_code == 200
        assert response["HX-Reswap"] == "none"
        assert DEVICE_TYPE_GONE.encode() in response.content
        reloaded = Device.objects.get(pk=existing_device.pk)
        assert reloaded.device_type_id == old_type_id
        assert stored_mapping_for_test(reloaded) == {self.server_key: {"id": 10}}

    def test_override_platform_manufacturer_mismatch_rejected(self):
        """An override platform whose manufacturer differs from the device type's is rejected (update_fields skips full_clean, so the cross-field invariant is enforced explicitly), and nothing is committed."""
        from dcim.models import Device, Manufacturer, Platform

        view = self._make_view()
        existing_device = make_device(
            "promote-badplat",
            serial="PROMOTE-BAD-PLATFORM-SERIAL",
            librenms_cf={self.server_key: {"id": 10}},
        )
        # A platform under a DIFFERENT manufacturer than the device's device_type.
        other_mfr, _ = Manufacturer.objects.get_or_create(name="OtherMfr-3001", slug="othermfr-3001")
        bad_platform, _ = Platform.objects.get_or_create(
            name="BadPlat-3001", slug="badplat-3001", defaults={"manufacturer": other_mfr}
        )
        assert bad_platform.manufacturer_id != existing_device.device_type.manufacturer_id

        self._register_host_device(17, "promote-bad-platform-host", serial=existing_device.serial, os=bad_platform.name)
        request = make_view_request(
            "post",
            {
                "server_key": self.server_key,
                "existing_device_id": str(existing_device.pk),
                "override_platform_id": str(bad_platform.pk),
            },
            user=self._device_writer("promote-bad-platform-user", (("view", Platform),)),
            HTTP_HX_REQUEST="true",
        )

        response = post_view(view, request, device_id=17)

        assert response.status_code == 200
        assert response["HX-Reswap"] == "none"
        assert b"Update the platform first" in response.content
        reloaded = Device.objects.get(pk=existing_device.pk)
        assert reloaded.platform_id is None  # the bad override was never persisted
        assert stored_mapping_for_test(reloaded)[self.server_key] == {"id": 10}  # host swap not committed

    def test_aborts_when_incoming_host_id_owned_by_another_device(self):
        """The incoming host id must not already belong to another NetBox device."""
        from dcim.models import Device

        view = self._make_view()
        existing_device = make_device(
            "promote-host-controller",
            serial="PROMOTE-OWNER-RACE-SERIAL",
            librenms_cf={self.server_key: {"id": 10}},
        )
        # A different real device gains LibreNMS id 17 after validation.
        conflicting_device = make_device("promote-thief")
        self._register_host_device(17, "promote-host", serial=existing_device.serial)
        request = make_view_request(
            "post",
            {"server_key": self.server_key, "existing_device_id": str(existing_device.pk)},
            user=self._device_writer("promote-owner-race-user", (("view", Device),)),
            HTTP_HX_REQUEST="true",
        )

        def claim_incoming_id():
            seed_stored_mapping_row(conflicting_device, {self.server_key: {"id": 17}})

        response = _post_after_step(view, request, 17, claim_incoming_id)

        assert response.status_code == 200
        assert response["HX-Reswap"] == "none"
        assert b"already assigned to device &#x27;promote-thief&#x27;" in response.content
        # Nothing committed: the host slot is unchanged and no OOB slot was written.
        entry = stored_mapping_for_test(Device.objects.get(pk=existing_device.pk))[self.server_key]
        assert entry == {"id": 10}
        conflict_entry = stored_mapping_for_test(Device.objects.get(pk=conflicting_device.pk))[self.server_key]
        assert conflict_entry == {"id": 17}


@pytest.mark.django_db
def test_a_lock_conflict_in_a_device_save_escapes_the_save_helper():
    """Only the middleware answers a lock conflict; the helper keeps its 409 text for other database errors."""
    from django.db import OperationalError, transaction

    from netbox_librenms_plugin.tests.lock_conflict_helpers import failing_statement
    from netbox_librenms_plugin.transactions import classify_conflict
    from netbox_librenms_plugin.views.imports.actions import _save_device

    device = make_device("save-helper-conflict")
    device.name = "save-helper-conflict-renamed"

    def update(sql, params):
        return sql.startswith('UPDATE "dcim_device"')

    with pytest.raises(OperationalError) as caught, transaction.atomic():
        with failing_statement(update, "40P01"):
            _save_device(device, ["name"], checked=checked_host(device))
    with transaction.atomic(), failing_statement(update, "57014"):
        response = _save_device(device, ["name"], checked=checked_host(device))
        transaction.set_rollback(True)

    assert classify_conflict(caught.value)
    assert response.status_code == 409


@pytest.mark.django_db
class _MergeViewHarness:
    """Drive merge actions through real validation, permissions, HTTP, and ORM state."""

    @pytest.fixture(autouse=True)
    def _configure_merge_server(self, request, settings, monkeypatch):
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
        self.server_key = f"merge-{request.node.name}".replace("_", "-")
        with run_librenms_server() as server:
            configure_test_servers(
                settings,
                {
                    self.server_key: {
                        "librenms_url": server.url,
                        "api_token": "test-token",
                        "verify_ssl": False,
                    }
                },
            )
            self.librenms_server = server
            yield

    def _post_merge(self, winner, donor, *, device_id=99, after_validation=None, user=None, serial=None, reviewed=None):
        from dcim.models import Device
        from netbox_librenms_plugin.views.imports.actions import MergeNetBoxDevicesView

        if not donor.serial:
            donor.serial = f"MERGE-{donor.pk}"
            donor.save(update_fields=["serial"])

        def serve_row(row_serial):
            self.librenms_server.device_info_response(
                device_id=device_id,
                hostname=winner.name,
                hardware=winner.device_type.model,
                os="ios",
                serial=row_serial,
                ip=ROW_ADDRESS,
            )

        serve_row(donor.serial if serial is None else serial)
        self.librenms_server.vc_inventory_callable(device_id, [], {})
        _serve_linked_rows(self.librenms_server, self.server_key, winner, donor)
        request = make_view_request(
            "post",
            {
                "server_key": self.server_key,
                "winner_pk": str(winner.pk),
            },
            user=user or make_view_user(f"merge-user-{winner.pk}-{donor.pk}", [("change", Device)]),
            HTTP_HX_REQUEST="true",
        )
        if reviewed is not None:
            # The dialog showed *reviewed* as the donor; then LibreNMS reports the serial of *donor*.
            _serve_linked_rows(self.librenms_server, self.server_key, reviewed)
            serve_row(reviewed.serial)
            open_dialog(request, device_id)
            serve_row(donor.serial)
        view = MergeNetBoxDevicesView()
        if after_validation is not None:
            validate = view.get_validated_device_with_selections

            def validate_then_change(*args, **kwargs):
                result = validate(*args, **kwargs)
                after_validation()
                return result

            view.get_validated_device_with_selections = validate_then_change
        return post_view(view, request, device_id=device_id)


class TestMergeReadsTheSerialLive(_MergeViewHarness):
    """The merge selects its donor by serial, so it reads the serial from LibreNMS, not from the row cache."""

    def test_a_replaced_serial_read_live_merges_nothing(self):
        from netbox_librenms_plugin.import_utils.device_operations import fetch_device_with_cache
        from netbox_librenms_plugin.librenms_api import LibreNMSAPI

        winner = make_device("merge-replaced-winner", librenms_cf={self.server_key: {"id": 20}})
        donor = make_device("merge-replaced-donor", serial="MERGE-OLD-HW", librenms_cf={self.server_key: {"id": 10}})
        self.librenms_server.device_info_response(
            device_id=99, hostname=winner.name, hardware=winner.device_type.model, os="ios", serial=donor.serial, ip=""
        )
        self.librenms_server.vc_inventory_callable(99, [], {})
        # The import search cached the row with the serial of the old hardware.
        assert fetch_device_with_cache(99, LibreNMSAPI(server_key=self.server_key))["serial"] == "MERGE-OLD-HW"

        response = self._post_merge(winner, donor, serial="MERGE-NEW-HW")

        assert response.headers.get("HX-Reswap") == "none"
        assert stored_mapping_for_test(type(winner).objects.get(pk=winner.pk)) == {self.server_key: {"id": 20}}
        assert stored_mapping_for_test(type(donor).objects.get(pk=donor.pk)) == {self.server_key: {"id": 10}}


class TestMergeKeepsTheReviewedPair(_MergeViewHarness):
    """The merge writes only the pair that the dialog showed, also when the live serial names another donor."""

    def test_a_live_serial_of_another_holder_merges_nothing(self):
        winner = make_device("merge-pair-winner", librenms_cf={self.server_key: {"id": 20}})
        reviewed = make_device(
            "merge-pair-reviewed", serial="MERGE-PAIR-SHOWN", librenms_cf={self.server_key: {"id": 10}}
        )
        other = make_device("merge-pair-other", serial="MERGE-PAIR-LIVE", librenms_cf={self.server_key: {"id": 30}})

        from netbox_librenms_plugin.views.imports.shown import SHOWN_CHANGED

        response = self._post_merge(winner, other, reviewed=reviewed)

        assert response.headers.get("HX-Reswap") == "none"
        assert SHOWN_CHANGED in unescape(response.content.decode())
        for device, mapping in ((winner, {"id": 20}), (reviewed, {"id": 10}), (other, {"id": 30})):
            assert stored_mapping_for_test(type(device).objects.get(pk=device.pk)) == {self.server_key: mapping}

    def test_the_reviewed_pair_merges(self):
        winner = make_device("merge-pair-kept-winner", librenms_cf={self.server_key: {"id": 20}})
        donor = make_device("merge-pair-kept-donor", librenms_cf={self.server_key: {"id": 10}})

        response = self._post_merge(winner, donor)

        assert response.status_code == 200
        assert stored_mapping_for_test(type(donor).objects.get(pk=donor.pk)) != {self.server_key: {"id": 10}}


class TestMergeNetBoxDevicesViewOOBTransfer(_MergeViewHarness):
    """MergeNetBoxDevicesView.post: oob_ip may only move to the winner when its underlying IP already sits on a winner interface (the merge does not move interfaces, and the save skips full_clean())."""

    def _run(self, *, oob_on_winner):
        """Drive a merge where the donor's oob_ip sits on an interface owned by the winner (``oob_on_winner=True``) or by the donor (``False``)."""
        from dcim.models import Device
        from netbox_librenms_plugin.tests.conftest import ip_on

        winner = make_device("merge-winner", librenms_cf={self.server_key: {"id": 20}})
        donor = make_device("merge-donor", librenms_cf={self.server_key: {"id": 10}})

        # The donor carries an oob_ip whose underlying IP is assigned to an interface
        # owned by whichever device the scenario dictates. save() (not full_clean) lets
        # us seed the winner-interface case the view is designed to resolve.
        oob_host = winner if oob_on_winner else donor
        oob_ip = ip_on(oob_host, "192.0.2.7/32", "mgmt0")
        donor.oob_ip = oob_ip
        donor.save()

        resp = self._post_merge(winner, donor)
        assert resp.status_code == 200
        return Device.objects.get(pk=winner.pk), Device.objects.get(pk=donor.pk), oob_ip

    def test_transfers_when_oob_ip_on_winner_interface(self):
        winner, donor, oob_ip = self._run(oob_on_winner=True)
        # The transfer actually persisted: winner now owns the oob_ip, donor cleared.
        assert winner.oob_ip_id == oob_ip.pk
        assert donor.oob_ip_id is None

    def test_skips_when_oob_ip_on_donor_interface(self):
        winner, donor, oob_ip = self._run(oob_on_winner=False)
        # Left on the donor (its interface owns the IP); winner not given a donor-owned IP.
        assert donor.oob_ip_id == oob_ip.pk
        assert winner.oob_ip_id is None

    def test_oob_ip_and_owning_interface_locked_for_update(self):
        """The oob_ip transfer must SELECT ... FOR UPDATE the IPAddress and its owning interface so a concurrent interface move can't leave winner.oob_ip on an interface no longer on the winner."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from netbox_librenms_plugin.tests.conftest import ip_on

        winner = make_device("merge-winner-lock", librenms_cf={self.server_key: {"id": 20}})
        donor = make_device("merge-donor-lock", librenms_cf={self.server_key: {"id": 10}})
        oob_ip = ip_on(winner, "192.0.2.9/32", "mgmt0")  # IP on a WINNER interface → transfer path runs
        donor.oob_ip = oob_ip
        donor.save()

        with CaptureQueriesContext(connection) as ctx:
            resp = self._post_merge(winner, donor)
        assert resp.status_code == 200

        def _locked(table):
            return any(table in q["sql"].lower() and "for update" in q["sql"].lower() for q in ctx.captured_queries)

        assert _locked("ipam_ipaddress"), "the transferred oob_ip must be SELECT ... FOR UPDATE"
        assert _locked("dcim_interface"), "the oob_ip's owning interface must be SELECT ... FOR UPDATE"
        # And the transfer still completes.
        winner.refresh_from_db()
        donor.refresh_from_db()
        assert winner.oob_ip_id == oob_ip.pk
        assert donor.oob_ip_id is None

    def test_save_failure_rolls_back_donor_oob_release_and_marker(self, monkeypatch):
        """Forced persist failure mid-merge must roll back the donor's already-executed save."""
        from dcim.models import Device
        from django.db import IntegrityError
        from netbox_librenms_plugin.tests.conftest import ip_on

        winner = make_device("merge-winner-fail", librenms_cf={self.server_key: {"id": 20}})
        donor = make_device("merge-donor-fail", librenms_cf={self.server_key: {"id": 10}})
        # oob_ip on a winner-owned interface → the transfer path runs (oob_ip in update_fields).
        oob_ip = ip_on(winner, "192.0.2.8/32", "mgmt0")
        donor.oob_ip = oob_ip
        donor.save()

        # Force the SECOND Device.save (the winner's, per the donor-then-winner order) to fail,
        # so the donor's release is already written inside the savepoint when rollback fires.
        real_save = Device.save
        save_calls = []

        def flaky_save(self, *args, **kwargs):
            save_calls.append(self.pk)
            if len(save_calls) == 2:
                raise IntegrityError("forced winner save failure")
            return real_save(self, *args, **kwargs)

        monkeypatch.setattr(Device, "save", flaky_save)
        resp = self._post_merge(winner, donor)

        # Surfaced as the HTMX OOB error toast (200 + HX-Reswap:none), not a 500.
        assert resp.status_code == 200
        assert resp["HX-Reswap"] == "none"
        assert b"database integrity constraint was violated" in resp.content
        assert b"forced winner save failure" not in resp.content
        # The donor's save (release + marker) was rolled back: it still owns the oob_ip, the
        # winner never claimed it, and no migration marker was stamped.
        donor.refresh_from_db()
        winner.refresh_from_db()
        assert donor.oob_ip_id == oob_ip.pk
        assert winner.oob_ip_id is None
        entry = stored_mapping_for_test(donor)[self.server_key]
        assert entry == {"id": 10}
        assert "_migrated_to" not in entry

    def test_transfer_survives_interface_move_onto_winner_between_read_and_lock(self, monkeypatch):
        """A concurrent interface move ONTO the winner, landing between the assigned_object read and the interface lock, must not spuriously fail the merge: the locked IP's GFK cache is refreshed to the freshly-locked (winner-owned) interface before set_device_ip_fk re-checks ownership."""
        from dcim.models import Interface
        from netbox_librenms_plugin.tests.conftest import ip_on

        winner = make_device("merge-winner-race", librenms_cf={self.server_key: {"id": 20}})
        donor = make_device("merge-donor-race", librenms_cf={self.server_key: {"id": 10}})
        # The IP starts on a DONOR interface, so the merge's assigned_object read caches device_id=donor.
        oob_ip = ip_on(donor, "192.0.2.11/32", "mgmt0")
        donor.oob_ip = oob_ip
        donor.save()
        iface_pk = oob_ip.assigned_object_id

        # Simulate the concurrent move: the first Interface SELECT ... FOR UPDATE (the oob_ip's owning
        # interface lock) fires AFTER the merge cached assigned_object with device_id=donor. Move the
        # interface onto the winner right then, so the freshly locked row is winner-owned while the
        # cached GFK is stale — exactly the TOCTOU the freshen-after-lock guards against.
        real_sfu = Interface.objects.select_for_update
        state = {"moved": False}

        def moving_sfu(*args, **kwargs):
            queryset = real_sfu(*args, **kwargs)
            real_filter = queryset.filter

            def moving_filter(*filter_args, **filter_kwargs):
                if not state["moved"] and filter_kwargs.get("pk") == iface_pk:
                    state["moved"] = True
                    Interface.objects.filter(pk=iface_pk).update(device=winner)
                return real_filter(*filter_args, **filter_kwargs)

            queryset.filter = moving_filter
            return queryset

        monkeypatch.setattr(Interface.objects, "select_for_update", moving_sfu)
        resp = self._post_merge(winner, donor)

        assert resp.status_code == 200
        winner.refresh_from_db()
        donor.refresh_from_db()
        # The interface is now on the winner, so the transfer MUST complete — not be rejected against
        # the stale cached device_id and roll the merge back.
        assert winner.oob_ip_id == oob_ip.pk
        assert donor.oob_ip_id is None
        assert state["moved"], "the injected interface move never fired — test wiring is stale"


def _two_member_vc(name, *, m1_cf=None, m2_cf=None):
    """Create a real 2-member VirtualChassis (positions 1, 2). m1 becomes the sync device when it is the member holding the ``librenms_id``."""
    from dcim.models import VirtualChassis

    vc = VirtualChassis.objects.create(name=name)
    m1 = make_device(f"{name}-m1", librenms_cf=m1_cf)
    m1.virtual_chassis = vc
    m1.vc_position = 1
    m1.save()
    m2 = make_device(f"{name}-m2", librenms_cf=m2_cf)
    m2.virtual_chassis = vc
    m2.vc_position = 2
    m2.save()
    return vc, m1, m2


@pytest.mark.django_db
class TestMergeNetBoxDevicesViewVCSyncDevice(_MergeViewHarness):
    """MergeNetBoxDevicesView.post: when a merge candidate is a Virtual Chassis member, the LibreNMS link (host id / OOB) and the ``_migrated_to`` marker must be merged on the VC's sync device (``get_librenms_sync_device``), not the raw selected member. Writing to a non-sync member either split-brains a VC that already has a linked member, or leaves the donor's real link (on its sync sibling) uncleared."""

    def _run_merge(self, *, winner, donor):
        resp = self._post_merge(winner, donor)
        assert resp.status_code == 200
        return resp

    def _entry(self, device):
        device.refresh_from_db()
        return (stored_mapping_for_test(device) or {}).get(self.server_key) or {}

    def test_winner_is_non_sync_vc_member_link_lands_on_sync_device(self):
        """Winner is a non-sync VC member whose sync sibling already holds a host id; the donor's id must merge onto the sync sibling (into its OOB half) and NEVER onto the raw winner member — otherwise two members of one chassis hold ``librenms_id`` (split brain)."""
        _vc, m1, m2 = _two_member_vc("mrg-vc-win", m1_cf={self.server_key: {"id": 30}}, m2_cf=None)
        donor = make_device("mrg-vc-win-donor", librenms_cf={self.server_key: {"id": 40}})

        self._run_merge(winner=m2, donor=donor)

        # The raw non-sync winner member must stay clean — no host id planted on it.
        assert "id" not in self._entry(m2), "non-sync VC member must not receive the merged host id (split brain)"
        # The VC's sync device keeps its own id and absorbs the donor's id into its OOB slot.
        m1_entry = self._entry(m1)
        assert m1_entry.get("id") == 30
        assert (m1_entry.get("oob") or {}).get("id") == 40, "donor id should merge onto the sync device's OOB slot"
        # Donor cleared + marked migrated toward the sync device (the real link holder).
        donor_entry = self._entry(donor)
        assert "id" not in donor_entry
        assert donor_entry.get("_migrated_to", {}).get("device_id") == m1.pk

    def test_donor_is_non_sync_vc_member_clears_link_on_sync_device(self):
        """Donor is a non-sync VC member; its real link lives on the sync sibling. The merge must read + clear that sibling's link (and mark IT migrated), not the empty selected member — otherwise the source VC stays linked to LibreNMS."""
        _vc, m1, m2 = _two_member_vc("mrg-vc-don", m1_cf={self.server_key: {"id": 30}}, m2_cf=None)
        winner = make_device("mrg-vc-don-winner", librenms_cf={self.server_key: {"id": 50}})

        self._run_merge(winner=winner, donor=m2)

        # The donor VC's sync sibling holds the real link: it must be absorbed and cleared + marked.
        m1_entry = self._entry(m1)
        assert "id" not in m1_entry, "the donor VC's sync device must be cleared, not left linked to LibreNMS"
        assert m1_entry.get("_migrated_to", {}).get("device_id") == winner.pk
        # Winner absorbed the sync sibling's id into its OOB slot (winner already had a host id).
        winner_entry = self._entry(winner)
        assert winner_entry.get("id") == 50
        assert (winner_entry.get("oob") or {}).get("id") == 30
        # The raw selected member (m2) never held a link; nothing is planted on it.
        assert "id" not in self._entry(m2)

    def _merged_chassis(self, name):
        """Return the winner, the master and the member of a chassis after the merge of the member with the link."""
        vc, m1, m2 = _two_member_vc(name, m1_cf=None, m2_cf={self.server_key: {"id": 31}})
        m1.primary_ip4 = make_ip("198.18.61.1/32", assigned_object=make_interface(m1, "mgmt0"))
        m1.save()
        vc.master = m1
        vc.save()
        winner = make_device(f"{name}-winner", librenms_cf={self.server_key: {"id": 51}})
        self._run_merge(winner=winner, donor=m2)
        assert self._entry(m2).get("_migrated_to", {}).get("device_id") == winner.pk
        assert self._entry(m1) == {}
        return winner, m1, m2

    def test_a_cached_id_does_not_relink_the_master_of_a_chassis_with_a_marked_member(self, client):
        """A discovery ID cached before the merge: the master's Sync page must not read the retired chassis."""
        from django.core.cache import cache

        from netbox_librenms_plugin.librenms_api import librenms_id_cache_key

        _winner, m1, _m2 = self._merged_chassis("mrg-vc-cached")
        cache.set(librenms_id_cache_key(m1, self.server_key), 78)
        client.force_login(make_superuser("mrg-vc-cached-user"))

        response = client.get(url_for("plugins:netbox_librenms_plugin:device_librenms_sync", args=[m1.pk]))

        assert response.status_code == 200
        assert response.context["has_librenms_id"] is False
        assert self._entry(m1) == {}

    def test_a_cached_id_does_not_drive_vc_serials_on_a_chassis_with_a_marked_member(self, client):
        """A discovery ID cached before the merge: VC Serials must not write member serials from its inventory."""
        from django.core.cache import cache

        from netbox_librenms_plugin.librenms_api import librenms_id_cache_key

        _winner, m1, _m2 = self._merged_chassis("mrg-vc-serials")
        cache.set(librenms_id_cache_key(m1, self.server_key), 78)
        self.librenms_server.device_info_response(device_id=78, hostname="mrg-vc-serials-row", ip="198.18.61.1")
        self.librenms_server.inventory_response(78, [])
        client.force_login(make_superuser("mrg-vc-serials-user"))

        response = client.post(
            url_for("plugins:netbox_librenms_plugin:assign_vc_serial", kwargs={"pk": m1.pk}),
            {"server_key": self.server_key, "librenms_serial_1": "RETIRED-SERIAL", "member_id_1": str(m1.pk)},
        )

        m1.refresh_from_db()
        assert m1.serial != "RETIRED-SERIAL"
        assert view_message_texts(response.wsgi_request, level="error") == [REFUSALS[Reason.MERGED]]
        assert not any("/inventory/78" in request["path"] for request in self.librenms_server.requests)

    def test_legacy_id_on_donor_sync_sibling_gets_convert_first_message(self):
        """A legacy link on the donor's sync sibling gets the friendly convert-first message."""
        _vc, _sync_member, selected_member = _two_member_vc("mrg-vc-legacy", m1_cf=30, m2_cf=None)
        winner = make_device("mrg-vc-legacy-winner", librenms_cf={self.server_key: {"id": 50}})

        response = self._run_merge(winner=winner, donor=selected_member)

        assert CONVERT_FIRST in unescape(response.content.decode())

    def test_merge_locks_every_vc_member_before_resolving_the_sync_device(self):
        """The merge must lock every VC member (incl. bystanders) before resolving the sync device."""
        import re

        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        vc, m1, m2 = _two_member_vc("mrg-vc-lock", m1_cf={self.server_key: {"id": 30}}, m2_cf=None)
        # A bystander member: not the selected winner (m2) and not the sync device (m1).
        m3 = make_device("mrg-vc-lock-m3", librenms_cf=None)
        m3.virtual_chassis = vc
        m3.vc_position = 3
        m3.save()
        donor = make_device("mrg-vc-lock-donor", librenms_cf={self.server_key: {"id": 40}})

        with CaptureQueriesContext(connection) as ctx:
            self._run_merge(winner=m2, donor=donor)

        locked_pks = set()
        for q in ctx.captured_queries:
            sql = q["sql"]
            if "dcim_device" in sql and "FOR UPDATE" in sql:
                match = re.search(r"IN \(([\d, ]+)\)", sql)
                if match:
                    locked_pks.update(int(p) for p in match.group(1).split(","))
        # The whole chassis (m1 sync + m2 winner + m3 bystander) plus the donor must be locked. m3
        # missing means the sync device was resolved from unlocked rows — the bug this guards.
        assert {m1.pk, m2.pk, m3.pk, donor.pk} <= locked_pks, (
            f"expected every VC member locked before sync-device resolution; locked={locked_pks}, "
            f"bystander m3={m3.pk} missing"
        )


@pytest.mark.django_db
class TestMergeNetBoxDevicesViewFailClosed(_MergeViewHarness):
    def test_a_donor_link_that_changed_before_the_lock_is_refused(self):
        """The live row of the new ID was not read, so nothing says that it can be the controller of the winner."""
        from django.db import connection

        winner = make_device("merge-moved-winner", librenms_cf={self.server_key: {"id": 20}})
        donor = make_device("merge-moved-donor", librenms_cf={self.server_key: {"id": 30}})
        relinked = []

        def relink_at_the_lock(execute, sql, params, many, context):
            if not relinked and 'FROM "dcim_device"' in sql and "FOR UPDATE" in sql:
                relinked.append(donor)
                seed_stored_mapping_row(donor, {self.server_key: {"id": 31}})
            return execute(sql, params, many, context)

        with connection.execute_wrapper(relink_at_the_lock):
            response = self._post_merge(winner, donor)

        assert REFUSALS[Reason.IDENTITY_CHANGED] in response.content.decode()
        for device, entry in ((winner, {"id": 20}), (donor, {"id": 31})):
            device.refresh_from_db()
            assert stored_mapping_for_test(device) == {self.server_key: entry}

    """Merge preparation failures must return a toast and leave the donor unmigrated."""

    @transactional_db_with_all_apps()
    def test_a_lock_conflict_on_the_merge_locks_reaches_the_middleware(self):
        """The merge rolls back and the conflict escapes, so the middleware gives its "try again" answer."""
        from dcim.models import Device
        from django.db import OperationalError

        from netbox_librenms_plugin.transactions import classify_conflict

        winner = make_device("merge-lock-winner", librenms_cf={self.server_key: {"id": 20}})
        # A serial of its own, so the harness writes nothing while the donor row is locked.
        donor = make_device("merge-lock-donor", serial="MERGE-LOCK-DONOR", librenms_cf={self.server_key: {"id": 10}})

        with second_connection() as other:
            lock_row(other, Device, donor.pk)
            with lock_timeout(200), pytest.raises(OperationalError) as caught:
                self._post_merge(winner, donor)

        assert classify_conflict(caught.value)
        donor.refresh_from_db()
        assert stored_mapping_for_test(donor)[self.server_key] == {"id": 10}

    @pytest.mark.parametrize("change", ["hidden-duplicate", "target-serial-changed"])
    def test_a_serial_peer_that_no_longer_holds_under_the_lock_refuses_the_merge(self, change):
        """The donor is the serial peer of the hostname match; a write after validation breaks that evidence."""
        from dcim.models import Device

        from netbox_librenms_plugin.views.imports.serials import SERIAL_MATCH_LOST

        _seed_decorated_serial_rule()
        winner = make_device(f"merge-serial-lost-{change}-winner", librenms_cf={self.server_key: {"id": 20}})
        donor = make_device(
            f"merge-serial-lost-{change}-donor", serial="MERGE-SERIAL-LOST", librenms_cf={self.server_key: {"id": 10}}
        )

        user = make_view_user(
            f"merge-serial-lost-{change}-user",
            [("change", Device)],
            constraints=_hidden_twin_scope(change, winner, donor),
        )

        resp = self._post_merge(winner, donor, after_validation=_serial_match_lost(donor, change, user), user=user)

        assert resp["HX-Reswap"] == "none"
        assert SERIAL_MATCH_LOST.encode() in resp.content
        assert f"{donor.name}-twin".encode() not in resp.content
        assert stored_mapping_for_test(Device.objects.get(pk=donor.pk))[self.server_key] == {"id": 10}

    def test_orphan_host_id_merge_fails_closed_and_leaves_donor_unmigrated(self):
        """A winner holding both host id + oob and a donor with a distinct host-id-only link fails closed."""
        winner = make_device(
            "merge-orphan-winner",
            librenms_cf={self.server_key: {"id": 100, "oob": {"id": 50, "type": "idrac"}}},
        )
        donor = make_device(
            "<script>merge-orphan-donor</script>",
            librenms_cf={self.server_key: {"id": 200}},
        )

        resp = self._post_merge(winner, donor)

        assert resp.status_code == 200
        assert resp["HX-Reswap"] == "none"
        assert b"Cannot merge" in resp.content
        assert b"&lt;script&gt;merge-orphan-donor&lt;/script&gt;" in resp.content
        assert b"&amp;lt;script&amp;gt;" not in resp.content
        # Donor's link is preserved and it was NOT marked migrated (no orphaned LibreNMS host).
        donor.refresh_from_db()
        entry = stored_mapping_for_test(donor)[self.server_key]
        assert entry == {"id": 200}
        assert "_migrated_to" not in entry

    def test_corrupt_donor_oob_id_with_winner_oob_fails_closed_not_500(self):
        """A donor oob id the link merge skipped (winner already has an oob) fails closed at the marker, not a 500."""
        winner = make_device(
            "merge-f2-winner",
            librenms_cf={self.server_key: {"id": 5, "oob": {"id": 9, "type": "idrac"}}},
        )
        # Same host id (so the orphan guard doesn't fire) but a corrupt donor oob id. Because the
        # winner already holds an oob, the link merge skips validating the donor oob id; the
        # donor's migration marker is the one that rejects it, and that refusal must be guarded too.
        donor = make_device(
            "merge-f2-donor",
            librenms_cf={self.server_key: {"id": 5, "oob": {"id": "abc"}}},
        )

        resp = self._post_merge(winner, donor)

        assert resp.status_code == 200
        assert resp["HX-Reswap"] == "none"
        assert b"expected a positive integer" in resp.content
        donor.refresh_from_db()
        entry = stored_mapping_for_test(donor)[self.server_key]
        assert entry == {"id": 5, "oob": {"id": "abc"}}
        assert "_migrated_to" not in entry

    def test_a_refused_winner_save_rolls_back_the_donor_saved_before_it(self):
        """The donor saves first; when the winner's save refuses, the whole group rolls back and the refusal shows."""
        from django.db import IntegrityError, connection

        winner = make_device("merge-refused-winner", librenms_cf={self.server_key: {"id": 20}})
        donor = make_device("merge-refused-donor", librenms_cf={self.server_key: {"id": 10}})

        def refuse_the_winner_update(execute, sql, params, many, context):
            # A database refusal is not reproducible here without a second writer; inject it at the statement.
            if sql.startswith('UPDATE "dcim_device"') and params and params[-1] == winner.pk:
                raise IntegrityError("injected refusal of the winner's save")
            return execute(sql, params, many, context)

        with connection.execute_wrapper(refuse_the_winner_update):
            resp = self._post_merge(winner, donor)

        assert resp.status_code == 200
        assert resp["HX-Reswap"] == "none"
        assert b"integrity constraint" in resp.content
        donor.refresh_from_db()
        winner.refresh_from_db()
        assert stored_mapping_for_test(donor) == {self.server_key: {"id": 10}}
        assert stored_mapping_for_test(winner) == {self.server_key: {"id": 20}}

    def test_oob_transfer_valueerror_fails_closed_and_rolls_back(self, monkeypatch):
        """A ValueError from the oob_ip transfer (the TOCTOU race the lock guards) fails closed with rollback, not a 500."""
        import netbox_librenms_plugin.views.imports.actions as actions_mod
        from netbox_librenms_plugin.tests.conftest import ip_on

        winner = make_device("merge-f5-winner", librenms_cf={self.server_key: {"id": 20}})
        donor = make_device("merge-f5-donor", librenms_cf={self.server_key: {"id": 10}})
        oob_ip = ip_on(winner, "192.0.2.11/32", "mgmt0")  # IP on a WINNER interface → transfer path runs
        donor.oob_ip = oob_ip
        donor.save()

        # The pre-check (locked_iface.device_id == winner.pk) passes, but set_device_ip_fk re-reads
        # a now-stale cached assignment and raises — the concurrency race the lock exists to catch.
        # Patch the exact boundary (the race is not deterministically reproducible single-threaded).
        real = actions_mod.set_device_ip_fk

        def racy(device, field, ip, *, save=True):
            if field == "oob_ip" and ip is not None:
                raise ValueError("set_device_ip_fk: address is not assigned to an interface on that device")
            return real(device, field, ip, save=save)

        monkeypatch.setattr(actions_mod, "set_device_ip_fk", racy)
        resp = self._post_merge(winner, donor)

        assert resp.status_code == 200
        assert resp["HX-Reswap"] == "none"
        assert b"address is not assigned to an interface" in resp.content
        # Rolled back: donor keeps its oob_ip and link, winner never claimed it, no marker stamped.
        donor.refresh_from_db()
        winner.refresh_from_db()
        assert donor.oob_ip_id == oob_ip.pk
        assert winner.oob_ip_id is None
        entry = stored_mapping_for_test(donor)[self.server_key]
        assert entry == {"id": 10}
        assert "_migrated_to" not in entry

    def test_oob_ip_lock_database_error_fails_closed_without_leaking_backend_text(self, monkeypatch):
        """A DB failure while acquiring the OOB-IP lock returns a safe toast and rolls back."""
        from django.db import DatabaseError

        from ipam.models import IPAddress
        from netbox_librenms_plugin.tests.conftest import ip_on

        winner = make_device("merge-db-lock-winner", librenms_cf={self.server_key: {"id": 20}})
        donor = make_device("merge-db-lock-donor", librenms_cf={self.server_key: {"id": 10}})
        oob_ip = ip_on(winner, "192.0.2.12/32", "mgmt0")
        donor.oob_ip = oob_ip
        donor.save()

        def fail_oob_lock():
            raise DatabaseError("forced lock timeout with backend detail")

        monkeypatch.setattr(IPAddress.objects, "select_for_update", fail_oob_lock)
        resp = self._post_merge(winner, donor)

        assert resp.status_code == 200
        assert resp["HX-Reswap"] == "none"
        assert b"database operation failed" in resp.content
        assert b"forced lock timeout" not in resp.content
        donor.refresh_from_db()
        winner.refresh_from_db()
        assert donor.oob_ip_id == oob_ip.pk
        assert winner.oob_ip_id is None
        assert stored_mapping_for_test(donor)[self.server_key] == {"id": 10}

    def test_device_lock_database_error_fails_closed_without_leaking_backend_text(self, monkeypatch):
        """A DB failure while locking the merge pair returns a safe retry toast, not a 500."""
        from dcim.models import Device
        from django.db import DatabaseError

        winner = make_device("merge-device-lock-winner", librenms_cf={self.server_key: {"id": 20}})
        donor = make_device("merge-device-lock-donor", librenms_cf={self.server_key: {"id": 10}})

        def fail_device_lock():
            raise DatabaseError("forced primary lock timeout with backend detail")

        monkeypatch.setattr(Device.objects, "select_for_update", fail_device_lock)
        resp = self._post_merge(winner, donor)

        assert resp.status_code == 200
        assert resp["HX-Reswap"] == "none"
        assert b"database operation failed" in resp.content
        assert b"forced primary lock timeout" not in resp.content
        donor.refresh_from_db()
        winner.refresh_from_db()
        assert stored_mapping_for_test(donor)[self.server_key] == {"id": 10}
        assert stored_mapping_for_test(winner)[self.server_key] == {"id": 20}


@pytest.mark.django_db
class TestSuggestOOBInterface:
    """_suggest_oob_interface: pre-select an OOB/mgmt-named interface + default new name."""

    def test_picks_idrac_named_interface(self):
        from netbox_librenms_plugin.views.imports.actions import _suggest_oob_interface

        dev = make_device("oob-suggest-idrac")
        make_interface(dev, "eth0")
        idrac = make_interface(dev, "iDRAC")
        sid, new_name = _suggest_oob_interface(dev, {"type": "idrac"})
        assert sid == idrac.pk
        assert new_name == "idrac0"

    def test_picks_cimc_named_interface(self):
        # cimc is in OOB_TYPES (detection) but was missing from the interface-suggester pattern,
        # so a cimc0 interface was never pre-selected. The pattern is now derived from OOB_TYPES.
        from netbox_librenms_plugin.views.imports.actions import _suggest_oob_interface

        dev = make_device("oob-suggest-cimc")
        make_interface(dev, "eth0")
        cimc = make_interface(dev, "cimc0")
        sid, new_name = _suggest_oob_interface(dev, {"type": "cimc"})
        assert sid == cimc.pk
        assert new_name == "cimc0"

    def test_no_match_returns_none_and_typed_default(self):
        from netbox_librenms_plugin.views.imports.actions import _suggest_oob_interface

        dev = make_device("oob-suggest-nomatch")
        make_interface(dev, "eth0")
        sid, new_name = _suggest_oob_interface(dev, {"type": "ilo"})
        assert sid is None
        assert new_name == "ilo0"

    def test_missing_type_defaults_to_oob(self):
        from netbox_librenms_plugin.views.imports.actions import _suggest_oob_interface

        dev = make_device("oob-suggest-notype")
        sid, new_name = _suggest_oob_interface(dev, {})
        assert sid is None
        assert new_name == "oob0"

    def test_substring_token_is_not_matched(self):
        """A name that merely contains an OOB token as a substring (no word boundary) is not pre-selected."""
        from netbox_librenms_plugin.views.imports.actions import _suggest_oob_interface

        dev = make_device("oob-suggest-substring")
        # "bmcswitch-uplink" contains "bmc" and "submgmt" contains "mgmt", but neither is an
        # OOB/management interface — without word-boundary anchoring both falsely matched.
        make_interface(dev, "bmcswitch-uplink")
        make_interface(dev, "submgmt")
        sid, new_name = _suggest_oob_interface(dev, {"type": "bmc"})
        assert sid is None
        assert new_name == "bmc0"

    def test_token_with_trailing_index_still_matches(self):
        """A genuine OOB/management interface (token + optional index) is still pre-selected."""
        from netbox_librenms_plugin.views.imports.actions import _suggest_oob_interface

        dev = make_device("oob-suggest-mgmt")
        make_interface(dev, "eth0")
        mgmt = make_interface(dev, "mgmt0")
        sid, new_name = _suggest_oob_interface(dev, {"type": "oob"})
        assert sid == mgmt.pk
        assert new_name == "oob0"


@pytest.mark.django_db
class TestResolveOOBInterface:
    """AddAsOOBView._resolve_oob_interface: select existing / create new / none."""

    def _view(self):
        from netbox_librenms_plugin.views.imports.actions import AddAsOOBView

        return object.__new__(AddAsOOBView)

    def test_none_when_no_selection(self):
        view = self._view()
        dev = make_device("oob-res-none")
        req = _make_request(post={})
        assert view._resolve_oob_interface(req, dev) == (None, None)

    def test_existing_interface_by_id(self):
        from django.db import transaction

        view = self._view()
        dev = make_device("oob-res-existing")
        iface = make_interface(dev, "eth0")
        # Superuser: the reused interface is now read through a restricted queryset, and this
        # test is about resolving the selection, not about the grant (see
        # TestGatedViewsRefuseOutOfScopeObjects for the scoping itself).
        req = _make_request(post={"oob_interface_id": str(iface.pk)}, user_is_superuser=True)
        with transaction.atomic():
            result_iface, reason = view._resolve_oob_interface(req, dev)
        assert result_iface.pk == iface.pk and reason is None

    def test_a_non_ascii_digit_id_is_refused(self):
        """Only plain ASCII digits name a pk; int() also reads fullwidth digits."""
        from django.db import transaction

        from dcim.models import Interface

        from netbox_librenms_plugin.tests.view_test_helpers import make_request, make_user_with_perms

        view = self._view()
        dev = make_device("oob-res-digit-forms")
        iface = make_interface(dev, "eth0")
        user = make_user_with_perms("oob-res-digit-forms", [("view", Interface)])
        # int() reads fullwidth digits too, so this string spells the real pk.
        fullwidth = "".join(chr(ord(digit) - ord("0") + 0xFF10) for digit in str(iface.pk))
        req = make_request("post", {"oob_interface_id": fullwidth}, user=user)

        with transaction.atomic():
            result_iface, reason = view._resolve_oob_interface(req, dev)

        assert (result_iface, reason) == (None, None)

    def test_create_new_interface(self):
        from django.db import transaction

        from dcim.models import Interface

        view = self._view()
        dev = make_device("oob-res-create")
        req = _make_request(
            post={"oob_interface_id": "__new__", "oob_new_interface_name": "idrac0"},
            user_is_superuser=True,
        )
        with transaction.atomic():
            result_iface, reason = view._resolve_oob_interface(req, dev)
        assert reason is None
        assert result_iface.pk is not None
        assert result_iface.name == "idrac0"
        assert result_iface.type == "other"
        # Really persisted on the device.
        assert Interface.objects.filter(device=dev, name="idrac0").exists()

    def test_create_new_interface_invalid_name_returns_reason(self):
        """A name far over the length limit fails real ``full_clean`` → reason 'interface_name' (surfaced as a warning), not a 500, and nothing is persisted."""
        from django.db import transaction

        from dcim.models import Interface

        view = self._view()
        dev = make_device("oob-res-badname")
        long_name = "x" * 500
        req = _make_request(
            post={"oob_interface_id": "__new__", "oob_new_interface_name": long_name},
            user_is_superuser=True,
        )
        with transaction.atomic():
            result_iface, reason = view._resolve_oob_interface(req, dev)
        assert result_iface is None
        assert reason == "interface_name"
        assert not Interface.objects.filter(device=dev, name=long_name).exists()

    def test_new_reuses_existing_locked_interface(self):
        """An interface with the requested (device, name) already exists → it is reused, no create, regardless of the 'add' permission."""
        from dcim.models import Interface
        from django.db import transaction

        from netbox_librenms_plugin.tests.view_test_helpers import make_request, make_user_with_perms

        view = self._view()
        dev = make_device("oob-res-reuse")
        existing = make_interface(dev, "idrac0")
        user = make_user_with_perms("oob-res-reuse", [("view", Interface)])
        req = make_request(
            "post",
            {"oob_interface_id": "__new__", "oob_new_interface_name": "idrac0"},
            user=user,
        )
        assert not user.has_perm("dcim.add_interface")
        with transaction.atomic():
            result_iface, reason = view._resolve_oob_interface(req, dev)
        assert result_iface.pk == existing.pk and reason is None

    def test_new_does_not_reuse_an_interface_outside_the_view_grant(self):
        """The name-based reuse path must match the scoped explicit-PK path."""
        from dcim.models import Interface
        from django.db import transaction

        from netbox_librenms_plugin.tests.view_test_helpers import grant, make_request, make_user_with_perms

        view = self._view()
        device = make_device("oob-res-name-scope")
        hidden = make_interface(device, "idrac0")
        allowed = make_interface(device, "eth0")
        user = make_user_with_perms("oob-interface-view-scope", [("add", Interface)])
        user = grant(user, "view", Interface, constraints={"pk": allowed.pk})
        request = make_request(
            "post",
            {"oob_interface_id": "__new__", "oob_new_interface_name": hidden.name},
            user=user,
        )

        with transaction.atomic():
            result_iface, reason = view._resolve_oob_interface(request, device)

        # A dedicated reason, not the "no selection made" pair: the caller DID choose a name, and
        # the message chain would otherwise tell the operator to choose one.
        assert result_iface is None and reason == "interface_unavailable"

    def test_explicit_pk_outside_the_view_grant_reports_the_scope_reason(self):
        """An explicit PK the caller may not view must report the scope reason, not "no selection"."""
        from dcim.models import Interface
        from django.db import transaction

        from netbox_librenms_plugin.tests.view_test_helpers import grant, make_request, make_user_with_perms

        view = self._view()
        device = make_device("oob-res-pk-scope")
        hidden = make_interface(device, "idrac0")
        allowed = make_interface(device, "eth0")
        user = make_user_with_perms("oob-interface-pk-scope", [("add", Interface)])
        user = grant(user, "view", Interface, constraints={"pk": allowed.pk})
        request = make_request("post", {"oob_interface_id": str(hidden.pk)}, user=user)

        with transaction.atomic():
            result_iface, reason = view._resolve_oob_interface(request, device)

        # The caller DID select an interface, so the "no selection made" pair would make the
        # message chain tell the operator to choose one.
        assert result_iface is None and reason == "interface_unavailable"

    def test_create_without_add_perm_is_refused(self):
        """No existing row + user lacks Interface 'add' → the write-time re-check refuses the create rather than silently creating it."""
        from django.db import transaction

        from dcim.models import Interface

        view = self._view()
        dev = make_device("oob-res-noperm")
        req = make_view_request(
            "post",
            {"oob_interface_id": "__new__", "oob_new_interface_name": "idrac0"},
            user=make_view_user("oob-res-no-add-user", [("view", Interface)]),
        )
        with transaction.atomic():
            result_iface, reason = view._resolve_oob_interface(req, dev)
        assert result_iface is None and reason == "add_interface"
        assert not Interface.objects.filter(device=dev, name="idrac0").exists()

    def test_new_without_name_returns_none(self):
        view = self._view()
        dev = make_device("oob-res-noname")
        req = _make_request(post={"oob_interface_id": "__new__", "oob_new_interface_name": ""})
        assert view._resolve_oob_interface(req, dev) == (None, None)


@pytest.mark.django_db
class TestAttachOOBIp:
    """AddAsOOBView._attach_oob_ip: reuse/re-home or create an interface-assigned IP."""

    def _view(self):
        from netbox_librenms_plugin.views.imports.actions import AddAsOOBView

        return object.__new__(AddAsOOBView)

    def test_invalid_ip_returns_invalid(self):
        view = self._view()
        dev = make_device("oob-ip-invalid")
        iface = make_interface(dev, "idrac0")
        ip, reason = view._attach_oob_ip(_make_request(post={}), "not-an-ip", iface)
        assert ip is None and reason == "invalid"

    def test_creates_v4_slash32_when_missing(self):
        from django.db import transaction

        view = self._view()
        dev = make_device("oob-ip-create")
        iface = make_interface(dev, "idrac0")
        with transaction.atomic():
            ip, reason = view._attach_oob_ip(
                _make_request(post={}, user_is_superuser=True),
                "10.0.0.9",
                iface,
            )
        assert reason is None
        assert str(ip.address) == "10.0.0.9/32"
        assert ip.assigned_object == iface
        assert ip.status == "active"

    def test_rehomes_existing_unassigned_ip(self):
        from django.db import transaction
        from ipam.models import IPAddress

        from netbox_librenms_plugin.tests.view_test_helpers import make_request, make_user_with_perms

        view = self._view()
        dev = make_device("oob-ip-rehome")
        iface = make_interface(dev, "idrac0")
        existing = make_ip("10.0.0.9/24")  # unassigned host match
        user = make_user_with_perms("oob-ip-rehome", [("change", IPAddress)])
        request = make_request("post", user=user)
        with change_logging(request), transaction.atomic():
            ip, reason = view._attach_oob_ip(request, "10.0.0.9", iface)
        assert ip.pk == existing.pk and reason is None
        existing.refresh_from_db()
        assert existing.assigned_object == iface
        assert_update_logged(existing, "assigned_object_id", None, iface.pk)

    def test_an_address_already_on_the_interface_is_returned_without_a_write(self):
        from django.db import transaction
        from ipam.models import IPAddress

        from netbox_librenms_plugin.tests.view_test_helpers import make_request, make_user_with_perms

        view = self._view()
        dev = make_device("oob-ip-already-home")
        iface = make_interface(dev, "idrac0")
        existing = make_ip("10.0.0.9/24", assigned_object=iface)
        stored = IPAddress.objects.values_list("last_updated", flat=True).get(pk=existing.pk)
        request = make_request("post", user=make_user_with_perms("oob-ip-already-home", [("change", IPAddress)]))
        with change_logging(request), transaction.atomic():
            ip, reason = view._attach_oob_ip(request, "10.0.0.9", iface)
        assert ip.pk == existing.pk and reason is None
        assert IPAddress.objects.values_list("last_updated", flat=True).get(pk=existing.pk) == stored

    def test_vrf_scoped_ip_not_rehomed_creates_global_ip(self):
        """A same-host IP that lives in a VRF must NOT be re-homed: the create path makes a global (no-VRF) /32, so the lookup must be scoped to the global table — overlapping RFC1918 space in a tenant VRF is a different address."""
        from django.db import transaction

        from ipam.models import VRF

        view = self._view()
        dev = make_device("oob-ip-vrf")
        iface = make_interface(dev, "idrac0")
        vrf = VRF.objects.create(name="cust-a")
        from ipam.models import IPAddress

        tenant_ip = IPAddress.objects.create(address="10.0.0.9/24", vrf=vrf, status="active")
        with transaction.atomic():
            ip, reason = view._attach_oob_ip(
                _make_request(post={}, user_is_superuser=True),
                "10.0.0.9",
                iface,
            )
        assert reason is None
        # A NEW global /32 was created; the tenant's VRF row was not hijacked.
        assert ip.pk != tenant_ip.pk
        assert ip.vrf_id is None and str(ip.address) == "10.0.0.9/32"
        assert ip.assigned_object == iface
        tenant_ip.refresh_from_db()
        assert tenant_ip.assigned_object is None and tenant_ip.vrf_id == vrf.pk

    def test_vrf_row_does_not_make_global_match_ambiguous(self):
        """A VRF row sharing the host IP must not trip the ambiguity refusal: the single global-table row is the unambiguous re-home candidate."""
        from django.db import transaction

        from ipam.models import VRF, IPAddress

        from netbox_librenms_plugin.tests.view_test_helpers import make_request, make_user_with_perms

        view = self._view()
        dev = make_device("oob-ip-vrf-ambig")
        iface = make_interface(dev, "idrac0")
        existing = make_ip("10.0.0.9/24")  # global, unassigned → the legitimate candidate
        IPAddress.objects.create(address="10.0.0.9/24", vrf=VRF.objects.create(name="cust-b"), status="active")
        user = make_user_with_perms("oob-ip-vrf-ambig", [("change", IPAddress)])
        with transaction.atomic():
            ip, reason = view._attach_oob_ip(make_request("post", user=user), "10.0.0.9", iface)
        assert reason is None and ip.pk == existing.pk
        existing.refresh_from_db()
        assert existing.assigned_object == iface

    def test_does_not_steal_ip_from_other_device(self):
        from django.db import transaction

        view = self._view()
        dev = make_device("oob-ip-mine")
        iface = make_interface(dev, "idrac0")
        other = make_device("oob-ip-other")
        other_iface = make_interface(other, "eth0")
        make_ip("10.0.0.9/24", assigned_object=other_iface)
        with transaction.atomic():
            ip, reason = view._attach_oob_ip(_make_request(post={}), "10.0.0.9", iface)
        assert ip is None and reason == "address_taken"

    def test_ambiguous_match_is_refused(self):
        """Two IPAddress rows share the host IP (net_host ignores prefix length): refuse rather than re-home the wrong one by DB ordering."""
        from django.db import transaction

        from ipam.models import IPAddress

        view = self._view()
        dev = make_device("oob-ip-ambig")
        iface = make_interface(dev, "idrac0")
        make_ip("10.0.0.9/24")
        make_ip("10.0.0.9/32")
        with transaction.atomic():
            ip, reason = view._attach_oob_ip(_make_request(post={}), "10.0.0.9", iface)
        assert ip is None and reason == "ambiguous"
        # Neither was re-homed and no third row was created.
        assert IPAddress.objects.filter(address__net_host="10.0.0.9").count() == 2

    def test_rehome_denied_without_change_permission(self):
        """TOCTOU backstop: re-homing an existing IP needs 'change'; an add-only user is refused."""
        from django.db import transaction

        view = self._view()
        dev = make_device("oob-ip-nochg")
        iface = make_interface(dev, "idrac0")
        existing = make_ip("10.0.0.9/24")  # unassigned → re-home path
        req = _make_request(post={})
        with transaction.atomic():
            ip, reason = view._attach_oob_ip(req, "10.0.0.9", iface)
        assert ip is None and reason == "change_address"
        existing.refresh_from_db()
        assert existing.assigned_object is None  # not re-homed

    def test_rehome_denied_outside_the_constrained_change_grant(self):
        """A model-level change permission must not re-home an excluded IP row."""
        from django.db import transaction
        from ipam.models import IPAddress

        from netbox_librenms_plugin.tests.view_test_helpers import grant, make_request, make_user_with_perms

        view = self._view()
        device = make_device("oob-ip-change-scope")
        interface = make_interface(device, "idrac0")
        hidden = make_ip("10.0.0.9/24")
        allowed = make_ip("10.0.0.10/24")
        user = make_user_with_perms("oob-ip-change-scope", [])
        user = grant(user, "change", IPAddress, constraints={"pk": allowed.pk})
        request = make_request("post", user=user)

        with transaction.atomic():
            ip, reason = view._attach_oob_ip(request, "10.0.0.9", interface)

        assert ip is None and reason == "change_address"
        hidden.refresh_from_db()
        assert hidden.assigned_object is None

    def test_create_denied_without_add_permission(self):
        """TOCTOU backstop on the create path: the locked create re-verifies 'add' and refuses an add-lacking user rather than creating the IP."""
        from django.db import transaction

        from ipam.models import IPAddress

        view = self._view()
        dev = make_device("oob-ip-noadd")
        iface = make_interface(dev, "idrac0")
        req = _make_request(post={})
        with transaction.atomic():
            ip, reason = view._attach_oob_ip(req, "10.0.0.9", iface)
        assert ip is None and reason == "add_address"
        assert not IPAddress.objects.filter(address__net_host="10.0.0.9").exists()

    def test_locks_candidate_row_with_select_for_update(self):
        """The candidate IP address row is locked through the caller's change-scoped queryset in the emitted SQL."""
        from django.db import connection, transaction
        from django.test.utils import CaptureQueriesContext
        from ipam.models import IPAddress

        from netbox_librenms_plugin.tests.view_test_helpers import make_request, make_user_with_perms

        view = self._view()
        dev = make_device("oob-ip-lock-sql")
        iface = make_interface(dev, "idrac0")
        existing = make_ip("10.0.0.9/24")
        user = make_user_with_perms("oob-ip-lock-sql", [("change", IPAddress)])
        with transaction.atomic(), CaptureQueriesContext(connection) as captured:
            ip, reason = view._attach_oob_ip(make_request("post", user=user), "10.0.0.9", iface)

        assert reason is None and ip.pk == existing.pk
        locking = [q["sql"] for q in captured.captured_queries if "FOR UPDATE" in q["sql"].upper()]
        assert locking, "the candidate row was never locked"
        # Name the locked table: a bare "OF " matches any substring, and the clause is what keeps
        # a permission join added by restrict() out of the lock set. The scoping itself is pinned
        # by test_rehome_denied_outside_the_constrained_change_grant.
        assert any('FOR UPDATE OF "IPAM_IPADDRESS"' in sql.upper() for sql in locking), (
            f"the lock did not name the address row: {locking}"
        )


@pytest.mark.django_db
class TestDecideOobIp:
    """decide_oob_ip: which rows of the address count, and which permissions the attach needs."""

    ADDRESS = "10.0.0.9"

    def _reason(self, device, *grants, address=ADDRESS):
        from netbox_librenms_plugin.views.imports.oob_ip import decide_oob_ip

        request = make_view_request("post", {}, user=make_view_user("oob-decision-user", grants))
        return decide_oob_ip(request, device, address).reason

    def test_a_new_address_and_a_new_interface_need_the_add_permissions(self):
        from dcim.models import Interface
        from ipam.models import IPAddress

        device = make_device("oob-decision")

        assert self._reason(device, ("add", Interface), ("add", IPAddress)) is None

    @pytest.mark.parametrize(("missing", "reason"), [("address", "add_address"), ("interface", "add_interface")])
    def test_a_missing_add_permission_is_a_reason(self, missing, reason):
        from dcim.models import Interface
        from ipam.models import IPAddress

        grant = ("add", Interface) if missing == "address" else ("add", IPAddress)

        assert self._reason(make_device("oob-decision"), grant) == reason

    @pytest.mark.parametrize("address", ["not-an-ip", "10.0.0.300"])
    def test_an_invalid_address_is_a_reason(self, address):
        assert self._reason(make_device("oob-decision"), address=address) == "invalid"

    def test_an_address_of_a_vrf_does_not_count(self):
        """The writer creates a global address, so it needs the add permission, not the change permission."""
        from ipam.models import VRF, IPAddress

        device = make_device("oob-decision")
        make_interface(device, "eth0")
        IPAddress.objects.create(address="10.0.0.9/24", vrf=VRF.objects.create(name="tenant"), status="active")
        from dcim.models import Interface

        assert self._reason(device, ("view", Interface), ("add", IPAddress)) is None

    @pytest.mark.parametrize("change", [True, False])
    @pytest.mark.parametrize("address", ["10.0.0.9", "10.0.0.9/24", "2001:db8::9"])
    def test_an_address_of_the_device_needs_the_change_permission(self, address, change):
        from dcim.models import Interface
        from ipam.models import IPAddress

        device = make_device("oob-decision")
        host = address.partition("/")[0]
        make_ip(f"{host}/{64 if ':' in host else 24}", assigned_object=make_interface(device, "eth0"))
        grants = [("view", Interface), ("add", IPAddress), *([("change", IPAddress)] if change else [])]

        assert self._reason(device, *grants, address=address) == (None if change else "change_address")

    def test_an_address_of_a_vm_belongs_to_another_object(self):
        """The interface of the VM can have the pk of an interface of the Device."""
        from virtualization.models import VMInterface

        port = VMInterface.objects.create(virtual_machine=make_vm("oob-decision-vm"), name="eth0")
        make_ip("10.0.0.9/32", assigned_object=port)

        assert self._reason(make_device("oob-decision")) == "address_taken"

    def test_several_rows_of_the_address_are_ambiguous(self):
        device = make_device("oob-decision")
        make_ip("10.0.0.9/32", assigned_object=make_interface(device, "idrac0"))
        make_ip("10.0.0.9/24")

        assert self._reason(device) == "ambiguous"


class TestOOBInterfaceSelectTemplate:
    """The OOB interface picker toggles the "new name" input via a script block (extracted from an inline onchange) so it works under CSP and is maintainable."""

    def _render(self):
        from django.template.loader import render_to_string

        return render_to_string(
            "netbox_librenms_plugin/htmx/_oob_interface_select.html",
            {
                "libre_device": {"device_id": 7},
                "oob_interfaces": [],
                "oob_suggested_interface_id": None,
                "oob_default_new_name": "",
                "validation": {},
            },
        )

    def test_no_inline_onchange_handler(self):
        assert "onchange=" not in self._render()

    def test_wires_change_handler_via_script_block(self):
        html = self._render()
        assert 'addEventListener("change"' in html
        # Targets this device's own select id (namespaced by device_id).
        assert 'getElementById("oob-iface-7")' in html

    def test_initializes_create_state_on_load(self):
        """The script must sync the "new name" input once on load (not only on change), so the input matches the rendered selection even if it differs from the server-side display logic (e.g. a browser-restored form value)."""
        html = self._render()
        assert "function syncCreateState()" in html
        # Bound to change AND invoked immediately so initial state is authoritative.
        assert 'addEventListener("change", syncCreateState)' in html
        assert "syncCreateState();" in html


# ---------------------------------------------------------------------------
# AddAsOOBView._attach_oob_ip — foreign-key conflict handling (real DB)
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestAttachOobIpForeignKeyConflict:
    """_attach_oob_ip must not try to re-home an IP that is another device's primary/oob FK."""

    def test_conflict_when_ip_is_another_devices_oob_fk(self):
        from dcim.models import Interface
        from django.db import transaction
        from ipam.models import IPAddress

        from netbox_librenms_plugin.views.imports.actions import AddAsOOBView

        donor = make_device("oob-donor")
        target = make_device("oob-target")
        target_iface = Interface.objects.create(device=target, name="mgmt0", type="1000base-t")

        # X is not assigned to ANY interface, yet it IS the donor's oob_ip — a state reachable
        # because the import path persists oob_ip via save(update_fields=[...]) (no full_clean()).
        ip = IPAddress.objects.create(address="10.10.0.5/32", status="active")
        donor.oob_ip = ip
        donor.save(update_fields=["oob_ip"])
        ip.refresh_from_db()
        assert ip.assigned_object is None

        request = RequestFactory().post("/")
        request.user = make_superuser()

        # select_for_update needs an open transaction (the real caller provides one).
        with transaction.atomic():
            result_ip, reason = AddAsOOBView._attach_oob_ip(request, "10.10.0.5", target_iface)

        # Must surface a clean conflict, NOT re-home the IP into a doomed UNIQUE-constraint save.
        assert result_ip is None
        assert reason == "address_taken"
        # The donor still owns it; nothing was silently re-homed.
        donor.refresh_from_db()
        ip.refresh_from_db()
        assert donor.oob_ip_id == ip.pk
        assert ip.assigned_object is None


# ---------------------------------------------------------------------------
# _save_device — update_fields save still honours cross-field consistency (real DB)
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestSaveDeviceValidatesPlatformDeviceTypeConsistency:
    """update_fields saves skip full_clean(), but a device_type/platform write must still honour the platform/manufacturer cross-field rule."""

    def test_update_fields_save_rejects_manufacturer_mismatch(self):
        from dcim.models import DeviceType, Manufacturer, Platform

        from netbox_librenms_plugin.views.imports.actions import _save_device

        device = make_device("dt-consistency")  # device_type=TestDT, manufacturer=TestMfr
        mfr_a = Manufacturer.objects.get(slug="test-mfr")
        mfr_b, _ = Manufacturer.objects.get_or_create(name="OtherMfr", slug="other-mfr")
        # Platform limited to TestMfr — consistent with the device's current device_type.
        platform = Platform.objects.create(name="P-testmfr", slug="p-testmfr", manufacturer=mfr_a)
        device.platform = platform
        device.save(update_fields=["platform"])
        # A device_type from a DIFFERENT manufacturer than the platform allows.
        dt_other = DeviceType.objects.create(model="DT-other", slug="dt-other", manufacturer=mfr_b)

        device.device_type = dt_other
        resp = _save_device(device, ["device_type"], checked=checked_host(device))

        # Rejected with an error response, NOT silently persisted with a success toast.
        assert resp is not None
        device.refresh_from_db()
        assert device.device_type_id != dt_other.pk

    def test_update_fields_save_allows_consistent_device_type(self):
        from dcim.models import DeviceType, Manufacturer, Platform

        from netbox_librenms_plugin.views.imports.actions import _save_device

        device = make_device("dt-consistent-ok")
        mfr_a = Manufacturer.objects.get(slug="test-mfr")
        platform = Platform.objects.create(name="P-ok", slug="p-ok", manufacturer=mfr_a)
        device.platform = platform
        device.save(update_fields=["platform"])
        # Same-manufacturer device_type — the consistent case must still save cleanly.
        dt_same = DeviceType.objects.create(model="DT-same", slug="dt-same", manufacturer=mfr_a)

        device.device_type = dt_same
        resp = _save_device(device, ["device_type"], checked=checked_host(device))

        assert resp is None
        device.refresh_from_db()
        assert device.device_type_id == dt_same.pk


# ---------------------------------------------------------------------------
# DeviceValidationDetailsView._build_id_server_info — per-server id validation (real DB)
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestBuildIdServerInfoRejectsNonPositiveIds:
    """Per-server mapping rows must reject 0/negative/malformed host ids (LibreNMS ids start at 1)."""

    def test_zero_negative_and_malformed_host_ids_skipped(self):
        from netbox_librenms_plugin.views.imports.actions import DeviceValidationDetailsView

        device = make_device("idsrv")
        seed_stored_mapping(
            device,
            {
                "s_zero_int": 0,
                "s_zero_str": "0",
                "s_dict_zero": {"id": 0},
                "s_neg": -5,
                "s_bool": True,
                "s_good": 42,
                "s_good_dict": {"id": 7},
            },
            save=True,
        )

        result = DeviceValidationDetailsView._build_id_server_info(device)

        # Only the genuinely-positive host ids survive — no bogus device_id 0 / -5 rows.
        server_keys = {r["server_key"]: r["device_id"] for r in (result or [])}
        assert server_keys == {"s_good": 42, "s_good_dict": 7}

    def test_oob_only_entry_is_surfaced_with_controller_id(self):
        from netbox_librenms_plugin.views.imports.actions import DeviceValidationDetailsView

        device = make_device("idsrv-oob")
        seed_stored_mapping(
            device,
            {
                "host_srv": {"id": 10},
                "oob_srv": {"oob": {"id": 99}},  # OOB-only link: no host "id"
            },
            save=True,
        )

        result = DeviceValidationDetailsView._build_id_server_info(device)

        # The OOB-only link is still a real link — surface it (controller id), mirroring the
        # device-sync modal, rather than dropping it and risking a duplicate re-import.
        mapping = {r["server_key"]: r["device_id"] for r in (result or [])}
        assert mapping == {"host_srv": 10, "oob_srv": 99}


# ---------------------------------------------------------------------------
# _suggest_oob_interface — reuses a caller-materialized interface list (real DB)
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestSuggestOobInterfaceReusesMaterializedList:
    """_suggest_oob_interface must reuse a caller-materialized interface list, not re-query."""

    def test_no_query_when_interfaces_supplied(self):
        from dcim.models import Interface
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from netbox_librenms_plugin.views.imports.actions import _suggest_oob_interface

        device = make_device("oob-reuse")
        Interface.objects.create(device=device, name="idrac0", type="1000base-t")
        interfaces = list(device.interfaces.all())  # caller already materialized them

        with CaptureQueriesContext(connection) as ctx:
            iface_id, default_name = _suggest_oob_interface(device, {"type": "idrac"}, interfaces=interfaces)

        assert iface_id is not None  # matched idrac0
        assert default_name == "idrac0"
        # The supplied list is reused — no second device.interfaces.all() query.
        assert len(ctx.captured_queries) == 0


# ---------------------------------------------------------------------------
# AddDeviceTypeMappingView — single upfront [:2] ambiguity fetch (real DB)
# ---------------------------------------------------------------------------


@contextmanager
def _another_session_commits_before(create, model, statement, *, occurrence):
    """Run ``create()`` in another session and commit it just before the *occurrence*-th *statement* on *model*'s table."""
    table = f'"{model._meta.db_table}"'
    seen = 0

    def in_own_session():
        try:
            create()
        finally:
            connections.close_all()

    def hook(execute, sql, params, many, context):
        nonlocal seen
        if sql.lstrip().upper().startswith(statement) and table in sql:
            seen += 1
            if seen == occurrence:
                with bounded_executor(max_workers=1) as pool:
                    pool.submit(in_own_session).result(timeout=10)
        return execute(sql, params, many, context)

    with connection.execute_wrapper(hook):
        yield
    assert seen >= occurrence, f"only {seen} {statement} statement(s) on {table} ran"


@pytest.mark.django_db
class TestMappingChangeScope:
    """Natural-key mapping updates must remain inside constrained change grants."""

    @pytest.fixture(autouse=True)
    def _configure_librenms_server(self, request, settings, monkeypatch):
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
        self.server_key = f"mapping-scope-{request.node.name}".replace("_", "-")
        with run_librenms_server() as server:
            configure_test_servers(
                settings,
                {
                    self.server_key: {
                        "librenms_url": server.url,
                        "api_token": "test-token",
                        "verify_ssl": False,
                    }
                },
            )
            self.librenms_server = server
            yield

    def _register_device(self, name, *, hardware="Mapping Scope Hardware", os="mapping-scope-os"):
        device_id = 73
        target = make_device(name, librenms_cf={self.server_key: {"id": device_id}})
        self.librenms_server.device_info_response(
            device_id=device_id,
            hostname=name,
            hardware=hardware,
            os=os,
            serial=target.serial,
            ip="198.18.0.73",
        )
        self.librenms_server.vc_inventory_callable(device_id, [], {})
        return target, device_id

    def _post(self, view, user, device_id, **data):
        request = make_view_request(
            "post",
            {"server_key": self.server_key, **data},
            user=user,
            HTTP_HX_REQUEST="true",
        )
        with change_logging(request):
            return post_view(view, request, device_id=device_id)

    def test_device_type_mapping_outside_change_grant_is_not_updated(self):
        from dcim.models import DeviceType

        from netbox_librenms_plugin.models import DeviceTypeMapping
        from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms
        from netbox_librenms_plugin.utils import apply_normalization_rules
        from netbox_librenms_plugin.views.imports.actions import AddDeviceTypeMappingView

        old_type = make_device("mapping-scope-old").device_type
        new_type = DeviceType.objects.create(
            manufacturer=old_type.manufacturer,
            model="Mapping Scope New Type",
            slug="mapping-scope-new-type",
        )
        allowed = DeviceTypeMapping.objects.create(librenms_hardware="allowed-hw", netbox_device_type=old_type)
        raw_hardware = "Hidden Hardware Scope"
        mapping_hardware = apply_normalization_rules(value=raw_hardware, scope="device_type")
        hidden = DeviceTypeMapping.objects.create(librenms_hardware=mapping_hardware, netbox_device_type=old_type)
        _target, device_id = self._register_device("mapping-scope-hidden-device", hardware=raw_hardware)
        user = make_user_with_perms("mapping-change-scope", [("view", type(old_type))])
        user = grant(user, "change", DeviceTypeMapping, constraints={"pk": allowed.pk})

        response = self._post(
            AddDeviceTypeMappingView(),
            user,
            device_id,
            device_type_id=str(new_type.pk),
        )

        # The refusal text, not just the unchanged row: a failed permission gate, a rebind
        # failure and the broad except all leave the mapping alone too.
        assert b"Existing mapping is no longer available." in response.content
        hidden.refresh_from_db()
        assert hidden.netbox_device_type_id == old_type.pk

    def test_platform_mapping_outside_change_grant_is_not_updated(self):
        from dcim.models import Platform

        from netbox_librenms_plugin.models import PlatformMapping
        from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms
        from netbox_librenms_plugin.views.imports.actions import AddPlatformMappingView

        old_platform = Platform.objects.create(name="Mapping Scope Old", slug="mapping-scope-old")
        new_platform = Platform.objects.create(name="Mapping Scope New", slug="mapping-scope-new")
        allowed = PlatformMapping.objects.create(librenms_os="allowed-os", netbox_platform=old_platform)
        hidden = PlatformMapping.objects.create(librenms_os="hidden-os", netbox_platform=old_platform)
        _target, device_id = self._register_device("platform-mapping-scope-hidden-device", os=hidden.librenms_os)
        user = make_user_with_perms("platform-mapping-change-scope", [("view", Platform)])
        user = grant(user, "change", PlatformMapping, constraints={"pk": allowed.pk})

        response = self._post(
            AddPlatformMappingView(),
            user,
            device_id,
            platform_id=str(new_platform.pk),
        )

        assert b"Existing mapping is no longer available." in response.content
        hidden.refresh_from_db()
        assert hidden.netbox_platform_id == old_platform.pk

    def test_device_type_mapping_inside_change_grant_is_updated(self):
        """An in-scope device-type mapping still updates, proving the restricted path does not skip all writes."""
        from dcim.models import DeviceType

        from netbox_librenms_plugin.models import DeviceTypeMapping
        from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms
        from netbox_librenms_plugin.utils import apply_normalization_rules
        from netbox_librenms_plugin.views.imports.actions import AddDeviceTypeMappingView

        old_type = make_device("mapping-control-old").device_type
        new_type = DeviceType.objects.create(
            manufacturer=old_type.manufacturer,
            model="Mapping Control New Type",
            slug="mapping-control-new-type",
        )
        raw_hardware = "Allowed Hardware Control"
        mapping_hardware = apply_normalization_rules(value=raw_hardware, scope="device_type")
        allowed = DeviceTypeMapping.objects.create(librenms_hardware=mapping_hardware, netbox_device_type=old_type)
        _target, device_id = self._register_device("mapping-scope-allowed-device", hardware=raw_hardware)
        user = make_user_with_perms("mapping-change-control", [("view", type(old_type))])
        user = grant(user, "change", DeviceTypeMapping, constraints={"pk": allowed.pk})

        response = self._post(
            AddDeviceTypeMappingView(),
            user,
            device_id,
            device_type_id=str(new_type.pk),
        )

        assert b"Existing mapping is no longer available." not in response.content
        assert b' id="htmx-modal-content"' in response.content
        allowed.refresh_from_db()
        assert allowed.netbox_device_type_id == new_type.pk
        assert_update_logged(allowed, "netbox_device_type", old_type.pk, new_type.pk)

    def test_platform_mapping_inside_change_grant_is_updated(self):
        """Control for the platform refusal above (see the device-type control)."""
        from dcim.models import Platform

        from netbox_librenms_plugin.models import PlatformMapping
        from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms
        from netbox_librenms_plugin.views.imports.actions import AddPlatformMappingView

        old_platform = Platform.objects.create(name="Mapping Control Old", slug="mapping-control-old")
        new_platform = Platform.objects.create(name="Mapping Control New", slug="mapping-control-new")
        allowed = PlatformMapping.objects.create(librenms_os="allowed-control-os", netbox_platform=old_platform)
        _target, device_id = self._register_device("platform-mapping-scope-allowed-device", os=allowed.librenms_os)
        user = make_user_with_perms("platform-mapping-change-control", [("view", Platform)])
        user = grant(user, "change", PlatformMapping, constraints={"pk": allowed.pk})

        response = self._post(
            AddPlatformMappingView(),
            user,
            device_id,
            platform_id=str(new_platform.pk),
        )

        assert b"Existing mapping is no longer available." not in response.content
        assert b' id="htmx-modal-content"' in response.content
        allowed.refresh_from_db()
        assert allowed.netbox_platform_id == new_platform.pk
        assert_update_logged(allowed, "netbox_platform", old_platform.pk, new_platform.pk)

    def _concurrent_mapping_case(self, kind, username, actions):
        """Return a device whose LibreNMS key has no mapping, two targets, and a user with *actions* on the mapping."""
        from dcim.models import DeviceType, Platform

        from netbox_librenms_plugin.models import DeviceTypeMapping, PlatformMapping
        from netbox_librenms_plugin.utils import apply_normalization_rules
        from netbox_librenms_plugin.views.imports.actions import AddDeviceTypeMappingView, AddPlatformMappingView

        if kind == "device_type":
            other = make_device(f"{username}-type-holder").device_type
            target = DeviceType.objects.create(
                manufacturer=other.manufacturer, model=f"{username} Target", slug=f"{username}-target"
            )
            raw_hardware = f"{username} Hardware"
            key = apply_normalization_rules(value=raw_hardware, scope="device_type").lower()
            _device, device_id = self._register_device(f"{username}-device", hardware=raw_hardware)
            case = Namespace(
                view=AddDeviceTypeMappingView,
                model=DeviceTypeMapping,
                field="netbox_device_type",
                key={"librenms_hardware": key},
                data={"device_type_id": str(target.pk)},
                target_model=DeviceType,
            )
        else:
            other = Platform.objects.create(name=f"{username} Other", slug=f"{username}-other")
            target = Platform.objects.create(name=f"{username} Target", slug=f"{username}-target")
            _device, device_id = self._register_device(f"{username}-device", os=f"{username}-os")
            case = Namespace(
                view=AddPlatformMappingView,
                model=PlatformMapping,
                field="netbox_platform",
                key={"librenms_os": f"{username}-os"},
                data={"platform_id": str(target.pk)},
                target_model=Platform,
            )
        case.other, case.target, case.device_id = other, target, device_id
        case.user = make_view_user(
            username, [("view", case.target_model), *((action, case.model) for action in actions)]
        )
        # The dialog is open before another session writes the mapping.
        case.data |= shown_values(case.user, device_id, {"server_key": self.server_key})
        return case

    def _post_with_request(self, case):
        request = make_view_request(
            "post",
            {"server_key": self.server_key, **case.data},
            user=case.user,
            HTTP_HX_REQUEST="true",
        )
        with change_logging(request):
            return request, post_view(case.view(), request, device_id=case.device_id)

    @transactional_db_with_all_apps()
    @pytest.mark.parametrize("kind", ["device_type", "platform"])
    def test_a_mapping_created_after_the_read_is_not_changed_without_change_permission(self, kind):
        """The upfront read found no mapping, so the user needed only 'add'; the new row is outside any change grant."""
        from core.models import ObjectChange

        case = self._concurrent_mapping_case(kind, f"race-add-only-{kind}".replace("_", "-"), ["add"])
        create = partial(case.model.objects.create, **case.key, **{case.field: case.other})

        with _another_session_commits_before(create, case.model, "SELECT", occurrence=3):
            _request, response = self._post_with_request(case)

        assert b"Mapping was created concurrently. Please try again." in response.content
        row = case.model.objects.get(**case.key)
        assert getattr(row, f"{case.field}_id") == case.other.pk
        assert not ObjectChange.objects.filter(changed_object_id=row.pk, action="update").exists()

    @transactional_db_with_all_apps()
    @pytest.mark.parametrize("kind", ["device_type", "platform"])
    def test_a_mapping_created_after_the_read_is_changed_with_change_permission(self, kind):
        case = self._concurrent_mapping_case(kind, f"race-add-change-{kind}".replace("_", "-"), ["add", "change"])
        create = partial(case.model.objects.create, **case.key, **{case.field: case.other})

        with _another_session_commits_before(create, case.model, "SELECT", occurrence=3):
            request, response = self._post_with_request(case)

        assert view_message_texts(request, "error") == []
        assert b' id="htmx-modal-content"' in response.content
        row = case.model.objects.get(**case.key)
        assert_update_logged(row, case.field, case.other.pk, case.target.pk)

    @transactional_db_with_all_apps()
    @pytest.mark.parametrize("kind", ["device_type", "platform"])
    def test_a_lock_conflict_on_the_mapping_row_gives_the_try_again_answer(self, kind, client, caplog):
        """Another session holds the mapping row, so the locked write meets a real 55P03 that the middleware answers."""
        from django.urls import reverse

        from netbox_librenms_plugin.middleware import TRY_AGAIN_MESSAGE
        from netbox_librenms_plugin.tests.lock_conflict_helpers import lock_row, lock_timeout, second_connection

        case = self._concurrent_mapping_case(kind, f"locked-mapping-{kind}".replace("_", "-"), ["add", "change"])
        row = case.model.objects.create(**case.key, **{case.field: case.other})
        case.data |= shown_values(case.user, case.device_id, {"server_key": self.server_key})
        client.force_login(case.user)
        url = reverse(f"plugins:netbox_librenms_plugin:add_{kind}_mapping", kwargs={"device_id": case.device_id})

        with second_connection() as other:
            lock_row(other, case.model, row.pk)
            with lock_timeout(200), caplog.at_level("ERROR"):
                response = client.post(url, {"server_key": self.server_key, **case.data}, HTTP_HX_REQUEST="true")

        assert response.status_code == 200
        assert response["HX-Reswap"] == "none"
        assert TRY_AGAIN_MESSAGE in response.content.decode()
        row.refresh_from_db()
        assert getattr(row, f"{case.field}_id") == case.other.pk
        assert [record.getMessage() for record in caplog.records if record.levelname == "ERROR"] == []

    @transactional_db_with_all_apps()
    @pytest.mark.parametrize("kind", ["device_type", "platform"])
    @pytest.mark.parametrize("statement, occurrence", [("SELECT", 4), ("INSERT", 1)], ids=["unique-check", "insert"])
    def test_a_mapping_created_just_before_the_insert_asks_to_try_again(self, kind, statement, occurrence):
        """The row appears after the helper's own read: before the unique check, or between that check and the INSERT."""
        case = self._concurrent_mapping_case(kind, f"race-insert-{kind}-{statement}".replace("_", "-").lower(), ["add"])
        create = partial(case.model.objects.create, **case.key, **{case.field: case.other})

        with _another_session_commits_before(create, case.model, statement, occurrence=occurrence):
            request, response = self._post_with_request(case)

        assert b"Mapping was created concurrently. Please try again." in response.content
        row = case.model.objects.get(**case.key)
        assert getattr(row, f"{case.field}_id") == case.other.pk


# ---------------------------------------------------------------------------
# _rebind_or_htmx_error — fail-closed rebind helper for import HTMX endpoints
# ---------------------------------------------------------------------------
class TestRebindOrHtmxErrorHelper:
    """The extracted fail-closed rebind helper used across the import HTMX endpoints."""

    def _view(self):
        from netbox_librenms_plugin.views.imports.actions import AddDeviceTypeMappingView

        view = object.__new__(AddDeviceTypeMappingView)  # any LibreNMSAPIMixin view
        view._librenms_api = None
        return view

    def test_unresolved_server_key_returns_htmx_error_toast(self):
        from netbox_librenms_plugin.views.imports.actions import _rebind_or_htmx_error

        view = self._view()
        request = RequestFactory().post("/", {"server_key": "ghost"})
        resp = _rebind_or_htmx_error(view, request)

        assert resp is not None
        assert resp.status_code == 200
        assert resp["HX-Reswap"] == "none"
        assert b"no longer configured" in resp.content

    def test_resolved_server_key_returns_none_and_binds(self):
        from netbox_librenms_plugin.views.imports.actions import _rebind_or_htmx_error

        view = self._view()
        request = RequestFactory().post("/", {"server_key": "prod"})
        assert _rebind_or_htmx_error(view, request) is None
        assert view._librenms_api.server_key == "prod"


class TestHtmxErrorResponse:
    def test_plain_dynamic_message_is_html_escaped_once(self):
        from netbox_librenms_plugin.views.mixins import _htmx_error_response

        response = _htmx_error_response("Conflict with '<script>alert(1)</script>'.")

        assert b"<script>" not in response.content
        assert b"&lt;script&gt;alert(1)&lt;/script&gt;" in response.content
        assert b"&amp;lt;script&amp;gt;" not in response.content


@pytest.mark.django_db
class TestSerialActionsNormalizeAndLock:
    """Serial-writing actions must persist/compare the TRIMMED serial and guard conflicts without a second row lock."""

    @pytest.fixture(autouse=True)
    def _configure_serial_server(self, request, settings, monkeypatch):
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
        self.server_key = f"serial-{request.node.name}".replace("_", "-")
        with run_librenms_server() as server:
            configure_test_servers(
                settings,
                {
                    self.server_key: {
                        "librenms_url": server.url,
                        "api_token": "test-token",
                        "verify_ssl": False,
                    }
                },
            )
            self.librenms_server = server
            yield

    def _post_action(self, action, target, serial, *, hostname=None):
        """Drive the real conflict action through LibreNMS HTTP and ORM validation."""
        from dcim.models import Device
        from netbox_librenms_plugin.views.imports.actions import DeviceConflictActionView

        self.librenms_server.device_info_response(
            device_id=10,
            hostname=hostname or target.name,
            hardware=target.device_type.model,
            os="ios",
            serial=serial,
            ip=ROW_ADDRESS,
        )
        self.librenms_server.vc_inventory_callable(10, [], {})
        request = make_view_request(
            "post",
            {
                "action": action,
                "existing_device_id": str(target.pk),
                "server_key": self.server_key,
            },
            user=make_view_user(
                f"serial-user-{target.pk}-{action}",
                [("change", Device)],
            ),
            HTTP_HX_REQUEST="true",
        )
        return post_view(DeviceConflictActionView(), request, device_id=10)

    @staticmethod
    def _row_locks_of(sqls, device):
        """Return the queries that lock the row of *device*."""
        lock_clause = re.compile(r"\bFOR (?:NO KEY UPDATE|UPDATE|KEY SHARE|SHARE)\b")
        pk_filter = re.compile(r'"dcim_device"\."id" (?:= (\d+)|IN \(([0-9, ]+)\))')
        return [
            sql
            for sql in sqls
            if lock_clause.search(sql)
            and any(
                int(pk) == device.pk
                for equality, membership in pk_filter.findall(sql.partition(" WHERE ")[2])
                for pk in (equality or membership).split(",")
            )
        ]

    def _post_with_the_holder_locked(self, action, target, serial, holder, **row):
        """
        Post *action*; before its first lock another session gives *holder* the serial, and holds its row.

        A lookup that locks the row of the holder fails in 200 ms.
        """
        from dcim.models import Device

        given = []

        def give_the_holder_the_serial(execute, sql, params, many, context):
            if not given and "pg_advisory_xact_lock" in sql:
                given.append(holder.pk)
                commit_row_change(other, Device, holder.pk, {"serial": serial})
                lock_row(other, Device, holder.pk)
            return execute(sql, params, many, context)

        with second_connection() as other:
            with (
                lock_timeout(200),
                CaptureQueriesContext(connection) as ctx,
                connection.execute_wrapper(give_the_holder_the_serial),
            ):
                resp = self._post_action(action, target, serial, **row)
        assert given
        return resp, [q["sql"] for q in ctx.captured_queries]

    def test_update_serial_persists_trimmed_serial(self):
        """A padded LibreNMS serial is stored trimmed so the next exact lookup still matches."""
        target = make_device("ser-act-upd")
        self._post_action("update_serial", target, " SN-4200 ")
        target.refresh_from_db()
        assert target.serial == "SN-4200"

    def test_sync_serial_persists_trimmed_serial(self):
        """sync_serial stores the trimmed serial, consistent with validate/import normalization."""
        target = make_device("ser-act-sync")
        self._post_action("sync_serial", target, " SN-4300 ")
        target.refresh_from_db()
        assert target.serial == "SN-4300"

    def test_update_serial_detects_conflict_against_trimmed_stored_serial(self):
        """A padded incoming serial must still hit the conflict guard when another device stored the trimmed value."""
        make_device("ser-act-owner", serial="SN-7000")
        target = make_device("ser-act-loser")
        resp = self._post_action("update_serial", target, " SN-7000 ")
        assert b"Serial conflict" in resp.content
        target.refresh_from_db()
        assert target.serial == ""  # nothing persisted

    @transactional_db_with_all_apps()
    def test_sync_serial_uses_advisory_lock_not_conflict_row_lock(self):
        """The conflict guard serializes on an advisory lock keyed by the serial value; a second row lock would deadlock two swap-direction requests (A then B vs B then A)."""
        from dcim.models import Device

        holder = make_device("ser-act-lock-holder", serial="SN-7700-BEFORE")
        target = make_device("ser-act-lock")
        resp, sqls = self._post_with_the_holder_locked("sync_serial", target, "SN-7700", holder)
        assert b"Serial conflict" in resp.content
        assert first_serial_lock(sqls, Device, "SN-7700") >= 0, "advisory lock on the serial value not taken"
        # The own-row lock is expected; the conflict lookup must not lock the holder.
        conflict_row_locks = self._row_locks_of(sqls, holder)
        assert conflict_row_locks == [], f"conflict lookup still takes a row lock: {conflict_row_locks}"

    def test_serial_advisory_lock_uses_a_stable_application_key(self):
        """Equal serials use one stable application key while distinct serials use different keys."""
        from dcim.models import Device
        from django.db import connection, transaction
        from django.test.utils import CaptureQueriesContext

        from netbox_librenms_plugin.serial_identity import SerialRules, assignment_lock

        rules = SerialRules(())
        with transaction.atomic(), CaptureQueriesContext(connection) as ctx:
            assignment_lock(["SN-STABLE"], model=Device, rules=rules)
            assignment_lock([" SN-STABLE "], model=Device, rules=rules)
            assignment_lock(["SN-DIFFERENT"], model=Device, rules=rules)

        lock_sqls = [q["sql"] for q in ctx.captured_queries if "pg_advisory_xact_lock" in q["sql"]]
        assert len(lock_sqls) == 3
        assert lock_sqls[0] == lock_sqls[1]
        assert lock_sqls[0] != lock_sqls[2]
        assert "-1635233324441925838" in lock_sqls[0]
        assert all("hashtext" not in sql.lower() for sql in lock_sqls)

    @transactional_db_with_all_apps()
    def test_update_action_serializes_on_the_serial_advisory_lock(self):
        """The update action's serial write takes the same advisory lock (same deadlock shape as sync_serial)."""
        from dcim.models import Device

        holder = make_device("ser-act-upd-lock-holder", serial="SN-8800-BEFORE")
        target = make_device("ser-act-upd-lock")
        target.primary_ip4 = ip_on(target, f"{ROW_ADDRESS}/32", "eth0")
        target.save()
        resp, sqls = self._post_with_the_holder_locked(
            "update", target, "SN-8800", holder, hostname="ser-act-upd-lock-renamed"
        )
        assert b"Serial conflict" in resp.content
        assert first_serial_lock(sqls, Device, "SN-8800") >= 0
        assert self._row_locks_of(sqls, holder) == []

    @transactional_db_with_all_apps()
    def test_update_serial_action_serializes_on_the_serial_advisory_lock(self):
        """The dedicated update_serial action takes the same serial-keyed advisory lock."""
        from dcim.models import Device

        holder = make_device("ser-act-upd-serial-lock-holder", serial="SN-8900-BEFORE")
        target = make_device("ser-act-upd-serial-lock")
        resp, sqls = self._post_with_the_holder_locked("update_serial", target, "SN-8900", holder)
        assert b"Serial conflict" in resp.content
        assert first_serial_lock(sqls, Device, "SN-8900") >= 0
        assert self._row_locks_of(sqls, holder) == []

    def test_conflict_toast_escapes_the_conflicting_device_name(self):
        """_htmx_error_response substitutes the message via format_html('{}', ...), so a marked-up conflicting device name renders escaped — adding escape() at the call site would double-escape."""
        make_device("<script>alert(1)</script>-owner", serial="SN-XSS")
        target = make_device("ser-act-xss-target")
        resp = self._post_action("update_serial", target, "SN-XSS")
        assert b"Serial conflict" in resp.content
        assert b"<script>" not in resp.content
        assert b"&lt;script&gt;" in resp.content

    def test_conflict_detected_against_legacy_padded_stored_serial(self):
        """The migration canonicalizes a legacy owner before the exact conflict lookup runs."""
        import importlib
        from types import SimpleNamespace

        from django.apps import apps
        from django.db import connection

        owner = make_device("ser-act-legacy-owner", serial=" SN-LEG-9 ")
        migration = importlib.import_module("netbox_librenms_plugin.migrations.0012_normalize_device_serials")
        migration.normalize_device_serials(apps, SimpleNamespace(connection=connection))
        owner.refresh_from_db()
        assert owner.serial == "SN-LEG-9"
        target = make_device("ser-act-legacy-loser")
        resp = self._post_action("update_serial", target, "SN-LEG-9")
        assert b"Serial conflict" in resp.content
        target.refresh_from_db()
        assert target.serial == ""


@pytest.mark.django_db
class TestConflictActionsObjectScope:
    """Conflict and out-of-band mutation endpoints resolve the posted ``existing_device_id`` with object scope."""

    _scoped_writer = staticmethod(_scoped_device_writer)

    @pytest.fixture(autouse=True)
    def _configure_scope_server(self, settings, monkeypatch):
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
        with run_librenms_server() as server:
            configure_test_servers(
                settings,
                {
                    "default": {
                        "librenms_url": server.url,
                        "api_token": "test-token",
                        "verify_ssl": False,
                    }
                },
            )
            self.librenms_server = server
            yield

    def _post_conflict(self, user, target, action="link", after_validation=None):
        """Drive the conflict action through real HTTP validation and object permissions."""
        from netbox_librenms_plugin.views.imports.actions import DeviceConflictActionView

        self.librenms_server.device_info_response(
            device_id=4242,
            hostname=target.name,
            hardware=target.device_type.model,
            os="ios",
            serial=target.serial,
            ip=ROW_ADDRESS,
        )
        self.librenms_server.vc_inventory_callable(4242, [], {})
        request = make_view_request(
            "post",
            {"action": action, "existing_device_id": str(target.pk), "server_key": "default"},
            user=user,
            HTTP_HX_REQUEST="true",
        )
        if after_validation is not None:
            return _post_after_step(
                DeviceConflictActionView(), request, 4242, after_validation, step="validate_and_apply_selections"
            )
        return post_view(DeviceConflictActionView(), request, device_id=4242)

    @pytest.mark.parametrize("visible", [False, True])
    def test_id_conflict_identity_respects_view_scope(self, visible):
        """Only callers who can view the ID owner receive its identity."""
        from virtualization.models import VirtualMachine

        target = make_device("conflict-scope-target")
        conflict = VirtualMachine.objects.create(
            pk=9000001, name="private-conflict-owner", cluster=make_cluster("conflict-scope"), status="active"
        )
        user = self._scoped_writer(target, "conflict-identity-reader")
        if visible:
            user = grant_view_permission(user, "view", VirtualMachine, constraints={"pk": conflict.pk})
        assert VirtualMachine.objects.restrict(user, "view").filter(pk=conflict.pk).exists() is visible

        response = self._post_conflict(
            user, target, after_validation=lambda: seed_mapping(conflict, "default", own=4242)
        )

        body = response.content.decode()
        if visible:
            assert f"LibreNMS ID 4242 is already assigned to VM &#x27;{conflict.name}&#x27;" in body
        else:
            assert conflict.name not in body
            assert str(conflict.pk) not in body
            assert REFUSALS[Reason.IDENTITY_OWNED] in body
        target.refresh_from_db()
        assert not stored_mapping_for_test(target)

    def _post_add_as_oob(self, user, target, ip=ROW_ADDRESS, extra_post=None, after_validation=None):
        """Drive OOB attachment through real HTTP validation and object permissions."""
        from netbox_librenms_plugin.views.imports.actions import AddAsOOBView

        if not target.serial:
            target.serial = f"SCOPE-OOB-{target.pk}"
            target.save(update_fields=["serial"])
        self.librenms_server.device_info_response(
            device_id=4343,
            hostname=f"{target.name}-idrac",
            hardware="Integrated Remote Access Controller",
            os="idrac",
            serial=target.serial,
            ip=ip,
        )
        self.librenms_server.vc_inventory_callable(4343, [], {})
        request = make_view_request(
            "post",
            {"existing_device_id": str(target.pk), "server_key": "default", **(extra_post or {})},
            user=user,
            HTTP_HX_REQUEST="true",
        )
        self.last_request = request
        if after_validation is not None:
            return _post_after_step(
                AddAsOOBView(), request, 4343, after_validation, step="validate_and_apply_selections"
            )
        return post_view(AddAsOOBView(), request, device_id=4343)

    @pytest.mark.parametrize("visible", [False, True])
    def test_oob_id_conflict_identity_respects_view_scope(self, visible):
        """Only callers who can view the OOB ID owner receive its identity."""
        from django.utils.html import escape
        from virtualization.models import VirtualMachine

        target = make_device("oob-conflict-scope-target")
        conflict = VirtualMachine.objects.create(
            pk=9000001, name="private-oob-conflict-owner", cluster=make_cluster("oob-conflict-scope"), status="active"
        )
        user = self._scoped_writer(target, "oob-conflict-identity-reader")
        assert not user.is_superuser
        if visible:
            user = grant_view_permission(user, "view", VirtualMachine, constraints={"pk": conflict.pk})
        assert VirtualMachine.objects.restrict(user, "view").filter(pk=conflict.pk).exists() is visible

        response = self._post_add_as_oob(
            user, target, after_validation=lambda: seed_mapping(conflict, "default", own=4343)
        )

        body = response.content.decode()
        if visible:
            assert escape(f"LibreNMS ID 4343 is already assigned to VM '{conflict.name}'") in body
        else:
            assert conflict.name not in body
            assert str(conflict.pk) not in body
            assert REFUSALS[Reason.IDENTITY_OWNED] in body
        target.refresh_from_db()
        assert not stored_mapping_for_test(target)

    def test_conflict_action_cannot_link_an_out_of_scope_device(self):
        """A pk-constrained change_device grant clears the model-level gate but must not link a device outside its scope."""
        from dcim.models import Device

        in_scope = make_device("scope-conflict-in")
        out_of_scope = make_device("scope-conflict-out")
        user = self._scoped_writer(in_scope, "scoped-conflict-writer")

        response = self._post_conflict(user, out_of_scope)

        assert b"Existing device not found" in response.content
        assert stored_mapping_for_test(Device.objects.get(pk=out_of_scope.pk)) is None

    def test_conflict_action_still_links_the_in_scope_device(self):
        """The device the grant DOES cover resolves through the restricted lookup (no over-block)."""
        from dcim.models import Device

        in_scope = make_device("scope-conflict-in-2")
        user = self._scoped_writer(in_scope, "scoped-conflict-writer-2")

        response = self._post_conflict(user, in_scope)

        assert b"Existing device not found" not in response.content
        assert stored_mapping_for_test(Device.objects.get(pk=in_scope.pk))["default"] == 4242

    def test_an_ip_matched_oob_attach_never_writes_to_a_master_outside_the_chassis(self):
        """No member is linked, and the chassis names an outside master with a primary IP: it owns nothing."""
        from dcim.models import Device, VirtualChassis

        from netbox_librenms_plugin.tests.conftest import make_interface, make_ip, make_virtual_chassis
        from netbox_librenms_plugin.views.imports.actions import AddAsOOBView

        target = make_device("oob-outside-member")
        other_member = make_device("oob-outside-other-member")
        chassis = make_virtual_chassis("oob-outside-vc", target, other_member)
        outside = make_device("oob-outside-master")
        outside_ip = make_ip("198.18.51.9/24", assigned_object=make_interface(outside, "eth0"))
        Device.objects.filter(pk=outside.pk).update(primary_ip4=outside_ip)
        VirtualChassis.objects.filter(pk=chassis.pk).update(master=outside)
        address = make_ip("198.18.51.4/24", assigned_object=make_interface(target, "mgmt0"))
        Device.objects.filter(pk=target.pk).update(oob_ip=address)
        self.librenms_server.device_info_response(
            device_id=4343,
            hostname=f"{target.name}-idrac",
            hardware="Integrated Remote Access Controller",
            os="idrac",
            serial="OOB-OUTSIDE-UNMATCHED",
            ip="198.18.51.4",
        )
        self.librenms_server.vc_inventory_callable(4343, [], {})
        request = make_view_request(
            "post",
            {"existing_device_id": str(target.pk), "server_key": "default"},
            user=make_superuser(),
            HTTP_HX_REQUEST="true",
        )

        post_view(AddAsOOBView(), request, device_id=4343)

        # The member at the lowest position is the sync device, so it gets the OOB link.
        assert stored_mapping_for_test(Device.objects.get(pk=target.pk))["default"]["oob"]["id"] == 4343
        assert stored_mapping_for_test(Device.objects.get(pk=outside.pk)) is None

    def test_add_as_oob_cannot_attach_to_an_out_of_scope_device(self):
        """AddAsOOB must object-scope its target too: a constrained grant cannot attach an OOB link elsewhere."""
        from dcim.models import Device

        in_scope = make_device("scope-oob-in")
        out_of_scope = make_device("scope-oob-out")
        user = self._scoped_writer(in_scope, "scoped-oob-writer")

        response = self._post_add_as_oob(user, out_of_scope)

        assert b"Existing device not found" in response.content
        assert stored_mapping_for_test(Device.objects.get(pk=out_of_scope.pk)) is None

    def test_add_as_oob_still_attaches_to_the_in_scope_device(self):
        """The in-scope device still resolves and receives the OOB link."""
        from dcim.models import Device

        in_scope = make_device("scope-oob-in-2")
        user = self._scoped_writer(in_scope, "scoped-oob-writer-2")

        response = self._post_add_as_oob(user, in_scope)

        assert b"Existing device not found" not in response.content
        stored = stored_mapping_for_test(Device.objects.get(pk=in_scope.pk))["default"]
        assert stored["oob"]["id"] == 4343

    @pytest.mark.parametrize("ip", ["192.0.2.77", "2001:db8::77"])
    def test_add_as_oob_creates_the_oob_ip_on_a_new_interface(self, ip):
        """The view creates the OOB IP as a host address on a new interface and saves it on the device."""
        from dcim.models import Device
        from django.contrib.messages import get_messages

        target = make_device(f"scope-oob-ip-{ip.count(':')}")
        post = {"oob_interface_id": "__new__", "oob_new_interface_name": "idrac"}

        self._post_add_as_oob(make_superuser(), target, ip=ip, extra_post=post)

        device = Device.objects.get(pk=target.pk)
        oob_ip = device.oob_ip
        assert oob_ip is not None
        assert str(oob_ip.address) == f"{ip}/{32 if ':' not in ip else 128}"
        assert oob_ip.vrf is None
        assert oob_ip.assigned_object.name == "idrac"
        assert oob_ip.assigned_object.device_id == device.pk
        assert stored_mapping_for_test(device)["default"]["oob"]["id"] == 4343
        texts = [str(m) for m in get_messages(self.last_request)]
        assert f"Set OOB IP {ip} on interface idrac." in texts

    def test_superuser_is_unaffected_by_the_restricted_lookup(self):
        """A superuser keeps the unrestricted queryset, so every device still resolves."""
        from dcim.models import Device

        target = make_device("scope-conflict-su")

        response = self._post_conflict(make_superuser(), target)

        assert b"Existing device not found" not in response.content
        assert stored_mapping_for_test(Device.objects.get(pk=target.pk))["default"] == 4242

    @staticmethod
    def _vc_pair(name, *, sync_cf):
        """Create a two-member chassis whose first member is the sync device."""
        from dcim.models import VirtualChassis

        vc = VirtualChassis.objects.create(name=name)
        m1 = make_device(f"{name}-m1", librenms_cf=sync_cf)
        m1.virtual_chassis = vc
        m1.vc_position = 1
        m1.save()
        m2 = make_device(f"{name}-m2")
        m2.virtual_chassis = vc
        m2.vc_position = 2
        m2.save()
        return m1, m2

    def test_add_as_oob_cannot_write_an_out_of_scope_vc_sync_device(self):
        """The OOB link lands on the VC sync sibling, so a grant covering only the selected member must not attach it."""
        from dcim.models import Device

        sync, selected = self._vc_pair("scope-oob-vc", sync_cf={"default": {"id": 30}})
        user = self._scoped_writer(selected, "scoped-oob-vc-writer")  # excludes the sync sibling

        response = self._post_add_as_oob(user, selected)

        assert NOT_CHANGEABLE in response.content.decode()
        sync_entry = stored_mapping_for_test(Device.objects.get(pk=sync.pk))["default"]
        assert sync_entry == {"id": 30}  # no OOB half written onto the unauthorized sibling
        assert stored_mapping_for_test(Device.objects.get(pk=selected.pk)) is None

    def test_add_as_oob_writes_the_vc_sync_device_when_it_is_in_scope(self):
        """Widening the grant to the sync sibling lets the same attach through (no over-block)."""
        from core.models import ObjectType
        from dcim.models import Device
        from django.contrib.auth import get_user_model
        from users.models import ObjectPermission

        sync, selected = self._vc_pair("scope-oob-vc-ok", sync_cf={"default": {"id": 30}})
        user = self._scoped_writer(selected, "scoped-oob-vc-writer-ok")
        extra = ObjectPermission.objects.create(
            name="scoped-oob-vc-sync", actions=["change"], constraints={"pk": sync.pk}
        )
        extra.object_types.set([ObjectType.objects.get_for_model(Device)])
        extra.users.set([user])
        user = get_user_model().objects.get(pk=user.pk)  # clear the per-request perm cache

        response = self._post_add_as_oob(user, selected)

        assert b"Existing device not found" not in response.content
        sync_entry = stored_mapping_for_test(Device.objects.get(pk=sync.pk))["default"]
        assert sync_entry["id"] == 30
        assert sync_entry["oob"]["id"] == 4343


@pytest.mark.django_db
class TestPromoteAndMergeObjectScope:
    """Promote and merge resolve client-supplied device IDs through a restricted queryset."""

    @pytest.fixture(autouse=True)
    def _configure_scope_server(self, settings, monkeypatch):
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
        with run_librenms_server() as server:
            configure_test_servers(
                settings,
                {
                    "default": {
                        "librenms_url": server.url,
                        "api_token": "test-token",
                        "verify_ssl": False,
                    }
                },
            )
            self.librenms_server = server
            yield

    def _post_promote(self, user, target, **overrides):
        """Drive promotion through real HTTP validation and object permissions."""
        from netbox_librenms_plugin.views.imports.actions import PromoteToHostView

        if not target.serial:
            target.serial = f"SCOPE-PROMOTE-{target.pk}"
            target.save(update_fields=["serial"])
        self.librenms_server.device_info_response(
            device_id=55,
            hostname=f"{target.name}-host",
            hardware=target.device_type.model,
            os="ios",
            serial=target.serial,
            ip=ROW_ADDRESS,
        )
        self.librenms_server.vc_inventory_callable(55, [], {})
        _serve_linked_rows(self.librenms_server, "default", target)
        post_data = {"existing_device_id": str(target.pk), "server_key": "default", **overrides}
        request = make_view_request(
            "post",
            post_data,
            user=user,
            HTTP_HX_REQUEST="true",
        )
        return post_view(PromoteToHostView(), request, device_id=55)

    def _post_merge(self, user, winner, donor):
        """Drive merge through real HTTP validation and object permissions."""
        from netbox_librenms_plugin.views.imports.actions import MergeNetBoxDevicesView

        if not donor.serial:
            donor.serial = f"SCOPE-MERGE-{donor.pk}"
            donor.save(update_fields=["serial"])
        self.librenms_server.device_info_response(
            device_id=99,
            hostname=winner.name,
            hardware=winner.device_type.model,
            os="ios",
            serial=donor.serial,
            ip=ROW_ADDRESS,
        )
        self.librenms_server.vc_inventory_callable(99, [], {})
        _serve_linked_rows(self.librenms_server, "default", winner, donor)
        request = make_view_request(
            "post",
            {
                "winner_pk": str(winner.pk),
                "server_key": "default",
            },
            user=user,
            HTTP_HX_REQUEST="true",
        )
        return post_view(MergeNetBoxDevicesView(), request, device_id=99)

    def test_promote_cannot_repoint_an_out_of_scope_device(self):
        """A pk-constrained change_device grant clears the model-level gate but must not promote a device outside its scope."""
        from dcim.models import Device

        in_scope = make_device("promote-scope-in")
        out_of_scope = make_device("promote-scope-out", librenms_cf={"default": {"id": 10}})
        user = _scoped_device_writer(in_scope, "scoped-promote-writer")

        response = self._post_promote(user, out_of_scope)

        assert b"Existing device not found" in response.content
        entry = stored_mapping_for_test(Device.objects.get(pk=out_of_scope.pk))["default"]
        assert entry["id"] == 10  # untouched: no host swap, no OOB demotion
        assert "oob" not in entry

    def test_promote_still_works_for_the_in_scope_device(self):
        """The device the grant DOES cover promotes normally (no over-block)."""
        from dcim.models import Device

        in_scope = make_device("promote-scope-in-2", librenms_cf={"default": {"id": 10}})
        user = _scoped_device_writer(in_scope, "scoped-promote-writer-2")

        response = self._post_promote(user, in_scope)

        assert b"Existing device not found" not in response.content
        entry = stored_mapping_for_test(Device.objects.get(pk=in_scope.pk))["default"]
        assert entry["id"] == 55
        assert entry["oob"]["id"] == 10

    def test_promote_rechecks_legacy_mapping_after_lock(self):
        """A concurrent legacy write between validation and row lock must fail closed without partially promoting."""
        from dcim.models import Device
        from django.db import connection

        target = make_device("promote-legacy-race", librenms_cf={"default": {"id": 10}})
        user = _scoped_device_writer(target, "scoped-promote-legacy-race")
        concurrent_write_applied = False

        def concurrent_legacy_write(execute, sql, params, many, context):
            nonlocal concurrent_write_applied
            if not concurrent_write_applied and "FOR UPDATE" in sql and 'FROM "dcim_device"' in sql:
                concurrent_write_applied = True
                seed_stored_mapping_row(target, 10)
            return execute(sql, params, many, context)

        with connection.execute_wrapper(concurrent_legacy_write):
            response = self._post_promote(user, target)

        assert concurrent_write_applied
        assert b"Convert mapping" in response.content
        assert stored_mapping_for_test(Device.objects.get(pk=target.pk)) == 10

    def test_promote_rejects_an_unviewable_device_type_override(self):
        """A catalog ID outside the user's view scope cannot change the promoted device type."""
        from dcim.models import Device, DeviceType

        target = make_device("promote-hidden-dt", librenms_cf={"default": {"id": 10}})
        hidden_type = DeviceType.objects.create(
            manufacturer=target.device_type.manufacturer,
            model="Hidden Promote Type",
            slug="hidden-promote-type",
        )
        user = _scoped_device_writer(target, "scoped-promote-hidden-dt")

        response = self._post_promote(user, target, override_device_type_id=str(hidden_type.pk))

        assert VALUE_NOT_OFFERED in response.content.decode()
        assert Device.objects.get(pk=target.pk).device_type_id == target.device_type_id

    def test_promote_rejects_an_unviewable_platform_override(self):
        """A catalog ID outside the user's view scope cannot change the promoted platform."""
        from dcim.models import Device, Platform

        target = make_device("promote-hidden-platform", librenms_cf={"default": {"id": 10}})
        hidden_platform = Platform.objects.create(
            name="Hidden Promote Platform",
            slug="hidden-promote-platform",
            manufacturer=target.device_type.manufacturer,
        )
        user = _scoped_device_writer(target, "scoped-promote-hidden-platform")

        response = self._post_promote(user, target, override_platform_id=str(hidden_platform.pk))

        assert VALUE_NOT_OFFERED in response.content.decode()
        assert Device.objects.get(pk=target.pk).platform_id is None

    def test_merge_cannot_absorb_an_out_of_scope_donor(self):
        """An out-of-scope donor must not be merged away, and is not offered as a candidate either."""
        from dcim.models import Device

        winner = make_device("merge-scope-winner", librenms_cf={"default": {"id": 20}})
        donor = make_device("merge-scope-donor", librenms_cf={"default": {"id": 10}})
        user = _scoped_device_writer(winner, "scoped-merge-writer")  # scoped to the winner only

        response = self._post_merge(user, winner, donor)

        # The disclosure gate withdraws the whole suggestion when either candidate is out of
        # scope, so the refusal now happens before the winner/donor pks are resolved.
        assert NOT_OFFERED in response.content.decode()
        assert "_migrated_to" not in stored_mapping_for_test(Device.objects.get(pk=donor.pk))["default"]
        assert "oob" not in stored_mapping_for_test(Device.objects.get(pk=winner.pk))["default"]

    def test_merge_succeeds_when_both_sides_are_in_scope(self):
        """A superuser (unrestricted queryset) still merges both candidates."""
        from dcim.models import Device

        winner = make_device("merge-scope-winner-2", librenms_cf={"default": {"id": 20}})
        donor = make_device("merge-scope-donor-2", librenms_cf={"default": {"id": 10}})

        response = self._post_merge(make_superuser(), winner, donor)

        assert NOT_CHANGEABLE not in response.content.decode()
        donor_entry = stored_mapping_for_test(Device.objects.get(pk=donor.pk))["default"]
        assert donor_entry["_migrated_to"]["device_id"] == winner.pk

    def test_merge_cannot_write_an_out_of_scope_vc_sync_device(self):
        """The donor's VC sync sibling holds the link the merge clears and stamps, so an out-of-scope sibling must block the merge."""
        from dcim.models import Device

        _vc, m1, m2 = _two_member_vc("mrg-scope-vc", m1_cf={"default": {"id": 30}}, m2_cf=None)
        winner = make_device("mrg-scope-winner", librenms_cf={"default": {"id": 50}})
        # Covers the selected winner and the selected donor member, but NOT the sync sibling m1.
        user = _constrained_device_writer({"pk__in": [winner.pk, m2.pk]}, "scoped-merge-vc-sync")

        response = self._post_merge(user, winner, m2)

        assert NOT_CHANGEABLE in response.content.decode()
        sync_entry = stored_mapping_for_test(Device.objects.get(pk=m1.pk))["default"]
        assert sync_entry["id"] == 30  # link not cleared
        assert "_migrated_to" not in sync_entry  # not stamped
        assert "oob" not in stored_mapping_for_test(Device.objects.get(pk=winner.pk))["default"]

    def test_merge_runs_when_the_vc_sync_device_is_also_in_scope(self):
        """Widening the grant to the sync sibling lets the same merge through (no over-block)."""
        from dcim.models import Device

        _vc, m1, m2 = _two_member_vc("mrg-scope-vc-ok", m1_cf={"default": {"id": 30}}, m2_cf=None)
        winner = make_device("mrg-scope-winner-ok", librenms_cf={"default": {"id": 50}})
        user = _constrained_device_writer({"pk__in": [winner.pk, m1.pk, m2.pk]}, "scoped-merge-vc-sync-ok")

        response = self._post_merge(user, winner, m2)

        assert NOT_CHANGEABLE not in response.content.decode()
        sync_entry = stored_mapping_for_test(Device.objects.get(pk=m1.pk))["default"]
        assert "id" not in sync_entry
        assert sync_entry["_migrated_to"]["device_id"] == winner.pk
        assert stored_mapping_for_test(Device.objects.get(pk=winner.pk))["default"]["oob"]["id"] == 30
