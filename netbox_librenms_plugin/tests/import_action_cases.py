"""The four identity actions of the import, and the dialog that offers them, for the tests of both."""

import json
from dataclasses import dataclass, field
from html import unescape
from html.parser import HTMLParser

from django.urls import reverse

from netbox_librenms_plugin.identity_rule import REFUSALS
from netbox_librenms_plugin.tests.conftest import ip_on, make_device
from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping, stored_mapping_for_test
from netbox_librenms_plugin.tests.view_test_helpers import with_shown

SERVER = "default"
ROW_ID, HOST_ID, DONOR_ID = 6701, 6702, 6703
ADDRESS = "198.51.100.71"
SERIAL = "IDENTITY-ACTION-SERIAL"
HIDDEN = "identity-action-hidden"

LINK, OOB, PROMOTE, MERGE = (
    "device_conflict_action",
    "device_add_as_oob",
    "device_promote_to_host",
    "device_merge_netbox_devices",
)


def serve(server, device_id=ROW_ID, **row):
    """Let the stub answer *device_id* with one row of a host at a free address."""
    row = {"hostname": "row.example.net", "serial": "", "os": "ios", "hardware": "Test chassis", "version": "", **row}
    row.setdefault("sysName", row["hostname"])
    server.register_device_row(device_id, device_id, **{"ip": ADDRESS, **row})
    server.vc_inventory_callable(device_id, [], {})
    return {"device_id": device_id, "ip": ADDRESS, **row}


def respond(client, view_name, **data):
    """Post one import action of the row, with the digest of a dialog that was opened now, and return its response."""
    response = client.post(
        reverse(f"plugins:netbox_librenms_plugin:{view_name}", args=[ROW_ID]),
        with_shown(client, ROW_ID, {"server_key": SERVER, **data}),
        headers={"HX-Request": "true"},
    )
    assert response.status_code == 200
    return response


def post(client, view_name, **data):
    """Post one import action of the row, and return its text."""
    return unescape(respond(client, view_name, **data).content.decode())


def stored(obj):
    return stored_mapping_for_test(type(obj).objects.get(pk=obj.pk))


class LinkCase:
    """An unlinked Device that has the name of the row."""

    view, role = LINK, "host"

    def __init__(self, server):
        self.target = make_device("link.example.net")
        self.row = {"hostname": self.target.name}
        self.data = {"action": "link", "existing_device_id": str(self.target.pk)}
        self.objects = [self.target]
        self.linked = {SERVER: ROW_ID}
        self.moved = {}


class AttachCase:
    """A linked Device that has the serial of the controller row."""

    view, role = OOB, "controller"

    def __init__(self, server):
        self.target = seed_mapping(make_device("attach-host", serial=SERIAL), SERVER, own=HOST_ID)
        self.row = {"hostname": "attach-bmc.example.net", "serial": SERIAL, "os": "idrac"}
        self.data = {"existing_device_id": str(self.target.pk)}
        self.objects = [self.target]
        self.linked = {SERVER: {"id": HOST_ID, "oob": {"id": ROW_ID, "type": "idrac"}}}
        self.moved = {}


class PromoteCase:
    """A Device linked to its controller, which has the serial of the host row."""

    view, role = PROMOTE, "host"

    def __init__(self, server):
        self.target = seed_mapping(make_device("promote-idrac", serial=SERIAL), SERVER, own=HOST_ID)
        self.row = {"hostname": "promote.example.net", "serial": SERIAL}
        self.data = {"existing_device_id": str(self.target.pk)}
        self.objects = [self.target]
        self.linked = {SERVER: {"id": ROW_ID, "oob": {"id": HOST_ID, "type": "idrac"}}}
        self.moved = {HOST_ID: {"hostname": self.target.name, "os": "idrac", "ip": "198.51.100.72"}}
        for device_id, row in self.moved.items():
            serve(server, device_id, **row)


class MergeCase:
    """A Device with the name of the row, and a donor with its serial."""

    view, role = MERGE, None

    def __init__(self, server):
        self.target = seed_mapping(make_device("merge.example.net"), SERVER, own=HOST_ID)
        self.donor = seed_mapping(make_device("merge-donor", serial=SERIAL), SERVER, own=DONOR_ID)
        self.row = {"hostname": self.target.name, "serial": SERIAL}
        self.data = {"winner_pk": str(self.target.pk)}
        self.objects = [self.target, self.donor]
        self.linked = {SERVER: {"id": HOST_ID, "oob": {"id": DONOR_ID, "type": "oob"}}}
        self.moved = {DONOR_ID: {"hostname": self.donor.name, "ip": "198.51.100.73"}}
        for device_id, row in self.moved.items():
            serve(server, device_id, **row)


CASES = [LinkCase, AttachCase, PromoteCase, MergeCase]


def refused(client, case, reason, **data):
    """Post the action of *case*, require the fixed text of *reason*, and require that no mapping changed."""
    before = [stored(obj) for obj in case.objects]
    text = post(client, case.view, **{**case.data, **data})
    assert REFUSALS[reason] in text
    assert [stored(obj) for obj in case.objects] == before
    return text


