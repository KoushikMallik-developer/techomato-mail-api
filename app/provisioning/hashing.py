"""Dovecot-compatible password hashes for virtual_users.password."""

import warnings

from app.core.security import hash_password, verify_password

with warnings.catch_warnings():
    warnings.simplefilter("ignore", DeprecationWarning)
    # shortcut: stdlib `crypt` is removed in Python 3.13; the image pins 3.12. Switch to ARGON2ID
    # (or a maintained SHA512-crypt library) before upgrading Python.
    import crypt

# Written over a mailbox's password to block logins while keeping the row and its Maildir.
# "!" is not a valid crypt salt, so Dovecot can never verify anything against it.
DISABLED_HASH = "{CRYPT}!disabled-by-email"


def mailbox_password_hash(plain: str, scheme: str, app_hash: str | None = None) -> str:
    """`app_hash` (the app's Argon2id hash of the same password) is reused for ARGON2ID."""
    if scheme == "ARGON2ID":
        return "{ARGON2ID}" + (app_hash or hash_password(plain))
    if scheme == "SHA512-CRYPT":
        # glibc $6$ with 100k rounds; Dovecot reads the rounds from the hash.
        return "{SHA512-CRYPT}" + crypt.crypt(plain, crypt.mksalt(crypt.METHOD_SHA512, rounds=100_000))
    raise ValueError(f"unsupported mailbox password scheme {scheme!r}")


def verify_mailbox_hash(plain: str, stored: str) -> bool:
    """Same check Dovecot performs; used to self-test hashes before they are written."""
    if stored.startswith("{ARGON2ID}"):
        return verify_password(plain, stored.removeprefix("{ARGON2ID}"))
    if stored.startswith("{SHA512-CRYPT}"):
        digest = stored.removeprefix("{SHA512-CRYPT}")
        return crypt.crypt(plain, digest) == digest
    return False
