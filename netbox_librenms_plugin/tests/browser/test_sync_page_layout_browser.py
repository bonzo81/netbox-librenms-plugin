"""Browser checks for the sync page and the import confirmation layout at phone width."""

from pathlib import Path
from types import SimpleNamespace

import pytest


TEMPLATES_DIR = Path(__file__).parents[2] / "templates"
STYLE_PATH = Path(__file__).parents[2] / "static" / "netbox_librenms_plugin" / "css" / "librenms_sync.css"
IMPORT_STYLE_PATH = STYLE_PATH.with_name("librenms_import.css")
PHONE_WIDTH = 390

# The netbox.css rules that set how far the sync page cards can shrink.
NETBOX_PAGE_CSS = """
*, ::before, ::after { box-sizing: border-box; }
body { margin: 0; font: 14px/1.4 sans-serif; }
.page-body { padding: 0 16px; }
.row { display: flex; flex-wrap: wrap; margin: 0 -.75rem; }
.row > * { flex-shrink: 0; width: 100%; max-width: 100%; padding: 0 .75rem; }
@media (min-width: 768px) { .col-md-3 { flex: 0 0 auto; width: 25%; } .col-md-9 { flex: 0 0 auto; width: 75%; } }
.card { display: flex; flex-direction: column; min-width: 0; border: 1px solid #ccc; }
.card-header { margin: 0; padding: .75rem 1rem; }
.table { width: 100%; border-collapse: collapse; }
.table th, .table td { padding: .25rem .5rem; vertical-align: top; }
.table thead th { font-size: .75rem; text-transform: uppercase; letter-spacing: .04em; white-space: nowrap; }
.d-flex { display: flex !important; }
.flex-wrap { flex-wrap: wrap !important; }
.align-items-center { align-items: center !important; }
.column-gap-2 { column-gap: .5rem !important; }
.column-gap-3 { column-gap: 1rem !important; }
.row-gap-1 { row-gap: .25rem !important; }
.ms-2 { margin-left: .5rem !important; }
.ms-3 { margin-left: 1rem !important; }
.text-nowrap { white-space: nowrap !important; }
.small { font-size: .875em; }
.visually-hidden { position: absolute !important; width: 1px; height: 1px; overflow: hidden; white-space: nowrap; }
.badge { display: inline-flex; gap: .25rem; padding: .25em .5em; font-size: .857em; white-space: nowrap; }
.btn { display: inline-flex; padding: .25rem .5rem; white-space: nowrap; }
.modal, .d-none { display: none !important; }
"""


def _engine():
    """Return a template engine for the plugin templates, with NetBox's base template and tags stubbed."""
    from django.template import Engine, Library

    stubs = Library()

    @stubs.simple_tag(name="url")
    def url(*args, **kwargs):
        return "/stub/"

    @stubs.simple_tag(name="static")
    def static(path):
        return f"/static/{path}"

    @stubs.simple_tag(name="render_table")
    def render_table(*args, **kwargs):
        return ""

    @stubs.filter(name="meta")
    def meta(obj, attr):
        return obj._meta[attr]

    # The plugin package needs NetBox, so the serial and name text filters are stubs.
    @stubs.filter(name="page_text")
    def page_text(value):
        return "" if value is None else str(value)

    @stubs.filter(name="name_text")
    def name_text(value):
        return "" if value is None else str(value)

    # The real tag reads the request's page query, which this request-less render has none of.
    sync_query = Library()
    sync_query.simple_tag(lambda *args, **kwargs: "?", name="sync_tab_url")
    sync_query.simple_tag(lambda *args, **kwargs: [], name="sync_tab_query_items")
    sync_query.simple_tag(lambda *args: "interface_name_field=ifName", name="sync_selection_scope")

    base = ("django.template.loaders.locmem.Loader", {"generic/object.html": "{% block content %}{% endblock %}"})
    engine = Engine(dirs=[str(TEMPLATES_DIR)], loaders=[base, "django.template.loaders.filesystem.Loader"])
    engine.template_builtins.append(stubs)
    engine.template_libraries.update(
        {name: Library() for name in ("buttons", "helpers", "plugins", "static", "i18n", "librenms_serial")}
    )
    engine.template_libraries["django_tables2"] = stubs
    engine.template_libraries["librenms_sync_query"] = sync_query
    return engine


