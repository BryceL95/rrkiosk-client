"""
rrkiosk - shared client for the RRdev Kiosk REST API (/kiosk/api/v1).

Mounted as a git submodule at <kiosk repo>/rrkiosk/ in every kiosk firmware
(transponder, presenter, checkin, relay, dualslalom), pinned to a release tag.

    from rrkiosk import api, log, passings, status, uploads
    log.event("PAGE_LOADED", screen=1, url=url)
"""

__version__ = "1.4.0"

from . import api, log, passings, status, tokendir, uploads  # noqa: E402,F401
