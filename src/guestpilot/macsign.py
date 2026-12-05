"""Host-side code signing for the macOS helper binary.

macOS grants Accessibility / Screen Recording to a code signature; an ad-hoc one changes with
every build and loses the grant on each update. Signing happens on the host with hardened runtime
so the signing identity's private key never leaves the host.
"""

import os
import secrets
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path

from . import utm

_LOCK = threading.Lock()
_IDENTITY = "guestpilot-agent"
_OPENSSL = "/usr/bin/openssl"  # Homebrew OpenSSL 3 PKCS#12 output does not import into macOS keychains
_CONF = (
    "[req]\ndistinguished_name=dn\nx509_extensions=ext\nprompt=no\n"
    "[dn]\nCN=guestpilot-agent\n"
    "[ext]\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=critical,codeSigning\nbasicConstraints=critical,CA:false\n"
)


def _run(step: str, cmd: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True)
    except OSError as e:
        raise utm.UtmError(f"host-side signing failed: {step}: {str(e)[:200]}") from None
    if r.returncode != 0:
        msg = (r.stderr or r.stdout or f"exit {r.returncode}").strip()
        raise utm.UtmError(f"host-side signing failed: {step}: {msg[:200]}")
    return r


def _keychain_password(state: Path) -> str:
    pass_path = state / "sign.keychain-pass"
    try:
        pw = pass_path.read_text().strip()
        if pw:
            return pw
    except FileNotFoundError:
        pass
    pw = secrets.token_hex(32)
    tmp = tempfile.NamedTemporaryFile(mode="w", dir=state, prefix="sign.keychain-pass.", delete=False, encoding="utf-8")
    try:
        os.chmod(tmp.name, 0o600)
        tmp.write(pw)
        tmp.close()
        os.replace(tmp.name, pass_path)
    except BaseException:
        tmp.close()
        Path(tmp.name).unlink(missing_ok=True)
        raise
    return pw


def _ensure_identity(kc: Path, pw: str) -> None:
    try:
        found = subprocess.run(["security", "find-identity", "-p", "codesigning", str(kc)], capture_output=True, text=True)
    except OSError as e:
        raise utm.UtmError(f"host-side signing failed: security find-identity: {str(e)[:200]}") from None
    if found.returncode == 0 and _IDENTITY in (found.stdout or ""):
        return
    with tempfile.TemporaryDirectory() as d:
        td = Path(d)
        cnf, key, cert, p12 = td / "o.cnf", td / "k.pem", td / "c.pem", td / "c.p12"
        cnf.write_text(_CONF)
        _run(
            "openssl req",
            [_OPENSSL, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out", str(cert), "-days", "3650", "-config", str(cnf)],
        )
        _run(
            "openssl pkcs12",
            [_OPENSSL, "pkcs12", "-export", "-inkey", str(key), "-in", str(cert), "-out", str(p12), "-passout", "pass:x"],
        )
        kc.unlink(missing_ok=True)
        # Passwords go to `security` via argv (host-local, our own user); that is acceptable here.
        _run("security create-keychain", ["security", "create-keychain", "-p", pw, str(kc)])
        _run("security set-keychain-settings", ["security", "set-keychain-settings", str(kc)])
        _run("security import", ["security", "import", str(p12), "-k", str(kc), "-P", "x", "-T", "/usr/bin/codesign"])
        _run(
            "security set-key-partition-list",
            ["security", "set-key-partition-list", "-S", "apple-tool:,apple:,codesign:", "-s", "-k", pw, str(kc)],
        )


def signed_copy(src: Path) -> Path:
    """Return `src` if already Developer-ID signed, else a host-signed copy with hardened runtime."""
    try:
        dvv = subprocess.run(["codesign", "-dvv", str(src)], capture_output=True, text=True)
    except OSError as e:
        raise utm.UtmError(f"host-side signing failed: codesign -dvv: {str(e)[:200]}") from None
    if dvv.returncode == 0 and "Authority=Developer ID" in ((dvv.stdout or "") + (dvv.stderr or "")):
        return src
    state = utm.state_dir()
    kc = state / "sign.keychain-db"
    with _LOCK:
        pw = _keychain_password(state)
        _ensure_identity(kc, pw)
        _run("security unlock-keychain", ["security", "unlock-keychain", "-p", pw, str(kc)])
    fd, tmp_name = tempfile.mkstemp(dir=state, prefix=f"{src.name}.")
    os.close(fd)
    copy = Path(tmp_name)
    try:
        shutil.copyfile(src, copy)
        os.chmod(copy, 0o700)
        _run("codesign", ["codesign", "--force", "--options", "runtime", "--keychain", str(kc), "-s", _IDENTITY, str(copy)])
    except BaseException:
        copy.unlink(missing_ok=True)
        raise
    return copy