def _render_sync_page(model_name, **extra):
    """Render the real sync page template for one subject; *extra* adds context, such as the refusals of the rows."""
    from django.template import Context

    # The widest values seen live: a long FQDN name, an unmatched hardware string, and a missing OS platform.
    assessment = SimpleNamespace(
        reason="os_platform_missing", state="proposed", operation="create_os_platform", tracks_version=True
    )
    subject = SimpleNamespace(
        pk=1,
        name="dist-switch-01.dc1.example.net",
        serial="",
        site=SimpleNamespace(pk=1, name="Main datacenter"),
        device_type=None,
        platform=None,
        virtual_chassis=None,
        _meta={"model_name": model_name, "verbose_name": model_name},
    )
    context = {
        "object": subject,
        "object_model_name": model_name,
        "found_in_librenms": True,
        "librenms_device_id": 42,
        "sysName": "dist-switch-01.dc1.example.net",
        "resolved_name": "dist-switch-01",
        "librenms_device_hardware": "Juniper EX4650-48Y-AFO",
        "librenms_device_serial": "XH3721AF0042",
        "librenms_device_location": "Main datacenter, Rack 12",
        "platform_info": {"assessment": assessment, "librenms_os": "junos", "librenms_version": "23.4R2-S3.9"},
        "csrf_token": "t",
        **extra,
    }
    return (
        _engine()
        .get_template("netbox_librenms_plugin/librenms_sync_base.html")
        .render(Context(context, use_l10n=False))
    )


@pytest.mark.parametrize("model_name", ["device", "virtualmachine"])
def test_the_information_sync_card_fits_a_phone_width_page(page, model_name):
    """At 390 px the page does not scroll sideways, and the comparison table stays inside its card."""
    page.set_viewport_size({"width": PHONE_WIDTH, "height": 800})
    page.set_content(f"<style>{NETBOX_PAGE_CSS}</style><div class='page-body'>{_render_sync_page(model_name)}</div>")
    page.add_style_tag(path=str(STYLE_PATH))

    state = page.evaluate(
        """() => {
            const header = Array.from(document.querySelectorAll('.card-header'))
                .find((element) => element.textContent.includes('Information Sync'));
            const card = header.closest('.card').getBoundingClientRect();
            const table = header.closest('.card').querySelector('table').getBoundingClientRect();
            return {
                scrollWidth: document.documentElement.scrollWidth,
                innerWidth: window.innerWidth,
                card: [card.left, card.right],
                table: [table.left, table.right],
            };
        }"""
    )

    assert state["scrollWidth"] <= state["innerWidth"], state
    assert state["card"][0] <= state["table"][0] and state["table"][1] <= state["card"][1], state


@pytest.mark.parametrize("width", [PHONE_WIDTH, 1440])
def test_the_serial_and_its_state_icons_share_one_line(page, width):
    """A serial that NetBox stores in another form shows its check and its stored-form marker on the same line."""
    html = _render_sync_page(
        "device", serial_matches=True, serial_admitted=True, serial_stored_form_differs=True, serial_sync_offered=True
    )
    page.set_viewport_size({"width": width, "height": 800})
    page.set_content(f"<style>{NETBOX_PAGE_CSS}</style><div class='page-body'>{html}</div>")
    page.add_style_tag(path=str(STYLE_PATH))

    state = page.locator("td", has=page.locator("[data-stored-form-sync]")).evaluate(
        """(cell) => {
            const serial = document.createRange();
            serial.selectNodeContents(cell.firstChild);
            const middle = (rect) => (rect.top + rect.bottom) / 2;
            const line = serial.getBoundingClientRect();
            const marker = cell.querySelector("[data-stored-form-sync]").getBoundingClientRect();
            return {
                sameLine: middle(marker) > line.top && middle(marker) < line.bottom,
                inside: marker.right <= cell.getBoundingClientRect().right,
                icons: cell.querySelectorAll("i.mdi").length,
            };
        }"""
    )

    assert state == {"sameLine": True, "inside": True, "icons": 2}


# The prose words that break other than at a hyphen. A name or serial wider than its cell breaks inside, so the
# table stays inside its card; the check leaves out a token with a digit or an inner dot.
WORD_BREAKS = """(selector) => {
    const broken = [];
    for (const element of document.querySelectorAll(selector)) {
        const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
        for (let node = walker.nextNode(); node; node = walker.nextNode()) {
            for (const match of node.data.matchAll(/\\S+/g)) {
                if (/[0-9]|[.]\\w/.test(match[0])) continue;
                let top = null;
                for (let index = 0; index < match[0].length; index += 1) {
                    const range = document.createRange();
                    range.setStart(node, match.index + index);
                    range.setEnd(node, match.index + index + 1);
                    const rect = range.getBoundingClientRect();
                    if (top !== null && Math.round(rect.top) !== top && match[0][index - 1] !== "-") {
                        broken.push(match[0]);
                        break;
                    }
                    top = Math.round(rect.top);
                }
            }
        }
    }
    return broken;
}"""

