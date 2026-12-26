"""
Real-DB e2e: UpdateModuleInterfaceView must not announce "Updated interface" for a no-op rebind.

When the clicked row's LibreNMS port already sits on the module's interface, ``_bind_interface_librenms_id``
returns ``{"status": "bound", "changed": False, ...}`` — nothing was written. The success message
must gate on ``changed`` so a no-op click doesn't tell the user an interface was updated when it wasn't.

These drive the real view end-to-end: real Device/ModuleType/ModuleBay/Module/Interface, real request,
real message framework. The LibreNMS HTTP boundary is never touched (server_key is posted, and the
module type carries no interface templates so adoption resolves to a real no-op).
"""

import pytest
from dcim.models import Interface
from django.contrib.auth import get_user_model
from django.contrib.messages.storage.fallback import FallbackStorage
from django.test import RequestFactory
from django_htmx.middleware import HtmxDetails

from netbox_librenms_plugin.tests.conftest import configure_librenms_servers
from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping, stored_mapping_for_test

SERVER_KEY = "default"


@pytest.fixture(autouse=True)
def _configure_default_server(settings):
    """Configure the server key used by these real request tests."""
    configure_librenms_servers(
        settings, {SERVER_KEY: {"librenms_url": "https://default.example.com", "api_token": "test-token"}}
    )


def _seed(name, *, port_id_on_interface):
    from dcim.models import (
        Device,
        DeviceRole,
        DeviceType,
        Interface,
        Manufacturer,
        Module,
        ModuleBay,
        ModuleType,
        Site,
    )

    mfr, _ = Manufacturer.objects.get_or_create(name="MIB-Mfr", slug="mib-mfr")
    dt, _ = DeviceType.objects.get_or_create(manufacturer=mfr, model="MIB-DT", slug="mib-dt")
    role, _ = DeviceRole.objects.get_or_create(name="MIB-Role", slug="mib-role")
    site, _ = Site.objects.get_or_create(name="MIB-Site", slug="mib-site")
    device = Device.objects.create(name=name, device_type=dt, role=role, site=site, status="active")

    # A module type with NO interface templates: _adopt_existing_template_interfaces resolves to a
    # real "skipped" (nothing to adopt), leaving the port-bind result as the summary.
    mtype = ModuleType.objects.create(manufacturer=mfr, model=f"MT-{name}")
    bay = ModuleBay.objects.create(device=device, name=f"Bay-{name}")
    module = Module.objects.create(device=device, module_bay=bay, module_type=mtype, serial=f"SN-{name}")

    iface = Interface.objects.create(device=device, name="Gi0/1", type="1000base-t", module=module)
    if port_id_on_interface is not None:
        # Pre-bind the port ID under the real server so the rebind is a genuine no-op.
        seed_mapping(iface, SERVER_KEY, own=port_id_on_interface, save=False)
        iface.save()
    return device, module, iface


ENT_INDEX = 4077


def _post(device, fields):
    """Build the post of the rendered Update Interface form."""
    request = RequestFactory().post(f"/modules/{device.pk}/interface/", data=fields)
    request.user = get_user_model().objects.create_superuser(username=f"mib-{device.pk}", email="", password="x")
    request.session = {}
    request._messages = FallbackStorage(request)
    request.htmx = HtmxDetails(request)
    return request


def _drive(device, module, iface, *, port_id, ifname, bound_before_post=None):
    """Seed the row, take the Update Interface form the tab renders for it, then drive the real view over it."""
    from django.core.cache import cache

    from netbox_librenms_plugin.tests.view_test_helpers import (
        post as post_view,
    )
    from netbox_librenms_plugin.tests.view_test_helpers import (
        render_module_tab,
        rendered_module_form,
        trusted_module_inventory_payload,
    )
    from netbox_librenms_plugin.views.sync.modules import UpdateModuleInterfaceView

    view = UpdateModuleInterfaceView()
    inventory_item = {
        "entPhysicalIndex": ENT_INDEX,
        "entPhysicalClass": "module",
        "entPhysicalName": module.module_bay.name,
        "entPhysicalModelName": module.module_type.model,
        "entPhysicalSerialNum": module.serial,
        "_librenms_port_id": port_id,
        "_librenms_ifname": ifname,
    }
    # The view reads the port identity from the cached row for ent_index, never from the post.
    cache_key = view.get_cache_key(device, "inventory", server_key=SERVER_KEY)
    cache.set(
        cache_key,
        trusted_module_inventory_payload(
            device,
            [inventory_item],
            server_key=SERVER_KEY,
            librenms_id=4077,
        ),
        timeout=300,
    )
    try:
        _action, fields = rendered_module_form(render_module_tab(device), "update-module-interface", ENT_INDEX)
        if bound_before_post is not None:
            # Another writer binds the port between the render and the click, so the click is a no-op.
            seed_mapping(iface, SERVER_KEY, own=bound_before_post, save=False)
            iface.save()
        request = _post(device, fields)
        post_view(view, request, pk=device.pk)
    finally:
        cache.delete(cache_key)
    return [(m.level_tag, m.message) for m in request._messages]


@pytest.mark.django_db
class TestUpdateModuleInterfaceBindMessage:
    def test_noop_rebind_shows_no_updated_interface_message(self):
        # Interface already mapped to port_id 500 → posting the same port_id is a no-op.
        device, module, iface = _seed("mib-noop", port_id_on_interface=None)
        messages = _drive(device, module, iface, port_id=500, ifname="Gi0/1", bound_before_post=500)

        joined = " || ".join(msg for _, msg in messages)
        assert not any("Updated interface" in msg for _, msg in messages), joined
        # Only the bound summary is a success: a refusal, a missing identity or a failed bind warns or errors.
        assert [level for level, _ in messages] == ["success"], joined
        # The view wrote nothing: the row and its binding are as the concurrent writer left them.
        stored = Interface.objects.get(pk=iface.pk)
        assert stored.last_updated == iface.last_updated
        assert stored_mapping_for_test(stored) == stored_mapping_for_test(iface)

    def test_real_rebind_still_announces_updated_interface(self):
        # Positive control: the interface has NO port binding yet, so posting a port_id actually
        # writes it (changed=True) and the confirmation message must appear.
        device, module, iface = _seed("mib-real", port_id_on_interface=None)
        messages = _drive(device, module, iface, port_id=600, ifname="Gi0/1")

        joined = " || ".join(msg for _, msg in messages)
        assert any("Updated interface" in msg for _, msg in messages), joined
