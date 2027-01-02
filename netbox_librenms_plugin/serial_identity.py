"""
Hardware serial identity: the one owner of how the plugin reads, compares, finds, groups and stores a serial.

A serial identifies hardware only through its key. The key of a value under a context is the
trimmed value after the serial-scope NormalizationRule chain of that context: the rules of the
context's manufacturer, then the global rules, each ordered by priority and pk. A serial rule
extracts: when its pattern fullmatches the current value, the value becomes the one capture group
that the rule names. So a key is always a contiguous substring of the trimmed value.

A key is Absent when the value is a LibreNMS placeholder (before or after the rules), when a rule
extracts a group that did not take part in the match or is empty, or when the key has no run of
three ASCII letters or digits. An Absent key never identifies hardware.

Contexts: a Device in a Virtual Chassis uses the manufacturer of the chassis master's DeviceType
(its own one without a master); a Module uses the manufacturer of the Device that holds it. Before
the DeviceType of an import is known, the candidates are the global context and each manufacturer
that has serial rules.

A lookup keys each incoming value under every candidate context and reads the candidate rows in one
indexed query: the trimmed stored value equals an incoming value or a key, or contains a key. Each
candidate row is then confirmed under its own context. The count of confirmed rows is read before
any permission filter, so a row that the user cannot see still makes a match Ambiguous.

A writer takes ``assignment_lock`` for the serials of its whole write set before row locks,
then resolves again and writes ``stored_form``. Participating Module writers use
``module_writes`` to lock their complete Device scope before Module, bay and component rows.
"""

import enum
import hashlib
import json
import re
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from typing import NamedTuple

from django.core.exceptions import ValidationError
from django.db.models import BooleanField, CharField, F, Func
from django.utils.functional import cached_property

from netbox_librenms_plugin.constants import is_librenms_placeholder

# The characters that migrations 0018 and 0030 trim in their index expressions. Python's
# str.strip() removes more, so a key (a substring of the Python-trimmed value) is always a
# substring of the database-trimmed value too.
TRIM_CHARACTERS = " \t\n\r\v\f"
_TRIM_LITERAL = "'" + TRIM_CHARACTERS.replace("'", "''") + "'"
# A key without three consecutive ASCII letters or digits gives a LIKE pattern without a trigram.
_IDENTITY_RUN = re.compile(r"[A-Za-z0-9]{3}")
# PostgreSQL text holds neither a NUL byte nor a lone surrogate, in a column or in a query parameter.
_UNSTORABLE = re.compile("[\x00\ud800-\udfff]")
_SURROGATE = re.compile("[\ud800-\udfff]")
_LOCK_PREFIX = "netbox-librenms-plugin:serial-identity"
# Stop reading candidate rows when every incoming value has this many confirmed matches.
_AMBIGUOUS_AT = 2


class Comparison(enum.Enum):
    """The outcome of comparing two serial values under one context."""

    SAME = "same"
    DIFFERENT = "different"
    ABSENT = "absent"
    UNAVAILABLE = "unavailable"


class ResolutionKind(enum.Enum):
    """The outcome of a serial lookup."""

    ABSENT = "absent"
    NO_MATCH = "no_match"
    UNIQUE = "unique"
    AMBIGUOUS = "ambiguous"
    UNAVAILABLE = "unavailable"


UNAVAILABLE_MASTER_LINK = (
    "A virtual chassis names a master that is not one of its members, so its member serials cannot be compared."
)

# The outcomes that refuse a write: another row holds the identity, or the plugin cannot tell.
REFUSING = frozenset({ResolutionKind.UNIQUE, ResolutionKind.AMBIGUOUS, ResolutionKind.UNAVAILABLE})
# The reason of a device write refusal when only an uncertain row holds the written identity.
UNCERTAIN_HOLDER = "A NetBox device stores a serial that can be the same hardware. Check the serials manually."


@dataclass(frozen=True)
class Resolution:
    """
    The rows that hold one incoming serial.

    ``matches`` holds the confirmed rows of a Unique or an Ambiguous outcome. They come from an
    unrestricted read, so a caller names one only after its own permission check. ``object`` is
    the row of a Unique outcome and None for every other outcome. ``complete`` is False when the
    read stopped before it saw every match. ``uncertain`` holds the rows of a write lookup that
    can be the same hardware but are not confirmed: a legacy row that stores the writer's key of
    the value under a rule that changes its own output, and a matched row that only the writer's
    key of its own text joins to the value.
    """

    kind: ResolutionKind
    matches: tuple = ()
    reason: str = ""
    complete: bool = True
    uncertain: tuple = ()

    @property
    def object(self):
        """Return the one matching row of a Unique outcome, else None."""
        return self.matches[0] if self.kind is ResolutionKind.UNIQUE else None

    def excluding(self, pks) -> "Resolution":
        """
        Return this outcome without the rows whose pk is in *pks*.

        Raises:
            RuntimeError: The read stopped early and too few rows remain to count; the lookup needs more ``spare``.

        """
        excluded = set(pks)
        uncertain = tuple(row for row in self.uncertain if row.pk not in excluded)
        if self.kind not in (ResolutionKind.UNIQUE, ResolutionKind.AMBIGUOUS):
            return replace(self, uncertain=uncertain)
        remaining = tuple(row for row in self.matches if row.pk not in excluded)
        if not self.complete and len(remaining) < _AMBIGUOUS_AT:
            raise RuntimeError("The serial lookup stopped before the excluded rows; give it more spare reads.")
        return _counted(remaining, complete=self.complete, uncertain=uncertain)


def write_refusal(resolution: Resolution) -> Resolution | None:
    """
    Return the Resolution that refuses a device write, or None when the write may go on.

    A refusing outcome refuses as it is. A No match with uncertain rows becomes Unavailable: the
    lookup can neither confirm nor exclude that such a row is the same hardware.
    """
    if resolution.kind in REFUSING:
        return resolution
    if resolution.uncertain:
        return Resolution(ResolutionKind.UNAVAILABLE, reason=UNCERTAIN_HOLDER, uncertain=resolution.uncertain)
    return None


def _counted(matches: tuple, *, complete: bool = True, uncertain: tuple = ()) -> Resolution:
    if not matches:
        return Resolution(ResolutionKind.NO_MATCH, uncertain=uncertain)
    if len(matches) == 1:
        return Resolution(ResolutionKind.UNIQUE, matches, uncertain=uncertain)
    return Resolution(ResolutionKind.AMBIGUOUS, matches, complete=complete, uncertain=uncertain)


_ABSENT = Resolution(ResolutionKind.ABSENT)


def is_serial_value(value) -> bool:
    """Return whether a LibreNMS serial field has a serial's shape: absent, text, or a JSON number."""
    return value is None or (isinstance(value, (str, int, float)) and not isinstance(value, bool))


def _text(value) -> str:
    """Return a LibreNMS or NetBox value as trimmed text; LibreNMS sends an all-digit serial as a JSON number."""
    # A JSON bool, list or object is no serial, so its text has no identity.
    return str(value).strip() if value is not None and is_serial_value(value) else ""


MALFORMED_SERIAL = "LibreNMS reports a serial that is not text or a number."


