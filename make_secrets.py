"""Run this on your own computer to make the values Render needs:

    python make_secrets.py

It prints ADMIN_PASSWORD_HASH and SECRET_KEY. Paste them into the Render
dashboard (never commit them). Your plain password is never stored anywhere.
"""
import getpass
import secrets

from werkzeug.security import generate_password_hash

password = getpass.getpass("Choose an admin password (at least 12 characters): ")
if len(password) < 12:
    raise SystemExit("Too short. Use at least 12 characters.")
if password != getpass.getpass("Type it again: "):
    raise SystemExit("Passwords did not match.")

print()
print("ADMIN_PASSWORD_HASH=" + generate_password_hash(password))
print("SECRET_KEY=" + secrets.token_hex(32))
