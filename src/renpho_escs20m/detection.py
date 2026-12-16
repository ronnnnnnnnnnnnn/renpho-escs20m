"""Advertisement-based scale protocol detection.

QN frame (company ID 65535)::

    [0:2]  model identifier, 16-bit big-endian
    [2:4]  model-dependent constants
    [4]    pending stored-record count (varies with device state)
    [5:11] device MAC address, little-endian

AABB broadcast frame (company IDs in :data:`AABB_COMPANY_IDS`)::

    [0:2]  0xAABB magic
    [2:8]  device MAC address, forward byte order
    [8:]   protocol payload (see ``xaabb.protocol``)

0x55aa frame (company IDs in :data:`X55AA_COMPANY_IDS`)::

    [0:2]  00 04 or 00 08 prefix
    [2:4]  model identifier, 16-bit big-endian (0x0003 = basic flavor;
           0x0030/0x0031/0x003E = extended flavor; anything else is left
           unclassified)
    [4:10] device MAC address, forward byte order
    [10:]  trailing bytes

Those two frame families ride the same generic 0xFFFF (65535) company ID — QN
and AABB are disambiguated by the 0xAABB magic prefix, not by company ID. The
0x55aa variant advertises under its own vendor company ID instead.

Company ID 65535 is a catch-all used by many vendors, so for QN frames the
embedded MAC is validated against the device address before the identifier
is trusted; AABB frames validate their (forward-order) MAC echo the same
way. The model identifier is constant across a unit's advertisements;
identifiers MUST be compared as the full 16-bit value.
"""

from __future__ import annotations

import fnmatch
import logging
from enum import StrEnum

from .x55aa.protocol import KNOWN_MODEL_IDS as X55AA_KNOWN_MODEL_IDS
from .x55aa.protocol import MODEL_LABELS as _X55AA_MODEL_LABELS
from .x55aa.protocol import SUPPORTED_COMPANY_IDS as X55AA_COMPANY_IDS
from .x55aa.protocol import is_advertisement as _is_x55aa_advertisement
from .x55aa.protocol import parse_model_id as _parse_x55aa_model_id
from .xaabb.protocol import SUPPORTED_COMPANY_IDS as AABB_COMPANY_IDS

_LOGGER = logging.getLogger(__name__)

QN_MANUFACTURER_ID = 65535

_QN_MODEL_START = 0  # BE16 at bytes 0:2
_QN_MAC_SLICE = slice(5, 11)  # little-endian echo
_AABB_MAGIC = b"\xaa\xbb"
_AABB_MAC_SLICE = slice(2, 8)  # FORWARD byte order echo


class ScaleProtocol(StrEnum):
    """Supported scale protocols."""

    QN = "qn"
    AABB = "aabb"
    X55AA = "x55aa"


def _mac_bytes(address: str) -> bytes | None:
    """Forward-order bytes of a colon-separated MAC, or None if not a MAC."""
    octets = address.split(":")
    if len(octets) != 6:
        return None  # e.g. macOS CoreBluetooth UUID
    try:
        return bytes(int(o, 16) for o in octets)
    except ValueError:
        return None


def qn_advertised_mac(payload: bytes) -> bytes | None:
    """The MAC echoed in a QN (65535) payload, forward order, or None."""
    if len(payload) < _QN_MAC_SLICE.stop:
        return None
    return bytes(payload[_QN_MAC_SLICE])[::-1]


def parse_qn_model_code(payload: bytes) -> int | None:
    """Return the model identifier from a QN (65535) payload.

    ``payload`` is the manufacturer-data *value* (company ID stripped).
    The identifier is the first two bytes, big-endian. Returns None if too short.
    """
    if len(payload) < _QN_MODEL_START + 2:
        return None
    return int.from_bytes(payload[_QN_MODEL_START : _QN_MODEL_START + 2], "big")


def is_qn_frame(payload: bytes, address: str | None = None) -> bool:
    """Return True if ``payload`` has the QN frame shape.

    When ``address`` is a real MAC, the little-endian echo at bytes 5-11
    must match it.
    """
    if len(payload) < _QN_MAC_SLICE.stop:
        return False
    if address:
        mac = _mac_bytes(address)
        if mac is not None and payload[_QN_MAC_SLICE] != mac[::-1]:
            return False
    return True


