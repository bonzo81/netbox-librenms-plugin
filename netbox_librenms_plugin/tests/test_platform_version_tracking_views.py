"""Platform version tracking through the real sync page, its writer views, and the import paths."""

from contextlib import contextmanager
from copy import deepcopy

import pytest
from django.contrib.sessions.middleware import SessionMiddleware
from django.test import RequestFactory
from django.urls import reverse

from netbox_librenms_plugin.identity_rule import ANOTHER_DEVICE_ROW
from netbox_librenms_plugin.models import LibreNMSSettings
from netbox_librenms_plugin.platform_versions import HIDDEN_PLATFORM, version_platform_slug
from netbox_librenms_plugin.tests.conftest import (
    bounded_executor,
    make_device,
    make_superuser,
    make_virtual_chassis,
    make_vm,
    transactional_db_with_all_apps,
)
from netbox_librenms_plugin.tests.mapping_fixtures import seed_stored_mapping
from netbox_librenms_plugin.tests.mock_librenms_server import librenms_mock_server
from netbox_librenms_plugin.tests.view_test_helpers import (
    assert_update_logged,
    grant,
    make_user_with_perms,
    message_texts,
)

pytestmark = pytest.mark.django_db

SERVER_KEY = "default"
VERSION = "21.2R3-S4.8"


