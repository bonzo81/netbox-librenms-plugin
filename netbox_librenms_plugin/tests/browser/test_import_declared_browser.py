"""Browser checks for the host-or-controller choice of an import row without an IP address."""

import ast
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest
from playwright.sync_api import expect

HTMX_PATH = Path(__file__).parent / "vendor" / "htmx.min.js"
PLUGIN_ROOT = Path(__file__).parents[2]
UPDATE_URL = "https://plugin.example.com/import-choice"
LABELS = {"host": "Host", "controller": "Controller"}
COUNT_PENDING_REQUESTS = """() => {
    window.pendingRequests = 0;
    document.body.addEventListener("htmx:beforeRequest", () => { window.pendingRequests += 1; });
    document.body.addEventListener("htmx:afterRequest", () => { window.pendingRequests -= 1; });
}"""
CHOOSE_CONTROLLER = """select => {
    select.value = "controller";
    select.dispatchEvent(new Event("change", { bubbles: true }));
}"""


def _confirmation(declared):
    """Render the production confirmation with one device and its choice."""
    from django.conf import settings
    from django.template import Context, Engine, Library

    if not settings.configured:
        settings.configure(USE_I18N=False, USE_TZ=True)
    urls = Library()
    urls.simple_tag(lambda name, **kwargs: UPDATE_URL, name="url")
    engine = Engine(dirs=[PLUGIN_ROOT / "templates"])
    engine.template_builtins.append(urls)
    entry = {
        "device_id": 7,
        "device_name": "no-address",
        "needs_declared": True,
        "declared": declared,
        "validation": {"virtual_chassis": {}, "issues": []},
    }
    choices = [(SimpleNamespace(value=value), label) for value, label in LABELS.items()]
    html = engine.get_template("netbox_librenms_plugin/htmx/bulk_import_confirm.html").render(
        Context({"devices": [entry], "device_count": 1, "declared_choices": choices})
    )
    # The template compares the enum member with the declared value of the entry.
    return html.replace(f'<option value="{declared}">', f'<option value="{declared}" selected>')


def _import_row(declared):
    """Render the production choice of the import table in a row that a response swaps out of band."""
    from django.utils.html import format_html, format_html_join
    from django.utils.safestring import mark_safe

    source = (PLUGIN_ROOT / "tables" / "device_status.py").read_text(encoding="utf-8")
    [method] = [
        node
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.FunctionDef) and node.name == "render_declared"
    ]
    members = {value: SimpleNamespace(value=value) for value in LABELS}
    namespace = {
        "DECLARED_LABELS": SimpleNamespace(items=lambda: [(members[value], label) for value, label in LABELS.items()]),
        "PRESELECTED_DECLARED": members["host"],
        "format_html": format_html,
        "format_html_join": format_html_join,
        "import_row_hx_include": lambda device_id: f"[name=declared_{device_id}]",
        "lacks_address": lambda record: True,
        "mark_safe": mark_safe,
    }
    exec(compile(ast.Module([method], []), "device_status.py", "exec"), namespace)
    table = SimpleNamespace(_row_update_url=lambda *args: UPDATE_URL, _server_key_hx_vals=lambda: "")
    record = {"device_id": 7, "_validation": {"_import_intent": SimpleNamespace(declared=members[declared])}}
    cell = namespace["render_declared"](table, None, record)
    return f'<tr id="device-row-7" hx-swap-oob="true"><td>{cell}</td></tr>'


@pytest.mark.parametrize(
    ("render", "page_html"),
    [(_confirmation, "{}"), (_import_row, "<table><tbody>{}</tbody></table>")],
    ids=["confirmation", "import row"],
)
def test_the_last_of_two_quick_choices_stays(page, render, page_html):
    """The second change comes before the plugin answered the first one."""
    posted, held = [], []

    def answer(route):
        [declared] = parse_qs(route.request.post_data)["declared_7"]
        posted.append(declared)
        if len(posted) == 1:
            held.append(route)
        else:
            route.fulfill(content_type="text/html", body=render(declared))

    page.route(UPDATE_URL, answer)
    page.set_content(page_html.format(render("controller")))
    page.add_script_tag(path=HTMX_PATH)
    page.evaluate(COUNT_PENDING_REQUESTS)
    choice = page.locator('[name="declared_7"]')

    with page.expect_request(UPDATE_URL):
        choice.select_option("host")
    # Playwright waits for an enabled control, and a user does not.
    choice.evaluate(CHOOSE_CONTROLLER)
    held[0].fulfill(content_type="text/html", body=render("host"))
    page.wait_for_function("window.pendingRequests === 0")

    expect(choice).to_have_value("controller")
    assert posted == ["host", "controller"]