def is_x55aa_frame(payload: bytes, address: str | None = None) -> bool:
    """Return True if ``payload`` has the 0x55aa advertisement shape.

    When ``address`` is a real MAC, the forward-order echo at bytes 4-10
    must match it.
    """
    return _is_x55aa_advertisement(payload, address)


def is_aabb_frame(payload: bytes, address: str | None = None) -> bool:
    """Return True if ``payload`` has the AABB broadcast frame shape.

    Checks the 0xAABB magic and, when ``address`` is a real MAC, the
    forward-order echo at bytes 2-8.
    """
    if len(payload) < _AABB_MAC_SLICE.stop or payload[:2] != _AABB_MAGIC:
        return False
    if address:
        mac = _mac_bytes(address)
        if mac is not None and payload[_AABB_MAC_SLICE] != mac:
            return False
    return True


# Model identifiers (payload bytes 0:2 big-endian)
# Unknown variants are covered by FALLBACK_MATCHERS and reported via the log below.
# Add new identifiers as units are reported.
# The label says what each identifier has been seen on — a description for
# bug reports, not a marketed-model lookup (one identifier spans several
# product names and firmware revisions).
QN_SCALE_IDENTIFIER_LABELS: dict[int, str] = {
    0x095B: '"Renpho-Scale", FF:04:00 OUI',
    0x099B: '"QN-Scale", FF:04:00 OUI',
    0x09E9: '"QN-Scale", FF:03:00 OUI',
    0x0216: '"QN-Scale", D8:0B:CB OUI',
    0x0C77: '"Renpho-Scale", FF:05:00 OUI (R-MSB01)',
}
KNOWN_QN_SCALE_IDENTIFIERS: frozenset[int] = frozenset(QN_SCALE_IDENTIFIER_LABELS)


def model_label(protocol: ScaleProtocol | str, model_code: int | None) -> str | None:
    """Describe an advertised model identifier for a bug report.

    ``None`` when there is nothing to describe — no identifier, or a
    protocol without an identifier registry — and ``"unknown"`` for an
    identifier that is not registered.
    """
    if model_code is None:
        return None
    # Built for diagnostics, so it never raises: a protocol that has no
    # registry (or is not a protocol at all) simply has no label to give.
    try:
        labels = {
            ScaleProtocol.QN: QN_SCALE_IDENTIFIER_LABELS,
            ScaleProtocol.X55AA: _X55AA_MODEL_LABELS,
        }.get(ScaleProtocol(protocol))
    except ValueError:
        return None
    return None if labels is None else labels.get(model_code, "unknown")


# (company_id, identifier) pairs already reported via the fallback-path log.
_reported_identifiers: set[tuple[int, int]] = set()

# Fallback matchers, checked when no frame evidence classifies the device.
# Patterns are matched case-insensitively against the advertised local name
# and, if given, the device address.
FALLBACK_MATCHERS: list[tuple[ScaleProtocol, str]] = [
    (ScaleProtocol.QN, "Renpho-Scale*"),
    (ScaleProtocol.QN, "QN-Scale*"),
    (ScaleProtocol.QN, "FF:03:00:*"),
    (ScaleProtocol.QN, "FF:04:00:*"),
    (ScaleProtocol.QN, "FF:05:00:*"),
]


# Models that scramble the two resistance fields on the wire, so the values
# in their frames are not ohms. The library withholds them rather than
# reporting a number it knows to be wrong; see qn/scale.py.
#
# Identified by address prefix rather than by model identifier, because the
# identifier travels in the scan response — an active-scan-only field that
# passive scanners (e.g. a Home Assistant Bluetooth proxy in its default
# mode) never relay. The identifier is still honoured when it is available.
_OBFUSCATED_RESISTANCE_IDENTIFIERS: frozenset[int] = frozenset(
    {
        0x0C77,  # R-MSB01
    }
)
_OBFUSCATED_RESISTANCE_ADDRESSES: tuple[str, ...] = ("FF:05:00:*",)


def has_obfuscated_resistance(
    address: str | None, model_code: int | None = None
) -> bool:
    """Return True if this device's resistance fields are not raw ohms."""
    if model_code is not None and model_code in _OBFUSCATED_RESISTANCE_IDENTIFIERS:
        return True
    if not address:
        return False
    lowered = address.lower()
    return any(
        fnmatch.fnmatch(lowered, pattern.lower())
        for pattern in _OBFUSCATED_RESISTANCE_ADDRESSES
    )


