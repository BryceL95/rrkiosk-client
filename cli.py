"""
rrkiosk.cli - `python -m rrkiosk <command>` (installed as `rrkiosk`).

  rrkiosk pair     Show a pairing code and wait until it is claimed
  rrkiosk status   Device, pairing state and queue lengths
  rrkiosk unpair   Delete this device's token

Reads device.json, written by the running kiosk service, so the command acts
as exactly the same device. Run it as the kiosk user, not root.
"""

import argparse
import os
import sys
import time

from . import __version__, api, tokendir


def _find_device_file(explicit):
    candidates = [explicit] if explicit else [
        os.path.join(tokendir.TOKEN_DIR, "device.json"),
        os.path.abspath("device.json"),
    ]
    for path in candidates:
        if path and os.path.exists(path):
            return path
    sys.exit("No device.json found. Start the kiosk service once so it can "
             "write it, or pass --device-file.")


def _check_not_root(allow_root):
    if hasattr(os, "geteuid") and os.geteuid() == 0 and not allow_root:
        sys.exit("Run this as the kiosk user, not with sudo: a token written "
                 "by root can't be read by the kiosk service.")


def cmd_pair(args):
    _check_not_root(args.allow_root)
    d = api.configure_from_device_file(_find_device_file(args.device_file))
    if api.has_token() and not args.force:
        print(f"{d['device_id']} is already paired (token {api.token_prefix()}...). "
              f"Use --force to pair again.")
        return 0
    if args.force:
        api.clear_token()

    print(f"Pairing {d['device_id']} ({d['type']}, fw {d.get('fw')})")
    try:
        for state in api.pair(method="cli"):
            kind = state[0]
            if kind == "code":
                left = int(state[2] - time.time())
                print()
                print(f"  Pairing code:  {state[1]}")
                print("  Enter it at rrdev.brycelongacre.com/kiosk -> Add device")
                print(f"  (expires in {left // 60}:{left % 60:02d}; "
                      f"a new code follows automatically)")
                print()
            elif kind == "error":
                print(f"Cannot reach server ({state[1]}); retrying in {state[2]:.0f}s")
            elif kind == "paired":
                print(f"Paired to {state[1] or 'your account'}"
                      f"{' as ' + state[2] if state[2] else ''}.")
                print("The kiosk service picks up the new token on its next call.")
                return 0
    except KeyboardInterrupt:
        print("\nCancelled.")
        return 1
    if api.has_token():
        print("Paired (token saved by the running service).")
        return 0
    return 1


def cmd_status(args):
    path = _find_device_file(args.device_file)
    d = api.configure_from_device_file(path)
    print(f"rrkiosk-client  {__version__} (service started with "
          f"{d.get('client_version', '?')})")
    print(f"Device          {d['device_id']} ({d['type']})")
    print(f"Firmware        {d.get('fw')}   Hardware {d.get('hw')}")
    print(f"API             {api.API_BASE}")
    print(f"Token file      {api.TOKEN_FILE}")
    print(f"Paired          {'yes, token ' + api.token_prefix() + '...' if api.has_token() else 'no'}")
    if d.get("log_dir"):
        from . import log
        log.LOG_DIR = d["log_dir"]
        counts = log.queue_counts()
        v1 = f", {counts['v1']} in the old v1 format" if counts["v1"] else ""
        print(f"Log queue       {counts['v1'] + counts['v2']} lines{v1} ({log.queue_file()})")
    if d.get("passings_dir"):
        from . import passings
        passings.QUEUE_DIR = d["passings_dir"]
        print(f"Passings queue  {passings.queue_length()} lines ({passings.queue_file()})")
        if os.path.exists(passings.failed_file()):
            with open(passings.failed_file()) as f:
                print(f"Failed passings {sum(1 for _ in f)} lines ({passings.failed_file()})")
    if d.get("uploads_dir"):
        from . import uploads
        uploads.QUEUE_DIR = d["uploads_dir"]
        print(f"Upload queue    {uploads.queue_length()} files ({uploads.QUEUE_DIR})")
        if uploads.failed_count():
            print(f"Failed uploads  {uploads.failed_count()} files ({uploads.failed_dir()})")
    if api.has_token() and args.check:
        try:
            info = api.get_device()
            print(f"Server says     {info.get('account_name')} / {info.get('label')}")
        except api.ApiError as e:
            print(f"Server check    failed: {e.status} {e.code}")
    return 0


def cmd_unpair(args):
    _check_not_root(args.allow_root)
    d = api.configure_from_device_file(_find_device_file(args.device_file))
    if not api.has_token():
        print("Not paired.")
        return 0
    if not args.yes:
        answer = input(f"Delete the token for {d['device_id']}? The device stops "
                       f"sending data until it is paired again. [y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            print("Cancelled.")
            return 1
    api.clear_token()
    print("Token deleted. Disconnect the device in the dashboard too, "
          "then pair again with `rrkiosk pair`.")
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(prog="rrkiosk",
                                description=f"RRdev kiosk client {__version__}")
    p.add_argument("--version", action="version", version=__version__)
    p.add_argument("--device-file", help="path to device.json")
    sub = p.add_subparsers(dest="command", required=True)

    sp = sub.add_parser("pair", help="show a pairing code and wait")
    sp.add_argument("--force", action="store_true",
                    help="replace an existing token")
    sp.add_argument("--allow-root", action="store_true", help=argparse.SUPPRESS)
    sp.set_defaults(func=cmd_pair)

    ss = sub.add_parser("status", help="show device and queue status")
    ss.add_argument("--check", action="store_true",
                    help="also ask the server which account the token belongs to")
    ss.set_defaults(func=cmd_status)

    su = sub.add_parser("unpair", help="delete this device's token")
    su.add_argument("--yes", action="store_true", help="don't ask")
    su.add_argument("--allow-root", action="store_true", help=argparse.SUPPRESS)
    su.set_defaults(func=cmd_unpair)

    args = p.parse_args(argv)
    return args.func(args)