ROW_REFUSALS = {
    "name_refusal": "Stack member 2: its serial '12' has no identity, so the member name pattern '-{serial}' gives it no name.",
    "device_type_refusal": "No matching DeviceType found for hardware 'Juniper EX4650-48Y-AFO'",
    "serial_refusal": (
        "Serial conflict: 'XH3721AF0042' is already assigned to device 'dist-switch-02.dc1.example.net' (ID: 4242)"
    ),
}


@pytest.mark.parametrize("width", [PHONE_WIDTH, 1280])
def test_the_refusal_of_a_field_row_wraps_inside_its_cell(page, width):
    """A long refusal in place of the sync button wraps between words and stays inside its table cell."""
    page.set_viewport_size({"width": width, "height": 800})
    page.set_content(
        f"<style>{NETBOX_PAGE_CSS}</style><div class='page-body'>{_render_sync_page('device', **ROW_REFUSALS)}</div>"
    )
    page.add_style_tag(path=str(STYLE_PATH))
    selector = "[data-name-refusal], [data-device-type-refusal], [data-serial-refusal]"
    refusals = page.locator(selector)

    # A hidden card keeps its refusals in the DOM with zero-size boxes, which pass the checks below.
    assert [refusals.nth(index).is_visible() for index in range(refusals.count())] == [True] * len(ROW_REFUSALS)
    state = page.evaluate(
        """(selector) => ({
            scrollWidth: document.documentElement.scrollWidth,
            innerWidth: window.innerWidth,
            refusals: document.querySelectorAll(selector).length,
            outside: [...document.querySelectorAll(selector)].filter((element) => {
                const cell = element.closest("td").getBoundingClientRect();
                const own = element.getBoundingClientRect();
                return own.left < cell.left || own.right > cell.right + 0.5;
            }).length,
        })""",
        selector,
    )

    assert state == {"scrollWidth": state["innerWidth"], "innerWidth": width, "refusals": 3, "outside": 0}
    assert page.evaluate(WORD_BREAKS, selector) == []


@pytest.mark.parametrize("width", [PHONE_WIDTH, 1280])
def test_the_import_confirmation_lists_each_refusal_on_its_own_row(page, width):
    """A refusal can end with a full stop, so the confirmation shows one row per refusal, not one joined text."""
    from types import SimpleNamespace

    from django.template import Context

    errors = [
        "Device ID 96401 cannot be imported: You do not have the permissions that the import needs "
        "(missing: dcim.add_device, dcim.change_device, dcim.add_virtualchassis).",
        "Device ID 96415 cannot be imported: Stack member 2: it reports no serial, so the member name pattern "
        "'-{serial}' gives it no name.",
    ]
    validation = {"virtual_chassis": {"is_stack": False, "members": []}, "issues": []}
    device = {"device_id": 96402, "device_name": "dist-switch-01.dc1.example.net", "validation": validation}
    html = (
        _engine()
        .get_template("netbox_librenms_plugin/htmx/bulk_import_confirm.html")
        .render(
            Context(
                {
                    "devices": [{**device, "site": SimpleNamespace(name="Main datacenter")}],
                    "errors": errors,
                    "csrf_token": "t",
                },
                use_l10n=False,
            )
        )
    )
    page.set_viewport_size({"width": width, "height": 800})
    # The nesting of the import page modal, shown as Bootstrap shows it; the page loads its own stylesheet.
    page.set_content(
        f"<style>{NETBOX_PAGE_CSS} .modal.show {{ display: block !important; }}</style>"
        "<div class='page-body'><div class='modal fade show' id='htmx-modal' tabindex='-1'>"
        f"<div class='modal-dialog modal-xl'><div class='modal-content' id='htmx-modal-content'>{html}</div></div>"
        "</div></div>"
    )
    page.add_style_tag(path=str(IMPORT_STYLE_PATH))

    items = page.locator("#htmx-modal-content [data-bulk-confirm-errors] li")

    assert [items.nth(index).is_visible() for index in range(items.count())] == [True] * len(errors)
    assert items.all_inner_texts() == errors
    assert page.evaluate("document.documentElement.scrollWidth") == width
    # A clipped refusal keeps its text and its box, so each box must hold all of its content.
    clipped = page.locator("[data-bulk-confirm-errors], [data-bulk-confirm-errors] li").evaluate_all(
        "(nodes) => nodes.filter((node) => node.scrollWidth > node.clientWidth"
        " || node.scrollHeight > node.clientHeight).map((node) => node.textContent.trim())"
    )
    assert clipped == []
    assert page.evaluate(WORD_BREAKS, "[data-bulk-confirm-errors]") == []
