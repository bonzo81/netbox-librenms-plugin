"""Render the validation dialog of the import page, from a live row or from a fixed context."""

import re

import pytest

from netbox_librenms_plugin.tests._html_helpers import open_tags
from netbox_librenms_plugin.tests.conftest import bind_librenms_server, make_superuser
from netbox_librenms_plugin.tests.import_action_cases import (
    HOST_ID,
    MERGE,
    ROW_ID,
    SERVER,
    MergeCase,
    PromoteCase,
    open_dialog,
    serve,
)
from netbox_librenms_plugin.tests.mapping_fixtures import seed_stored_mapping


@pytest.mark.django_db
def test_unresolved_host_placement_is_not_rendered_as_valid():
    """A stale host object must not override the placement validator's failure state."""
    from django.contrib.auth.models import AnonymousUser
    from django.template.loader import render_to_string
    from django.test import RequestFactory

    from netbox_librenms_plugin.tests.conftest import make_device

    host = make_device("invalid-placement-host")
    request = RequestFactory().get("/")
    request.user = AnonymousUser()
    html = render_to_string(
        "netbox_librenms_plugin/htmx/device_validation_details.html",
        {
            "validation": {
                "can_import": False,
                "issues": ["Selected host device is unavailable"],
                "warnings": [],
                "existing_device": None,
                "import_as_vm": True,
                "vm_placement": {"method": "host", "found": False, "host_device": host},
                "cluster": {"found": False, "cluster": None},
                "site": {"found": False, "site": None},
                "device_type": {},
                "device_role": {},
                "platform": {},
            },
            "libre_device": {
                "device_id": 5,
                "sysName": "unresolved-host-vm",
                "hostname": "unresolved-host-vm",
                "serial": "",
                "hardware": "Virtual machine",
                "os": "linux",
                "ip": "198.18.7.55",
                "location": "Unmatched lab",
                "status": True,
            },
            "server_key": "default",
            "existing_device_model_name": None,
            "sync_info": {},
            "existing_id_servers": [],
            "use_sysname": True,
            "strip_domain": False,
        },
        request=request,
    )

    assert "No valid placement" in html
    assert f"Host: {host.name}" not in html


@pytest.mark.django_db
class TestRealDialog:
    """The dialog of a live row, as a user opens it."""

    @pytest.fixture(autouse=True)
    def _setup(self, client, librenms_server, settings):
        bind_librenms_server(settings, librenms_server, server_key=SERVER)
        client.force_login(make_superuser("real-dialog-user"))

    def _open(self, client, server, case_class):
        case = case_class(server)
        serve(server, **case.row)
        return open_dialog(client).html

    def test_merge_badge_pairs_background_with_text_colour(self, client, librenms_server):
        html = self._open(client, librenms_server, MergeCase)
        assert "Two NetBox devices" in html
        # A bare bg-warning renders grey on yellow, which no theme makes readable.
        assert re.search(
            r'class="(?=[^"]*\bbadge\b)(?=[^"]*\bbg-warning\b)(?=[^"]*\btext-dark\b)[^"]*"',
            html,
        ), "merge badge must pair bg-warning with text-dark on one element"

    def test_merge_derives_donor_without_client_state(self, client, librenms_server):
        """The merge form posts only the winner because the server derives the donor."""
        case = MergeCase(librenms_server)
        serve(librenms_server, HOST_ID, hostname="winner.example.net", ip="198.51.100.74")
        serve(librenms_server, **case.row)
        dialog = open_dialog(client)

        form = dialog.form(MERGE)

        assert set(form.options["winner_pk"]) == {str(case.target.pk), str(case.donor.pk)}
        assert "donor" not in " ".join(form.fields)

    def test_merge_posts_the_naming_switches_of_the_page(self, client, librenms_server):
        html = self._open(client, librenms_server, MergeCase)

        (tag,) = [form for form in open_tags(html, "form") if "merge-netbox-devices" in form.get("hx-post", "")]

        assert {"#use-sysname-toggle", "#strip-domain-toggle"} <= set(re.split(r",\s*", tag["hx-include"]))

    def test_a_merge_candidate_with_only_a_controller_link_is_not_shown_as_unlinked(self, client, librenms_server):
        case = MergeCase(librenms_server)
        seed_stored_mapping(case.target, {SERVER: {"oob": {"id": 77, "type": "iDRAC"}}}, save=True)
        serve(librenms_server, **case.row)

        html = open_dialog(client).html

        assert "currently linked to LibreNMS as OOB #77" in html
        assert "(iDRAC)" in html
        assert "not linked to LibreNMS" not in html

    def test_promote_modal_labelledby_targets_its_title_id(self, client, librenms_server):
        html = self._open(client, librenms_server, PromoteCase)

        assert f'aria-labelledby="promote-modal-label-{ROW_ID}"' in html
        assert re.search(
            rf'<h\d(?=[^>]*\bid="promote-modal-label-{ROW_ID}")(?=[^>]*\bclass="[^"]*\bmodal-title\b)[^>]*>',
            html,
        ), "aria-labelledby must reference the modal-title heading"


