"""
A stored LibreNMS link that the identity rule refuses shows a banner on the pages of its object.

Each test opens the real pages, with the database and the LibreNMS stub.
"""

from html import unescape

import pytest
from dcim.models import Device
from django.urls import reverse
from virtualization.models import VirtualMachine

from netbox_librenms_plugin.identity_rule import REFUSALS, Reason
from netbox_librenms_plugin.tests._html_helpers import open_tags
from netbox_librenms_plugin.tests.conftest import (
    bind_librenms_server,
    ip_on,
    make_device,
    make_superuser,
    make_virtual_chassis,
    make_vm,
)
from netbox_librenms_plugin.tests.import_action_cases import MERGE, SERVER, hold_oob_ip, post, serve, stored
from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping, seed_stored_mapping
from netbox_librenms_plugin.tests.view_test_helpers import make_user_with_perms

HOST, CONTROLLER = "host", "controller"
SECONDARY = "secondary"
# Values that occur nowhere else in a page.
HOST_ID, OOB_ID = 6804321, 6805432
HOST_IP, OOB_IP = "198.51.100.81", "198.51.100.82"


@pytest.fixture
def stub(settings, librenms_server):
    """Bind the plugin to the LibreNMS stub, which knows the host and its controller."""
    bind_librenms_server(settings, librenms_server, server_key=SERVER)
    librenms_server.register_device_row(HOST_ID, HOST_ID, ip=HOST_IP, hostname="banner-host.example.net", os="ios")
    librenms_server.register_device_row(OOB_ID, OOB_ID, ip=OOB_IP, hostname="banner-bmc.example.net", os="idrac")
    return librenms_server


def _viewer(client, *grants, **constraints):
    """Log in a user of the plugin who may view the Devices and VMs of *constraints*, or all."""
    models = grants or (Device, VirtualMachine)
    client.force_login(
        make_user_with_perms("identity-banner-viewer", [("view", model) for model in models], **constraints)
    )


def _banners(html):
    """Return the role and the reason of each identity banner in *html*."""
    return {
        (tag["data-identity-role"], tag["data-identity-refusal"])
        for tag in open_tags(html, "div")
        if "data-identity-refusal" in tag
    }


def _get(client, url, **query):
    response = client.get(url, query)
    assert response.status_code == 200
    return unescape(response.content.decode())


def _placeholder(page):
    """Return the URL that the object page loads the banner from, or None."""
    urls = [tag["hx-get"] for tag in open_tags(page, "div") if "data-identity-banner" in tag]
    assert len(urls) < 2
    return urls[0] if urls else None


def _fragment_url(obj):
    return reverse("plugins:netbox_librenms_plugin:identity_banner", args=[obj._meta.model_name, obj.pk])


def _sync_page(client, obj, **query):
    name = "device_librenms_sync" if isinstance(obj, Device) else "vm_librenms_sync"
    return _get(client, reverse(f"plugins:netbox_librenms_plugin:{name}", args=[obj.pk]), **query)


