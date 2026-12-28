"""Who may use the app's page: a private key that stays in ~/.baton, and codes that let a browser in once.

The key never leaves that folder. The browser's cookie is made from it, so it lasts across restarts of Chrome, the Mac
and baton, until `baton app --sign-out` makes another key. `baton app` opens the page with a code in the address: it
works once and for a minute, so a copy left in the browser's history is worth nothing. A code is saved only as its hash,
as an empty file. Using one is deleting that file, which only one request can do, also after a restart.
"""
import hashlib
import hmac
import os
import secrets
import time

from . import runs

CODE_SECONDS = 60


def folder():
    where = runs.home() / "app"
    where.mkdir(parents=True, exist_ok=True, mode=0o700)
    return where


def key(make=False):
    """The key, or None when there's none yet (or it's damaged) and make is off."""
    path = folder() / "key"
    for _ in range(2):
        try:
            found = path.read_text().strip()
        except (OSError, ValueError):
            found = ""
        if len(found) >= 40:
            return found
        if not make:
            return None
        new_key(only_if_none=not path.exists())
    raise OSError(f"can't make a sign-in key in {path}")


def new_key(only_if_none=False):
    """Swapped in whole, so nobody reads half a key. With only_if_none, another baton that was quicker wins."""
    path, fresh = folder() / "key", folder() / f"key.{secrets.token_hex(4)}"
    with os.fdopen(os.open(fresh, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        f.write(secrets.token_urlsafe(32) + "\n")
    try:
        if only_if_none:
            os.link(fresh, path)
        else:
            os.replace(fresh, path)
    except FileExistsError:
        pass
    finally:
        fresh.unlink(missing_ok=True)


def cookie():
    """What a signed-in browser holds. It's made from the key, so it can't be turned back into it."""
    found = key()
    return found and hmac.new(found.encode(), b"baton app cookie", hashlib.sha256).hexdigest()


def fits(given):
    """Whether this is the cookie. The key is read each time, so signing out counts at once."""
    right = cookie()
    return bool(right) and hmac.compare_digest(given.encode(errors="replace"), right.encode())


def codes():
    where = folder() / "codes"
    where.mkdir(exist_ok=True, mode=0o700)
    return where


def new_code():
    """A code for one sign-in. Whoever can write in ~/.baton can make one, and nobody else."""
    key(make=True)
    for old in codes().iterdir():
        try:
            if time.time() - old.stat().st_mtime > CODE_SECONDS:
                old.unlink()
        except OSError:
            pass  # used in between
    code = secrets.token_urlsafe(24)
    os.close(os.open(codes() / _name(code), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    return code


def use(code):
    """Whether this code lets its browser in. Asking uses it up."""
    path = codes() / _name(code)
    try:
        age = time.time() - path.stat().st_mtime
        path.unlink()  # only one request can
    except OSError:
        return False
    return -5 <= age <= CODE_SECONDS  # -5: the clock may be set back a little, not a lot


def sign_out():
    new_key()
    for code in codes().iterdir():
        code.unlink(missing_ok=True)


def _name(code):
    return hashlib.sha256(code.encode(errors="replace")).hexdigest()