def hold_oob_ip(address=ADDRESS, name=HIDDEN):
    """Give the address of a row to the OOB port of a Device that no action names."""
    holder = make_device(name)
    holder.oob_ip = ip_on(holder, f"{address}/32", "mgmt0")
    holder.save()
    return holder


@dataclass
class Form:
    """One form of the dialog: what its button submits, with the values that the dialog adds to each request."""

    url: str
    fields: dict = field(default_factory=dict)
    options: dict = field(default_factory=dict)
    enabled: bool = True

    def submit(self, name, value):
        """Add one submitted field; a request refuses a field of the import row that it gets twice."""
        assert name not in self.fields, f"{self.url} submits {name} twice"
        self.fields[name] = value


@dataclass
class Dialog:
    """What a user can read and submit in the validation dialog."""

    html: str
    forms: list[Form] = field(default_factory=list)
    refusals: list[tuple[str | None, str]] = field(default_factory=list)
    declared: str | None = None
    declared_url: str | None = None
    promote_refusals: dict = field(default_factory=dict)
    # The answer that each request of the dialog takes from the control at the time of the request.
    answer: dict = field(default_factory=dict)

    def form(self, view_name, **fields) -> Form | None:
        """Return the form that posts to *view_name* with *fields*, or None."""
        url = reverse(f"plugins:netbox_librenms_plugin:{view_name}", args=[ROW_ID])
        found = [form for form in self.forms if form.url == url and fields.items() <= form.fields.items()]
        assert len(found) < 2
        return found[0] if found else None

    @property
    def reasons(self) -> set:
        """Return the reasons of the identity rule that the dialog shows."""
        return {reason for reason, _text in self.refusals if reason}


class _DialogParser(HTMLParser):
    _VOID = frozenset({"input", "br", "hr", "img", "meta", "link"})

    def __init__(self, html, url_attribute):
        super().__init__()
        self._url_attribute = url_attribute
        self.dialog = Dialog(html)
        self._open = []
        self._form = self._select = self._text = None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag not in self._VOID:
            self._open.append((tag, attrs))
        if tag == "form":
            self._form = Form(attrs.get("hx-post"), {})
            for _tag, opened in self._open:
                for name, value in json.loads(opened.get("hx-vals") or "{}").items():
                    self._form.submit(name, value)
                if opened.get("hx-include") == f"#dialog-declared-{ROW_ID}":
                    self.dialog.answer = {f"declared_{ROW_ID}": self.dialog.declared}
                    self._form.submit(f"declared_{ROW_ID}", self.dialog.declared)
            self.dialog.forms.append(self._form)
        elif tag == "input" and self._form is not None and "disabled" not in attrs:
            self._read_input(attrs)
        elif tag == "button" and self._form is not None and attrs.get("type") == "submit":
            self._form.enabled = "disabled" not in attrs
        elif tag == "select":
            self._select = attrs
            if attrs.get("name") == f"declared_{ROW_ID}":
                self.dialog.declared_url = attrs[self._url_attribute]
        elif tag == "option" and self._select is not None and "selected" in attrs:
            if self._form is not None:
                self._form.submit(self._select["name"], attrs["value"])
            elif self._select.get("name") == f"declared_{ROW_ID}":
                self.dialog.declared = attrs["value"]
        if "data-offer-refusal" in attrs:
            self._text = [attrs.get("data-identity-refusal"), attrs.get("title") or ""]
            self._refusal_depth = len(self._open)
        if tag == "script" and attrs.get("id") == f"promote-refusals-{ROW_ID}":
            self._text = "promote"

    def _read_input(self, attrs):
        name, kind = attrs.get("name"), attrs.get("type")
        if kind == "hidden":
            self._form.submit(name, attrs.get("value", ""))
        elif kind == "radio":
            self._form.options.setdefault(name, []).append(attrs.get("data-override-value", attrs.get("value")))
            if "checked" in attrs:
                self._form.submit(name, attrs["value"])
        elif kind == "checkbox":
            self._form.options[name] = [attrs.get("value", "on")]
        elif name:
            self._form.submit(name, attrs.get("value", ""))

    def handle_data(self, data):
        if self._text == "promote":
            self.dialog.promote_refusals = json.loads(data)
            self._text = None
        elif self._text is not None:
            self._text[1] += data

    def handle_endtag(self, tag):
        if tag in self._VOID:
            return
        if tag == "form":
            self._form = None
        elif tag == "select":
            self._select = None
        if isinstance(self._text, list) and len(self._open) == self._refusal_depth:
            reason, text = self._text
            self.dialog.refusals.append((reason, " ".join(text.split())))
            self._text = None
        assert self._open.pop()[0] == tag


def read_dialog(html, url_attribute="hx-get") -> Dialog:
    """Return the forms and the refusals of the rendered dialog *html*, or of an import row."""
    return _DialogParser(html, url_attribute).dialog


def open_dialog(client, **params) -> Dialog:
    """Open the validation dialog of the row, as the button in the import row does."""
    response = client.get(
        reverse("plugins:netbox_librenms_plugin:device_validation_details", args=[ROW_ID]),
        {"server_key": SERVER, **params},
        headers={"HX-Request": "true"},
    )
    assert response.status_code == 200
    return read_dialog(response.content.decode())
