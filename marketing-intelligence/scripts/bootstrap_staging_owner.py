"""Create the first staging owner using a password entered on the VM console."""
from getpass import getpass
import os
from pathlib import Path
import stat
import sys
from urllib.parse import urlsplit
from uuid import uuid4

from auth_service.app import db, hasher
from auth_service.identity_policy import OWNER


def main():
    if not sys.stdin.isatty() or not sys.stderr.isatty():
        raise SystemExit('Run this script from an interactive terminal.')

    credentials = Path.home() / 'marketing-stage/staging-auth/database.env'
    metadata = credentials.lstat()
    if not stat.S_ISREG(metadata.st_mode) or stat.S_IMODE(metadata.st_mode) != 0o600 or metadata.st_uid != os.getuid():
        raise SystemExit('Staging credential file must be a private, owner-readable regular file.')
    env = dict(line.split('=', 1) for line in credentials.read_text().splitlines() if '=' in line)
    uri = urlsplit(env['MI_DATABASE_URL'])
    role = 'marketing_staging_runtime'
    if uri.username != role or env.get('MI_DB_USER') != role or uri.path != '/marketing_intelligence':
        raise SystemExit('Unexpected staging database identity.')
    os.environ.update(MI_DATABASE_URL=env['MI_DATABASE_URL'], MI_DB_USER=role,
                      MI_DB_NAME='marketing_intelligence')
    with db('marketing_registration') as connection:
        if connection.execute('SELECT 1 FROM auth_users WHERE email=%s', (OWNER,)).fetchone():
            raise SystemExit('Staging owner already exists.')

    password = getpass('New staging owner password (12–256 characters): ')
    if not 12 <= len(password) <= 256 or password != getpass('Confirm staging owner password: '):
        raise SystemExit('Passwords must match and be 12–256 characters long.')
    password_hash = hasher.hash(password)

    user, organization, workspace = (str(uuid4()) for _ in range(3))
    with db('marketing_registration') as connection:
        connection.execute("SELECT pg_advisory_xact_lock(hashtextextended('staging-owner-bootstrap',0))")
        if connection.execute('SELECT 1 FROM auth_users WHERE email=%s', (OWNER,)).fetchone():
            raise SystemExit('Staging owner already exists.')
        connection.execute("SELECT set_config('app.registration_org',%s,true),set_config('app.registration_user',%s,true)",
                           (organization, user))
        connection.execute('INSERT INTO auth_users(id,email,password_hash) VALUES (%s,%s,%s)',
                           (user, OWNER, password_hash))
        connection.execute("INSERT INTO organizations(id,name) VALUES (%s,'SafeNestT Staging')", (organization,))
        connection.execute("INSERT INTO organization_members(organization_id,user_id,role) VALUES (%s,%s,'owner')",
                           (organization, user))
        connection.execute("INSERT INTO workspaces(id,organization_id,name) VALUES (%s,%s,'Marketing Staging')",
                           (workspace, organization))
    print('Staging owner created. Sign in with the new password to enroll MFA, then link Google.')


if __name__ == '__main__':
    main()
