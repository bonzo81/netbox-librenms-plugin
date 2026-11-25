"""Browser checks for the host-or-controller choice of an import row without an IP address."""

import ast
import re
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from playwright.sync_api import expect

HTMX_PATH = Path(__file__).parent / "vendor" / "htmx.min.js"
# NetBox exposes no `htmx` global, so a script that needs it must fail here too.
HTMX_SCRIPT = f"window.htmxTest = (function () {{\n{HTMX_PATH.read_text()}\n; return htmx; }})();"
PLUGIN_ROOT = Path(__file__).parents[2]
IMPORT_SCRIPT = PLUGIN_ROOT / "static" / "netbox_librenms_plugin" / "js" / "librenms_import.js"
UPDATE_URL = "https://plugin.example.com/import-choice"
LABELS = {"host": "Host", "controller": "Controller"}
COUNT_PENDING_REQUESTS = """() => {
    window.pendingRequests = 0;
    window.sentRequests = 0;
    document.body.addEventListener("htmx:beforeSend", event => {
        window.pendingRequests += 1;
        window.sentRequests += 1;
        // The browser reports the end also for a control that a response removed.
        event.detail.xhr.addEventListener("loadend", () => { window.pendingRequests -= 1; });
    });
}"""
CHOOSE = """(select, value) => {
    select.value = value;
    select.dispatchEvent(new Event("change", { bubbles: true }));
}"""


def _confirmation(declared, device_ids=(7,), refused=(), withheld=()):
    """Render the production confirmation with the devices, their choice, the refused rows and the withheld devices."""
    from django.conf import settings
    from django.template import Context, Engine, Library

    if not settings.configured:
        settings.configure(USE_I18N=False, USE_TZ=True)
    urls = Library()
    urls.simple_tag(lambda name, **kwargs: UPDATE_URL, name="url")
    # The plugin package needs NetBox, so the serial and name text filters are stubs.
    for name in ("page_text", "name_text"):
        urls.filter(name, lambda value: "" if value is None else str(value))
    engine = Engine(dirs=[PLUGIN_ROOT / "templates"])
    engine.template_builtins.append(urls)
    engine.template_libraries["librenms_serial"] = Library()
    entries = [
        {
            "device_id": device_id,
            "executable": device_id not in withheld,
            "device_name": "no-address",
            "object_type": "device",
            "needs_declared": True,
            "declared": declared,
            "validation": {"virtual_chassis": {}, "issues": []},
        }
        for device_id in device_ids
    ]
    choices = [(SimpleNamespace(value=value), label) for value, label in LABELS.items()]
    context = {"devices": entries, "refused": refused, "declared_choices": choices}
    context["device_count"] = sum(entry["executable"] for entry in entries)
    html = engine.get_template("netbox_librenms_plugin/htmx/bulk_import_confirm.html").render(Context(context))
    # The template compares the enum member with the declared value of the entry.
    return html.replace(f'<option value="{declared}">', f'<option value="{declared}" selected>')


def _definitions(path, names, namespace):
    """Run the definitions with *names* of one production module, which cannot be imported without NetBox."""
    tree = ast.parse((PLUGIN_ROOT / path).read_text(encoding="utf-8"))
    nodes = [
        node
        for node in ast.walk(tree)
        if (isinstance(node, ast.FunctionDef) and node.name in names)
        or (isinstance(node, ast.Assign) and getattr(node.targets[0], "id", None) in names)
    ]
    assert len(nodes) == len(names)
    exec(compile(ast.Module(nodes, []), path, "exec"), namespace)
    return namespace