@pytest.mark.django_db
class TestSerialActionBadges:
    """The serial-match section must render a dedicated badge for each serial_action."""

    def _render(self, serial_action):
        from django.contrib.auth.models import AnonymousUser
        from django.template.loader import render_to_string
        from django.test import RequestFactory

        from netbox_librenms_plugin.tests.conftest import make_device

        existing = make_device("host-1")
        request = RequestFactory().get("/")
        request.user = AnonymousUser()
        ctx = {
            "validation": {
                "existing_device": existing,
                "existing_match_type": "serial",
                "serial_action": serial_action,
                "warnings": ["Device 'host-1' already has an OOB controller linked."],
            },
            "libre_device": {
                "device_id": 5,
                "sysName": "host-1",
                "hostname": "host-1",
                "serial": "ABC123",
                "hardware": "iDRAC9",
                "os": "idrac",
                "ip": "10.0.0.1",
                "location": "lab",
                "status": True,
            },
            "server_key": "default",
            "existing_device_model_name": "device",
            "existing_device_url": existing.get_absolute_url(),
            "sync_info": {},
            "existing_id_servers": [],
            "use_sysname": True,
            "strip_domain": False,
        }
        return render_to_string("netbox_librenms_plugin/htmx/device_validation_details.html", ctx, request=request)

    def test_oob_already_linked_shows_dedicated_badge(self):
        html = self._render("oob_already_linked")
        assert "OOB Already Linked" in html
        # It must not fall through to the generic serial-match badge.
        assert "Serial match" not in html

    def test_other_serial_action_still_shows_serial_match_badge(self):
        # A serial_action without its own badge still renders the generic fallback — confirms
        # the new branch didn't displace the default.
        html = self._render("some_other_action")
        assert "Serial match" in html
        assert "OOB Already Linked" not in html


@pytest.mark.django_db
class TestExistingLinkStateText:
    """The 'Exists as …' status line must reflect the existing device's LibreNMS link state for both serial- and hostname-matches: a host link, an OOB-only link, or genuinely unlinked."""

    def _render(self, *, match_type, link, name="host-link-1"):
        from django.contrib.auth.models import AnonymousUser
        from django.template.loader import render_to_string
        from django.test import RequestFactory

        from netbox_librenms_plugin.tests.conftest import make_device

        existing = make_device(name)
        request = RequestFactory().get("/")
        request.user = AnonymousUser()
        ctx = {
            "validation": {
                "existing_device": existing,
                "existing_match_type": match_type,
                "existing_librenms_link": link,
                "serial_action": None,
                "warnings": [],
            },
            "libre_device": {
                "device_id": 5,
                "sysName": "host-link-1",
                "hostname": "host-link-1",
                "serial": "ABC123",
                "hardware": "Model-X",
                "os": "ios",
                "ip": "10.0.0.1",
                "location": "lab",
                "status": True,
            },
            "server_key": "default",
            "existing_device_model_name": "device",
            "existing_device_url": existing.get_absolute_url(),
            "sync_info": {},
            "existing_id_servers": [],
            "use_sysname": True,
            "strip_domain": False,
        }
        return render_to_string("netbox_librenms_plugin/htmx/device_validation_details.html", ctx, request=request)

    def test_serial_match_oob_only_link_is_not_labelled_unlinked(self):
        html = self._render(match_type="serial", link={"host_id": None, "oob_id": 77, "oob_type": "idrac"})
        assert "currently linked to LibreNMS as OOB #77" in html
        assert "not linked to LibreNMS" not in html

    def test_hostname_match_linked_host_is_not_labelled_unlinked(self):
        html = self._render(match_type="hostname", link={"host_id": 42, "oob_id": None})
        assert "currently linked to LibreNMS device #42" in html
        assert "not linked to LibreNMS" not in html

    def test_hostname_match_genuinely_unlinked_still_says_not_linked(self):
        html = self._render(match_type="hostname", link={"host_id": None, "oob_id": None})
        assert "not linked to LibreNMS" in html

    def test_serial_and_hostname_branches_render_identical_link_status_clause(self):
        """Both branches share one include, so the full host+OOB clause renders identically (no drift)."""
        link = {"host_id": 91, "oob_id": 7, "oob_type": "idrac"}
        clause = "currently linked to LibreNMS device #91 (OOB #7, idrac)."
        assert clause in self._render(match_type="hostname", link=link, name="clause-host")
        assert clause in self._render(match_type="serial", link=link, name="clause-serial")