def _stored_text(value) -> str:
    """Return the persisted text of a NetBox serial field, untrimmed."""
    return "" if value is None else str(value)


def _rules_digest(rules) -> str:
    rows = [[rule.pk, rule.manufacturer_id, rule.match_pattern, rule.replacement, rule.priority] for rule in rules]
    return hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode()).hexdigest()


class SerialContext:
    """One serial rule chain: the rules of one manufacturer, then the global rules. Callers never read its keys."""

    def __init__(self, manufacturer_id, rules: tuple, *, unavailable: str = ""):
        self.manufacturer_id = manufacturer_id
        self._rules = rules
        self.unavailable = unavailable
        self._keys: dict = {}

    def __repr__(self):
        state = f" unavailable={self.unavailable!r}" if self.unavailable else ""
        return f"<SerialContext manufacturer={self.manufacturer_id}{state}>"

    @property
    def rules_digest(self) -> str:
        """Return a hash of the rule rows of this chain; a rule edit changes it."""
        return _rules_digest(self._rules)

    @property
    def fingerprint(self) -> str:
        """Return a hash of what this context decides with: its chain, its rules and an Unavailable reason."""
        parts = [self.manufacturer_id, self.unavailable, self.rules_digest]
        return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()

    def _key(self, value) -> str:
        text = _text(value)
        if text in self._keys:
            return self._keys[text]
        key = self._extract(text)
        self._keys[text] = key
        return key

    def _extract(self, text: str) -> str:
        # No stored serial holds such a character, and PostgreSQL refuses one in a query parameter.
        if is_librenms_placeholder(text) or _UNSTORABLE.search(text):
            return ""
        for rule in self._rules:
            # The rule's pattern and group reference raise RuleConfigurationError when they do not work.
            match = rule.compiled_match_pattern.fullmatch(text)
            if match is None:
                continue
            text = match.group(rule.serial_group)
            if not text:
                return ""
        text = text.strip()
        if is_librenms_placeholder(text) or not _IDENTITY_RUN.search(text):
            return ""
        return text


class SerialRules:
    """
    The serial-scope NormalizationRules of one request or batch, read once.

    A context checks its rules when it is first used. A rule whose pattern does not compile, or
    whose replacement is not one group reference that the pattern defines, raises
    RuleConfigurationError, so every decision that uses its chain fails closed.
    """

    def __init__(self, rules: Iterable | None = ()):
        self._rows = None if rules is None else list(rules)
        self._chains = None
        self._contexts: dict = {}

    @classmethod
    def load(cls) -> "SerialRules":
        """Return the serial-scope NormalizationRules, read in one query when a decision first needs them."""
        return cls(None)

    def _chains_by_manufacturer(self) -> dict:
        if self._chains is None:
            if self._rows is None:
                from netbox_librenms_plugin.models import NormalizationRule

                self._rows = list(NormalizationRule.objects.filter(scope=NormalizationRule.SCOPE_SERIAL))
            chains: dict = {}
            for rule in sorted(self._rows, key=lambda rule: (rule.priority, rule.pk)):
                chains.setdefault(rule.manufacturer_id, []).append(rule)
            self._chains = chains
        return self._chains

    @cached_property
    def digest(self) -> str:
        """Return a hash of every serial rule row; a rule edit changes it, so a cached derived result keys on it."""
        return _rules_digest(rule for chain in self._chains_by_manufacturer().values() for rule in chain)

    def context(self, manufacturer_id) -> SerialContext:
        """Return the chain of *manufacturer_id*; a manufacturer without serial rules uses the global chain."""
        chains = self._chains_by_manufacturer()
        context_id = manufacturer_id if manufacturer_id is not None and manufacturer_id in chains else None
        if context_id not in self._contexts:
            rules = (*(chains.get(context_id, ()) if context_id is not None else ()), *chains.get(None, ()))
            for rule in rules:
                _ = rule.compiled_match_pattern, rule.serial_group
            self._contexts[context_id] = SerialContext(context_id, rules)
        return self._contexts[context_id]

    def candidates(self) -> tuple:
        """Return the global context and the context of each manufacturer that has serial rules."""
        return tuple(self.iter_candidates())

    def iter_candidates(self) -> Iterable[SerialContext]:
        """Read each candidate context when the caller needs it."""
        yield self.context(None)
        scoped = sorted(
            manufacturer_id for manufacturer_id in self._chains_by_manufacturer() if manufacturer_id is not None
        )
        for manufacturer_id in scoped:
            yield self.context(manufacturer_id)

    def for_device_type(self, device_type) -> SerialContext:
        """Return the context that a Device of *device_type* uses as a chassis master; None gives the global context."""
        return self.context(getattr(device_type, "manufacturer_id", None))

    def for_module_target(self, device) -> SerialContext:
        """Return the context of a Module that *device* holds: the manufacturer of the device's own type."""
        return self.context(device.device_type.manufacturer_id)

    def for_device(self, device) -> SerialContext:
        """
        Return the context of *device*: its Virtual Chassis master's manufacturer, else its own.

        A master link that names a device outside the chassis gives an Unavailable context.
        """
        chassis_id = device.virtual_chassis_id
        if chassis_id is None:
            return self.for_module_target(device)
        chassis = device.virtual_chassis
        if chassis.master_id is None:
            return self.for_module_target(device)
        master = device if chassis.master_id == device.pk else chassis.master
        if master.virtual_chassis_id != chassis_id:
            # No identity in the text: it can reach a viewer who may not see the chassis.
            return SerialContext(None, (), unavailable=UNAVAILABLE_MASTER_LINK)
        return self.context(master.device_type.manufacturer_id)


def plain_context() -> SerialContext:
    """Return a context without rules, for stored recordings: only trimming, placeholders and admission apply."""
    return SerialContext(None, ())


def compare(stored, incoming, context: SerialContext) -> Comparison:
    """Compare two serial values under *context*; Absent when either value has no identity."""
    if context.unavailable:
        return Comparison.UNAVAILABLE
    stored_key = context._key(stored)
    incoming_key = context._key(incoming)
    if not (stored_key and incoming_key):
        return Comparison.ABSENT
    return Comparison.SAME if stored_key == incoming_key else Comparison.DIFFERENT


def is_identity(value, context: SerialContext) -> bool:
    """Return whether *value* identifies hardware under *context*."""
    return not context.unavailable and bool(context._key(value))


def follows_plan(device, value: str | None, planned: str | None) -> bool:
    """
    Return whether a write that stores the text *value* on *device* does what its offer *planned*; None stores nothing.

    A planned text that the Device has by now needs no write.
    """
    return value == planned or (value is None and device.serial == planned)


def module_move_identity(incoming, stored, destination: SerialContext) -> Comparison:
    """Return how the destination rules compare the stored serial of a moved module with the *incoming* serial."""
    return compare(stored, incoming, destination)


def stored_form_differs(stored, incoming, context: SerialContext) -> bool:
    """Return whether *stored* names the hardware of *incoming* but is not the form a writer stores for it."""
    # The exact stored text: padding around a matching serial is another form too.
    return compare(stored, incoming, context) is Comparison.SAME and _stored_text(stored) != display(incoming)


