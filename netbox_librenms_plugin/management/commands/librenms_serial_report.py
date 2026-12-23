"""
List the Devices and Modules whose stored serial changes under the current serial rules.

The plugin stores the trimmed LibreNMS text of a Device and keys it when it compares. Virtual
Chassis members that an older release wrote hold rule output instead. Such a row can stop matching
its LibreNMS serial: a rule that matched only part of the text, a rule that matches its own output,
a doubled vendor mark, or a deleted rule. The report lists each row whose key differs from its
stored text, so an operator can check it. It reads only the stored text, so it does not show a
row whose stored text keys to itself but no longer matches the LibreNMS serial. It changes nothing.

The report keys each row with the full-match rules. In this release the Modules tab still stores
and compares the output of a substitution, so the Module rows audit the full-match behavior, not
the comparison that the Modules tab makes.
"""

import re

from django.core.management.base import BaseCommand

from netbox_librenms_plugin.serial_identity import report_rows

# The control characters, and the line breaks that str.splitlines() breaks a line at.
_CONTROLS = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029]")


def _one_line(text) -> str:
    """Return *text* with each control character as its escape, so one row stays on one line and a terminal shows it."""
    return _CONTROLS.sub(lambda found: repr(found.group())[1:-1], str(text))


class Command(BaseCommand):
    """Report the stored serials that the current serial rules change."""

    help = (
        "List Devices and Modules whose stored serial changes under the full-match serial NormalizationRules. "
        "For Modules, this audits the full-match behavior, not the substitution that the Modules tab uses."
    )

    def handle(self, *args, **options):
        """Print one line per row, then the count."""
        count = 0
        for row, stored, key, reason in report_rows():
            count += 1
            kind = row._meta.model_name
            name = getattr(row, "name", None) or (
                f"{row.device.name} / {row.module_bay.name}" if kind == "module" else ""
            )
            outcome = f"keys to {key!r}" if key else reason
            self.stdout.write(f"{kind} {row.pk} ({_one_line(name)}): stored {stored!r} {_one_line(outcome)}")
        self.stdout.write(f"{count} row(s) reported.")
