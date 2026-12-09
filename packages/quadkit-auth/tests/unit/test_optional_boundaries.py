"""Optional-dependency boundaries: core imports without extras, hints with extras.

Base install carries no typer/authlib/pysaml2/xmlsec/ldap3. Core auth
(root, JWT, authz, User model) must import with all of those blocked, and
each extra-gated surface must fail with an install hint naming its extra
instead of a bare ImportError/AttributeError.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

PACKAGE_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = PACKAGE_ROOT / "src"

_PROBE = """
import asyncio
import sys

class Blocker:
    def __init__(self, *names):
        self.names = names
    def find_module(self, name, path=None):
        if name.split(".")[0] in self.names:
            return self
        return None
    def load_module(self, name):
        raise ImportError(f"blocked for minimal-install proof: {name}")

BLOCKED = ("typer", "authlib", "saml2", "xmlsec", "ldap3", "httpx")
sys.meta_path.insert(0, Blocker(*BLOCKED))
for _m in BLOCKED:
    sys.modules.pop(_m, None)

import quadkit.auth  # noqa: F401
from quadkit.auth.authn.jwt import JWTTokenManager  # noqa: F401
from quadkit.auth.authz.service import AuthorizationService  # noqa: F401
from quadkit.auth.models.user import User  # noqa: F401
print("core imports OK")

def expect_import_error(fn, needle):
    try:
        fn()
    except ImportError as exc:
        assert needle in str(exc), f"hint missing {needle!r}: {exc}"
        print(f"hint OK: {needle}")
        return
    raise AssertionError(f"no ImportError for {needle}")

expect_import_error(
    lambda: __import__("quadkit.auth.cli.commands"), "quadkit-auth[cli]"
)

from quadkit.auth.authn.ldap import LDAPManager
expect_import_error(lambda: LDAPManager(providers={}), "quadkit-auth[ldap]")

from quadkit.auth.authn.saml import SAMLManager
expect_import_error(lambda: SAMLManager(providers={}), "quadkit-auth[saml]")

from quadkit.auth.authn.oauth2 import OAuth2Manager
try:
    asyncio.run(OAuth2Manager(providers={}).get_authorization_url("x"))
    raise AssertionError("oauth2 no-op did not raise")
except RuntimeError as exc:
    assert "quadkit-auth[oauth2]" in str(exc), exc
    print("hint OK: quadkit-auth[oauth2]")

from quadkit.auth.authn.google_oauth import GoogleOAuthService
async def _go():
    svc = GoogleOAuthService(client_id="x")
    await svc._request_json("GET", "https://example.com")
expect_import_error(lambda: asyncio.run(_go()), "pip install httpx")
"""


def _run_probe() -> subprocess.CompletedProcess[str]:
    """Run the minimal-install probe in a fresh interpreter."""
    import os

    full_env = dict(os.environ)
    full_env["PYTHONPATH"] = str(SRC_ROOT) + os.pathsep + full_env.get(
        "PYTHONPATH", ""
    )
    return subprocess.run(
        [sys.executable, "-c", _PROBE],
        capture_output=True,
        text=True,
        cwd=str(PACKAGE_ROOT),
        env=full_env,
        timeout=120,
    )


def test_minimal_install_core_imports() -> None:
    """Core auth imports with all optional deps blocked."""
    proc = _run_probe()
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert "core imports OK" in proc.stdout


@pytest.mark.parametrize(
    "needle",
    [
        "quadkit-auth[cli]",
        "quadkit-auth[ldap]",
        "quadkit-auth[saml]",
        "quadkit-auth[oauth2]",
        "pip install httpx",
    ],
)
def test_missing_extra_hint(needle: str) -> None:
    """Each extra-gated surface names its install hint when blocked."""
    proc = _run_probe()
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert f"hint OK: {needle}" in proc.stdout