def _import_row(declared, role=""):
    """Render the production role, choice and details button of an import row that a response swaps out of band."""
    from django.forms.utils import flatatt
    from django.utils.html import format_html, format_html_join
    from django.utils.safestring import mark_safe

    members = {value: SimpleNamespace(value=value) for value in LABELS}
    namespace = {
        "DECLARED_LABELS": SimpleNamespace(items=lambda: [(members[value], label) for value, label in LABELS.items()]),
        "PRESELECTED_DECLARED": members["host"],
        "coerce_positive_int": int,
        "flatatt": flatatt,
        "format_html": format_html,
        "format_html_join": format_html_join,
        "lacks_address": lambda record: True,
        "mark_safe": mark_safe,
        "reverse": lambda *args, **kwargs: UPDATE_URL,
        "urlencode": urlencode,
    }
    selectors = {"_IMPORT_ROW_CONTROL_PREFIXES", "IMPORT_NAMING_INCLUDE"}
    _definitions("import_plan.py", selectors | {"import_row_hx_include"}, namespace)
    controls = {"render_netbox_role", "render_declared", "_row_update_attrs", "_has_declared_control"}
    _definitions("tables/device_status.py", controls | {"_details_button_attrs", "_details_url"}, namespace)
    roles = [SimpleNamespace(pk=pk, name=f"Role {pk}") for pk in (1, 2)]
    table = SimpleNamespace(server_key=None, _cached_roles=roles)
    table._details_url = lambda *args: namespace["_details_url"](table, *args)
    table._row_update_attrs = lambda *args: namespace["_row_update_attrs"](table, *args)
    selected = next((item for item in roles if str(item.pk) == role), None)
    validation = {
        "_import_intent": SimpleNamespace(declared=members[declared]),
        "device_role": {"found": selected is not None, "role": selected},
    }
    record = {"device_id": 7, "_validation": validation}
    cells = [namespace[name](table, None, record) for name in ("render_netbox_role", "render_declared")]
    details = f"<button{namespace['_details_button_attrs'](table, record)}>Details</button>"
    return f'<tr id="device-row-7" hx-swap-oob="true"><td>{cells[0]}{cells[1]}{details}</td></tr>'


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
    page.add_script_tag(content=HTMX_SCRIPT)
    page.evaluate(COUNT_PENDING_REQUESTS)
    choice = page.locator('[name="declared_7"]')

    with page.expect_request(UPDATE_URL):
        choice.select_option("host")
    # Playwright waits for an enabled control, and a user does not.
    choice.evaluate(CHOOSE, "controller")
    held[0].fulfill(content_type="text/html", body=render("host"))
    page.wait_for_function("window.pendingRequests === 0")

    expect(choice).to_have_value("controller")
    assert posted == ["host", "controller"]


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ([("role_7", "2"), ("declared_7", "controller")], {"role_7": "2", "declared_7": "controller"}),
        ([("declared_7", "controller"), ("role_7", "2")], {"role_7": "2", "declared_7": "controller"}),
        ([("role_7", "1"), ("role_7", "2")], {"role_7": "2", "declared_7": "host"}),
    ],
    ids=["role, then controller", "controller, then role", "two roles"],
)
def test_a_quick_second_change_of_an_import_row_keeps_every_choice(page, changes, expected):
    """The second change comes before the plugin answered the first one."""
    posted, held = [], []
    first_answered = False

    def answer(route, fields):
        route.fulfill(content_type="text/html", body=_import_row(fields["declared_7"], fields.get("role_7", "")))

    def receive(route):
        fields = {name: value for name, [value] in parse_qs(route.request.post_data).items()}
        posted.append(fields)
        if first_answered:
            answer(route, fields)
        else:
            held.append((route, fields))

    page.route(UPDATE_URL, receive)
    page.set_content(f"<table><tbody>{_import_row('host')}</tbody></table>")
    page.add_script_tag(content=HTMX_SCRIPT)
    page.evaluate(COUNT_PENDING_REQUESTS)

    (first, first_value), (second, second_value) = changes
    with page.expect_request(UPDATE_URL):
        page.locator(f'[name="{first}"]').evaluate(CHOOSE, first_value)
    page.locator(f'[name="{second}"]').evaluate(CHOOSE, second_value)
    answer(*held[0])
    page.wait_for_function("window.pendingRequests <= 1")
    first_answered = True
    for request in held[1:]:
        answer(*request)
    page.wait_for_function("window.pendingRequests === 0")

    shown = {name: page.locator(f'[name="{name}"]').input_value() for name in expected}
    assert shown == expected
    assert posted[-1] == expected