def test_promote_override_handler_clears_hidden_when_switching_back_to_keep():
    """
    The override JS must set the hidden from the 'new' radio's own checked state.

    The old handler only cleared the hidden when a radio carrying data-override-target had
    value 'keep' — but the Keep radio has no data-override-target, so switching back to Keep
    left the previous override value posted. Assert against the shipped template source.
    """
    from pathlib import Path

    import netbox_librenms_plugin

    source = (
        Path(netbox_librenms_plugin.__file__).parent
        / "templates"
        / "netbox_librenms_plugin"
        / "htmx"
        / "device_validation_details.html"
    ).read_text()

    # The fixed handler keys off the new radio's checked state (clears when unchecked).
    assert "hidden.value = r.checked ?" in source
    # The buggy keep-branch (which never fired, since Keep has no data-override-target) is gone.
    assert 'r.value === "keep"' not in source


def test_promote_form_reset_is_wired_to_both_close_paths():
    """The promote reset binds hidden.bs.modal and the dismiss-button click unconditionally, so a Bootstrap backdrop dismiss can't leave the form sticky on reopen."""
    from pathlib import Path

    import netbox_librenms_plugin

    source = (
        Path(netbox_librenms_plugin.__file__).parent
        / "templates"
        / "netbox_librenms_plugin"
        / "htmx"
        / "device_validation_details.html"
    ).read_text()

    # Isolate the complete one-time binding guard.
    start = source.index('modal.dataset.promoteResetBound = "1"')
    end = source.index("\n              }\n            })();", start)
    block = source[start:end]

    # hidden.bs.modal fires for EVERY Bootstrap close, including the backdrop click that the
    # dismiss-button handler never catches; the dismiss-button click covers the no-Bootstrap
    # fallback where hidden.bs.modal never fires.
    assert 'modal.addEventListener("hidden.bs.modal", resetPromoteForm)' in block
    assert 'btn.addEventListener("click", resetPromoteForm)' in block
    assert 'modal.addEventListener("change"' in block
    # Both are now bound unconditionally: the old render-time if/else picked exactly ONE path,
    # so a Bootstrap backdrop dismiss (fires only hidden.bs.modal) was unhandled whenever the
    # fallback branch had been taken at render. That either/or is gone.
    assert "} else {" not in block


IP_IMPORT_DEVICE_ID = 90311
LIBRENMS_IP = "198.51.100.21"


def _primary_ip_cells(body):
    """Return the NetBox and LibreNMS cells of the modal's Primary IP row, as text."""
    row = re.search(r"<td[^>]*>\s*Primary IP\s*</td>\s*<td>(.*?)</td>\s*<td>(.*?)</td>", body, flags=re.S)
    assert row is not None
    return tuple(re.sub(r"<[^>]+>", "", cell).strip() for cell in row.groups())


@pytest.mark.django_db
@pytest.mark.parametrize("netbox", ["none", "matched", "matched_with_primary"])
def test_the_netbox_primary_ip_shows_only_what_netbox_holds(client, librenms_server, settings, netbox):
    """The NetBox column never shows the LibreNMS IP: an import sets no primary IP."""
    from html import unescape

    from django.urls import reverse

    from netbox_librenms_plugin.tests.conftest import (
        configure_librenms_servers,
        make_device,
        make_interface,
        make_ip,
        make_superuser,
    )

    configure_librenms_servers(
        settings, {"default": {"librenms_url": librenms_server.url, "api_token": "t", "verify_ssl": False}}
    )
    hostname = "primary-ip-cell-host"
    librenms_server.register(
        f"/api/v0/devices/{IP_IMPORT_DEVICE_ID}",
        {
            "status": "ok",
            "devices": [
                {
                    "device_id": IP_IMPORT_DEVICE_ID,
                    "hostname": hostname,
                    "sysName": hostname,
                    "serial": "",
                    "os": "ios",
                    "hardware": "",
                    "version": "",
                    "ip": LIBRENMS_IP,
                }
            ],
        },
        method="GET",
    )
    expected = "-"
    if netbox != "none":
        device = make_device(hostname)
        if netbox == "matched_with_primary":
            device.primary_ip4 = make_ip("192.0.2.9/24", assigned_object=make_interface(device, "mgmt0"))
            device.save()
            expected = "192.0.2.9/24"
    client.force_login(make_superuser("primary-ip-cell-user"))

    response = client.get(
        reverse("plugins:netbox_librenms_plugin:device_validation_details", args=[IP_IMPORT_DEVICE_ID]),
        {"server_key": "default"},
        headers={"HX-Request": "true"},
    )

    assert response.status_code == 200
    assert _primary_ip_cells(unescape(response.content.decode())) == (expected, LIBRENMS_IP)
