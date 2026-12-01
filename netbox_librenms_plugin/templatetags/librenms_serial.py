"""Template filters for the serial and name text that LibreNMS reports."""

from django import template

from netbox_librenms_plugin.serial_identity import page_text
from netbox_librenms_plugin.utils import librenms_name_text

register = template.Library()
register.filter("page_text", page_text)
register.filter("name_text", librenms_name_text)