@pytest.mark.django_db
class TestTheObjectPage:
    @pytest.mark.parametrize("make", [make_device, make_vm])
    def test_it_loads_a_banner_for_each_refused_link(self, client, stub, make):
        obj = seed_mapping(make("banner-target"), SERVER, own=HOST_ID, oob=OOB_ID)
        holder = hold_oob_ip(HOST_IP)
        _viewer(client)

        page = _get(client, obj.get_absolute_url())

        # The page itself waits for no LibreNMS request.
        assert stub.requests == []
        assert _banners(page) == set()
        fragment = _get(client, _placeholder(page))
        assert _banners(fragment) == {(HOST, Reason.FOREIGN_CONTROLLER_ADDRESS)}
        assert REFUSALS[Reason.FOREIGN_CONTROLLER_ADDRESS] in fragment

        holder.oob_ip.address = f"{OOB_IP}/32"
        holder.oob_ip.save()
        assert _banners(_get(client, _fragment_url(obj))) == {(CONTROLLER, Reason.FOREIGN_CONTROLLER_ADDRESS)}

    def test_a_request_without_a_resolved_url_gets_the_banner_element(self):
        """NetBox 4.4 lets an error of a template extension break the page."""
        from django.test import RequestFactory

        from netbox_librenms_plugin.template_content import IdentityBannerExtension

        device = seed_mapping(make_device("banner-no-match"), SERVER, own=HOST_ID)
        request = RequestFactory().get("/")
        request.user = make_superuser("identity-banner-no-match")

        assert "data-identity-banner" in IdentityBannerExtension({"object": device, "request": request}).alerts()

    def test_an_accepted_link_has_no_banner(self, client, stub):
        device = seed_mapping(make_device("banner-accepted"), SERVER, own=HOST_ID, oob=OOB_ID)
        device.oob_ip = ip_on(device, f"{OOB_IP}/32", "mgmt0")
        device.save()
        _viewer(client)

        assert _banners(_get(client, _placeholder(_get(client, device.get_absolute_url())))) == set()

    def test_each_server_of_the_object_is_checked(self, client, stub, settings):
        servers = settings.PLUGINS_CONFIG["netbox_librenms_plugin"]["servers"]
        servers[SECONDARY] = {**servers[SERVER], "display_name": "Second LibreNMS"}
        links = {SERVER: {"oob": {"id": OOB_ID, "type": "idrac"}}, SECONDARY: HOST_ID, "retired": HOST_ID}
        device = seed_stored_mapping(make_device("banner-two-servers"), links, save=True)
        hold_oob_ip(HOST_IP)
        _viewer(client)

        fragment = _get(client, _fragment_url(device))

        assert "Second LibreNMS" in fragment
        # The link leads to the Sync page of the server that answered, which shows the same banner.
        (link,) = [tag["href"] for tag in open_tags(fragment, "a")]
        assert _banners(_get(client, link)) == _banners(fragment) == {(HOST, Reason.FOREIGN_CONTROLLER_ADDRESS)}

    def test_a_banner_links_only_to_a_sync_page_that_accepts_its_server(self, client, stub, settings):
        """The Sync page of a chassis takes its servers from the member with the host link."""
        servers = settings.PLUGINS_CONFIG["netbox_librenms_plugin"]["servers"]
        servers[SECONDARY] = {**servers[SERVER], "display_name": "Second LibreNMS"}
        host = seed_mapping(make_device("banner-host-member"), SERVER, own=HOST_ID)
        other = seed_stored_mapping(
            make_device("banner-oob-member"), {SECONDARY: {"oob": {"id": OOB_ID, "type": "idrac"}}}, save=True
        )
        make_virtual_chassis("banner-chassis", host, other)
        hold_oob_ip(HOST_IP)
        hold_oob_ip(OOB_IP, name="oob-holder")
        _viewer(client)
        fragment = _get(client, _fragment_url(host))

        assert {role for role, _reason in _banners(fragment)} == {HOST, CONTROLLER}
        assert "Second LibreNMS" in fragment
        (link,) = [tag["href"] for tag in open_tags(fragment, "a")]
        assert f"server_key={SERVER}" in link
        assert (HOST, Reason.FOREIGN_CONTROLLER_ADDRESS) in _banners(_get(client, link))

    def test_an_object_without_a_stored_link_loads_nothing(self, client, stub):
        device = make_device("banner-host.example.net")
        _viewer(client)

        assert _placeholder(_get(client, device.get_absolute_url())) is None
        assert _get(client, _fragment_url(device)).strip() == ""
        assert stub.requests == []

    def test_a_server_that_does_not_answer_shows_no_banner(self, client, stub):
        device = seed_mapping(make_device("banner-unavailable"), SERVER, own=HOST_ID)
        stub.register(f"/api/v0/devices/{HOST_ID}", {"status": "error"}, status=500, method="GET")
        _viewer(client)

        assert _get(client, _fragment_url(device)).strip() == ""


@pytest.mark.django_db
class TestWhoSeesTheBanner:
    @pytest.fixture
    def device(self, stub):
        hold_oob_ip(HOST_IP)
        return seed_mapping(make_device("banner-visible"), SERVER, own=HOST_ID)

    def test_a_viewer_without_the_plugin_permission_gets_nothing(self, client, stub, device):
        client.force_login(make_user_with_perms("banner-no-plugin", [("view", Device)], plugin_write=False))

        assert _placeholder(_get(client, device.get_absolute_url())) is None
        response = client.get(_fragment_url(device), headers={"HX-Request": "true"})
        assert (response.status_code, stub.requests) == (403, [])
        assert _banners(response.content.decode()) == set()

    def test_an_object_outside_the_scope_of_the_viewer_gives_nothing(self, client, stub, device):
        _viewer(client, constraints={"pk": device.pk + 1})

        response = client.get(_fragment_url(device), headers={"HX-Request": "true"})

        assert (response.status_code, stub.requests) == (404, [])

    def test_the_banner_names_no_object_outside_the_scope_of_the_viewer(self, client, stub, device):
        """The hidden member of the chassis holds the refused link, and a hidden Device has the OOB IP."""
        member = make_device("banner-member")
        make_virtual_chassis("banner-vc", member, device)
        owner = Device.objects.exclude(pk__in=[member.pk, device.pk]).get()
        _viewer(client, constraints={"pk": member.pk})

        for html in (_get(client, _placeholder(_get(client, member.get_absolute_url()))), _sync_page(client, member)):
            assert _banners(html) == {(HOST, Reason.FOREIGN_CONTROLLER_ADDRESS)}
            for value in (device.name, owner.name, str(HOST_ID), f"/devices/{device.pk}/", f"/devices/{owner.pk}/"):
                assert value not in html

    @pytest.mark.parametrize("sees_the_holder", [True, False])
    def test_a_duplicate_link_names_its_other_owner_only_with_a_visible_holder(self, client, stub, sees_the_holder):
        """The text has the ID of the link, and the ID belongs to the member that holds it."""
        holder = seed_mapping(make_device("banner-holder"), SERVER, own=HOST_ID)
        member = make_device("banner-member")
        make_virtual_chassis("banner-vc", member, holder)
        other = seed_mapping(make_device("banner-duplicate"), SERVER, own=HOST_ID)
        _viewer(client, constraints={"pk__in": [member.pk, other.pk, *([holder.pk] if sees_the_holder else [])]})

        html = _get(client, _fragment_url(member))

        assert _banners(html) == {(HOST, Reason.IDENTITY_OWNED)}
        assert (other.name in html, str(HOST_ID) in html) == (sees_the_holder, sees_the_holder)


