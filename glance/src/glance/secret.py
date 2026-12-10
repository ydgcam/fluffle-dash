"""Secret lookup through kc-fns.sh. The token is only ever returned, never logged."""

import os
import subprocess
from pathlib import Path

DEFAULT_KC_FNS = "~/bin/kc-fns.sh"
# Shipped with glance so it needs nothing else installed; GLANCE_KC_FNS overrides it.
BUNDLED_KC_FNS = Path(__file__).resolve().with_name("kc-fns.sh")


def kc_fns_path() -> str:
    """GLANCE_KC_FNS, else the copy bundled with glance, else ~/bin/kc-fns.sh."""
    env = os.environ.get("GLANCE_KC_FNS")
    if env:
        return os.path.expanduser(env)
    if BUNDLED_KC_FNS.is_file():
        return str(BUNDLED_KC_FNS)
    return os.path.expanduser(DEFAULT_KC_FNS)


class SecretMissing(Exception):
    """No usable secret in the store (missing, empty, unreadable or too-open permissions)."""


def read_token(service: str, account: str) -> str:
    """Return the secret for service/account. Stderr is discarded; the message never holds the secret."""
    kc_fns = kc_fns_path()
    argv = ["bash", "-c", '. "$1"; _kc_lookup "$2" "$3"', "_", kc_fns, service, account]
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        raise SecretMissing(f"no secret for service {service}") from None
    token = proc.stdout.decode("utf-8", "replace")
    if proc.returncode != 0 or not token:
        raise SecretMissing(f"no secret for service {service}")
    return token