def test_the_dialog_opens_with_a_choice_that_has_no_answer_yet(page):
    """The user opens the details before the plugin answered the change of the role."""
    opened = []

    def receive(route):
        if route.request.method == "GET":
            opened.append(parse_qs(urlsplit(route.request.url).query))
            route.fulfill(content_type="text/html", body="The dialog")

    page.route(f"{UPDATE_URL}**", receive)
    page.set_content(f'<table><tbody>{_import_row("host")}</tbody></table><div id="htmx-modal-content"></div>')
    page.add_script_tag(content=HTMX_SCRIPT)

    with page.expect_request(UPDATE_URL):
        page.locator('[name="role_7"]').select_option("2")
    page.get_by_role("button", name="Details").click()

    expect(page.locator("#htmx-modal-content")).to_have_text("The dialog")
    assert opened == [{"role_7": ["2"], "declared_7": ["host"]}]


@pytest.mark.parametrize("replaced", [False, True], ids=["same row", "row that an answer replaced"])
def test_a_loading_dialog_is_loaded_again_after_a_new_choice(page, replaced):
    """The user opens the details and changes the role before the dialog shows."""
    held = []
    page.route(f"{UPDATE_URL}**", lambda route: held.append(route))
    page.set_content(f'<table><tbody>{_import_row("host")}</tbody></table><div id="htmx-modal-content"></div>')
    page.add_script_tag(content=HTMX_SCRIPT)
    page.add_script_tag(path=IMPORT_SCRIPT)
    page.evaluate(COUNT_PENDING_REQUESTS)
    role = page.locator('[name="role_7"]')

    if replaced:
        role.select_option("1")
        _wait_for_pending(page, held, 1, 1)
    page.get_by_role("button", name="Details").click()
    if replaced:
        _wait_for_pending(page, held, 2, 2)
        held[0].fulfill(content_type="text/html", body=_import_row("host", "1"))
    _wait_for_pending(page, held, 1 + replaced, 1)
    role.select_option("2")
    # The new dialog request and the change of the row are open, and the first dialog request is not.
    _wait_for_pending(page, held, 3 + replaced, 2)

    opened = [route for route in held if route.request.method == "GET"]
    choices = [parse_qs(urlsplit(route.request.url).query) for route in opened]
    assert choices == [
        {"declared_7": ["host"], **({"role_7": ["1"]} if replaced else {})},
        {"declared_7": ["host"], "role_7": ["2"]},
    ]
    opened[1].fulfill(content_type="text/html", body="The new dialog")
    expect(page.locator("#htmx-modal-content")).to_have_text("The new dialog")


def test_the_last_of_two_opened_dialogs_shows(page):
    """An answer replaces the row between the two clicks, and the first dialog answers last."""
    held = []
    page.route(f"{UPDATE_URL}**", lambda route: held.append(route))
    page.set_content(f'<table><tbody>{_import_row("host")}</tbody></table><div id="htmx-modal-content"></div>')
    page.add_script_tag(content=HTMX_SCRIPT)
    page.add_script_tag(path=IMPORT_SCRIPT)
    page.evaluate(COUNT_PENDING_REQUESTS)
    details = page.get_by_role("button", name="Details")

    page.locator('[name="role_7"]').select_option("1")
    details.click()
    _wait_for_pending(page, held, 2, 2)
    held[0].fulfill(content_type="text/html", body=_import_row("host", "1"))
    _wait_for_pending(page, held, 2, 1)
    details.click()

    # Only the second dialog request stays open, also when the user clicks its button twice.
    _wait_for_pending(page, held, 3, 1)
    details.evaluate("button => { button.click(); button.click(); }")
    # The page can end the first request of the double click before the route handler gets it.
    page.wait_for_function("window.sentRequests === 5 && window.pendingRequests === 1")


def _bulk_import_button():
    """Return the production button that opens the confirmation of the selected devices."""
    template = (PLUGIN_ROOT / "templates" / "netbox_librenms_plugin" / "librenms_import.html").read_text()
    [button] = re.findall(r'<button [^>]*id="bulk-import-btn"[^>]*>', template)
    return re.sub(r"{%.*?%}", UPDATE_URL, button) + '<span id="import-count"></span></button>'