def keeps_stored_serial(stored, incoming, model) -> bool:
    """Return whether a serial writer leaves *stored* as it is for *incoming*: it stores that text already."""
    try:
        return _stored_text(stored) == stored_form(incoming, model)
    except ValidationError:
        return False


def direct_serial_sync_refusal(device) -> str:
    """Return why a device-level serial cannot be synced directly, or an empty string."""
    if device.virtual_chassis_id is not None:
        return "The LibreNMS device serial cannot identify this virtual chassis member."
    return ""


# NetBox stores a serial in a PostgreSQL text column, which refuses a NUL byte.
SERIAL_UNSTORABLE_REFUSAL = "The LibreNMS serial holds a NUL byte or a lone surrogate, which NetBox cannot store."


def lookup_refusal(value) -> str:
    """Return why no serial lookup can read the LibreNMS *value*, or "": it is not text or a number, or not storable."""
    if not is_serial_value(value):
        return MALFORMED_SERIAL
    if _UNSTORABLE.search(display(value)):
        return SERIAL_UNSTORABLE_REFUSAL
    return ""


def stored_form_refusal(value, model) -> str:
    """Return why a serial writer refuses to store the LibreNMS *value* in ``model.serial``, or "" when it can."""
    if refusal := lookup_refusal(value):
        return refusal
    text = display(value)
    max_length = model._meta.get_field("serial").max_length
    if max_length is not None and len(text) > max_length:
        return f"The LibreNMS serial has {len(text)} characters; the field holds at most {max_length}."
    return ""


def assignment_fit_refusal(value, model, context: SerialContext) -> str:
    """Return why ``device_assignment`` or ``module_assignment`` refuses to store *value*, or "" when it can."""
    # The assignment writers store only a serial with an identity; without one they write nothing.
    return stored_form_refusal(value, model) if is_identity(value, context) else ""


def display(value) -> str:
    """Return the source text of a serial for a page: trimmed, and "" for a placeholder."""
    text = _text(value)
    return "" if is_librenms_placeholder(text) else text


def _has_identity_run(value) -> bool:
    """Return whether *value* is storable and has a run of three ASCII letters or digits; else no chain gives it a key."""
    text = display(value)
    return bool(_IDENTITY_RUN.search(text)) and not _UNSTORABLE.search(text)


def message_text(value) -> str:
    r"""Return the source text of a serial for a message; a NUL byte and a lone surrogate show as escapes, which JSON data can hold."""
    return display(value).replace("\x00", "\\x00").encode("utf-8", "backslashreplace").decode("utf-8")


def page_text(value) -> str:
    """Return ``display(value)`` with each unpaired surrogate replaced by U+FFFD: a UTF-8 page cannot encode one."""
    return _SURROGATE.sub("\ufffd", display(value))


def stored_form(value, model) -> str:
    """
    Return the text that a plugin writer stores in ``model.serial`` for the LibreNMS *value*.

    Raises:
        ValidationError: ``stored_form_refusal`` gives a reason.

    """
    if refusal := stored_form_refusal(value, model):
        raise ValidationError({"serial": refusal})
    return display(value)


def naming_token(value, context: SerialContext) -> str:
    """Return the text that a ``{serial}`` name placeholder shows for *value*, or "" without an identity."""
    return "" if context.unavailable else context._key(value)


def anonymize_input(value, context: SerialContext) -> str:
    """Return the text that the anonymizer hashes for *value*, or "" when *value* has no identity."""
    return "" if context.unavailable else context._key(value)


def fingerprint(values: Iterable, context: SerialContext) -> str:
    """Return an opaque fingerprint of the identities in *values*, or "" when none has one."""
    keys = sorted({key for value in values if (key := naming_token(value, context))})
    return hashlib.sha256(json.dumps(keys).encode()).hexdigest() if keys else ""


def freshness_token(stored, context: SerialContext) -> int:
    """Return a positive int that a module grant signs: the stored text, its context and that context's rules."""
    payload = json.dumps([_text(stored), context.manufacturer_id, context.rules_digest], separators=(",", ":"))
    return int.from_bytes(hashlib.sha256(payload.encode()).digest()[:7], "big") + 1


@dataclass
class SerialGroups:
    """Observations grouped by identity under one context; a group of two or more is kept, never collapsed."""

    context: SerialContext
    _groups: dict = field(default_factory=dict)
    absent: list = field(default_factory=list)

    def add(self, value, item) -> None:
        """Add *item*, observed with serial *value*."""
        key = "" if self.context.unavailable else self.context._key(value)
        if key:
            self._groups.setdefault(key, []).append(item)
        else:
            self.absent.append(item)

    def find(self, value) -> tuple:
        """Return the items whose serial names the hardware of *value*; () without an identity."""
        key = "" if self.context.unavailable else self.context._key(value)
        return tuple(self._groups.get(key, ())) if key else ()

    def contains(self, value) -> bool:
        """Return whether the group has an item with the identity of *value*."""
        return not self.context.unavailable and self.context._key(value) in self._groups

    def __iter__(self):
        return (tuple(items) for items in self._groups.values())

    def __len__(self):
        return len(self._groups)


def group(observations: Iterable, context: SerialContext, *, serial: Callable = lambda item: item) -> SerialGroups:
    """Group *observations* by the identity of ``serial(observation)`` under *context*."""
    groups = SerialGroups(context)
    for observation in observations:
        groups.add(serial(observation), observation)
    return groups


class MemberSerials:
    """The Device serials of chassis members, each grouped under the context of its own Device serial."""

    def __init__(self, members: Iterable, member_context: Callable):
        by_context = {}
        for member in members:
            context = member_context(member)
            by_context.setdefault(context.fingerprint, (context, []))[1].append(member)
        self._groups = tuple(
            group(found, context, serial=lambda member: member.serial) for context, found in by_context.values()
        )

    def find(self, value) -> list:
        """Return the members whose serial names the hardware of *value* under their own context."""
        return [member for groups in self._groups for member in groups.find(value)]

    def admits(self, value) -> bool:
        """Return whether *value* has an identity under the context of at least one member."""
        return any(is_identity(value, groups.context) for groups in self._groups)

    def contexts(self) -> tuple:
        """Return the distinct serial contexts of the members, one per context."""
        return tuple(groups.context for groups in self._groups)


def trimmed_serial(field_name: str = "serial") -> Func:
    """Return the trimmed serial expression that the trigram and exact indexes of migrations 0018 and 0030 store."""
    # The trim set is a literal, never a bound parameter, so the expression is the indexed one in every binding mode.
    return Func(F(field_name), template=f"BTRIM(%(expressions)s, {_TRIM_LITERAL})", output_field=CharField())


class _SerialCandidates(Func):
    """The one candidate predicate: the trimmed serial equals a value or a key, or contains a key."""

    output_field = BooleanField()

    def __init__(self, exact, patterns):
        super().__init__(trimmed_serial())
        self.exact = list(exact)
        self.patterns = list(patterns)

    def as_sql(self, compiler, connection, **extra_context):
        sql, params = compiler.compile(self.source_expressions[0])
        return f"({sql} = ANY(%s) OR {sql} LIKE ANY(%s))", (*params, self.exact, *params, self.patterns)


