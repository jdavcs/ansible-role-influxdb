#!/usr/bin/python
# -*- coding: utf-8 -*-
# MIT License (see LICENSE)

DOCUMENTATION = r"""
module: influxdb_objects
short_description: Manage InfluxDB 1.x users, databases and grants
description:
  - Talks to the InfluxDB 1.x HTTP API using only the Python standard library
    and Ansible's own module_utils; nothing needs to be installed on the target.
  - Creates the admin user on first run (auth enabled, no users yet), and
    changes its password using O(admin_password_previous).
  - Creates databases and users, and keeps each listed user's password, admin
    flag and grants in line with the arguments. Users that are not listed are
    left alone, unless O(exclusive) is set.
  - Supports check mode and diff mode. Returns the list of changes (without
    passwords) in RV(changes).
options:
  url:
    description: Base URL of the InfluxDB HTTP API.
    type: str
    default: http://localhost:8086
  validate_certs:
    description: Verify the server's TLS certificate.
    type: bool
    default: true
  ca_path:
    description: CA certificate file to verify the server's certificate.
    type: path
  admin_user:
    description: Admin user the module logs in as. Created if no users exist.
    type: str
    required: true
  admin_password:
    description: Admin password.
    type: str
    required: true
  admin_password_previous:
    description:
      - Current admin password, when O(admin_password) is a new one. Used only
        if O(admin_password) is rejected.
    type: str
  databases:
    description: Databases to create.
    type: list
    elements: str
    default: []
  users:
    description: Users other than O(admin_user).
    type: list
    elements: dict
    default: []
    suboptions:
      user_name:
        type: str
        required: true
      user_password:
        type: str
        required: true
      admin:
        type: bool
        default: false
      grants:
        description:
          - All of the user's privileges; any others are revoked. Omit to
            leave the user's privileges alone. Ignored for admin users.
        type: list
        elements: dict
        suboptions:
          database:
            type: str
            required: true
          privilege:
            description: READ, WRITE or ALL (any case).
            type: str
            required: true
  exclusive:
    description:
      - Drop existing users that are not in O(users). O(admin_user) is never
        dropped.
    type: bool
    default: false
"""

RETURN = r"""
changes:
  description: Changes made (or, in check mode, that would be made).
  returned: always
  type: list
  elements: str
  sample: ["create user telegraf", "grant WRITE on telegraf to telegraf"]
"""

import base64
import json

from urllib.error import HTTPError
from urllib.parse import urlencode

from ansible.module_utils.basic import AnsibleModule
from ansible.module_utils.urls import open_url

PRIVILEGES = {"READ": "READ", "WRITE": "WRITE", "ALL": "ALL PRIVILEGES", "ALL PRIVILEGES": "ALL PRIVILEGES"}
NO_PRIVILEGES = "NO PRIVILEGES"
BOOTSTRAP_ERROR = "create admin user first"


class InfluxDBError(Exception):
    pass


# ---------------------------------------------------------------------------
# InfluxQL quoting


def ident(name):
    """Double-quoted InfluxQL identifier."""
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def string(value):
    """Single-quoted InfluxQL string literal."""
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


# ---------------------------------------------------------------------------
# Validation and planning: pure functions, unit tested without a server


def normalize_users(admin_user, users):
    """Validate the users argument. Returns a dict: name -> user."""
    errors = []
    result = {}
    for user in users:
        name = user["user_name"]
        if ":" in name:
            errors.append("user name %r: ':' is not allowed (HTTP basic auth separator)" % name)
        if name == admin_user:
            errors.append("user %r is admin_user; do not list it in users" % name)
        if name in result:
            errors.append("user %r is listed more than once" % name)
        grants = None
        if user.get("grants") is not None:
            grants = {}
            for grant in user["grants"]:
                privilege = PRIVILEGES.get(grant["privilege"].upper())
                if privilege is None:
                    errors.append("user %r: privilege %r is not READ, WRITE or ALL" % (name, grant["privilege"]))
                if grant["database"] in grants:
                    errors.append("user %r: database %r is listed more than once" % (name, grant["database"]))
                grants[grant["database"]] = privilege
        result[name] = {
            "password": user["user_password"],
            "admin": bool(user.get("admin")),
            "grants": grants,
        }
    if ":" in admin_user:
        errors.append("admin_user %r: ':' is not allowed (HTTP basic auth separator)" % admin_user)
    if errors:
        raise ValueError("; ".join(errors))
    return result