@pytest.fixture
def librenms_server(settings, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    with librenms_mock_server() as server:
        plugin_config = deepcopy(settings.PLUGINS_CONFIG)
        plugin_config["netbox_librenms_plugin"]["servers"] = {
            SERVER_KEY: {"librenms_url": server.url, "api_token": "token", "cache_timeout": 300, "verify_ssl": False}
        }
        plugin_config["netbox_librenms_plugin"].pop("librenms_url", None)
        settings.PLUGINS_CONFIG = plugin_config
        LibreNMSSettings.objects.update_or_create(pk=1, defaults={"selected_server": SERVER_KEY})
        yield server


def _tracking(enabled):
    LibreNMSSettings.objects.update_or_create(pk=1, defaults={"platform_version_tracking": enabled})


def _platform(name, *, parent=None):
    from dcim.models import Platform

    return Platform.objects.create(name=name, slug=version_platform_slug(name), parent=parent)


def _linked(name, server, device_id, *, platform=None, os="junos", version=VERSION):
    device = make_device(name, librenms_cf={SERVER_KEY: device_id})
    if platform is not None:
        device.platform = platform
        device.save()
    server.device_info_response(device_id=device_id, hostname=name, os=os, version=version)
    return device


def _linked_vm(name, server, device_id, *, platform=None, os="junos", version=VERSION):
    vm = make_vm(name)
    seed_stored_mapping(vm, {SERVER_KEY: device_id}, save=True)
    if platform is not None:
        vm.platform = platform
        vm.save()
    server.device_info_response(device_id=device_id, hostname=name, os=os, version=version)
    return vm


def _render_sync_page(obj, user=None):
    """GET the device or VM sync page through the real view and return its HTML."""
    from virtualization.models import VirtualMachine

    from netbox_librenms_plugin.views.object_sync.devices import DeviceLibreNMSSyncView
    from netbox_librenms_plugin.views.object_sync.vms import VMLibreNMSSyncView

    request = RequestFactory().get("/")
    request.user = user or make_superuser("tracking-page-su")
    request.htmx = False
    SessionMiddleware(lambda _request: None).process_request(request)
    view = VMLibreNMSSyncView() if isinstance(obj, VirtualMachine) else DeviceLibreNMSSyncView()
    view.setup(request, pk=obj.pk)
    response = view.get(request, pk=obj.pk)
    assert response.status_code == 200
    return response.content.decode()


def _platform_blind_device_user(username):
    """A user who may view and change devices, but may not view platforms."""
    from dcim.models import Device

    return make_user_with_perms(username, [("view", Device), ("change", Device)])


def _post(client, name, device, data=None):
    url = reverse(f"plugins:netbox_librenms_plugin:{name}", kwargs={"pk": device.pk})
    return client.post(url, {"server_key": SERVER_KEY, **(data or {})})


UPDATE_PLATFORM_ACTION = "update-platform/"


class TestSyncPagePlatformRow:
    def test_a_device_on_a_child_platform_is_current_when_tracking_is_off(self, librenms_server):
        """Turning tracking off never offers to move a device from its child platform back to the parent."""
        _tracking(False)
        os_platform = _platform("junos")
        device = _linked("page-child", librenms_server, 7301, platform=_platform("junos 20.1", parent=os_platform))

        html = _render_sync_page(device)

        assert UPDATE_PLATFORM_ACTION not in html
        assert 'title="Synced with LibreNMS"' in html

    def test_tracking_offers_to_create_the_missing_version_platform(self, librenms_server):
        _tracking(True)
        os_platform = _platform("junos")
        device = _linked("page-create", librenms_server, 7302, platform=os_platform)

        html = _render_sync_page(device)

        assert UPDATE_PLATFORM_ACTION in html
        assert f"Create version platform &#x27;junos {VERSION}&#x27; and set it" in html

    def test_a_blocked_row_shows_its_reason(self, librenms_server):
        _tracking(True)
        _platform("junos")
        _platform(f"junos {VERSION}")
        device = _linked("page-blocked", librenms_server, 7303)

        html = _render_sync_page(device)

        assert UPDATE_PLATFORM_ACTION not in html
        assert 'data-platform-blocked="name_taken"' in html
        assert f"is taken by &#x27;junos {VERSION}&#x27;" in html

    def test_a_viewer_who_cannot_add_platforms_sees_the_block(self, librenms_server):
        from dcim.models import Device

        _tracking(True)
        _platform("junos")
        device = _linked("page-denied", librenms_server, 7304)
        viewer = make_user_with_perms("page-denied-viewer", [("view", Device), ("change", Device)])

        html = _render_sync_page(device, viewer)

        assert 'data-platform-blocked="add_platform_denied"' in html

    def test_the_create_modal_posts_the_version_when_tracking_is_on(self, librenms_server):
        _tracking(True)
        device = _linked("page-modal", librenms_server, 7305)

        html = _render_sync_page(device)

        assert 'id="create-platform-modal"' in html
        assert f'name="librenms_version" value="{VERSION}"' in html


class TestUpdateDevicePlatformView:
    def test_tracking_creates_and_assigns_the_version_platform(self, client, librenms_server):
        from dcim.models import Platform

        _tracking(True)
        os_platform = _platform("junos")
        device = _linked("update-create", librenms_server, 7311, platform=os_platform)
        client.force_login(make_superuser("update-create-su"))

        response = _post(client, "update_device_platform", device)

        version_platform = Platform.objects.get(parent=os_platform)
        device.refresh_from_db()
        assert device.platform == version_platform
        assert version_platform.name == f"junos {VERSION}"
        assert_update_logged(device, "platform", os_platform.pk, version_platform.pk)
        texts = message_texts(response.wsgi_request, "success")
        assert f"Created platform 'junos {VERSION}'" in texts
        assert f"Device platform updated from 'junos' to 'junos {VERSION}'" in texts

    def test_an_actor_who_cannot_add_platforms_is_blocked_with_the_reason(self, client, librenms_server):
        from dcim.models import Device, Platform

        _tracking(True)
        os_platform = _platform("junos")
        device = _linked("update-denied", librenms_server, 7312, platform=os_platform)
        client.force_login(make_user_with_perms("update-denied", [("view", Device), ("change", Device)]))

        response = _post(client, "update_device_platform", device)

        device.refresh_from_db()
        assert device.platform == os_platform
        assert not Platform.objects.filter(parent=os_platform).exists()
        assert message_texts(response.wsgi_request, "error") == [
            f"You do not have permission to add platforms, so a new version platform for version '{VERSION}' "
            "cannot be created."
        ]

    def test_an_ambiguous_version_platform_changes_nothing(self, client, librenms_server):
        _tracking(True)
        os_platform = _platform("junos")
        _platform(VERSION, parent=os_platform)
        _platform(f"Juniper {VERSION}", parent=os_platform)
        device = _linked("update-ambiguous", librenms_server, 7313, platform=os_platform)
        client.force_login(make_superuser("update-ambiguous-su"))

        response = _post(client, "update_device_platform", device)

        device.refresh_from_db()
        assert device.platform == os_platform
        assert any("Multiple version platforms" in text for text in message_texts(response.wsgi_request, "error"))


class TestCreateAndAssignPlatformView:
    def test_tracking_creates_the_os_and_the_version_platform_and_maps_the_os_platform(self, client, librenms_server):
        from dcim.models import Platform

        from netbox_librenms_plugin.models import PlatformMapping

        _tracking(True)
        device = _linked("create-tracked", librenms_server, 7321)
        client.force_login(make_superuser("create-tracked-su"))

        _post(
            client,
            "create_and_assign_platform",
            device,
            {
                "platform_name": "Juniper Junos",
                "librenms_os": "junos",
                "librenms_version": VERSION,
                "create_mapping": "on",
            },
        )

        os_platform = Platform.objects.get(name="Juniper Junos")
        device.refresh_from_db()
        assert device.platform.name == f"Juniper Junos {VERSION}"
        assert device.platform.parent == os_platform
        assert PlatformMapping.objects.get(librenms_os="junos").netbox_platform == os_platform

    def test_a_same_named_platform_of_another_manufacturer_needs_no_view_permission(self, client, librenms_server):
        """Only the platform that the create would reuse needs "view": the name under the selected manufacturer."""
        from dcim.models import Device, Manufacturer, Platform

        _tracking(False)
        device = _linked("create-other-vendor-name", librenms_server, 7322)
        vendor = device.device_type.manufacturer
        other = Manufacturer.objects.create(name="Other Vendor Page", slug="other-vendor-page")
        Platform.objects.create(name="Juniper Junos", slug="juniper-junos", manufacturer=other)
        perms = [("view", Device), ("change", Device), ("add", Platform), ("view", Manufacturer)]
        client.force_login(make_user_with_perms("create-other-vendor-name", perms))

        _post(
            client,
            "create_and_assign_platform",
            device,
            {"platform_name": "Juniper Junos", "librenms_os": "junos", "manufacturer": str(vendor.pk)},
        )

        device.refresh_from_db()
        assert (device.platform.name, device.platform.manufacturer) == ("Juniper Junos", vendor)


class TestAVirtualChassisMemberReadsTheChassisFacts:
    """The sync page of an unmapped member shows the chassis facts, so its platform writes read them too."""

    def _unmapped_member(self, tag, server, device_id):
        mapped = _linked(f"{tag}-m1", server, device_id)
        unmapped = make_device(f"{tag}-m2")
        make_virtual_chassis(f"vc-{tag}", mapped, unmapped)
        return unmapped

    def test_the_update_sets_the_chassis_version_platform_on_the_member(self, client, librenms_server):
        from dcim.models import Platform

        _tracking(True)
        os_platform = _platform("junos")
        member = self._unmapped_member("vc-update", librenms_server, 7441)
        client.force_login(make_superuser("vc-update-su"))

        response = _post(client, "update_device_platform", member)

        member.refresh_from_db()
        assert member.platform == Platform.objects.get(parent=os_platform, name=f"junos {VERSION}")
        assert message_texts(response.wsgi_request, "error") == []

    def test_the_create_sets_the_named_platform_on_the_member(self, client, librenms_server):
        _tracking(False)
        member = self._unmapped_member("vc-create", librenms_server, 7442)
        client.force_login(make_superuser("vc-create-su"))

        response = _post(
            client, "create_and_assign_platform", member, {"platform_name": "Juniper Junos", "librenms_os": "junos"}
        )

        member.refresh_from_db()
        assert member.platform.name == "Juniper Junos"
        assert message_texts(response.wsgi_request, "error") == []


def _chassis(tag, server, device_id, *platforms):
    """Return the members of a new virtual chassis; only the first is linked, and member *n* has ``platforms[n]``."""
    members = [_linked(f"{tag}-m1", server, device_id)]
    members += [make_device(f"{tag}-m{position}") for position in range(2, len(platforms) + 1)]
    make_virtual_chassis(f"vc-{tag}", *members)
    for member, platform in zip(members, platforms, strict=True):
        member.platform = platform
        member.save()
    return members


def _platforms(members):
    for member in members:
        member.refresh_from_db()
    return [member.platform for member in members]


class TestTheSyncSetsThePlatformOnEveryChassisMember:
    """The platform sync on a member's sync page gives every member of the chassis the platform of the chassis facts."""

    def test_tracking_gives_every_member_the_version_platform(self, client, librenms_server):
        from dcim.models import Platform

        _tracking(True)
        os_platform = _platform("junos")
        members = _chassis("vc-all-tracked", librenms_server, 7451, os_platform, os_platform, None)
        client.force_login(make_superuser("vc-all-tracked-su"))

        response = _post(client, "update_device_platform", members[1])

        version_platform = Platform.objects.get(parent=os_platform)
        assert _platforms(members) == [version_platform] * 3
        assert message_texts(response.wsgi_request, "success") == [
            f"Created platform 'junos {VERSION}'",
            f"Platform 'junos {VERSION}' set on 3 of 3 virtual chassis members",
        ]

    def test_without_tracking_every_member_gets_the_os_platform(self, client, librenms_server):
        _tracking(False)
        os_platform = _platform("junos")
        members = _chassis("vc-all-os", librenms_server, 7452, None, _platform("eos"), None)
        client.force_login(make_superuser("vc-all-os-su"))

        response = _post(client, "update_device_platform", members[2])

        assert _platforms(members) == [os_platform] * 3
        assert message_texts(response.wsgi_request, "success") == [
            "Platform 'junos' set on 3 of 3 virtual chassis members"
        ]

    def test_a_member_on_the_platform_is_not_written(self, client, librenms_server):
        _tracking(True)
        os_platform = _platform("junos")
        version_platform = _platform(f"junos {VERSION}", parent=os_platform)
        members = _chassis("vc-one-current", librenms_server, 7453, os_platform, version_platform, None)
        stamp = members[1].last_updated
        client.force_login(make_superuser("vc-one-current-su"))

        response = _post(client, "update_device_platform", members[1])

        assert _platforms(members) == [version_platform] * 3
        assert members[1].last_updated == stamp
        assert message_texts(response.wsgi_request, "success") == [
            f"Platform 'junos {VERSION}' set on 2 of 3 virtual chassis members"
        ]

    def test_a_chassis_on_the_platform_reports_no_change(self, client, librenms_server):
        _tracking(False)
        os_platform = _platform("junos")
        members = _chassis("vc-all-current", librenms_server, 7454, os_platform, os_platform)
        client.force_login(make_superuser("vc-all-current-su"))

        response = _post(client, "update_device_platform", members[0])

        assert message_texts(response.wsgi_request, "info") == [
            "All 2 virtual chassis members already match platform 'junos'"
        ]

    def test_an_actor_who_cannot_change_every_member_changes_no_member(self, client, librenms_server):
        """No partial chassis: the refusal changes nothing, and it names no member that the actor cannot view."""
        from dcim.models import Device

        _tracking(False)
        _platform("junos")
        members = _chassis("vc-scoped", librenms_server, 7455, None, None, None)
        actor = make_user_with_perms(
            "vc-scoped-actor", [("view", Device), ("change", Device)], constraints={"pk": members[1].pk}
        )
        client.force_login(actor)

        response = _post(client, "update_device_platform", members[1])

        assert _platforms(members) == [None] * 3
        texts = message_texts(response.wsgi_request)
        assert texts == [
            "You do not have permission to change every member of the virtual chassis, so no platform was changed."
        ]
        assert not any(members[index].name in text for text in texts for index in (0, 2))

    def test_create_and_sync_sets_the_named_platform_on_every_member(self, client, librenms_server):
        _tracking(False)
        members = _chassis("vc-all-create", librenms_server, 7456, None, None)
        client.force_login(make_superuser("vc-all-create-su"))

        _post(
            client, "create_and_assign_platform", members[1], {"platform_name": "Juniper Junos", "librenms_os": "junos"}
        )

        assert [platform.name for platform in _platforms(members)] == ["Juniper Junos"] * 2

    def test_a_device_outside_a_chassis_changes_only_itself(self, client, librenms_server):
        _tracking(False)
        os_platform = _platform("junos")
        device = _linked("vc-none", librenms_server, 7457)
        other = make_device("vc-none-other")
        client.force_login(make_superuser("vc-none-su"))

        response = _post(client, "update_device_platform", device)

        assert _platforms([device, other]) == [os_platform, None]
        assert message_texts(response.wsgi_request, "success") == ["Device platform set to 'junos'"]

    def test_the_sync_member_page_offers_the_sync_when_another_member_differs(self, librenms_server):
        """Only the sync member's page shows the comparison; another member's page links to it."""
        _tracking(False)
        os_platform = _platform("junos")
        members = _chassis("vc-page", librenms_server, 7458, os_platform, os_platform, None)

        html = _render_sync_page(members[0])

        assert UPDATE_PLATFORM_ACTION in html
        assert 'data-chassis-pending="1"' in html
        assert "Set platform to &#x27;junos&#x27; on 1 of 3 virtual chassis members" in html

    def test_the_sync_member_page_shows_the_chassis_in_sync_when_every_member_matches(self, librenms_server):
        _tracking(False)
        os_platform = _platform("junos")
        members = _chassis("vc-page-synced", librenms_server, 7459, os_platform, os_platform)

        html = _render_sync_page(members[0])

        assert UPDATE_PLATFORM_ACTION not in html
        assert 'title="Synced with LibreNMS"' in html


class TestImportDetailsPlatformCell:
    def _render(self, *, can_add_platform, platform_add_constrained=False):
        from django.contrib.auth.models import AnonymousUser
        from django.template.loader import render_to_string

        from netbox_librenms_plugin.platform_versions import PlatformFacts, assess_platform
        from netbox_librenms_plugin.views.imports.actions import _platform_display

        _tracking(True)
        os_platform = _platform("junos")
        assessment = assess_platform(None, PlatformFacts.from_librenms("junos", VERSION), tracking=True)
        request = RequestFactory().get("/")
        request.user = AnonymousUser()
        return render_to_string(
            "netbox_librenms_plugin/htmx/device_validation_details.html",
            {
                "validation": {
                    "can_import": True,
                    "issues": [],
                    "warnings": [],
                    "existing_device": None,
                    "site": {},
                    "device_type": {},
                    "device_role": {},
                    "platform": {"platform": os_platform, "assessment": assessment, "reason_text": ""},
                },
                "libre_device": {
                    "device_id": 9,
                    "sysName": "details",
                    "hostname": "details",
                    "serial": "",
                    "hardware": "Test Router",
                    "os": "junos",
                    "version": VERSION,
                    "ip": "198.18.7.9",
                    "location": "Lab",
                    "status": True,
                },
                "server_key": SERVER_KEY,
                "existing_device_model_name": None,
                "sync_info": {},
                "existing_id_servers": [],
                "use_sysname": True,
                "strip_domain": False,
                "can_add_platform": can_add_platform,
                "platform_add_constrained": platform_add_constrained,
                "platform_display": _platform_display(
                    {"platform": os_platform, "assessment": assessment}, make_superuser("details-cell-su")
                ),
            },
            request=request,
        )

    def test_the_version_platform_is_created_on_import_for_an_actor_who_may_add_it(self):
        html = self._render(can_add_platform=True)

        assert 'data-version-platform="create"' in html
        assert f"junos {VERSION}" in html

    def test_a_constrained_add_grant_makes_the_creation_conditional(self):
        """Only the saved row can decide a constrained grant, so the import may assign the OS platform instead."""
        html = self._render(can_add_platform=True, platform_add_constrained=True)

        assert 'data-version-platform="create-if-permitted"' in html
        assert 'data-version-platform="create"' not in html

    def test_the_missing_version_platform_is_shown_for_an_actor_who_may_not_add_it(self):
        html = self._render(can_add_platform=False)

        assert 'data-version-platform="missing"' in html
        assert f"&#x27;junos {VERSION}&#x27; missing" in html


class TestPlatformNamesFollowTheViewerScope:
    def test_a_blocked_row_does_not_name_a_platform_the_viewer_cannot_view(self, librenms_server):
        from netbox_librenms_plugin.models import PlatformMapping

        _tracking(True)
        PlatformMapping.objects.create(librenms_os="junos", netbox_platform=_platform("Secret Junos"))
        _platform(f"Secret Junos {VERSION}")
        device = _linked("page-hidden-holder", librenms_server, 7331)

        html = _render_sync_page(device, _platform_blind_device_user("page-hidden-holder-viewer"))

        assert 'data-platform-blocked="name_taken"' in html
        assert HIDDEN_PLATFORM in html
        assert "Secret" not in html

    def test_ambiguous_version_platforms_are_not_named_to_a_viewer_who_cannot_view_them(self, librenms_server):
        _tracking(True)
        os_platform = _platform("junos")
        _platform(f"Lab {VERSION}", parent=os_platform)
        _platform(f"Core {VERSION}", parent=os_platform)
        device = _linked("page-hidden-ambiguous", librenms_server, 7332)

        html = _render_sync_page(device, _platform_blind_device_user("page-hidden-ambiguous-viewer"))

        assert 'data-platform-blocked="version_platform_ambiguous"' in html
        assert "Lab " not in html
        assert "Core " not in html


class TestVirtualMachinePlatformRow:
    def test_the_vm_sync_page_offers_the_platform_sync(self, librenms_server):
        _tracking(True)
        os_platform = _platform("junos")
        vm = _linked_vm("vm-page", librenms_server, 7341, platform=os_platform)

        html = _render_sync_page(vm)

        assert f"/virtual-machines/{vm.pk}/update-platform/" in html
        assert f"Create version platform &#x27;junos {VERSION}&#x27; and set it" in html

    def test_the_vm_sync_page_offers_create_and_sync_for_a_missing_os_platform(self, librenms_server):
        _tracking(False)
        vm = _linked_vm("vm-page-missing", librenms_server, 7342)

        html = _render_sync_page(vm)

        assert 'id="create-platform-modal"' in html
        assert f"/virtual-machines/{vm.pk}/create-and-assign-platform/" in html

    def test_the_vm_sync_creates_and_assigns_the_version_platform(self, client, librenms_server):
        from dcim.models import Platform
        from virtualization.models import VirtualMachine

        _tracking(True)
        os_platform = _platform("junos")
        vm = _linked_vm("vm-update", librenms_server, 7343, platform=os_platform)
        from netbox_librenms_plugin.tests.view_test_helpers import grant

        actor = make_user_with_perms("vm-update-adder", [("change", VirtualMachine), ("view", Platform)])
        client.force_login(grant(actor, "add", Platform))

        response = _post(client, "update_vm_platform", vm)

        vm.refresh_from_db()
        assert vm.platform.parent == os_platform
        assert response.url.startswith(reverse("plugins:netbox_librenms_plugin:vm_librenms_sync", kwargs={"pk": vm.pk}))
        assert f"Virtual machine platform updated from 'junos' to 'junos {VERSION}'" in message_texts(
            response.wsgi_request, "success"
        )

    def test_the_vm_sync_without_add_platform_is_blocked(self, client, librenms_server):
        from dcim.models import Platform
        from virtualization.models import VirtualMachine

        _tracking(True)
        os_platform = _platform("junos")
        vm = _linked_vm("vm-update-denied", librenms_server, 7344, platform=os_platform)
        client.force_login(make_user_with_perms("vm-update-denied", [("change", VirtualMachine)]))

        response = _post(client, "update_vm_platform", vm)

        vm.refresh_from_db()
        assert vm.platform == os_platform
        assert not Platform.objects.filter(parent=os_platform).exists()
        assert any("permission to add platforms" in text for text in message_texts(response.wsgi_request, "error"))

    def test_the_vm_sync_needs_change_on_the_virtual_machine(self, client, librenms_server):
        from dcim.models import Device, Platform

        _tracking(True)
        os_platform = _platform("junos")
        vm = _linked_vm("vm-update-forbidden", librenms_server, 7345, platform=os_platform)
        client.force_login(make_user_with_perms("vm-update-forbidden", [("change", Device), ("add", Platform)]))

        response = _post(client, "update_vm_platform", vm)

        vm.refresh_from_db()
        assert vm.platform == os_platform
        assert not Platform.objects.filter(parent=os_platform).exists()
        errors = message_texts(response.wsgi_request, "error")
        assert any("virtualization.change_virtualmachine" in text for text in errors), errors

    def test_vm_create_and_sync_creates_the_os_platform(self, client, librenms_server):
        _tracking(False)
        vm = _linked_vm("vm-create", librenms_server, 7346)
        client.force_login(make_superuser("vm-create-su"))

        response = _post(
            client, "create_and_assign_vm_platform", vm, {"platform_name": "Juniper Junos", "librenms_os": "junos"}
        )

        vm.refresh_from_db()
        assert vm.platform.name == "Juniper Junos"
        assert response.url.startswith(reverse("plugins:netbox_librenms_plugin:vm_librenms_sync", kwargs={"pk": vm.pk}))


class TestCreateAndSyncChecksTheFormAgainstNetBoxAndLibreNMS:
    def test_a_version_that_changed_since_the_form_was_rendered_changes_nothing(self, client, librenms_server):
        from dcim.models import Platform

        _tracking(True)
        device = _linked("create-stale", librenms_server, 7351, version="22.1R1")
        client.force_login(make_superuser("create-stale-su"))
        count = Platform.objects.count()

        response = _post(
            client,
            "create_and_assign_platform",
            device,
            {"platform_name": "Juniper Junos", "librenms_os": "junos", "librenms_version": VERSION},
        )

        device.refresh_from_db()
        assert device.platform is None
        assert Platform.objects.count() == count
        assert any("now reports version '22.1R1'" in text for text in message_texts(response.wsgi_request, "error"))

    def test_unreadable_librenms_facts_refuse_the_create(self, client, librenms_server):
        from dcim.models import Platform

        _tracking(True)
        device = make_device("create-unreadable", librenms_cf={SERVER_KEY: 7352})
        librenms_server.register("/api/v0/devices/7352", {"status": "error"}, status=404)
        client.force_login(make_superuser("create-unreadable-su"))
        count = Platform.objects.count()

        response = _post(
            client,
            "create_and_assign_platform",
            device,
            {"platform_name": "Juniper Junos", "librenms_os": "junos", "librenms_version": VERSION},
        )

        device.refresh_from_db()
        assert device.platform is None
        assert Platform.objects.count() == count
        assert any("Failed to retrieve device info" in text for text in message_texts(response.wsgi_request, "error"))

    def test_a_mapping_added_after_the_form_was_rendered_changes_nothing(self, client, librenms_server):
        from dcim.models import Platform

        from netbox_librenms_plugin.models import PlatformMapping

        _tracking(True)
        device = _linked("create-mapped-since", librenms_server, 7353)
        PlatformMapping.objects.create(librenms_os="junos", netbox_platform=_platform("Mapped Junos"))
        client.force_login(make_superuser("create-mapped-since-su"))
        count = Platform.objects.count()

        response = _post(
            client,
            "create_and_assign_platform",
            device,
            {"platform_name": "Juniper Junos", "librenms_os": "junos", "librenms_version": VERSION},
        )

        device.refresh_from_db()
        assert device.platform is None
        assert Platform.objects.count() == count
        assert any("now matches LibreNMS OS 'junos'" in text for text in message_texts(response.wsgi_request, "error"))


class TestCreateAndSyncReadsOnlyThePostedServer:
    @pytest.mark.parametrize("subject", ["device", "virtualmachine"])
    def test_a_removed_server_key_refuses_the_create_without_a_fallback_read(self, client, librenms_server, subject):
        from dcim.models import Platform

        _tracking(True)
        if subject == "device":
            obj, view_name = _linked("create-removed-key", librenms_server, 7361), "create_and_assign_platform"
        else:
            obj, view_name = _linked_vm("create-removed-key-vm", librenms_server, 7362), "create_and_assign_vm_platform"
        librenms_server.requests.clear()
        client.force_login(make_superuser(f"create-removed-key-{subject}-su"))
        count = Platform.objects.count()

        url = reverse(f"plugins:netbox_librenms_plugin:{view_name}", kwargs={"pk": obj.pk})
        response = client.post(
            url,
            {
                "server_key": "removed",
                "platform_name": "Juniper Junos",
                "librenms_os": "junos",
                "librenms_version": VERSION,
            },
        )

        obj.refresh_from_db()
        assert obj.platform is None
        assert Platform.objects.count() == count
        assert list(librenms_server.requests) == []
        assert "Selected LibreNMS server is no longer configured." in message_texts(response.wsgi_request, "error")


@contextmanager
def _failing_after_the_assignment(prefix, table, sqlstate):
    """Fail each statement that starts with *prefix* and names *table*, after the subject's platform UPDATE."""
    from django.db import connection

    from netbox_librenms_plugin.tests.lock_conflict_helpers import wrapped_database_error

    state, failed = {"assigned": False}, []

    def fail(execute, sql, params, many, context):
        if sql.startswith('UPDATE "dcim_device"'):
            state["assigned"] = True
        elif state["assigned"] and sql.startswith(prefix) and table in sql:
            failed.append(sql)
            raise wrapped_database_error(sqlstate)
        return execute(sql, params, many, context)

    with connection.execute_wrapper(fail):
        yield failed


class TestTheMappingFollowUpKeepsTheCommittedAssignment:
    @pytest.mark.parametrize("statement", ["SELECT", "INSERT"], ids=["first-select", "insert"])
    def test_a_lock_conflict_on_a_mapping_query_is_reported_after_the_assignment(
        self, client, librenms_server, statement
    ):
        """The mapping runs once more after a conflict; a conflict on both attempts is a warning."""
        from netbox_librenms_plugin.models import PlatformMapping
        from netbox_librenms_plugin.transactions import TRY_AGAIN_MESSAGE

        _tracking(False)
        device = _linked(f"mapping-follow-up-{statement.lower()}", librenms_server, 7421)
        client.force_login(make_superuser(f"mapping-follow-up-{statement.lower()}-su"))
        table = "netbox_librenms_plugin_platformmapping"
        prefix = "SELECT" if statement == "SELECT" else f'INSERT INTO "{table}"'

        with _failing_after_the_assignment(prefix, table, "55P03") as failed:
            response = _post(
                client,
                "create_and_assign_platform",
                device,
                {"platform_name": "Juniper Junos", "librenms_os": "junos", "create_mapping": "on"},
            )

        assert len(failed) == 2
        device.refresh_from_db()
        assert response.status_code == 302
        assert device.platform.name == "Juniper Junos"
        assert not PlatformMapping.objects.filter(librenms_os="junos").exists()
        assert message_texts(response.wsgi_request, "warning") == [
            f"Platform mapping for 'junos' not created: {TRY_AGAIN_MESSAGE}"
        ]

    def test_a_lock_conflict_on_the_recovery_select_is_still_reported(self, client, librenms_server):
        from django.db import connection

        from netbox_librenms_plugin.tests.lock_conflict_helpers import wrapped_database_error
        from netbox_librenms_plugin.transactions import TRY_AGAIN_MESSAGE

        _tracking(False)
        device = _linked("mapping-follow-up-recovery", librenms_server, 7422)
        client.force_login(make_superuser("mapping-follow-up-recovery-su"))
        table = "netbox_librenms_plugin_platformmapping"
        insert_failed, select_failed = [], []

        def fail(execute, sql, params, many, context):
            # Each attempt's insert meets a duplicate, and the recovery select after it meets a conflict.
            if table in sql and sql.startswith(f'INSERT INTO "{table}"'):
                insert_failed.append(sql)
                raise wrapped_database_error("23505")
            if table in sql and sql.startswith("SELECT") and len(select_failed) < len(insert_failed):
                select_failed.append(sql)
                raise wrapped_database_error("55P03")
            return execute(sql, params, many, context)

        with connection.execute_wrapper(fail):
            response = _post(
                client,
                "create_and_assign_platform",
                device,
                {"platform_name": "Juniper Junos", "librenms_os": "junos", "create_mapping": "on"},
            )

        device.refresh_from_db()
        assert (len(insert_failed), len(select_failed)) == (2, 2)
        assert device.platform.name == "Juniper Junos"
        assert message_texts(response.wsgi_request, "warning") == [
            f"Platform mapping for 'junos' not created: {TRY_AGAIN_MESSAGE}"
        ]

    def test_a_platform_query_failing_after_the_mapping_insert_still_reports_it_added(self, client, librenms_server):
        from netbox_librenms_plugin.models import PlatformMapping
        from netbox_librenms_plugin.tests.lock_conflict_helpers import failing_statement

        _tracking(False)
        device = _linked("mapping-follow-up-label", librenms_server, 7423)
        client.force_login(make_superuser("mapping-follow-up-label-su"))
        state = {"inserted": False}

        def matches(sql, _params):
            if sql.startswith('INSERT INTO "netbox_librenms_plugin_platformmapping"'):
                state["inserted"] = True
                return False
            return state["inserted"] and sql.startswith("SELECT") and '"dcim_platform"' in sql

        with failing_statement(matches, "55P03"):
            response = _post(
                client,
                "create_and_assign_platform",
                device,
                {"platform_name": "Juniper Junos", "librenms_os": "junos", "create_mapping": "on"},
            )

        assert PlatformMapping.objects.filter(librenms_os="junos").exists()
        assert message_texts(response.wsgi_request, "warning") == []
        assert "Platform mapping 'junos' to 'Juniper Junos' added" in message_texts(response.wsgi_request, "success")


def _import_linked(name, server, device_id, *, os="junos", version=VERSION):
    """A device that the import page matches to LibreNMS device *device_id*."""
    device = make_device(name, librenms_cf={SERVER_KEY: device_id})
    server.device_info_response(
        device_id=device_id, hostname=name, hardware=device.device_type.model, os=os, version=version
    )
    server.vc_inventory_callable(device_id, [], {})
    return device


def _import_post(client, device, device_id, data):
    url = reverse("plugins:netbox_librenms_plugin:create_platform_from_import", kwargs={"device_id": device_id})
    return client.post(url, {"server_key": SERVER_KEY, "device_pk": str(device.pk), **data}, HTTP_HX_REQUEST="true")


def _import_error(response):
    from html import unescape

    assert response.status_code == 200
    assert response.headers.get("HX-Reswap") == "none", response.content.decode()
    return unescape(response.content.decode())


def _import_actor(username, *grants):
    """A user who may change and view devices, with *grants* as ``(action, model, constraints)``."""
    from dcim.models import Device

    actor = make_user_with_perms(username, [("view", Device), ("change", Device)])
    for action, model, constraints in grants:
        actor = grant(actor, action, model, constraints=constraints)
    return actor


class TestImportCreatePlatformModal:
    def test_a_slug_taken_for_the_manufacturer_gets_the_next_free_suffix(self, client, librenms_server):
        from dcim.models import Platform

        _tracking(False)
        device = _import_linked("import-slug", librenms_server, 7401)
        manufacturer = device.device_type.manufacturer
        Platform.objects.create(name="Juniper Other", slug="juniper-junos", manufacturer=manufacturer)
        client.force_login(make_superuser("import-slug-su"))

        _import_post(
            client,
            device,
            7401,
            {"platform_name": "Juniper Junos", "librenms_os": "junos", "manufacturer": str(manufacturer.pk)},
        )

        created = Platform.objects.get(name="Juniper Junos")
        device.refresh_from_db()
        assert created.slug == "juniper-junos-2"
        assert device.platform == created

    def test_a_name_without_ascii_letters_gets_a_fallback_slug(self, client, librenms_server):
        from dcim.models import Platform

        _tracking(False)
        device = _import_linked("import-unicode-slug", librenms_server, 7402)
        manufacturer = device.device_type.manufacturer
        client.force_login(make_superuser("import-unicode-slug-su"))

        _import_post(
            client,
            device,
            7402,
            {"platform_name": "华为", "librenms_os": "junos", "manufacturer": str(manufacturer.pk)},
        )

        created = Platform.objects.get(name="华为")
        device.refresh_from_db()
        assert created.slug == "platform"
        assert device.platform == created

    def test_a_constrained_add_grant_that_excludes_the_new_platform_creates_nothing(self, client, librenms_server):
        from dcim.models import Platform

        _tracking(False)
        device = _import_linked("import-constrained", librenms_server, 7402)
        client.force_login(
            _import_actor(
                "import-constrained", ("view", Platform, None), ("add", Platform, {"name": "some other platform"})
            )
        )

        response = _import_post(client, device, 7402, {"platform_name": "Juniper Junos", "librenms_os": "junos"})

        device.refresh_from_db()
        assert "You do not have permission to add platforms, so 'Juniper Junos' cannot be created." in _import_error(
            response
        )
        assert device.platform is None
        assert not Platform.objects.filter(name="Juniper Junos").exists()

    def test_an_existing_visible_platform_with_the_name_is_reused(self, client, librenms_server):
        from dcim.models import Platform

        _tracking(False)
        device = _import_linked("import-reuse", librenms_server, 7403)
        existing = Platform.objects.create(name="Juniper Junos", slug="juniper-junos")
        client.force_login(_import_actor("import-reuse", ("view", Platform, None)))

        response = _import_post(client, device, 7403, {"platform_name": "juniper junos", "librenms_os": "junos"})

        device.refresh_from_db()
        assert response.status_code == 200
        assert device.platform == existing
        assert Platform.objects.filter(name__iexact="juniper junos").count() == 1
        assert "Platform 'Juniper Junos' already existed and was used as it is" in message_texts(
            response.wsgi_request, "success"
        )

    def test_a_refused_assignment_rolls_back_the_new_platform(self, client, librenms_server):
        from dcim.models import Manufacturer, Platform

        _tracking(False)
        device = _import_linked("import-refused", librenms_server, 7405)
        other = Manufacturer.objects.create(name="Import other vendor", slug="import-other-vendor")
        client.force_login(make_superuser("import-refused-su"))

        response = _import_post(
            client,
            device,
            7405,
            {"platform_name": "Juniper Junos", "librenms_os": "junos", "manufacturer": str(other.pk)},
        )

        device.refresh_from_db()
        assert "Failed to assign platform 'Juniper Junos' to the device: " in _import_error(response)
        assert device.platform is None
        assert not Platform.objects.filter(name="Juniper Junos").exists()

    def test_a_version_that_changed_since_the_modal_was_rendered_creates_nothing(self, client, librenms_server):
        from dcim.models import Platform

        _tracking(True)
        device = _import_linked("import-stale", librenms_server, 7406, version="22.1R1")
        client.force_login(make_superuser("import-stale-su"))
        count = Platform.objects.count()

        response = _import_post(
            client,
            device,
            7406,
            {"platform_name": "Juniper Junos", "librenms_os": "junos", "librenms_version": VERSION},
        )

        device.refresh_from_db()
        assert "now reports version '22.1R1'" in _import_error(response)
        assert device.platform is None
        assert Platform.objects.count() == count

    @staticmethod
    def _cache_import_row(device, device_id):
        """Seed the import row cache with the device as LibreNMS reported it when the page loaded."""
        from django.core.cache import cache

        from netbox_librenms_plugin.import_utils.cache import get_import_device_cache_key

        cached_row = {
            "device_id": device_id,
            "hostname": device.name,
            "sysName": device.name,
            "hardware": device.device_type.model,
            "os": "junos",
            "version": VERSION,
            "serial": "SN123",
            "ip": "",
        }
        cache.set(get_import_device_cache_key(device_id, SERVER_KEY), cached_row, timeout=300)

    def test_a_version_changed_behind_the_cached_import_row_creates_nothing(self, client, librenms_server):
        """The import row comes from a cache; the create reads LibreNMS live, as Create & Sync does."""
        from dcim.models import Platform
        from django.core.cache import cache

        from netbox_librenms_plugin.import_utils.cache import get_import_device_cache_key

        _tracking(True)
        device = _import_linked("import-stale-cached", librenms_server, 7407, version="22.1R1")
        self._cache_import_row(device, 7407)
        client.force_login(make_superuser("import-stale-cached-su"))
        count = Platform.objects.count()

        response = _import_post(
            client,
            device,
            7407,
            {"platform_name": "Juniper Junos", "librenms_os": "junos", "librenms_version": VERSION},
        )

        device.refresh_from_db()
        assert "now reports version '22.1R1'" in _import_error(response)
        assert device.platform is None
        assert Platform.objects.count() == count
        # The refusal asks for a refresh, so the modal must not read the stale row again.
        assert cache.get(get_import_device_cache_key(7407, SERVER_KEY)) is None

    def test_a_same_named_platform_of_another_manufacturer_needs_no_view_permission(self, client, librenms_server):
        from dcim.models import Manufacturer, Platform

        _tracking(False)
        device = _import_linked("import-other-vendor-name", librenms_server, 7409)
        vendor = device.device_type.manufacturer
        other = Manufacturer.objects.create(name="Other Vendor Import", slug="other-vendor-import")
        Platform.objects.create(name="Juniper Junos", slug="juniper-junos", manufacturer=other)
        client.force_login(
            _import_actor("import-other-vendor-name", ("add", Platform, None), ("view", Manufacturer, None))
        )

        _import_post(
            client,
            device,
            7409,
            {"platform_name": "Juniper Junos", "librenms_os": "junos", "manufacturer": str(vendor.pk)},
        )

        device.refresh_from_db()
        assert (device.platform.name, device.platform.manufacturer) == ("Juniper Junos", vendor)

    def test_a_device_gone_from_librenms_behind_the_cached_import_row_creates_nothing(self, client, librenms_server):
        from dcim.models import Platform

        _tracking(False)
        device = _import_linked("import-gone-cached", librenms_server, 7408)
        self._cache_import_row(device, 7408)
        librenms_server.register("/api/v0/devices/7408", {"status": "error"}, status=404)
        client.force_login(make_superuser("import-gone-cached-su"))
        count = Platform.objects.count()

        response = _import_post(client, device, 7408, {"platform_name": "Juniper Junos", "librenms_os": "junos"})

        device.refresh_from_db()
        assert "Device not found in LibreNMS." in _import_error(response)
        assert device.platform is None
        assert Platform.objects.count() == count

    def test_a_user_without_platform_permission_is_refused_before_the_live_device_read(self, client, librenms_server):
        from django.core.cache import cache

        from netbox_librenms_plugin.import_utils.cache import get_import_device_cache_key

        _tracking(False)
        device = _import_linked("import-no-platform-perm", librenms_server, 7410)
        self._cache_import_row(device, 7410)
        librenms_server.register("/api/v0/devices/7410", {"status": "error"}, status=404)
        client.force_login(_import_actor("import-no-platform-perm"))

        response = _import_post(client, device, 7410, {"platform_name": "Juniper Junos", "librenms_os": "junos"})

        device.refresh_from_db()
        assert device.platform is None
        assert "Device not found in LibreNMS." not in response.content.decode()
        assert cache.get(get_import_device_cache_key(7410, SERVER_KEY)) is not None


class TestImportPlatformSyncAction:
    def test_the_row_response_confirms_the_created_and_assigned_platform(self, client, librenms_server):
        """The import page's Sync platform action is an HTMX row swap; its confirmations arrive as toasts."""
        from html import unescape

        _tracking(True)
        _platform("junos")
        device = _import_linked("import-sync-platform", librenms_server, 7420)
        client.force_login(make_superuser("import-sync-platform-su"))
        url = reverse("plugins:netbox_librenms_plugin:device_conflict_action", kwargs={"device_id": 7420})

        response = client.post(
            url,
            {"server_key": SERVER_KEY, "action": "sync_platform", "existing_device_id": device.pk},
            HTTP_HX_REQUEST="true",
        )

        device.refresh_from_db()
        content = unescape(response.content.decode())
        assert device.platform.name == f"junos {VERSION}"
        assert response.headers.get("HX-Reswap") != "none", content
        assert 'id="django-messages"' in content
        assert f"Created platform 'junos {VERSION}'" in content
        assert f"Device platform set to 'junos {VERSION}'" in content


def _mapping_added(_username):
    return make_superuser("mapping-outcome-su")


def _mapping_not_granted(username):
    from dcim.models import Platform

    return _import_actor(username, ("view", Platform, None), ("add", Platform, None))


def _mapping_constrained(username):
    from dcim.models import Platform

    from netbox_librenms_plugin.models import PlatformMapping

    return _import_actor(
        username, ("view", Platform, None), ("add", Platform, None), ("add", PlatformMapping, {"librenms_os": "eos"})
    )


_ADDED = ("success", "Platform mapping 'junos' to 'Juniper Junos' added", True)
_DENIED = ("warning", "Platform mapping for 'junos' not created: you lack permission to add mappings.", False)
# outcome: (actor factory, posted LibreNMS OS, expected level, expected text, mapping created)
_MAPPING_OUTCOMES = {
    "added": (_mapping_added, "junos", *_ADDED),
    "not-granted": (_mapping_not_granted, "junos", *_DENIED),
    "constrained-grant": (_mapping_constrained, "junos", *_DENIED),
}


@pytest.mark.parametrize("endpoint", ["sync", "import"])
@pytest.mark.parametrize("outcome", list(_MAPPING_OUTCOMES))
def test_both_create_platform_modals_report_the_mapping_alike(client, librenms_server, endpoint, outcome):
    from netbox_librenms_plugin.models import PlatformMapping

    _tracking(False)
    actor_factory, posted_os, level, text, created = _MAPPING_OUTCOMES[outcome]
    _platform("eos")
    device = _import_linked(f"mapping-{endpoint}-{outcome}", librenms_server, 7410)
    client.force_login(actor_factory(f"mapping-{endpoint}-{outcome}"))
    data = {"platform_name": "Juniper Junos", "librenms_os": posted_os, "create_mapping": "1"}

    if endpoint == "sync":
        response = _post(client, "create_and_assign_platform", device, data)
    else:
        response = _import_post(client, device, 7410, data)

    device.refresh_from_db()
    assert device.platform.name == "Juniper Junos"
    assert text in message_texts(response.wsgi_request, level)
    assert PlatformMapping.objects.filter(librenms_os="junos").exists() is created
    assert not PlatformMapping.objects.filter(librenms_os="eos").exists()


@pytest.mark.parametrize("endpoint", ["sync", "import"])
@pytest.mark.parametrize("posted_os", ["junos", None], ids=["changed-os", "missing-os"])
def test_an_os_that_differs_from_the_form_creates_and_maps_nothing(client, librenms_server, endpoint, posted_os):
    """LibreNMS now reports eos; the form showed junos, or posted no OS."""
    from dcim.models import Platform

    from netbox_librenms_plugin.models import PlatformMapping

    _tracking(False)
    device = _import_linked(f"os-changed-{endpoint}-{posted_os}", librenms_server, 7411, os="eos")
    client.force_login(make_superuser(f"os-changed-{endpoint}-{posted_os}"))
    data = {"platform_name": "Juniper Junos", "create_mapping": "1"}
    if posted_os is not None:
        data["librenms_os"] = posted_os
    count = Platform.objects.count()

    if endpoint == "sync":
        response = _post(client, "create_and_assign_platform", device, data)
        errors = " ".join(message_texts(response.wsgi_request, "error"))
    else:
        errors = _import_error(_import_post(client, device, 7411, data))

    device.refresh_from_db()
    assert "LibreNMS now reports OS 'eos', not the OS the page showed." in errors
    assert device.platform is None
    assert Platform.objects.count() == count
    assert not PlatformMapping.objects.exists()


@pytest.mark.parametrize("endpoint", ["sync", "import"])
@pytest.mark.parametrize("librenms_os", ["", "-"], ids=["empty-os", "dash-os"])
def test_a_device_without_a_librenms_os_gets_no_named_platform(client, librenms_server, endpoint, librenms_os):
    """LibreNMS reports no OS, and the form posted none: no OS rule could find the platform later."""
    from dcim.models import Platform

    from netbox_librenms_plugin.models import PlatformMapping

    _tracking(False)
    name = f"no-os-{endpoint}-{librenms_os or 'empty'}"
    device = _import_linked(name, librenms_server, 7412, os=librenms_os)
    client.force_login(make_superuser(name))
    data = {"platform_name": "Juniper Junos", "librenms_os": "", "create_mapping": "1"}
    count = Platform.objects.count()

    if endpoint == "sync":
        response = _post(client, "create_and_assign_platform", device, data)
        errors = " ".join(message_texts(response.wsgi_request, "error"))
    else:
        errors = _import_error(_import_post(client, device, 7412, data))

    device.refresh_from_db()
    assert "LibreNMS reports no OS." in errors
    assert device.platform is None
    assert Platform.objects.count() == count
    assert not PlatformMapping.objects.exists()


@pytest.mark.parametrize("posted_os", ["junos", None], ids=["posted-os", "no-posted-os"])
def test_a_device_gone_from_librenms_creates_no_platform(client, librenms_server, posted_os):
    """The import row names a LibreNMS device that LibreNMS no longer has."""
    from dcim.models import Platform

    from netbox_librenms_plugin.models import PlatformMapping

    _tracking(False)
    device = make_device(f"gone-{posted_os}")
    client.force_login(make_superuser(f"gone-{posted_os}"))
    data = {"platform_name": "Juniper Junos", "create_mapping": "1"}
    if posted_os is not None:
        data["librenms_os"] = posted_os
    count = Platform.objects.count()

    errors = _import_error(_import_post(client, device, 7421, data))

    device.refresh_from_db()
    assert ANOTHER_DEVICE_ROW in errors
    assert device.platform is None
    assert Platform.objects.count() == count
    assert not PlatformMapping.objects.exists()


@transactional_db_with_all_apps()
class TestANamedPlatformRaceWinnerNeedsViewScope:
    def test_a_winner_created_between_preflight_and_apply_is_not_reused_without_view(self, client, librenms_server):
        """Another session commits the named platform after the view's preflight; the actor may add, not view."""
        from dcim.models import Device, Platform
        from django.db import connection, connections

        _tracking(False)
        device = _linked("named-race", librenms_server, 7431)
        # A root that sorts after the new platform, so its insert shifts the later root trees first.
        Platform.objects.create(name="Zz later root", slug="zz-later-root")
        client.force_login(make_user_with_perms("named-race-actor", [("change", Device), ("add", Platform)]))
        winners = []

        def create_winner():
            try:
                winners.append(Platform.objects.create(name="Juniper Junos", slug="juniper-junos-winner"))
            finally:
                connections.close_all()

        def insert_after_the_winner(execute, sql, params, many, context):
            # Before NetBox 4.7, the MPTT tree UPDATE (indented SQL) comes first and locks the tree rows.
            if sql.lstrip().startswith(('UPDATE "dcim_platform"', 'INSERT INTO "dcim_platform"')) and not winners:
                with bounded_executor(1) as executor:
                    executor.submit(create_winner).result(timeout=10)
            return execute(sql, params, many, context)

        with connection.execute_wrapper(insert_after_the_winner):
            response = _post(
                client, "create_and_assign_platform", device, {"platform_name": "Juniper Junos", "librenms_os": "junos"}
            )

        device.refresh_from_db()
        assert winners
        assert response.status_code == 302
        assert device.platform is None
        assert Platform.objects.filter(name="Juniper Junos").count() == 1


@transactional_db_with_all_apps()
class TestARefusedMemberWriteLeavesNoChassisChange:
    """A refused member write rolls back the whole chassis, and NetBox sends no event for it; the commit decides."""

    def test_a_refused_member_write_rolls_back_every_member_and_its_event(
        self, client, librenms_server, flushed_events
    ):
        from dcim.models import Device

        _tracking(False)
        _platform("junos")
        members = _chassis("vc-refused", librenms_server, 7460, None, None)
        # NetBox refuses a chassis member without a position; the update skips that check.
        Device.objects.filter(pk=members[1].pk).update(vc_position=None)
        client.force_login(make_superuser("vc-refused-su"))

        response = _post(client, "update_device_platform", members[0])

        assert _platforms(members) == [None, None]
        errors = message_texts(response.wsgi_request, "error")
        assert len(errors) == 1
        assert errors[0].startswith(f"Cannot assign platform 'junos' to device '{members[1].name}'")
        assert flushed_events == []

    def test_a_refused_member_write_rolls_back_the_new_version_platform_and_its_event(
        self, client, librenms_server, flushed_events
    ):
        from dcim.models import Device, Platform

        _tracking(True)
        os_platform = _platform("junos")
        members = _chassis("vc-refused-version", librenms_server, 7462, os_platform, os_platform)
        Device.objects.filter(pk=members[1].pk).update(vc_position=None)
        client.force_login(make_superuser("vc-refused-version-su"))

        response = _post(client, "update_device_platform", members[0])

        assert _platforms(members) == [os_platform, os_platform]
        assert not Platform.objects.filter(parent=os_platform).exists()
        assert len(message_texts(response.wsgi_request, "error")) == 1
        assert flushed_events == []


@transactional_db_with_all_apps()
class TestAChassisChangeDuringTheLibreNMSReadChangesNothing:
    """The facts belong to the chassis that the lookup read; a membership change before the write refuses it."""

    @pytest.mark.parametrize("endpoint", ["update_device_platform", "create_and_assign_platform"])
    @pytest.mark.parametrize("moved", ["subject", "source"])
    def test_a_member_that_moves_while_librenms_answers_stops_the_sync(self, client, librenms_server, endpoint, moved):
        from dcim.models import Device, Platform
        from django.db import connections

        _tracking(False)
        if endpoint == "update_device_platform":
            _platform("junos")
        tag = f"vc-race-{endpoint[:6]}-{moved}"
        source, subject = _chassis(f"{tag}-a", librenms_server, 7470, None, None)
        other = [make_device(f"{tag}-b{position}") for position in (1, 2)]
        target = make_virtual_chassis(f"vc-{tag}-b", *other)
        mover = subject if moved == "subject" else source
        facts = librenms_server.routes["/api/v0/devices/7470"]

        def move_then_answer(**request):
            try:
                Device.objects.filter(pk=mover.pk).update(virtual_chassis=target, vc_position=9)
            finally:
                connections.close_all()
            return facts

        librenms_server.register("/api/v0/devices/7470", move_then_answer)
        client.force_login(make_superuser(f"{tag}-su"))

        response = _post(client, endpoint, subject, {"platform_name": "Juniper Junos", "librenms_os": "junos"})

        assert _platforms([source, subject, *other]) == [None] * 4
        assert not Platform.objects.filter(name="Juniper Junos").exists()
        assert message_texts(response.wsgi_request) == [
            "The virtual chassis changed after LibreNMS was read. Refresh the page and try again."
        ]


@transactional_db_with_all_apps()
class TestARefusedPlatformCreateLeavesNoEvent:
    """A create that the actor's grant or NetBox refuses rolls back, and NetBox sends no event for it."""

    def _unmatched(self, server, device_id):
        server.device_info_response(device_id=device_id, hostname=f"sw-unmatched-{device_id}", os="junos", ip="")
        server.vc_inventory_callable(device_id, [], {})

    def _post_unmatched(self, client, device_id, data):
        url = reverse("plugins:netbox_librenms_plugin:create_platform_from_import", kwargs={"device_id": device_id})
        return client.post(url, {"server_key": SERVER_KEY, **data}, HTTP_HX_REQUEST="true")

    def test_an_import_create_outside_the_add_grant_leaves_no_platform_and_no_event(
        self, client, librenms_server, flushed_events
    ):
        from dcim.models import Platform

        _tracking(False)
        self._unmatched(librenms_server, 7480)
        actor = make_user_with_perms("import-unmatched-denied", [("view", Platform)])
        client.force_login(grant(actor, "add", Platform, constraints={"name": "some other platform"}))

        response = self._post_unmatched(client, 7480, {"platform_name": "Juniper Junos", "librenms_os": "junos"})

        assert "You do not have permission to add platforms" in _import_error(response)
        assert not Platform.objects.filter(name="Juniper Junos").exists()
        assert flushed_events == []

    def test_an_import_create_that_netbox_refuses_leaves_no_platform_and_no_event(
        self, client, settings, librenms_server, flushed_events
    ):
        from dcim.models import Platform
        from extras.validators import CustomValidator

        class Refuses(CustomValidator):
            def validate(self, instance, request):
                self.fail("Platforms are frozen.")

        _tracking(False)
        self._unmatched(librenms_server, 7481)
        settings.CUSTOM_VALIDATORS = {"dcim.platform": [Refuses()]}
        client.force_login(make_superuser("import-unmatched-invalid-su"))

        response = self._post_unmatched(client, 7481, {"platform_name": "Juniper Junos", "librenms_os": "junos"})

        assert "could not be created" in _import_error(response)
        assert not Platform.objects.filter(name="Juniper Junos").exists()
        assert flushed_events == []

    def test_a_mapping_outside_the_add_grant_leaves_no_mapping_and_no_event(
        self, client, librenms_server, flushed_events
    ):
        from dcim.models import Device, Platform

        from netbox_librenms_plugin.models import PlatformMapping

        _tracking(False)
        device = _linked("mapping-denied", librenms_server, 7482)
        actor = make_user_with_perms("mapping-denied", [("change", Device), ("add", Platform), ("view", Platform)])
        client.force_login(grant(actor, "add", PlatformMapping, constraints={"librenms_os": "other"}))

        response = _post(
            client,
            "create_and_assign_platform",
            device,
            {"platform_name": "Juniper Junos", "librenms_os": "junos", "create_mapping": "on"},
        )

        assert not PlatformMapping.objects.exists()
        assert "Platform mapping for 'junos' not created: you lack permission to add mappings." in message_texts(
            response.wsgi_request, "warning"
        )
        assert not [event for event in flushed_events if event[0] == "platformmapping"]