def contains_pattern(key: str) -> str:
    """Return the LIKE pattern that finds a trimmed serial containing *key*, with the LIKE wildcards escaped."""
    escaped = key.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _probe_keys(values, rules: SerialRules) -> dict:
    """Return ``{value: keys}``: the keys of each value under every candidate context."""
    # A key is a part of the value with a three-character run, so a value without one reads no rule.
    contexts = rules.candidates() if any(_has_identity_run(value) for value in values) else ()
    return {value: {key for context in contexts if (key := context._key(value))} for value in values}


def _matches_serial(stored, incoming, context, writer):
    if compare(stored, incoming, context) is Comparison.SAME:
        return True
    own_key = writer._key(incoming) if writer is not None else ""
    # Both directions: the row's own key, or the key that the writer's context gives the row's text.
    return bool(own_key) and own_key in (context._key(stored), writer._key(stored))


def _writer_only_match(stored, incoming, context, writer) -> bool:
    """Return whether only the writer's key of the row's text joins *stored* to *incoming*: a conflict, not a holder."""
    return compare(stored, incoming, context) is not Comparison.SAME and writer._key(incoming) != context._key(stored)


def _values_by_key(values, probes) -> dict:
    """Return ``{key: values}`` over the probe keys; a value's key under a row's own context is one of them."""
    by_key: dict = {}
    for value in values:
        for key in probes[value]:
            by_key.setdefault(key, []).append(value)
    return by_key


def _writer_keys(values, probes, writer) -> dict:
    """Return ``{key: values}`` over the keys that *writer* gives the values; add each key to its value's probes."""
    by_own_key: dict = {}
    if writer is None:
        return by_own_key
    for value in values:
        if key := writer._key(value):
            probes[value].add(key)
            by_own_key.setdefault(key, []).append(value)
    return by_own_key


def _row_candidates(stored, context, by_key, by_own_key, writer) -> tuple:
    """Return the values that a row with *stored* text under *context* can match, each one once."""
    candidates = by_key.get(context._key(stored), [])
    if writer is not None:
        candidates = [*candidates, *by_own_key.get(writer._key(stored), ())]
    return tuple(dict.fromkeys(candidates))


def _uncertain_candidates(stored, context, writer, by_own_key, unsettled):
    """Either row can store the other row's key when a rule changes its own output."""
    possible = by_own_key.get(stored, ())
    if writer is not None and (key := context._key(stored)) in unsettled and key not in possible:
        return (*possible, key)
    return possible


def _settle(value, count, full, probes, by_key, by_own_key, unsettled):
    """Remove a settled value from each candidate lookup so later rows skip it."""
    if count != full:
        return
    unsettled.remove(value)
    for bucket in (by_key, by_own_key):
        for key in probes[value]:
            if value in (values := bucket.get(key, ())):
                values.remove(value)


def _mark_unavailable(unavailable, values, probes, stored, reason):
    for value in values:
        if stored == value or any(key in stored for key in probes[value]):
            unavailable.setdefault(value, reason)


def _resolve(
    queryset,
    values,
    *,
    rules,
    row_context,
    lock,
    spare=0,
    writer=None,
    stop_at_ambiguity=False,
):
    """
    Read the candidate rows of *values* once and confirm each row under its own context.

    *writer* is the target's context of a write. A row also matches when its own key, or the key
    that *writer* gives its text, equals the key that *writer* gives a value: after the write, the
    two rows would have one identity, or a lookup of the row's text would find the target.
    """
    values = list(dict.fromkeys(_text(value) for value in values))
    probes = _probe_keys(values, rules)
    by_own_key = _writer_keys(values, probes, writer)
    results = {value: _ABSENT for value, keys in probes.items() if not keys}
    open_values = [value for value in values if probes[value]]
    if not open_values:
        return results
    exact = sorted(set(open_values) | {key for value in open_values for key in probes[value]})
    patterns = sorted({contains_pattern(key) for value in open_values for key in probes[value]})
    queryset = queryset.filter(_SerialCandidates(exact, patterns)).order_by("pk")
    matches = {value: [] for value in open_values}
    # The pks of matches[value]: a list scan for each row would make many duplicate holders quadratic.
    matched_pks = {value: set() for value in open_values}
    uncertain = {value: [] for value in open_values}
    by_key = _values_by_key(open_values, probes)
    full = _AMBIGUOUS_AT + spare
    unsettled = set(open_values)
    unavailable = {}
    complete = True
    # One client-side read: a server-side cursor plans for its first rows and can leave the trigram index.
    for row in queryset:
        context = row_context(row)
        stored = _text(row.serial)
        candidates = _row_candidates(stored, context, by_key, by_own_key, writer) if complete else ()
        if lock and any(_matches_serial(stored, value, context, writer) for value in candidates):
            # A substring candidate can name unrelated hardware. Lock only confirmed matches,
            # then read their identity again after the lock to exclude a concurrent change.
            # A locking read with joins drops the row when a joined key changed during the wait, so lock it alone.
            type(row)._base_manager.select_for_update().filter(pk=row.pk).values_list("pk").first()
            row = queryset.filter(pk=row.pk).first()
            if row is None:
                continue
            context = row_context(row)
            stored = _text(row.serial)
            candidates = _row_candidates(stored, context, by_key, by_own_key, writer)
        if context.unavailable:
            _mark_unavailable(unavailable, open_values, probes, stored, context.unavailable)
        elif complete:
            for value in candidates:
                if _matches_serial(stored, value, context, writer):
                    matches[value].append(row)
                    matched_pks[value].add(row.pk)
                    _settle(value, len(matches[value]), full, probes, by_key, by_own_key, unsettled)
                    if writer is not None and _writer_only_match(stored, value, context, writer):
                        uncertain[value].append(row)
            for value in _uncertain_candidates(stored, context, writer, by_own_key, unsettled):
                if row.pk not in matched_pks[value]:
                    uncertain[value].append(row)
            complete = bool(unsettled)
            # Device contexts can be unavailable even after the match count is settled.
            if stop_at_ambiguity and not complete:
                break
    for value in open_values:
        if value in unavailable:
            results[value] = Resolution(ResolutionKind.UNAVAILABLE, reason=unavailable[value])
        else:
            capped = len(matches[value]) == full
            results[value] = _counted(tuple(matches[value]), complete=not capped, uncertain=tuple(uncertain[value]))
    return results


def _row_context(rules: SerialRules, master, context: SerialContext | None = None):
    """
    Return the context reader of a Device lookup.

    It reads the members of the chassis master *master* under *context*; None takes the type that the object holds.
    """
    if master is None or master.virtual_chassis_id is None:
        return rules.for_device

    def row_context(row):
        if row.virtual_chassis_id == master.virtual_chassis_id and row.virtual_chassis.master_id == master.pk:
            return rules.for_device(master) if context is None else context
        return rules.for_device(row)

    return row_context