def test_the_import_confirmation_ends_the_request_of_a_details_dialog(page):
    """The user opens the details, does not wait, and starts the import."""
    held = []
    button = _bulk_import_button().replace(" disabled", "")
    page.route(f"{UPDATE_URL}**", lambda route: held.append(route))
    page.set_content(f'{button}<table><tbody>{_import_row("host")}</tbody></table><div id="htmx-modal-content"></div>')
    page.add_script_tag(content=HTMX_SCRIPT)
    page.evaluate(COUNT_PENDING_REQUESTS)

    page.get_by_role("button", name="Details").click()
    _wait_for_pending(page, held, 1, 1)
    page.locator("#bulk-import-btn").click()
    _wait_for_pending(page, held, 2, 1)

    held[1].fulfill(content_type="text/html", body="The confirmation")
    expect(page.locator("#htmx-modal-content")).to_have_text("The confirmation")


def test_each_import_button_sends_its_own_devices_while_a_confirmation_loads(page):
    """The user imports the selection, then one row, then a new selection, and does not wait between them."""
    held = []
    page.route(f"{UPDATE_URL}**", lambda route: held.append(route))
    rows = "".join(
        f'<input type="checkbox" name="select" value="{pk}" form="import-selection-form">'
        f'<button type="button" class="device-import-btn device-ready" data-device-id="{pk}">Import {pk}</button>'
        for pk in (7, 8, 9)
    )
    page.set_content(
        f'<form id="import-selection-form"></form>{rows}{_bulk_import_button()}'
        '<span id="selection-count"></span><div id="device-import-results"></div>'
        # The user closed an earlier confirmation of the same device.
        '<div id="htmx-modal-content"><input type="hidden" name="select" value="7" form="confirmed"></div>'
    )
    page.add_script_tag(content=HTMX_SCRIPT)
    page.add_script_tag(path=IMPORT_SCRIPT)
    page.evaluate(COUNT_PENDING_REQUESTS)

    page.locator('[type="checkbox"][value="7"]').check()
    page.locator("#bulk-import-btn").click()
    _wait_for_pending(page, held, 1, 1)
    page.get_by_role("button", name="Import 8").click()
    _wait_for_pending(page, held, 2, 1)

    # The import of one row does not change the selection of the user.
    expect(page.locator('[type="checkbox"][value="7"]')).to_be_checked()
    expect(page.locator('[type="checkbox"][value="8"]')).not_to_be_checked()

    page.locator('[type="checkbox"][value="7"]').uncheck()
    page.locator('[type="checkbox"][value="9"]').check()
    page.locator("#bulk-import-btn").click()
    _wait_for_pending(page, held, 3, 1)

    assert [parse_qs(route.request.post_data)["select"] for route in held] == [["7"], ["8"], ["9"]]


def _dialog_control(template, tag):
    """Return the production control of a dialog that loads another dialog."""
    source = (PLUGIN_ROOT / "templates" / "netbox_librenms_plugin" / "htmx" / template).read_text()
    [control] = re.findall(rf'<{tag}[^>]*hx-get="[^>]*hx-target="#htmx-modal-content"[^>]*>', source)
    return re.sub(r"{{.*?}}", UPDATE_URL, control).replace(f"<{tag}", f'<{tag} data-in-dialog="1"') + f"</{tag}>"


@pytest.mark.parametrize(
    ("template", "tag"),
    [("device_validation_details.html", "select"), ("_platform_manage_icon.html", "button")],
    ids=["choice of the dialog", "platform editor"],
)
def test_a_new_dialog_ends_the_request_of_a_control_in_the_old_dialog(page, template, tag):
    """The user starts a request in the dialog, closes the dialog, and opens the details of a row."""
    held = []
    control = _dialog_control(template, tag)
    page.route(f"{UPDATE_URL}**", lambda route: held.append(route))
    page.set_content(f'<table><tbody>{_import_row("host")}</tbody></table><div id="htmx-modal-content">{control}</div>')
    page.add_script_tag(content=HTMX_SCRIPT)
    page.evaluate(COUNT_PENDING_REQUESTS)

    page.locator("[data-in-dialog]").dispatch_event("change" if tag == "select" else "click")
    _wait_for_pending(page, held, 1, 1)
    page.get_by_role("button", name="Details").click()

    _wait_for_pending(page, held, 2, 1)


