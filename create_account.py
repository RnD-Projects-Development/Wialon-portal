"""
Create a portal account, or reset an account's password
=======================================================
There is no sign-up page: accounts are made here. The password is typed at a hidden prompt, so it never
lands in shell history or on screen.

  python create_account.py --username unilever_ops --client unilever [--email a@b.com] [--name "Ops"]
  python create_account.py --username unilever_ops --reset-password

Resetting a password signs out every device still using the old one.
Needs SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY (or SUPABASE_KEY) in .env.
"""

import argparse
import getpass
import sys

import auth


def _ask_password():
    password = getpass.getpass("Password: ")
    if len(password) < auth.MIN_PASSWORD_LENGTH:
        sys.exit(f"Password must be at least {auth.MIN_PASSWORD_LENGTH} characters.")
    if getpass.getpass("Confirm password: ") != password:
        sys.exit("Passwords do not match.")
    return password


def main():
    p = argparse.ArgumentParser(description="Create a portal account or reset its password.")
    p.add_argument("--username", required=True)
    p.add_argument("--client", choices=sorted(auth.CLIENTS), help="which portal the account opens")
    p.add_argument("--email")
    p.add_argument("--name", default="")
    p.add_argument("--reset-password", action="store_true", help="set a new password on an existing account")
    a = p.parse_args()

    username = auth.normalize_username(a.username)
    if not auth.valid_username(username):
        sys.exit("Username must be 3-30 characters: letters, digits, underscore and dot only.")
    existing = auth.STORE.find("username", username)

    if a.reset_password:
        if not existing:
            sys.exit(f"No account named {username}.")
        auth.STORE.set_password(existing["id"], auth.hash_password(_ask_password()))
        print(f"Password updated for {existing['username']}. Other devices are signed out.")
        return

    if not a.client:
        sys.exit(f"--client is required when creating an account ({', '.join(sorted(auth.CLIENTS))}).")
    if existing:
        sys.exit(f"Username {username} is already taken.")
    email = auth.normalize_email(a.email) if a.email else None
    if email is not None:
        if not auth.valid_email(email):
            sys.exit("That email address is not valid.")
        if auth.STORE.find("email", email):
            sys.exit(f"Email {email} is already registered.")

    row = auth.STORE.create({
        "username": username, "email": email, "name": a.name.strip(), "client": a.client,
        "password_hash": auth.hash_password(_ask_password()),
    })
    print(f"Created {row['username']} ({row['client']}) - id {row['id']}")


if __name__ == "__main__":
    main()