def resolve_devices(
    serials: Iterable, *, rules: SerialRules | None = None, exclude_pks=(), lock=False, master=None
) -> dict:
    """
    Return ``{serial_text: Resolution}``: the Devices that hold each incoming serial, in one query.

    Args:
        serials: The incoming LibreNMS serials. Result keys are their trimmed text.
        rules: The batch's serial rules; None reads them.
        exclude_pks: Devices to leave out before the count, for example the device that a write changes.
        lock: Lock confirmed matches ``FOR UPDATE`` and check their identity again; the caller holds a transaction.
        master: A chassis master whose object can hold a new type; its members are read under that type.

    """
    from dcim.models import Device

    rules = rules or SerialRules.load()
    queryset = Device.objects.select_related("device_type", "virtual_chassis__master__device_type")
    if exclude_pks:
        queryset = queryset.exclude(pk__in=list(exclude_pks))
    return _resolve(queryset, serials, rules=rules, row_context=_row_context(rules, master), lock=lock)


def resolve_device(serial, *, rules: SerialRules | None = None, exclude_pks=(), lock=False) -> Resolution:
    """Return the Resolution of one incoming serial among Devices; see :func:`resolve_devices`."""
    return resolve_devices([serial], rules=rules, exclude_pks=exclude_pks, lock=lock)[_text(serial)]


def resolve_devices_write(
    serials: Iterable, context: SerialContext, *, rules: SerialRules, exclude_pks=(), master=None
) -> dict:
    """
    Return the Devices that each write under *context* would duplicate, keyed by trimmed serial text.

    A row matches when it holds the LibreNMS text under its own context, as in ``resolve_devices``,
    and also when its own key, or the key that *context* gives the row's text, equals the key that
    *context* gives the incoming text. So the two write orders of two rows give one result. The
    lookup is one query. When *master* is the chassis master that the write decides, its members
    are read under *context*, the context that the write gives them.
    """
    from dcim.models import Device

    if context.unavailable:
        # No key is decided under this context, so no write under it may pass.
        refused = Resolution(ResolutionKind.UNAVAILABLE, reason=context.unavailable)
        return {_text(serial): refused for serial in serials}
    queryset = Device.objects.select_related("device_type", "virtual_chassis__master__device_type")
    if exclude_pks:
        queryset = queryset.exclude(pk__in=list(exclude_pks))
    row_context = _row_context(rules, master, context)
    return _resolve(queryset, serials, rules=rules, row_context=row_context, lock=False, writer=context)


def resolve_device_write(
    incoming, context: SerialContext, *, rules: SerialRules, exclude_pks=(), master=None
) -> Resolution:
    """Return the Devices that a write of *incoming* under *context* would duplicate; see ``resolve_devices_write``."""
    return resolve_devices_write([incoming], context, rules=rules, exclude_pks=exclude_pks, master=master)[
        _text(incoming)
    ]


def is_sole_holder(device, incoming, *, rules: SerialRules, exclude_pks=()) -> bool:
    """Return whether *device* is the one Device, apart from *exclude_pks*, that holds the hardware *incoming* names."""
    # The text of a boolean or a list can equal a stored serial, but such a value names no hardware.
    if not is_serial_value(incoming):
        return False
    holder = resolve_device(incoming, rules=rules, exclude_pks=exclude_pks).object
    return holder is not None and holder.pk == device.pk


def resolve_modules(
    serials: Iterable,
    *,
    rules: SerialRules | None = None,
    device_ids=None,
    exclude_pks=(),
    lock=False,
    spare=0,
    writer: SerialContext | None = None,
) -> dict:
    """
    Return ``{serial_text: Resolution}``: the Modules that hold each incoming serial, in one query.

    Args:
        serials: The incoming LibreNMS serials. Result keys are their trimmed text.
        rules: The batch's serial rules; None reads them.
        device_ids: Only Modules on these Devices count; None counts every Module.
        exclude_pks: Modules to leave out before the count, for example the module that a write replaces.
        lock: Lock confirmed matches ``FOR UPDATE`` and check their identity again; the caller holds a transaction.
        spare: Read this many matches past the Ambiguous count, so that ``Resolution.excluding`` can
            leave out up to this many rows per serial later.
        writer: The target's context of a write; the result then also holds the ``uncertain`` rows of a Resolution.

    """
    from dcim.models import Module

    rules = rules or SerialRules.load()
    queryset = Module.objects.select_related("device__device_type", "module_type", "module_bay")
    if device_ids is not None:
        queryset = queryset.filter(device_id__in=list(device_ids))
    if exclude_pks:
        queryset = queryset.exclude(pk__in=list(exclude_pks))
    return _resolve(
        queryset,
        serials,
        rules=rules,
        row_context=lambda module: rules.for_module_target(module.device),
        lock=lock,
        spare=spare,
        stop_at_ambiguity=True,
        writer=writer,
    )


def resolve_module(
    serial, *, rules: SerialRules | None = None, device_ids=None, exclude_pks=(), lock=False, writer=None
):
    """Return the Resolution of one incoming serial among Modules; see :func:`resolve_modules`."""
    return resolve_modules(
        [serial], rules=rules, device_ids=device_ids, exclude_pks=exclude_pks, lock=lock, writer=writer
    )[_text(serial)]


def assignment_lock(serials: Iterable, *, model, rules: SerialRules) -> None:
    """
    Take the transaction advisory locks of every identity that the write set *serials* can have.

    Call it once per transaction and model, with every serial the transaction writes, before any row lock.
    The keys come from every candidate context, so two writers of rule-equivalent serials share a
    lock. The locks are taken in one sorted order.

    Raises:
        RuntimeError: The connection has no open transaction.

    """
    from netbox_librenms_plugin.utils import acquire_advisory_transaction_lock, advisory_lock_key

    label = model._meta.label_lower
    # Text first: the probe map keys on the value, and the JSON numbers 123 and 123.0 are one Python key.
    texts = [_text(serial) for serial in serials]
    # A legacy row can store another serial's key, so its original text must share that lock.
    identities = {
        f"{_LOCK_PREFIX}:{label}:{key}"
        for text, keys in _probe_keys(texts, rules).items()
        if keys
        for key in keys | {text}
    }
    for identity in sorted(identities, key=advisory_lock_key):
        acquire_advisory_transaction_lock(identity)


def read_lock_rules(serials: Iterable, *, rules: SerialRules) -> None:
    """Read each serial rule that ``assignment_lock`` reads for *serials*, so a page stops on the broken rule that stops the write."""
    _probe_keys([_text(serial) for serial in serials], rules)


@dataclass(frozen=True)
class Assignment:
    """
    What a Device or Module serial writer may store on its locked target.

    ``value`` is the text to store, or None when nothing is written: the incoming serial has no
    identity (an update never clears a stored serial), the target already stores that text, or
    ``conflict`` refuses the write.
    """

    value: str | None
    conflict: Resolution | None = None
    absent: bool = False


def _share_locked_master_id(chassis_id, *, wait=True):
    """
    Return the master id of the chassis *chassis_id* under ``FOR SHARE`` on its row; None without a chassis.

    The lock waits for a master change that has not committed, but not for another holder of the lock.
    Without *wait*, a conflicting holder raises the lock conflict ``55P03`` at once.
    """
    from dcim.models import VirtualChassis
    from django.db import connection

    if chassis_id is None:
        return None
    mode = "FOR SHARE" if wait else "FOR SHARE NOWAIT"
    with connection.cursor() as cursor:
        cursor.execute(f'SELECT master_id FROM "{VirtualChassis._meta.db_table}" WHERE id = %s {mode}', [chassis_id])
        row = cursor.fetchone()
    return row[0] if row else None


