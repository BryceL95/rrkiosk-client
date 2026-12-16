"""
rrkiosk.status - change-only device health (Presenter's DeviceStatus, shared).

A problem that lasts (a screen missing, a box unplugged) is logged once when
it starts and once when it ends:

  * set(code, ...)    logs the problem's own code (WARN/ERROR) the first time
                      it is set; again only if its level changes.
  * clear(code)       logs STATUS_CLEARED (code, duration_s) while other
                      problems remain, or STATUS_OK (cleared) when none do.
  * report(problems)  for a periodic check: give every problem present now
                      ({code: data} or a list of codes). New ones are set,
                      missing ones cleared (several at once give one
                      STATUS_OK). The first report with no problems logs
                      STATUS_OK with cleared=[].

Usage:
    from rrkiosk import status
    status.set("DISPLAY_MISSING", msg="Expected 2 screens, 1 connected",
               expected=2, connected=["HDMI-1"])
    status.clear("DISPLAY_MISSING")
    status.report({"TIMING_BOX_MISSING": {"port": "/dev/ttyUSB0"}})

The module functions use one shared DeviceStatus; make your own instance if
a firmware needs separate groups.
"""

import threading
import time

from . import log


class DeviceStatus:
    def __init__(self):
        self._lock = threading.Lock()
        self._problems = {}     # code -> {"since": monotonic, "level", "data"}
        self._reported = False

    @property
    def problems(self):
        """{code: data} of the problems open now."""
        with self._lock:
            return {c: dict(p["data"]) for c, p in self._problems.items()}

    @property
    def ok(self):
        with self._lock:
            return not self._problems

    def set(self, code, level=None, msg=None, data=None, **kw):
        """Open a problem. Logs only when it is new or its level changed.
        Returns True if a record was written."""
        data = dict(data or {}, **kw)
        info = log.code_info(code) or {}
        level = level or info.get("level", "WARN")
        with self._lock:
            p = self._problems.get(code)
            if p is not None and p["level"] == level:
                p["data"] = data
                return False
            since = p["since"] if p else time.monotonic()
            self._problems[code] = {"since": since, "level": level, "data": data}
        log.event(code, level, msg, data)
        return True

    def clear(self, code):
        """Close a problem. Returns True if it was open."""
        return bool(self._clear([code]))

    def clear_all(self):
        with self._lock:
            codes = list(self._problems)
        return self._clear(codes)

    def _clear(self, codes):
        now = time.monotonic()
        with self._lock:
            closed = {}
            for code in codes:
                p = self._problems.pop(code, None)
                if p is not None:
                    closed[code] = round(now - p["since"], 1)
            remaining = bool(self._problems)
        if not closed:
            return closed
        if remaining:
            for code, duration in closed.items():
                log.event("STATUS_CLEARED", data={"code": code,
                                                  "duration_s": duration})
        else:
            log.event("STATUS_OK", cleared=sorted(closed), durations=closed)
        return closed

    def report(self, problems=None):
        """
        Give the complete set of problems present now: {code: data} (data
        may be None) or an iterable of codes. Returns the codes cleared.
        """
        if problems is None:
            problems = {}
        elif not isinstance(problems, dict):
            problems = {code: None for code in problems}
        with self._lock:
            first = not self._reported
            self._reported = True
            gone = [c for c in self._problems if c not in problems]
        for code, data in problems.items():
            self.set(code, data=data or {})
        closed = self._clear(gone)
        if first and not problems and not closed:
            log.event("STATUS_OK", cleared=[])
        return list(closed)


_default = DeviceStatus()


def set(code, level=None, msg=None, data=None, **kw):     # noqa: A001
    return _default.set(code, level, msg, data, **kw)


def clear(code):
    return _default.clear(code)


def clear_all():
    return _default.clear_all()


def report(problems=None):
    return _default.report(problems)


def problems():
    return _default.problems


def ok():
    return _default.ok