def test_a_new_name_setting_loads_the_dialog_again(page):
    """The dialog shows the name, and the user changes the name settings before the dialog shows."""
    held = []
    settings = "".join(
        f'<span id="{name}"><input type="checkbox" id="{name}-cb" name="{name}"></span>'
        for name in ("use-sysname-toggle", "strip-domain-toggle")
    )
    page.route(f"{UPDATE_URL}**", lambda route: held.append(route))
    page.set_content(
        f"{settings}<table><tbody>{_import_row('host')}</tbody></table>"
        '<div id="device-import-results"></div><div id="htmx-modal-content"></div>'
    )
    page.add_script_tag(content=HTMX_SCRIPT)
    page.add_script_tag(path=IMPORT_SCRIPT)
    page.evaluate(COUNT_PENDING_REQUESTS)

    page.get_by_role("button", name="Details").click()
    _wait_for_pending(page, held, 1, 1)
    page.locator("#strip-domain-toggle-cb").check()
    _wait_for_pending(page, held, 2, 1)

    sent = [parse_qs(urlsplit(route.request.url).query).get("strip-domain-toggle") for route in held]
    assert sent == [None, ["on"]]


def test_a_dialog_that_the_user_closed_stays_closed(page):
    """The user starts the platform editor, and closes the dialog before the editor shows."""
    held = []
    page.route(f"{UPDATE_URL}**", lambda route: held.append(route))
    page.set_content(
        '<div id="device-import-results"></div><div id="htmx-modal" class="modal"><div id="htmx-modal-content">'
        f"{_dialog_control('_platform_manage_icon.html', 'button')}</div></div>"
    )
    page.add_script_tag(content=HTMX_SCRIPT)
    page.add_script_tag(path=IMPORT_SCRIPT)
    page.evaluate(COUNT_PENDING_REQUESTS)
    page.evaluate("document.getElementById('htmx-modal').classList.add('show')")

    page.locator("[data-in-dialog]").dispatch_event("click")
    _wait_for_pending(page, held, 1, 1)
    # The answer of an older write hides the dialog, but the user can load another one already.
    page.evaluate("document.body.dispatchEvent(new CustomEvent('closeModal'))")
    _wait_for_pending(page, held, 1, 1)
    page.evaluate("document.getElementById('htmx-modal').classList.add('show')")
    page.keyboard.press("Escape")

    _wait_for_pending(page, held, 1, 0)


@pytest.mark.parametrize("others", [(8,), ()], ids=["one of two devices", "the only device"])
def test_a_refused_card_shows_the_error_and_leaves_the_import(page, others):
    """The update of a card finds no row for its device."""
    posted = []

    def answer(route):
        posted.append(parse_qs(route.request.post_data))
        body = _confirmation("host", others, refused=[(7, "No row for this device.")])
        route.fulfill(content_type="text/html", body=body)

    page.route(UPDATE_URL, answer)
    page.set_content(_confirmation("host", (7, *others)))
    page.add_script_tag(content=HTMX_SCRIPT)
    submit = page.locator("[data-bulk-confirm-submit]")

    page.locator('[name="declared_7"]').select_option("controller")

    expect(page.locator("#bulk-entry-7")).to_have_text("No row for this device.")
    expect(page.locator('[name="declared_7"]')).to_have_count(0)
    if not others:
        expect(submit).to_be_disabled()
        return
    expect(submit).to_contain_text("Import 1 device")
    with page.expect_response(UPDATE_URL):
        submit.click()
    assert posted[0]["select"] == ["7", "8"]
    assert posted[1]["select"] == ["8"]
    assert not [name for name in posted[1] if name.endswith("_7")]


def _answer_from_the_choices(posted):
    """Answer like the confirmation view: only the posted rows get a card, and a controller is withheld."""

    def answer(route):
        fields = parse_qs(route.request.post_data)
        posted.append(fields)
        rows = sorted({int(row) for row in [*fields.get("select", []), *fields["updated_card"]]})
        withheld = [row for row in rows if fields[f"declared_{row}"] == ["controller"]]
        route.fulfill(content_type="text/html", body=_confirmation("", rows, withheld=withheld))

    return answer


