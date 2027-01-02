"""
Server-key scoping for the device-field update views, driven by real plugin settings.

``UpdateDeviceNameView.post`` rebinds the LibreNMS client to the POSTed ``server_key``
before resolving the Virtual-Chassis sync device. The sync-device resolution must be
scoped to that same server, otherwise a multi-server VC whose viewed member has no own
``librenms_id`` is renamed from the WRONG LibreNMS device (the server-agnostic
"any member with any id" fallback picks a sibling linked to a different server).

These tests drive the real ``get_librenms_sync_device`` against a real DB Virtual Chassis,
the real ``settings.PLUGINS_CONFIG`` path, and a loopback LibreNMS server.
"""

import copy

import pytest
from django.conf import settings
from django.test import override_settings

from netbox_librenms_plugin.tests.conftest import make_device, map_device_to_librenms
from netbox_librenms_plugin.tests.mock_librenms_server import librenms_mock_server
from netbox_librenms_plugin.tests.view_test_helpers import make_request, messages_on
from netbox_librenms_plugin.tests.view_test_helpers import post as _post


TWO_SERVERS = {
    "default": {"librenms_url": "https://default.example.com", "api_token": "default-token"},
    "siteB": {"librenms_url": "https://siteb.example.com", "api_token": "siteb-token"},
}


@pytest.fixture
def librenms_server(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    with librenms_mock_server() as server:
        yield server


def _plugins_config_with_servers(servers):
    """Return a PLUGINS_CONFIG copy with the plugin's ``servers`` set to ``servers``."""
    config = copy.deepcopy(settings.PLUGINS_CONFIG)
    plugin_config = dict(config.get("netbox_librenms_plugin", {}))
    plugin_config["servers"] = servers
    config["netbox_librenms_plugin"] = plugin_config
    return config


@pytest.mark.django_db
class TestUpdateDeviceNameServerScoping:
    def test_vc_sync_device_resolved_for_posted_server(self, librenms_server):
        """
        A POST scoped to ``siteB`` resolves the siteB-linked sibling as the chassis sync member, not the default one.

        VC layout (viewed member has no own librenms_id):
          * sib_default -> {"default": {"id": 10}}  (host id only on the default server)
          * sib_siteB   -> {"siteB": {"id": 20}}    (host id only on siteB)

        Scoped to siteB the sync member is ``sib_siteB``, so its name sync reads device 20. The page shows the
        field rows only for the sync member, so the name sync of another member refuses and reads nothing.
        """
        from dcim.models import VirtualChassis

        from netbox_librenms_plugin.views.sync.device_fields import (
            CHASSIS_MEMBER_FIELDS_REFUSAL,
            UpdateDeviceNameView,
            field_sync_device,
        )

        vc = VirtualChassis.objects.create(name="vcscope")

        # Names/positions chosen so the default-linked sibling iterates first — that is the
        # member a server-agnostic resolution would wrongly pick.
        sib_default = make_device("vcscope-a-default")
        sib_default.virtual_chassis = vc
        sib_default.vc_position = 1
        sib_default.save()
        map_device_to_librenms(sib_default, 10, server_key="default")

        sib_siteB = make_device("vcscope-b-siteb")
        sib_siteB.virtual_chassis = vc
        sib_siteB.vc_position = 2
        sib_siteB.save()
        map_device_to_librenms(sib_siteB, 20, server_key="siteB")

        viewed = make_device("vcscope-c-viewed")
        viewed.virtual_chassis = vc
        viewed.vc_position = 3
        viewed.save()

        servers = {key: {"librenms_url": librenms_server.url, "api_token": "test-token"} for key in TWO_SERVERS}
        librenms_server.device_info_response(device_id=20, hostname="siteb-source", serial="SITEB20")

        refused_request = make_request("post", {"server_key": "siteB"})
        with override_settings(PLUGINS_CONFIG=_plugins_config_with_servers(servers)):
            # Before the rename: the new name of the siteB member would sort it first in every member scan.
            resolved = field_sync_device(viewed, server_key="siteB")
            refused = _post(UpdateDeviceNameView(), refused_request, pk=viewed.pk)
            synced = _post(UpdateDeviceNameView(), make_request("post", {"server_key": "siteB"}), pk=sib_siteB.pk)

        assert refused.status_code == synced.status_code == 302
        # The viewed member resolves a sync member that is not itself, so its own rename refuses before any read.
        assert messages_on(refused_request) == [("error", CHASSIS_MEMBER_FIELDS_REFUSAL)]
        assert [entry["path"] for entry in librenms_server.requests] == ["/api/v0/devices/20"]
        assert resolved == sib_siteB
        viewed.refresh_from_db()
        sib_siteB.refresh_from_db()
        assert viewed.name == "vcscope-c-viewed"
        assert sib_siteB.name == "siteb-source-M2"