# Models that compute the full body-composition panel on-device and stream
# it in extra frames right after each final measurement. For these the
# final reading is held briefly and delivered once, merged with the panel
# (see qn/scale.py). The panel layout is only trusted per registered
# model: frames from an unregistered sender are ignored with a report-it
# warning rather than parsed on an assumption. Kept separate from the
# obfuscation registry above — the two capabilities are independent even
# though the R-MSB01 happens to have both — but identified the same way,
# and for the same reason: the model identifier only travels in the scan
# response, which passive scanners never relay.
_METRICS_PANEL_IDENTIFIERS: frozenset[int] = frozenset(
    {
        0x0C77,  # R-MSB01
    }
)
_METRICS_PANEL_ADDRESSES: tuple[str, ...] = ("FF:05:00:*",)


def sends_metrics_panel(address: str | None, model_code: int | None = None) -> bool:
    """Return True if this device streams an on-device body-composition panel."""
    if model_code is not None and model_code in _METRICS_PANEL_IDENTIFIERS:
        return True
    if not address:
        return False
    lowered = address.lower()
    return any(
        fnmatch.fnmatch(lowered, pattern.lower())
        for pattern in _METRICS_PANEL_ADDRESSES
    )


def detect_protocol(
    local_name: str | None,
    manufacturer_data: dict[int, bytes] | None,
    address: str | None = None,
) -> ScaleProtocol | None:
    """Classify an advertisement; return None if it is not a known scale.

    Frame evidence is authoritative: a valid AABB frame or a QN frame with
    a known identifier classifies without any name. Name/address matchers
    are a fallback.
    """
    manufacturer_data = manufacturer_data or {}

    for company in AABB_COMPANY_IDS:
        payload = manufacturer_data.get(company)
        if payload is not None and is_aabb_frame(payload, address):
            return ScaleProtocol.AABB

    for company in X55AA_COMPANY_IDS:
        payload = manufacturer_data.get(company)
        if payload is not None and is_x55aa_frame(payload, address):
            model_id = _parse_x55aa_model_id(payload)
            if model_id in X55AA_KNOWN_MODEL_IDS:
                return ScaleProtocol.X55AA
            # A 0x55aa-family unit whose model id has never been captured.
            # Deliberately unclassified: connecting would hold the scale's
            # BLE link away from the official app without producing
            # readings. The frame is conclusive family evidence, so the
            # name/address fallbacks below must not reclassify it as QN.
            if (
                model_id is not None
                and (company, model_id) not in _reported_identifiers
            ):
                _reported_identifiers.add((company, model_id))
                _LOGGER.warning(
                    "Detected a 0x55aa-family scale with unsupported model "
                    "identifier 0x%04x (%d) — not classified. If this is a "
                    "scale you can capture, please report it on the issue "
                    "tracker.",
                    model_id,
                    model_id,
                )
            return None

    qn_code = None
    payload = manufacturer_data.get(QN_MANUFACTURER_ID)
    if payload is not None and is_qn_frame(payload, address):
        qn_code = parse_qn_model_code(payload)
        if qn_code is not None and qn_code in KNOWN_QN_SCALE_IDENTIFIERS:
            return ScaleProtocol.QN

    for protocol, pattern in FALLBACK_MATCHERS:
        for candidate in (local_name, address):
            if candidate and fnmatch.fnmatch(candidate.lower(), pattern.lower()):
                if (
                    qn_code is not None
                    and (QN_MANUFACTURER_ID, qn_code) not in _reported_identifiers
                ):
                    # A scale whose identifier isn't in the registry yet —
                    # every such report lets us extend KNOWN_QN_SCALE_IDENTIFIERS.
                    _reported_identifiers.add((QN_MANUFACTURER_ID, qn_code))
                    _LOGGER.warning(
                        "Detected likely %s scale via fallback matcher %r with "
                        "unrecognized model identifier 0x%04x (%d) — please "
                        "report this identifier so it can be added to the "
                        "registry.",
                        protocol.value,
                        pattern,
                        qn_code,
                        qn_code,
                    )
                return protocol
    return None