@pytest.mark.django_db
class TestTheSyncPage:
    def test_a_refused_controller_link_shows_its_own_banner(self, client, stub):
        device = seed_mapping(make_device("banner-sync"), SERVER, own=HOST_ID, oob=OOB_ID)
        hold_oob_ip(OOB_IP)
        _viewer(client)

        page = _sync_page(client, device)

        assert _banners(page) == {(CONTROLLER, Reason.FOREIGN_CONTROLLER_ADDRESS)}
        # The page shows its own banner, so it loads no second one.
        assert _placeholder(page) is None
        assert _placeholder(_get(client, reverse("dcim:device_librenms_sync", args=[device.pk]))) is None

    @pytest.mark.parametrize("chassis", [False, True], ids=["standalone", "chassis"])
    def test_a_merge_leaves_no_banner_when_the_donor_keeps_its_oob_ip(self, client, stub, chassis):
        """The interface with the OOB IP stays on the donor, also when its winner merges into another Device."""
        client.force_login(make_superuser("banner-merge-user"))
        donor = seed_mapping(make_device("banner-donor", serial="BANNER-DONOR"), SERVER, own=OOB_ID)
        donor.oob_ip = ip_on(donor, f"{OOB_IP}/32", "mgmt0")
        donor.save()
        winner = seed_mapping(make_device("banner-winner"), SERVER, own=HOST_ID)
        if chassis:
            make_virtual_chassis("banner-merge-vc", make_device("banner-other-member"), winner)

        serve(stub, hostname=winner.name, serial=donor.serial)
        post(client, MERGE, winner_pk=str(winner.pk))

        assert stored(winner)[SERVER]["oob"]["id"] == OOB_ID
        assert Device.objects.get(pk=donor.pk).oob_ip_id is not None
        for html in (_sync_page(client, winner), _get(client, _fragment_url(winner))):
            assert _banners(html) == set()

    def test_a_second_merge_leaves_no_banner(self, client, stub):
        client.force_login(make_superuser("banner-second-merge-user"))
        stub.register_device_row(OOB_ID, OOB_ID, ip=OOB_IP, hostname="banner-donor", os="ios")
        donor = seed_mapping(make_device("banner-donor", serial="BANNER-DONOR"), SERVER, own=OOB_ID)
        donor.oob_ip = ip_on(donor, f"{OOB_IP}/32", "mgmt0")
        donor.save()
        winner = make_device("banner-winner", serial="BANNER-WINNER")
        serve(stub, hostname=winner.name, serial=donor.serial)
        post(client, MERGE, winner_pk=str(winner.pk))

        last = seed_mapping(make_device("banner-last"), SERVER, own=HOST_ID)
        serve(stub, hostname=last.name, serial=winner.serial)
        post(client, MERGE, winner_pk=str(last.pk))

        assert stored(last)[SERVER]["oob"]["id"] == OOB_ID
        assert _banners(_sync_page(client, last)) == set()


@pytest.mark.django_db
class TestASplitChassis:
    """One member holds the host link, and another member holds the controller link of the same server."""

    @pytest.fixture(params=["answers", "unavailable"])
    def members(self, request, stub):
        host = seed_mapping(make_device("banner-split-host"), SERVER, own=HOST_ID)
        bmc = seed_stored_mapping(
            make_device("banner-split-bmc"), {SERVER: {"oob": {"id": OOB_ID, "type": "idrac"}}}, save=True
        )
        other = make_device("banner-split-other")
        make_virtual_chassis("banner-split-vc", host, bmc, other)
        if request.param == "unavailable":
            stub.register(f"/api/v0/devices/{HOST_ID}", {"status": "error"}, status=500, method="GET")
        return host, bmc, other

    def test_each_member_shows_one_banner(self, client, stub, members):
        _viewer(client)

        for member in members:
            fragment = _get(client, _placeholder(_get(client, member.get_absolute_url())))
            for html in (fragment, _sync_page(client, member)):
                assert _banners(html) == {("chassis", Reason.CHASSIS_SPLIT)}
                assert html.count("data-identity-refusal") == 1

    def test_the_banner_names_no_hidden_member(self, client, stub, members):
        host, bmc, other = members
        _viewer(client, constraints={"pk": other.pk})

        for html in (_get(client, _fragment_url(other)), _sync_page(client, other)):
            assert _banners(html) == {("chassis", Reason.CHASSIS_SPLIT)}
            for value in (host.name, bmc.name, str(HOST_ID), str(OOB_ID)):
                assert value not in html