def lock_chassis_of(device_pk) -> None:
    """
    Take ``FOR SHARE`` on the chassis row of the Device *device_pk*; a writer calls it before it locks that row.

    NetBox's chassis edit locks the chassis row before the member rows, and a writer of one member takes the same
    order. An OOB attach that matched another member than the link holder locks the matched member first. PostgreSQL
    then can end one of the two transactions as a deadlock, which saves nothing, and the user tries again.
    """
    from dcim.models import Device

    _share_locked_master_id(Device.objects.filter(pk=device_pk).values_list("virtual_chassis_id", flat=True).first())


def locked_context(device, *, rules: SerialRules) -> SerialContext:
    """
    Return the serial context of the locked *device*, under a lock on the row whose DeviceType decides it.

    A standalone device or a chassis master decides its own context: the caller holds its row, and
    the object may carry a type that the same write sets. A member reads the context of its master
    after it locks the master row, so a type change of the master that has not committed is
    waited for and then read. The master link is read under a share lock on the chassis row.
    """
    chassis_id = device.virtual_chassis_id
    # Held already after lock_chassis_of(); a chassis that the device joined later is never waited for under its row.
    master_id = _share_locked_master_id(chassis_id, wait=False)
    if chassis_id is None or master_id is None or master_id == device.pk:
        return rules.for_module_target(device)
    master_chassis_id, manufacturer_id = _lock_type_row(master_id)
    if master_chassis_id != chassis_id:
        return SerialContext(None, (), unavailable=UNAVAILABLE_MASTER_LINK)
    return rules.context(manufacturer_id)


def _lock_type_row(device_pk) -> tuple:
    """
    Lock the Device row *device_pk* ``FOR NO KEY UPDATE``; return its chassis id and its type's manufacturer id.

    The lock statement reads no other table: a join is checked again against the row that a type
    change commits, and drops the row. The type is read after the lock, in its own statement.
    """
    from dcim.models import Device, DeviceType

    chassis_id, type_id = (
        Device.objects.select_for_update(no_key=True)
        .filter(pk=device_pk)
        .values_list("virtual_chassis_id", "device_type_id")
        .get()
    )
    return chassis_id, DeviceType.objects.filter(pk=type_id).values_list("manufacturer_id", flat=True).get()


def locked_type_context(device, *, rules: SerialRules | None) -> SerialContext:
    """
    Return the serial context of the DeviceType of *device*, under a lock on the device row.

    It is the context of the device's Modules, and of the members of a chassis that the device
    masters. A type change holds the row until it commits, so a write waits and then reads the new
    type; call it before the lookup of the write. None reads the rules.
    """
    _chassis_id, manufacturer_id = _lock_type_row(device.pk)
    return (rules or SerialRules.load()).context(manufacturer_id)


def device_assignment(device, incoming, *, rules: SerialRules, write_set_pks=(), context=None) -> Assignment:
    """
    Decide the serial write of a locked Device, after ``assignment_lock``.

    A stored serial that names the same hardware in another form is written in the raw form (healing).
    Another Device that holds the identity, a legacy row that can be the same hardware (``uncertain``), or an
    identity the plugin cannot read, refuses the write.
    The Devices *write_set_pks* of the same write set do not refuse it: their serials can change in the
    set, so the writer calls ``written_device_conflict`` for each written Device after the last write.
    *context* is the serial context that the caller read; None reads :func:`locked_context`. A page
    passes the context of the device that it shows and holds no lock.
    """
    from dcim.models import Device

    if not _has_identity_run(incoming):
        return Assignment(None, absent=True)
    context = locked_context(device, rules=rules) if context is None else context
    if not is_identity(incoming, context):
        if context.unavailable:
            return Assignment(None, Resolution(ResolutionKind.UNAVAILABLE, reason=context.unavailable))
        return Assignment(None, absent=True)
    value = stored_form(incoming, Device)
    if _stored_text(device.serial) == value:
        return Assignment(None)
    # A master's members take the context of its type as the object holds it, also a type that the same write sets.
    conflict = resolve_device_write(
        incoming, context, rules=rules, exclude_pks=[device.pk, *write_set_pks], master=device
    )
    if (refusal := write_refusal(conflict)) is not None:
        return Assignment(None, refusal)
    return Assignment(value)


def other_device_holder(device, incoming, *, rules: SerialRules) -> Resolution | None:
    """Return the refusing Resolution of the Devices apart from *device* that hold *incoming*, as an import lookup counts them."""
    other = resolve_devices([incoming], rules=rules, exclude_pks=[device.pk], master=device)[_text(incoming)]
    return other if other.kind in REFUSING else None


def written_device_conflict(device, *, rules: SerialRules, exclude_pks=()) -> Resolution | None:
    """Return the refusing Resolution of the serial that the locked *device* now stores; *exclude_pks* do not count."""
    if not _has_identity_run(device.serial):
        return None
    context = locked_context(device, rules=rules)
    if context.unavailable:
        # The writer refuses a write under this context; the check after the write refuses it the same way.
        return Resolution(ResolutionKind.UNAVAILABLE, reason=context.unavailable)
    conflict = resolve_device_write(
        device.serial, context, rules=rules, exclude_pks=[device.pk, *exclude_pks], master=device
    )
    return write_refusal(conflict)


def module_assignment(module, incoming, *, rules: SerialRules) -> Assignment:
    """
    Decide the serial write of a locked Module, after ``assignment_lock``.

    The caller holds the Device owner lock before the Module row lock. The Module's
    device decides the context. Another Module on that device that holds the identity
    refuses the write, as an install refuses it.
    """
    from dcim.models import Module

    if not _has_identity_run(incoming):
        return Assignment(None, absent=True)
    device = module.device
    context = locked_type_context(device, rules=rules)
    if not is_identity(incoming, context):
        return Assignment(None, absent=True)
    value = stored_form(incoming, Module)
    if _stored_text(module.serial) == value:
        return Assignment(None)
    # The Device lock serializes its module writers. A conflict only refuses this write,
    # so it must not wait for a Module held by a writer that is waiting for this Device.
    (held,) = held_on_devices([HolderQuery(incoming, device.pk, context, (module.pk,))], rules=rules)
    if held is not None:
        return Assignment(None, held)
    return Assignment(value)


@dataclass(frozen=True)
class HolderQuery:
    """One question to :func:`held_on_devices`: does a Module on *device_id* hold *serial*, apart from *exclude_pks*."""

    serial: object
    device_id: int
    # The writer context of the target Device.
    context: SerialContext
    exclude_pks: tuple = ()