def test_a_withheld_card_can_come_back_into_the_import(page):
    """The identity rule refuses a controller, and the host choice of the same card is accepted."""
    posted = []
    page.route(UPDATE_URL, _answer_from_the_choices(posted))
    page.set_content(_confirmation("", (7, 8)))
    page.add_script_tag(content=HTMX_SCRIPT)
    selected = page.locator('[name="select"][form="bulk-import-confirm-form"]')
    choice = page.locator('[name="declared_7"]')
    page.locator('[name="declared_8"]').evaluate("select => { select.value = 'host'; }")
    page.evaluate("document.body.addEventListener('htmx:afterSettle', () => { window.settled = true; })")

    choice.select_option("controller")
    page.wait_for_function("window.settled")
    expect(selected).to_have_count(1)
    choice.select_option("host")
    expect(selected).to_have_count(2)

    # A repeated field makes the plugin refuse the row.
    assert [{name: values for name, values in fields.items() if name.endswith("_7")} for fields in posted] == [
        {"object_type_7": ["device"], "declared_7": ["controller"]},
        {"object_type_7": ["device"], "declared_7": ["host"]},
    ]
    assert [fields["select"] for fields in posted] == [["7", "8"], ["8"]]


def test_the_submit_button_agrees_with_the_cards_after_two_answers_in_the_wrong_order(page):
    """Both devices become controllers, and the answer for the first one comes last."""
    held = []
    page.route(UPDATE_URL, lambda route: held.append(route))
    page.set_content(_confirmation("host", (7, 8)))
    page.add_script_tag(content=HTMX_SCRIPT)
    page.evaluate(COUNT_PENDING_REQUESTS)

    for device_id in (7, 8):
        with page.expect_request(UPDATE_URL):
            page.locator(f'[name="declared_{device_id}"]').select_option("controller")
    _wait_for_pending(page, held, 2, 2)
    held[1].fulfill(content_type="text/html", body=_confirmation("controller", (7, 8), withheld=(7, 8)))
    page.wait_for_function("window.pendingRequests === 1")
    held[0].fulfill(content_type="text/html", body=_confirmation("controller", (7, 8), withheld=(7,)))
    page.wait_for_function("window.pendingRequests === 0")

    expect(page.locator('[name="select"][form="bulk-import-confirm-form"]')).to_have_count(0)
    expect(page.locator("[data-bulk-confirm-submit]")).to_be_disabled()


def _open_dialog(page, *args, **kwargs):
    """Show a confirmation, and return the list that collects its unanswered requests."""
    held = []
    page.route(UPDATE_URL, lambda route: held.append(route))
    page.set_content(f'<div id="htmx-modal-content">{_confirmation(*args, **kwargs)}</div>')
    page.add_script_tag(content=HTMX_SCRIPT)
    page.evaluate(COUNT_PENDING_REQUESTS)
    return held


def _wait_for_pending(page, held, received, pending):
    deadline = time.monotonic() + 10
    while len(held) < received:
        assert time.monotonic() < deadline, f"{len(held)} of {received} requests came"
        page.wait_for_timeout(10)
    # htmx connects the controls of an answer when it removes this class.
    page.wait_for_function(f"window.pendingRequests === {pending} && !document.querySelector('.htmx-added')")


def test_the_import_waits_for_the_answer_of_a_card(page):
    """An import before the answer would miss the device that the user just made a host."""
    held = _open_dialog(page, "controller", (7, 8), withheld=(7,))
    submit = page.locator("[data-bulk-confirm-submit]")
    expect(submit).to_be_enabled()

    page.locator('[name="declared_7"]').select_option("host")
    expect(submit).to_be_disabled()
    _wait_for_pending(page, held, 1, 1)
    held[0].fulfill(content_type="text/html", body=_confirmation("host", (7, 8)))

    expect(submit).to_be_enabled()
    submit.click()
    _wait_for_pending(page, held, 2, 1)
    assert parse_qs(held[1].request.post_data)["select"] == ["7", "8"]


