from django.views import View

from netbox_librenms_plugin.identity_rule import Discovery, checked_host_row


def discover_host(api, obj, checked):
    # ok: librenms-id-through-identity-rule
    return api._store_librenms_id(obj, checked)


def resolve_from_hostname(api, obj, checked):
    # ruleid: librenms-id-through-identity-rule
    api._store_librenms_id(obj, checked)


def job_reader(api, device):
    # ruleid: librenms-id-through-identity-rule
    return api.get_librenms_id(device, store=True)


def function_writer(view, device):
    # ruleid: librenms-id-through-identity-rule
    return view.resolve_librenms_id(device)


class LibreNMSAPIMixin:
    def resolve_librenms_id(self, obj, store):
        # ok: librenms-id-through-identity-rule
        return self.librenms_api.get_librenms_id(obj, store=store)

    def snapshot_subject_refusal(self, obj):
        # ok: librenms-id-through-identity-rule
        return self.resolve_librenms_id(obj)[1]


class BaseInterfaceTableView(View):
    def post(self, request, device):
        # ok: librenms-id-through-identity-rule
        return self.resolve_librenms_id(device)


class UpdateDeviceNameView(View):
    def post(self, request, device):
        # ruleid: librenms-id-through-identity-rule
        librenms_id, _error = self.resolve_librenms_id(device)
        return librenms_id


class CheckedWriterView(View):
    def post(self, request, device):
        # ok: librenms-id-through-identity-rule
        return checked_host_row(self.librenms_api, device, live=True, discovery=Discovery.STORE)