def plan(admin_user, existing_users, existing_databases, current_grants, databases, users, bad_passwords,
         exclusive=False):
    """Work out the changes.

    existing_users: dict name -> admin (bool)
    existing_databases: list of names
    current_grants: dict name -> {database: privilege}, for users with grants
    databases: list of databases to create
    users: normalize_users() result
    bad_passwords: names of existing users whose password was rejected
    exclusive: drop existing users that are not listed (never admin_user)

    Returns a list of (description, query) tuples, in execution order.
    """
    actions = []
    for name in databases:
        if name not in existing_databases:
            actions.append(("create database %s" % name, "CREATE DATABASE %s" % ident(name)))

    for name, user in users.items():
        if name not in existing_users:
            query = "CREATE USER %s WITH PASSWORD %s" % (ident(name), string(user["password"]))
            if user["admin"]:
                query += " WITH ALL PRIVILEGES"
            actions.append(("create user %s%s" % (name, " (admin)" if user["admin"] else ""), query))
            continue
        if name in bad_passwords:
            actions.append(("set password for %s" % name,
                            "SET PASSWORD FOR %s = %s" % (ident(name), string(user["password"]))))
        if existing_users[name] != user["admin"]:
            if user["admin"]:
                actions.append(("make %s admin" % name, "GRANT ALL PRIVILEGES TO %s" % ident(name)))
            else:
                actions.append(("remove admin from %s" % name, "REVOKE ALL PRIVILEGES FROM %s" % ident(name)))

    if exclusive:
        for name in sorted(existing_users):
            if name != admin_user and name not in users:
                actions.append(("drop user %s" % name, "DROP USER %s" % ident(name)))

    for name, user in users.items():
        if user["admin"] or user["grants"] is None:
            continue
        current = current_grants.get(name, {})
        for database, privilege in user["grants"].items():
            if current.get(database, NO_PRIVILEGES) != privilege:
                actions.append(("grant %s on %s to %s" % (privilege, database, name),
                                "GRANT %s ON %s TO %s" % (privilege, ident(database), ident(name))))
        for database, privilege in sorted(current.items()):
            if privilege != NO_PRIVILEGES and database not in user["grants"]:
                actions.append(("revoke %s on %s from %s" % (privilege, database, name),
                                "REVOKE ALL ON %s FROM %s" % (ident(database), ident(name))))
    return actions


# ---------------------------------------------------------------------------
# HTTP API


class Client(object):
    def __init__(self, module):
        self.module = module
        self.url = module.params["url"].rstrip("/")

    def request(self, path, query=None, user=None, password=None, method="POST"):
        """Returns (status, parsed JSON body or None)."""
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        if user is not None:
            token = base64.b64encode(("%s:%s" % (user, password)).encode("utf-8")).decode("ascii")
            headers["Authorization"] = "Basic " + token
        data = urlencode({"q": query}) if query is not None else None
        try:
            response = open_url(
                self.url + path,
                data=data,
                method=method,
                headers=headers,
                validate_certs=self.module.params["validate_certs"],
                ca_path=self.module.params["ca_path"],
                timeout=30,
            )
            status, body = response.getcode(), response.read()
        except HTTPError as e:
            status, body = e.code, e.read()
        except Exception as e:  # connection refused, TLS errors, ...
            raise InfluxDBError("cannot reach %s: %s" % (self.url, e))
        try:
            return status, json.loads(body) if body else None
        except ValueError:
            return status, None

    def query(self, query, user, password):
        """Run a statement that must succeed. Returns its result dict."""
        status, body = self.request("/query", query, user, password)
        if status != 200:
            raise InfluxDBError("HTTP %s: %s" % (status, (body or {}).get("error", body)))
        result = body["results"][0]
        if "error" in result:
            raise InfluxDBError(result["error"])
        return result


def rows(result):
    """The values of the first series of a query result ([] if none)."""
    series = result.get("series") or [{}]
    return series[0].get("values") or []


# ---------------------------------------------------------------------------