def held_on_devices(queries, *, rules: SerialRules | None, lock=False) -> list:
    """
    Return, per :class:`HolderQuery`, the refusing Resolution of the Modules on its Device that hold its serial, or None.

    This is the one reader of a serial holder on a module write's target Device: the Modules tab and the module
    writers both call it. Identity is device-scoped: a serial on another Device never refuses. A legacy row that
    stores the writer's key of the serial can be the same part, so it refuses too, and so does an identity that
    cannot be read. One read per writer context; *lock* locks the confirmed matches in the caller's transaction.
    """
    results = [None] * len(queries)
    groups = {}
    for position, query in enumerate(queries):
        groups.setdefault(query.context.fingerprint, []).append((position, query))
    for members in groups.values():
        devices = {query.device_id for _position, query in members}
        excluded = {pk for _position, query in members for pk in query.exclude_pks}
        found = _holder_read([query for _position, query in members], devices, excluded, rules=rules, lock=lock)
        # Rows that ask the same question of one Device share its read alone.
        alone = {}
        for position, query in members:
            held = _held_on(found[_text(query.serial)], query, alone=len(devices) == 1)
            if held is None:
                # The read of several Devices stopped early or met an unreadable row: read this Device alone.
                key = (query.device_id, _text(query.serial), frozenset(query.exclude_pks))
                if key not in alone:
                    one = _holder_read([query], {query.device_id}, set(query.exclude_pks), rules=rules, lock=lock)
                    alone[key] = _held_on(one[_text(query.serial)], query, alone=True)
                held = alone[key]
            results[position] = held or None
    return results


def _holder_read(queries, devices, excluded, *, rules, lock):
    """Read the Modules on *devices* that hold the serials of *queries* under their common writer context."""
    single = len(queries) == 1
    return resolve_modules(
        [query.serial for query in queries],
        rules=rules,
        device_ids=sorted(devices),
        # One query leaves its rows out of the read; a batch reads past them and leaves them out per query.
        exclude_pks=excluded if single else (),
        spare=0 if single else len(excluded),
        lock=lock,
        writer=queries[0].context,
    )


def _held_on(found: Resolution, query: HolderQuery, *, alone: bool):
    """
    Return the refusing Resolution of *found* on the Device of *query*, False when none holds it, or None when unknown.

    *alone* is True when the read covered only that Device. A read of several Devices cannot tell when it stopped
    early or met an unreadable row, because the rows it did not count can be on any of them.
    """
    if found.kind is ResolutionKind.UNAVAILABLE:
        return found if alone else None
    if not found.complete and not alone:
        return None
    excluded = set(query.exclude_pks)
    matches = tuple(row for row in found.matches if row.device_id == query.device_id and row.pk not in excluded)
    uncertain = tuple(row for row in found.uncertain if row.device_id == query.device_id and row.pk not in excluded)
    if not matches and not uncertain:
        return False
    return _counted(matches, complete=found.complete, uncertain=uncertain)


# The refusal of a DeviceType change; it names no device, because the lookup is unrestricted.
RETYPE_HELD = (
    "This device type would give one serial identity to two rows, or the serials changed while the type was "
    "checked. Resolve the duplicate serial, or try again."
)
# The refusal of a DeviceType change when another request deleted the type before ``locked_device_type`` read it.
DEVICE_TYPE_GONE = "The matched device type no longer exists. Reload the page and try again."


@dataclass(frozen=True)
class RetypeScope:
    """
    The serials whose identity a new DeviceType of one device decides, as ``(pk, serial)`` pairs.

    ``devices``: the device's own serial; for a chassis master, every member serial; for another
    member, none, because it keeps the master's context. ``modules``: the serials of the device's
    Modules, which use the manufacturer of the device's own type.
    """

    devices: tuple
    modules: tuple


def retype_scope(device) -> RetypeScope:
    """
    Read the serials whose identity a new DeviceType of *device* decides, from the database.

    It takes no lock: the first read comes before the locks, and ``retype_conflict`` reads it again under them.
    """
    from dcim.models import Device, Module

    row = Device.objects.filter(pk=device.pk).values("virtual_chassis_id", "virtual_chassis__master_id").first()
    chassis_id = row["virtual_chassis_id"] if row else None
    master_id = row["virtual_chassis__master_id"] if row else None
    if chassis_id is None or master_id is None:
        devices = Device.objects.filter(pk=device.pk)
    elif master_id == device.pk:
        devices = Device.objects.filter(virtual_chassis_id=chassis_id)
    else:
        devices = Device.objects.none()
    return RetypeScope(
        tuple(devices.order_by("pk").values_list("pk", "serial")),
        tuple(Module.objects.filter(device_id=device.pk).order_by("pk").values_list("pk", "serial")),
    )


def retype_lock(scope: RetypeScope, *, rules: SerialRules, serials=()) -> None:
    """
    Take the identity locks of a DeviceType change before any row lock: the Device locks, then the Module locks.

    *serials* are the other Device serials that the same transaction writes; the Device locks are
    taken in one call with them.
    """
    from dcim.models import Device, Module

    assignment_lock([*serials, *(serial for _pk, serial in scope.devices)], model=Device, rules=rules)
    assignment_lock([serial for _pk, serial in scope.modules], model=Module, rules=rules)


def _new_shared_key(rows, old: SerialContext, new: SerialContext, *, stored=None) -> bool:
    """
    Return whether *new* keys two of *rows* to one identity that *old* did not give them both.

    *stored* maps a pk to the serial that the row holds before the write; *old* keys that serial.
    """
    stored = stored or {}
    groups: dict = {}
    for pk, serial in rows:
        if key := new._key(serial):
            groups.setdefault(key, []).append(old._key(stored.get(pk, serial)))
    return any(len(before) > 1 and (not before[0] or len(set(before)) > 1) for before in groups.values())


def locked_device_type(device_type):
    """
    Return *device_type* as its row holds it now, locked ``FOR NO KEY UPDATE`` until the transaction ends.

    A writer that sets a new type calls it after the device row lock and before any serial
    decision, so a manufacturer edit cannot change the context between the decision and the save.
    The save writes the type row's device count anyway, so the lock adds no new contention.
    """
    from dcim.models import DeviceType

    return DeviceType.objects.select_for_update(no_key=True).get(pk=device_type.pk)


def retype_conflict(device, device_type, *, rules: SerialRules, scope: RetypeScope) -> bool:
    """
    Return whether the DeviceType *device_type* must not be saved on *device*.

    Call it after ``retype_lock`` and the device row lock, before the save. It refuses when the
    serials of *scope* changed since they were read, when an Unavailable chassis link hides the
    current identities, when the new type gives one identity to two serials in *scope* that did
    not share it, and when another Device holds a Device serial of *scope* under the new type.
    The serial of *device* comes from the object, so a serial that the same write sets counts.
    The manufacturer of *device_type* is read again under a lock on its row.
    """
    # The caller holds the device row, so its chassis stays; this lock holds the master link until the save.
    _share_locked_master_id(device.virtual_chassis_id, wait=False)
    if retype_scope(device) != scope:
        return True
    return _retype_refused(device, locked_device_type(device_type), rules=rules, scope=scope)


def retype_held(device, device_type, *, rules: SerialRules) -> bool:
    """
    Return whether ``retype_conflict`` refuses *device_type* on *device* now; a page reads it without locks.

    Raises:
        RuleConfigurationError: A serial rule that ``retype_lock`` reads for the write is broken.

    """
    scope = retype_scope(device)
    read_lock_rules([serial for _pk, serial in (*scope.devices, *scope.modules)], rules=rules)
    return _retype_refused(device, device_type, rules=rules, scope=scope)


