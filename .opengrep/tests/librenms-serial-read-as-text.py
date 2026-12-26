from netbox_librenms_plugin.serial_identity import display
from netbox_librenms_plugin.utils import librenms_text
from netbox_librenms_plugin.views.base.modules_view import _clean_librenms_value


def transceiver_serial(txr):
    # ruleid: librenms-serial-read-as-text
    return _clean_librenms_value(txr.get("serial"))


def entity_serial(item):
    # ruleid: librenms-serial-read-as-text
    return librenms_text(item["entPhysicalSerialNum"])


def entity_serial_text(item):
    # ruleid: librenms-serial-read-as-text
    return str(item.get("entPhysicalSerialNum", ""))


def shown_serial(item):
    # ok: librenms-serial-read-as-text
    return display(item.get("entPhysicalSerialNum"))


def entity_model(item):
    # ok: librenms-serial-read-as-text
    return _clean_librenms_value(item.get("entPhysicalModelName"))