def main():
    grant_spec = dict(database=dict(type="str", required=True), privilege=dict(type="str", required=True))
    user_spec = dict(
        user_name=dict(type="str", required=True),
        user_password=dict(type="str", required=True, no_log=True),
        admin=dict(type="bool", default=False),
        grants=dict(type="list", elements="dict", options=grant_spec),
    )
    module = AnsibleModule(
        argument_spec=dict(
            url=dict(type="str", default="http://localhost:8086"),
            validate_certs=dict(type="bool", default=True),
            ca_path=dict(type="path"),
            admin_user=dict(type="str", required=True),
            admin_password=dict(type="str", required=True, no_log=True),
            admin_password_previous=dict(type="str", no_log=True),
            databases=dict(type="list", elements="str", default=[]),
            users=dict(type="list", elements="dict", default=[], options=user_spec),
            exclusive=dict(type="bool", default=False),
        ),
        supports_check_mode=True,
    )
    p = module.params
    admin, password = p["admin_user"], p["admin_password"]
    changes = []

    def finish(**extra):
        diff = {"prepared": "\n".join(changes) + "\n"} if changes else {}
        module.exit_json(changed=bool(changes), changes=changes, diff=diff, **extra)

    try:
        users = normalize_users(admin, p["users"])
        client = Client(module)

        # Admin credentials
        status, body = client.request("/query", "SHOW USERS", admin, password)
        error = (body or {}).get("error", "")
        if status == 403 and BOOTSTRAP_ERROR in error:
            changes.append("create user %s (admin)" % admin)
            if module.check_mode:
                # Nothing else can be read until the admin exists
                changes.extend(desc for desc, _ in plan(admin, {}, [], {}, p["databases"], users, set()))
                finish()
            client.query("CREATE USER %s WITH PASSWORD %s WITH ALL PRIVILEGES" % (ident(admin), string(password)),
                         None, None)
        elif status == 401:
            previous = p["admin_password_previous"]
            if previous is None:
                module.fail_json(msg="InfluxDB rejected the password for %s. To change the admin password, set "
                                     "admin_password_previous to the current one." % admin, changes=changes)
            status, body = client.request("/query", "SHOW USERS", admin, previous)
            if status != 200:
                module.fail_json(msg="InfluxDB rejected both admin_password and admin_password_previous for %s"
                                     % admin, changes=changes)
            changes.append("set password for %s" % admin)
            if module.check_mode:
                password = previous  # read the rest with the password that works now
            else:
                client.query("SET PASSWORD FOR %s = %s" % (ident(admin), string(p["admin_password"])), admin, previous)
        elif status == 403:
            # Logged in, but SHOW USERS needs admin privilege
            module.fail_json(msg="admin_user %s is not an admin: %s" % (admin, error), changes=changes)
        elif status != 200:
            module.fail_json(msg="unexpected response from InfluxDB: HTTP %s: %s" % (status, error or body),
                             changes=changes)

        # Current state
        existing_users = dict(rows(client.query("SHOW USERS", admin, password)))
        if admin in existing_users and not existing_users[admin]:
            module.fail_json(msg="admin_user %s is not an admin" % admin, changes=changes)
        if admin not in existing_users and "create user %s (admin)" % admin not in changes:
            # Authentication disabled: credentials are not checked, so the
            # admin may not exist yet
            changes.append("create user %s (admin)" % admin)
            if not module.check_mode:
                client.query("CREATE USER %s WITH PASSWORD %s WITH ALL PRIVILEGES" % (ident(admin), string(password)),
                             admin, password)
        existing_databases = [r[0] for r in rows(client.query("SHOW DATABASES", admin, password))]

        auth_status, _ = client.request("/query", "SHOW DATABASES")
        auth_enabled = auth_status == 401
        warnings = []
        bad_passwords = set()
        for name, user in users.items():
            if name not in existing_users:
                continue
            if not auth_enabled:
                continue
            status, _ = client.request("/query", "SHOW DATABASES", name, user["password"])
            if status == 401:
                bad_passwords.add(name)
            elif status != 200:
                raise InfluxDBError("checking the password of %s: HTTP %s" % (name, status))
        if not auth_enabled and users:
            warnings.append("InfluxDB authentication is disabled: passwords of existing users cannot be "
                            "checked and are set only when a user is created.")

        current_grants = {}
        for name, user in users.items():
            if name in existing_users and not user["admin"] and user["grants"] is not None:
                current_grants[name] = dict(rows(client.query("SHOW GRANTS FOR %s" % ident(name), admin, password)))

        # Apply
        for description, query in plan(admin, existing_users, existing_databases, current_grants,
                                       p["databases"], users, bad_passwords, p["exclusive"]):
            changes.append(description)
            if not module.check_mode:
                client.query(query, admin, password)
        for warning in warnings:
            module.warn(warning)
        finish()
    except (InfluxDBError, ValueError) as e:
        module.fail_json(msg=str(e), changes=changes)


if __name__ == "__main__":
    main()