def test_a_card_update_during_the_import_keeps_the_submit_button_disabled(page):
    """A second click would start the import again, and a failed import must not offer an empty one."""
    held = _open_dialog(page, "host")
    submit = page.locator("[data-bulk-confirm-submit]")

    submit.click()
    _wait_for_pending(page, held, 1, 1)
    page.locator('[name="declared_7"]').select_option("controller")
    _wait_for_pending(page, held, 2, 2)
    held[1].fulfill(content_type="text/html", body=_confirmation("host"))
    _wait_for_pending(page, held, 2, 1)
    expect(submit).to_be_disabled()

    page.locator('[name="declared_7"]').evaluate(CHOOSE, "controller")
    _wait_for_pending(page, held, 3, 2)
    held[2].fulfill(content_type="text/html", body=_confirmation("controller", withheld=(7,)))
    held[0].fulfill(status=400, body="The import failed")
    _wait_for_pending(page, held, 3, 0)

    expect(submit).to_be_disabled()
    expect(page.locator("[data-state='loading']")).to_have_class(re.compile("d-none"))


@pytest.mark.parametrize("failure", ["server error", "no connection", "refused without a new card"])
def test_a_failed_card_update_shows_the_choice_that_the_import_has(page, failure):
    """The import leaves device 7 out, so its card must not say that it is a host."""
    held = _open_dialog(page, "controller", (7, 8), withheld=(7,))
    choice = page.locator('[name="declared_7"]')

    choice.select_option("host")
    _wait_for_pending(page, held, 1, 1)
    if failure == "server error":
        held[0].fulfill(status=500, body="The update failed")
    elif failure == "refused without a new card":
        held[0].fulfill(content_type="text/html", headers={"HX-Reswap": "none"}, body="")
    else:
        held[0].abort()
    _wait_for_pending(page, held, 1, 0)

    expect(choice).to_have_value("controller")
    expect(page.locator("[data-bulk-confirm-submit]")).to_contain_text("Import 1 device")


def test_a_dialog_after_a_collision_can_import(page):
    """The answer of the import replaces the dialog that sent it."""
    held = _open_dialog(page, "host")
    page.locator("[data-bulk-confirm-submit]").click()
    _wait_for_pending(page, held, 1, 1)
    collision = '<div id="htmx-modal-content" hx-swap-oob="innerHTML">Two rows are one device</div>'
    held[0].fulfill(content_type="text/html", body=collision)
    expect(page.locator("#htmx-modal-content")).to_have_text("Two rows are one device")

    page.evaluate(
        "html => htmxTest.swap('#htmx-modal-content', html, { swapStyle: 'innerHTML' })", _confirmation("host", (7, 8))
    )
    page.locator('[name="declared_7"]').select_option("controller")
    _wait_for_pending(page, held, 2, 1)
    held[1].fulfill(content_type="text/html", body=_confirmation("controller", (7, 8), withheld=(7,)))

    expect(page.locator('[name="select"]')).to_have_count(1)
    expect(page.locator("[data-bulk-confirm-submit]")).to_be_enabled()


def test_a_started_import_cannot_start_again_while_the_next_page_loads(page):
    """The answer sends the browser to the page of the background job."""
    held = _open_dialog(page, "host")
    next_url = f"{UPDATE_URL}/job"
    # The browser keeps the page after an answer without content.
    page.route(next_url, lambda route: route.fulfill(status=204))
    submit = page.locator("[data-bulk-confirm-submit]")

    submit.click()
    _wait_for_pending(page, held, 1, 1)
    held[0].fulfill(content_type="text/html", headers={"HX-Redirect": next_url}, body="")
    _wait_for_pending(page, held, 1, 0)

    expect(submit).to_be_disabled()


def test_the_introduction_agrees_with_the_cards(page):
    """The only refused device becomes a host."""
    held = _open_dialog(page, "controller", withheld=(7,))
    review, empty = page.locator("[data-bulk-confirm-review]"), page.locator("[data-bulk-confirm-empty]")
    hidden = re.compile("d-none")
    expect(review).to_have_class(hidden)

    page.locator('[name="declared_7"]').select_option("host")
    _wait_for_pending(page, held, 1, 1)
    held[0].fulfill(content_type="text/html", body=_confirmation("host"))

    expect(empty).to_have_class(hidden)
    expect(review).not_to_have_class(hidden)
