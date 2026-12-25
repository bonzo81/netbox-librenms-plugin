"""Browser checks for the host-or-controller choice of the validation dialog, and for the banner of an object page."""

import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect

HTMX_PATH = Path(__file__).parent / "vendor" / "htmx.min.js"
PLUGIN_ROOT = Path(__file__).parents[2]
ORIGIN = "https://plugin.example.com"
DIALOG_URL = f"{ORIGIN}/dialog?server_key=default"
LABELS = {"host": "Host", "controller": "Controller"}


def _render(template, **context):
    """Render a production template; each ``{% url %}`` gives the name of its view."""
    from django.conf import settings
    from django.template import Context, Engine, Library

    if not settings.configured:
        settings.configure(USE_I18N=False, USE_TZ=True)
    urls = Library()
    urls.simple_tag(lambda name, **kwargs: f"{ORIGIN}/{name.rpartition(':')[2]}", name="url")
    engine = Engine(dirs=[PLUGIN_ROOT / "templates"])
    engine.template_builtins.append(urls)
    return engine.get_template(f"netbox_librenms_plugin/{template}").render(Context(context))


def _dialog(declared):
    """Render the dialog of a matched Device whose row has no IP address: only a host can be linked."""
    choices = [(SimpleNamespace(value=value), label) for value, label in LABELS.items()]
    withheld = declared == "controller"
    html = _render(
        "htmx/device_validation_details.html",
        validation={
            "existing_device": SimpleNamespace(pk=5, name="matched-device"),
            "existing_match_type": "hostname",
            "resolved_name": "matched-device",
        },
        libre_device={"device_id": 7, "hostname": "matched-device", "sysName": "matched-device", "os": "ios"},
        existing_device_model_name="device",
        server_key="default",
        shown_digest="digest-of-the-dialog",
        use_sysname=True,
        strip_domain=False,
        platform_window_url=f"{ORIGIN}/platform_window?shown_digest=digest-of-the-dialog",
        import_row_controls="#device-row-7 [name=object_type_7]",
        offers={},
        host_action="link",
        host_offer={"withheld": withheld, "text": "Only a host can be linked." if withheld else "", "reason": ""},
        declared_choices=choices,
        declared=declared,
        declared_url=DIALOG_URL,
        declared_vals=json.dumps({"declared_7": declared}),
    )
    # The template compares the enum member with the declared value.
    return html.replace(f'<option value="{declared}">', f'<option value="{declared}" selected>')


@pytest.fixture
def dialog(page):
    """Open the dialog over an import row that has its own control for the same device."""
    page.set_content(
        '<table><tbody><tr id="device-row-7"><td><select name="declared_7">'
        '<option value="host" selected>Host</option></select>'
        '<input type="hidden" name="object_type_7" value="device"></td></tr></tbody></table>'
        '<input type="checkbox" id="use-sysname-toggle" name="use-sysname-toggle">'
        f'<div id="htmx-modal-content">{_dialog("host")}</div>'
    )
    page.add_script_tag(path=HTMX_PATH)
    # htmx binds the swapped control when the swap settles.
    page.evaluate("document.body.addEventListener('htmx:afterSettle', () => { window.settled = true; })")
    return page


def test_a_changed_choice_renders_the_offers_again(dialog):
    asked = []

    def answer(route):
        [declared] = parse_qs(urlsplit(route.request.url).query)["declared_7"]
        asked.append(declared)
        route.fulfill(content_type="text/html", body=_dialog(declared))

    dialog.route(f"{ORIGIN}/dialog**", answer)
    choice = dialog.get_by_label("Import as")
    link = dialog.get_by_role("button", name="Link to LibreNMS")
    expect(link).to_be_visible()

    choice.select_option("controller")

    expect(dialog.locator("[data-offer-refusal]")).to_have_text("Only a host can be linked.")
    expect(link).to_have_count(0)
    expect(choice).to_have_value("controller")

    dialog.wait_for_function("window.settled")
    choice.select_option("host")

    expect(link).to_be_visible()
    assert asked == ["controller", "host"]


def test_a_request_of_the_dialog_carries_the_choice_of_the_dialog(dialog):
    """The controls of the import page behind the dialog do not answer for it."""
    posted = []

    def answer(route):
        posted.append(parse_qs(route.request.post_data))
        route.fulfill(content_type="text/html", body="")

    dialog.route(f"{ORIGIN}/device_conflict_action", answer)
    dialog.locator("#device-row-7 select").evaluate("select => { select.options[0].value = 'controller'; }")

    with dialog.expect_response(f"{ORIGIN}/device_conflict_action"):
        dialog.get_by_role("button", name="Link to LibreNMS").click()

    assert (posted[0]["declared_7"], posted[0]["action"]) == (["host"], ["link"])
    assert (posted[0]["shown_digest"], posted[0]["use-sysname-toggle"]) == (["digest-of-the-dialog"], ["on"])


def test_the_platform_window_gets_the_digest_of_the_dialog_and_the_controls_of_the_row(dialog):
    dialog.route(f"{ORIGIN}/platform_window**", lambda route: route.fulfill(content_type="text/html", body=""))

    with dialog.expect_request(f"{ORIGIN}/platform_window**") as asked:
        dialog.get_by_role("button", name="Map or create platform").click()

    query = parse_qs(urlsplit(asked.value.url).query)
    assert (query["shown_digest"], query["object_type_7"]) == (["digest-of-the-dialog"], ["device"])


@pytest.mark.parametrize("status", [200, 403])
def test_the_object_page_loads_its_banner(page, status):
    banner = {"reason": "foreign_controller_address", "is_controller": False, "text": "Refused.", "server_name": "LNMS"}
    fragment = _render("htmx/identity_banners.html", banners=[{**banner, "sync_url": f"{ORIGIN}/sync"}])
    page.route(
        f"{ORIGIN}/identity_banner",
        lambda route: route.fulfill(status=status, content_type="text/html", body=fragment if status == 200 else "No"),
    )
    placeholder = _render("inc/_identity_banner_placeholder.html", object_type="device", object=SimpleNamespace(pk=5))
    page.set_content(f"<main>{placeholder}<h1>Device</h1></main>")

    with page.expect_response(f"{ORIGIN}/identity_banner"):
        page.add_script_tag(path=HTMX_PATH)

    if status == 200:
        expect(page.get_by_role("alert")).to_contain_text("Refused.")
        expect(page.get_by_role("link")).to_have_attribute("href", f"{ORIGIN}/sync")
    else:
        expect(page.locator("main")).to_have_text("Device")
