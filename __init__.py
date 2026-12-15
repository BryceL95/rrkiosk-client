"""
rrkiosk - shared client for the RRdev Kiosk REST API (/kiosk/api/v1).

Mounted as a git submodule at <kiosk repo>/rrkiosk/ in every kiosk firmware
(transponder, presenter, checkin, relay, dualslalom), pinned to a release tag.

    from rrkiosk import api, log, passings
    from rrkiosk.log import log_event
"""

__version__ = "1.0.0"

from . import api, log, passings, tokendir  # noqa: E402,F401
