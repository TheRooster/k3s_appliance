"""Create or update an admin UI user with role admin. Usage: ADMIN_PASSWORD=... python3 -m app.create_user USERNAME
The password comes from the environment so it never appears in the process list. An existing user keeps their
roles and gets admin added."""
import os
import sys

from werkzeug.security import generate_password_hash

from .db import connect


def main():
    if len(sys.argv) != 2:
        sys.exit("usage: ADMIN_PASSWORD=... python3 -m app.create_user USERNAME")
    username, password = sys.argv[1], os.environ.get("ADMIN_PASSWORD", "")
    if len(password) < 8:
        sys.exit("ADMIN_PASSWORD must hold at least 8 characters")
    conn = connect()
    with conn, conn.cursor() as cur:
        cur.execute(
            """INSERT INTO admin_users (username, password_hash) VALUES (%s, %s)
               ON CONFLICT (username) DO UPDATE SET password_hash = EXCLUDED.password_hash,
                                                 sessions_valid_after = now()""",
            (username, generate_password_hash(password)))
        cur.execute("INSERT INTO user_roles (username, role) VALUES (%s, 'admin') ON CONFLICT DO NOTHING", (username,))
    print("admin user %s stored" % username)


if __name__ == "__main__":
    main()