def _retype_refused(device, device_type, *, rules: SerialRules, scope: RetypeScope) -> bool:
    """Return whether the serial context of the new *device_type* gives a serial of *scope* a new holder."""
    from dcim.models import Device

    rows = [(pk, device.serial if pk == device.pk else serial) for pk, serial in scope.devices]
    # A serial without a three-character run has no key under any chain, so a change of only such serials reads no rule.
    if not any(_has_identity_run(serial) for _pk, serial in (*rows, *scope.devices, *scope.modules)):
        return False
    new = rules.for_device_type(device_type)
    stored = Device.objects.select_related("device_type", "virtual_chassis__master__device_type").get(pk=device.pk)
    old = None
    if scope.devices:
        old = rules.for_device(stored)
        if old.unavailable:
            return True
        # The old identities are those of the stored serials: a serial that the same write sets is not one of them.
        if _new_shared_key(rows, old, new, stored=dict(scope.devices)):
            return True
    if scope.modules and _new_shared_key(scope.modules, rules.for_module_target(stored), new):
        return True
    # The same chain keeps every identity, so a change that writes no Device serial gives no serial a new holder.
    if old is new and rows == list(scope.devices):
        return False
    # Another holder refuses the change, also one that held a serial before: the read stops at two
    # rows, so it cannot tell a new holder from an old one.
    admitted = [serial for _pk, serial in rows if new._key(serial)]
    if not admitted:
        return False
    after = resolve_devices_write(admitted, new, rules=rules, exclude_pks=[pk for pk, _serial in rows])
    return any(write_refusal(resolution) is not None for resolution in after.values())


# The refusal of a module move; it names no module, because the lookup is unrestricted.
RELOCATION_HELD = (
    "Moving this module would give one serial identity to two modules of the destination device, or a moved "
    "serial changed while the move was checked. Nothing was moved."
)


class TreeModule(NamedTuple):
    """One Module of a module tree: what a write that deletes or moves the tree compares with its preview."""

    pk: int
    serial: str
    module_type_id: int


def module_subtree_serials(module_pk) -> tuple:
    """Return the sorted ``TreeModule`` rows of the Module *module_pk* and of every Module below it."""
    return module_subtrees([module_pk]).get(module_pk, ())


def module_subtrees(module_pks) -> dict:
    """Return, for each existing Module of *module_pks*, its ``module_subtree_serials`` value; one read per depth."""
    from dcim.models import Module

    roots = [pk for pk in module_pks if pk is not None]
    fields = ("pk", "serial", "module_type_id")
    found = {row[0]: [TreeModule(*row)] for row in Module.objects.filter(pk__in=roots).values_list(*fields)}
    # Each module below a root carries that root, so one read serves every tree of a depth.
    frontier = {pk: pk for pk in found}
    # A nesting cycle that bypassed NetBox validation would read its modules again without end.
    seen = {(pk, pk) for pk in found}
    while frontier:
        children = Module.objects.filter(module_bay__module_id__in=frontier).values_list(
            *fields, "module_bay__module_id"
        )
        next_frontier = {}
        for *row, parent in children:
            root = frontier[parent]
            if (root, row[0]) in seen:
                continue
            seen.add((root, row[0]))
            found[root].append(TreeModule(*row))
            next_frontier[row[0]] = root
        frontier = next_frontier
    return {pk: tuple(sorted(tree)) for pk, tree in found.items()}


def relocation_conflict(module, target_device, moving, *, rules: SerialRules, scope, exclude_pks=()) -> bool:
    """Check a move after the shared writer locked both Devices before any Module.

    The caller holds the complete owner set. This helper never expands that set.
    Compare the moved identities again before native relocation and counter saves.
    *exclude_pks* are rows that the move deletes first.
    """
    from dcim.models import Module

    scope.require_devices([module.device_id, target_device.pk])
    list(
        Module.objects.select_for_update()
        .filter(pk__in=[node.pk for node in moving])
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    target = locked_type_context(target_device, rules=rules)
    if module_subtree_serials(module.pk) != moving:
        return True
    return bool(relocations_held({module.pk: moving}, target, target_device.pk, rules=rules, exclude_pks=exclude_pks))


def _tree_holds_legacy_key(tree, target: SerialContext) -> bool:
    """Return whether a node of *tree* stores the destination key of another node's serial, as a legacy row does."""
    stored = Counter(_text(node.serial) for node in tree)
    for node in tree:
        key = target._key(node.serial)
        if key and stored[key] > (_text(node.serial) == key):
            return True
    return False


def relocations_held(trees, target: SerialContext, target_device_id, *, rules: SerialRules, exclude_pks=()) -> set:
    """Return the keys of the ``TreeModule`` *trees* that a move onto the target Device refuses; one read.

    The Move offers and ``relocation_conflict`` share this check. *exclude_pks* are rows that the move deletes first.
    """
    serials_of, held = {}, set()
    for key, tree in trees.items():
        serials_of[key] = [node.serial for node in tree if target._key(node.serial)]
        # The destination may not hold one identity twice, also when the moved modules shared it before.
        if len({target._key(serial) for serial in serials_of[key]}) < len(serials_of[key]) or _tree_holds_legacy_key(
            tree, target
        ):
            held.add(key)
    wanted = [serial for key, serials in serials_of.items() if key not in held for serial in serials]
    if not wanted:
        return held
    excluded = {node.pk for tree in trees.values() for node in tree} | set(exclude_pks)
    found = resolve_modules(wanted, rules=rules, device_ids=[target_device_id], exclude_pks=excluded, writer=target)
    for key, serials in serials_of.items():
        # A held tree sent no serial to the read. A legacy row that stores the key of a moved serial refuses too.
        if key not in held and any(
            found[_text(serial)].kind in REFUSING or found[_text(serial)].uncertain for serial in serials
        ):
            held.add(key)
    return held


def report_rows(rules: SerialRules | None = None):
    """
    Yield ``(row, stored text, key or "", reason)`` for each Device and Module whose stored text changes under the rules.

    A legacy row can hold rule output (Modules before raw storage, and Virtual Chassis members for
    a while). A rule that matches its own output keys such a row again, so the operator reviews it.
    """
    from dcim.models import Device, Module

    from netbox_librenms_plugin.models import RuleConfigurationError

    rules = rules or SerialRules.load()
    devices = Device.objects.exclude(serial="").select_related("device_type", "virtual_chassis__master__device_type")
    modules = Module.objects.exclude(serial="").select_related("device__device_type", "module_bay")
    sources = (
        (devices, rules.for_device),
        (modules, lambda module: rules.for_module_target(module.device)),
    )
    for queryset, row_context in sources:
        for row in queryset.order_by("pk").iterator(chunk_size=500):
            # The exact stored text: a writer stores neither padding nor a placeholder.
            stored = _stored_text(row.serial)
            try:
                context = row_context(row)
            except RuleConfigurationError as exc:
                # A broken rule fails only the rows of its chain; the scan reports them and goes on.
                yield row, stored, "", exc.public_message
                continue
            if context.unavailable:
                yield row, stored, "", context.unavailable
                continue
            key = context._extract(_text(stored))
            if key != stored:
                yield row, stored, key, "" if key else "no hardware identity under the current rules"
