"""
rrkiosk.tokendir - where the device token lives.

/etc/rrkiosk/token (folder mode 700, owned by the kiosk service user) when
that folder is usable, otherwise <project>/token.
"""

import getpass
import os
import subprocess

TOKEN_DIR = "/etc/rrkiosk"


def ensure_token_dir(user=None):
    """
    Create /etc/rrkiosk (mode 700, owned by the service user) using
    passwordless sudo. Returns True when the folder is usable. Used by the
    launchers, because devices updated with git pull never re-run install.sh.
    """
    if os.path.isdir(TOKEN_DIR) and os.access(TOKEN_DIR, os.W_OK):
        return True

    user = user or getpass.getuser()
    try:
        result = subprocess.run(
            ["sudo", "-n", "install", "-d", "-m", "700", "-o", user, TOKEN_DIR],
            capture_output=True, text=True)
    except FileNotFoundError:
        return False
    if result.returncode == 0:
        print(f"Created {TOKEN_DIR}")
        return True
    print(f"Could not create {TOKEN_DIR}; the token will be kept in the project folder")
    return False


def choose_token_file(project_dir):
    """
    A token that already exists (either place) wins; otherwise
    /etc/rrkiosk/token if that folder is writable, else <project_dir>/token.
    """
    etc_token = os.path.join(TOKEN_DIR, "token")
    local_token = os.path.join(os.path.abspath(project_dir), "token")
    if os.path.exists(etc_token):
        return etc_token
    if os.path.exists(local_token):
        return local_token
    if os.path.isdir(TOKEN_DIR) and os.access(TOKEN_DIR, os.W_OK):
        return etc_token
    return local_token
