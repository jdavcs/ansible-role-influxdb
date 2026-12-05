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
    description:
      - Databases to create. Each is a name or a dict with V(name) and,
        optionally, V(retention) (a duration such as V(30d) or V(INF)) and
        V(shard_duration).
      - With V(retention), the database's default retention policy (normally
        V(autogen)) is kept at that duration, changed in place. Without it,
        retention is left alone.
      - V(shard_duration) defaults to InfluxDB's own choice for the duration
        (1h below 2d, 1d below 180d, 7d otherwise). It is always set, because
        InfluxDB keeps the old shard duration when only the duration changes.
    type: list
    elements: raw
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
  allow_retention_decrease:
    description:
      - Allow shortening the retention of an existing database. InfluxDB then
        deletes the data older than the new duration within 30 minutes.
      - Without it, the module fails before making any change if a retention
        would be shortened. Changing only the shard duration deletes nothing
        and is always allowed.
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
uncertain:
  description: >-
    On failure, a change that was sent but whose response was lost or
    unreadable: it may or may not have been applied, and is not in changes.
  returned: when the response to a change was lost
  type: list
  elements: str
  sample: ["set password for telegraf"]
"""

import base64
import json
import re
import socket
import traceback

from urllib.error import HTTPError
from urllib.parse import urlencode

from ansible.module_utils.basic import AnsibleModule
from ansible.module_utils.urls import open_url

PRIVILEGES = {"READ": "READ", "WRITE": "WRITE", "ALL": "ALL PRIVILEGES", "ALL PRIVILEGES": "ALL PRIVILEGES"}
NO_PRIVILEGES = "NO PRIVILEGES"
BOOTSTRAP_ERROR = "create admin user first"


class InfluxDBError(Exception):
    pass


class UnknownOutcome(InfluxDBError):
    """A request may have reached InfluxDB, but its response was lost or is
    not InfluxDB's: a statement sent with it may or may not have been run."""


class RetentionDecrease(ValueError):
    def __init__(self, decreases):
        ValueError.__init__(self, "shortening a retention deletes the data older than the new duration (%s); set "
                                  "influxdb_allow_retention_decrease (the module's allow_retention_decrease) to do it"
                            % ", ".join(decreases))
        self.decreases = decreases


class MayHaveApplied(InfluxDBError):
    def __init__(self, description, cause):
        InfluxDBError.__init__(self, "%s may have been applied (%s); rerun to see the current state"
                               % (description, cause))
        self.description = description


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


NS = {"ns": 1, "u": 10**3, "us": 10**3, "\u00b5s": 10**3, "ms": 10**6, "s": 10**9,
      "m": 60 * 10**9, "h": 3600 * 10**9, "d": 86400 * 10**9, "w": 7 * 86400 * 10**9}
DURATION_RE = re.compile(r"(\d+)(ns|us|\u00b5s|u|ms|s|m|h|d|w)")
HOUR, DAY = NS["h"], NS["d"]


def parse_duration(value):
    """InfluxQL (30d, 1w2d, INF) or Go (720h0m0s) duration, in nanoseconds.
    0 means infinite."""
    value = str(value).strip()
    if value.upper() == "INF":
        return 0
    if not value or DURATION_RE.sub("", value):
        raise ValueError("%r is not a duration (examples: 1h, 30d, 1w2d, INF)" % value)
    return sum(int(n) * NS[unit] for n, unit in DURATION_RE.findall(value))


def format_duration(ns):
    """Duration literal for queries."""
    if ns == 0:
        return "INF"
    if ns % NS["s"] == 0:
        return "%ds" % (ns // NS["s"])
    return "%dns" % ns


def human_duration(ns):
    if ns == 0:
        return "INF"
    for unit in ("d", "h", "m", "s"):
        if ns % NS[unit] == 0:
            return "%d%s" % (ns // NS[unit], unit)
    return "%dns" % ns


def default_shard_duration(duration):
    """InfluxDB's shard group duration for a retention duration."""
    if duration == 0 or duration >= 180 * DAY:
        return 7 * DAY
    if duration >= 2 * DAY:
        return DAY
    return HOUR


def line_break(value):
    return "\n" in value or "\r" in value


def normalize_databases(databases):
    """Validate the databases argument. Returns an ordered dict: name -> None
    (retention not managed) or {duration, shard, text} in nanoseconds."""
    errors = []
    result = {}
    for entry in databases:
        if isinstance(entry, dict):
            unknown = set(entry) - {"name", "retention", "shard_duration"}
            if unknown:
                errors.append("database %r: unknown key(s) %s" % (entry.get("name"), ", ".join(sorted(unknown))))
            name = entry.get("name")
        else:
            entry, name = {}, entry
        if not isinstance(name, str) or not name:
            errors.append("database entry %r has no name" % (entry or name,))
            continue
        if line_break(name):
            errors.append("database name %r contains a line break" % name)
        if name in result:
            errors.append("database %r is listed more than once" % name)
        retention = None
        if entry.get("retention") is not None:
            try:
                duration = parse_duration(entry["retention"])
                if entry.get("shard_duration") is not None:
                    shard = parse_duration(entry["shard_duration"])
                else:
                    shard = default_shard_duration(duration)
                if 0 < duration < HOUR:
                    errors.append("database %r: retention must be at least 1h or INF" % name)
                elif shard < HOUR:
                    # InfluxDB rounds a shorter one up to 1h (and takes 0 for its default)
                    errors.append("database %r: shard_duration must be at least 1h" % name)
                elif duration and shard > duration:
                    errors.append("database %r: shard_duration is longer than retention" % name)
                else:
                    retention = {"duration": duration, "shard": shard,
                                 "text": "%s, shard %s" % (human_duration(duration), human_duration(shard))}
            except ValueError as e:
                errors.append("database %r: %s" % (name, e))
        elif entry.get("shard_duration") is not None:
            errors.append("database %r: shard_duration without retention" % name)
        result[name] = retention
    if errors:
        raise ValueError("; ".join(errors))
    return result


def normalize_users(admin_user, users):
    """Validate the users argument. Returns a dict: name -> user."""
    errors = []
    result = {}
    for user in users:
        name = user["user_name"]
        if not name:
            errors.append("empty user name in users")
        elif line_break(name):
            errors.append("user name %r contains a line break" % name)
        if line_break(user["user_password"]):
            errors.append("password of user %r contains a line break (a password file's trailing newline?)" % name)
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
                if not grant["database"] or line_break(grant["database"]):
                    errors.append("user %r: empty database, or one with a line break, in grants" % name)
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
    if not admin_user:
        errors.append("admin_user is empty")
    elif line_break(admin_user):
        errors.append("admin_user %r contains a line break" % admin_user)
    if ":" in admin_user:
        errors.append("admin_user %r: ':' is not allowed (HTTP basic auth separator)" % admin_user)
    if errors:
        raise ValueError("; ".join(errors))
    return result


def plan(admin_user, existing_users, existing_databases, current_grants, databases, users, bad_passwords,
         exclusive=False, current_retention=None, allow_retention_decrease=False, check_grants=True):
    """Work out the changes.

    existing_users: dict name -> admin (bool)
    existing_databases: list of names
    current_grants: dict name -> {database: privilege}, for users with grants
    databases: normalize_databases() result
    users: normalize_users() result
    bad_passwords: names of existing users whose password was rejected
    exclusive: drop existing users that are not listed (never admin_user)
    current_retention: dict name -> (policy name, duration, shard duration)
        of the default retention policy, for existing databases with retention
    allow_retention_decrease: allow shortening a retention, which deletes
        data; otherwise raise ValueError listing the decreases
    check_grants: raise ValueError for grants on databases that neither
        exist nor are created (off when the existing ones cannot be read)

    Returns a list of (description, query) tuples, in execution order.
    """
    if check_grants:
        available = set(existing_databases) | set(databases)
        unknown = sorted("%s (user %s)" % (database, name) for name, user in users.items()
                         if not user["admin"] and user["grants"]
                         for database in user["grants"] if database not in available)
        if unknown:
            raise ValueError("grants on databases that do not exist; add them to influxdb_databases: %s"
                             % ", ".join(unknown))

    actions = []
    decreases = []
    current_retention = current_retention or {}
    for name, retention in databases.items():
        if name not in existing_databases:
            if retention is None:
                actions.append(("create database %s" % name, "CREATE DATABASE %s" % ident(name)))
            else:
                actions.append(("create database %s (retention %s)" % (name, retention["text"]),
                                "CREATE DATABASE %s WITH DURATION %s SHARD DURATION %s"
                                % (ident(name), format_duration(retention["duration"]),
                                   format_duration(retention["shard"]))))
        elif retention is not None:
            policy, duration, shard = current_retention[name]
            if (duration, shard) != (retention["duration"], retention["shard"]):
                if retention["duration"] != 0 and (duration == 0 or retention["duration"] < duration):
                    decreases.append("%s from %s to %s" % (name, human_duration(duration),
                                                          human_duration(retention["duration"])))
                actions.append(("set retention of %s to %s" % (name, retention["text"]),
                                "ALTER RETENTION POLICY %s ON %s DURATION %s SHARD DURATION %s"
                                % (ident(policy), ident(name), format_duration(retention["duration"]),
                                   format_duration(retention["shard"]))))
    if decreases and not allow_retention_decrease:
        raise RetentionDecrease(decreases)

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
        """Returns (status, body as a dict). A body that is not a JSON object
        (an error page from a proxy, an empty body) becomes {"error": <its start>}."""
        status, raw = self.send(path, query, user, password, method)
        body = json_object(raw)
        if body is None:
            body = {"error": shorten(text(raw).strip()) if raw else "empty response"}
        elif "error" in body and not isinstance(body["error"], str):
            body["error"] = shorten(body["error"])  # callers search it
        return status, body

    def send(self, path, query, user, password, method):
        """Returns (status, raw body)."""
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
                timeout=30,
                # The API is on this host: a proxy from the environment would
                # get the credentials, and InfluxDB does not redirect
                use_proxy=False,
                follow_redirects="none",
            )
            status, body = response.getcode(), response.read()
        except HTTPError as e:
            try:
                status, body = e.code, e.read()
            except Exception as read_error:
                raise UnknownOutcome("HTTP %s from %s, then: %s" % (e.code, self.url, read_error))
        except Exception as e:
            if not_sent(e):
                raise InfluxDBError("cannot reach %s: %s" % (self.url, e))
            # timeout, reset connection, ...: the request may have arrived
            raise UnknownOutcome("no response from %s: %s" % (self.url, e))
        return status, body

    def query(self, query, user, password):
        """Run a statement that must succeed. Returns its result dict.

        Raises InfluxDBError if InfluxDB refused it, UnknownOutcome if the
        response does not say."""
        status, raw = self.send("/query", query, user, password, "POST")
        body = json_object(raw)
        if status != 200:
            error = body.get("error") if body is not None else None
            if 400 <= status < 500 and isinstance(error, str) and error:
                raise InfluxDBError("HTTP %s: %s" % (status, shorten(error)))
            # A 5xx (e.g. a proxy's 502 or 504) or a response that does not
            # say why: InfluxDB may have run the statement
            raise UnknownOutcome("unexpected response from InfluxDB: HTTP %s: %s"
                                 % (status, shorten(text(raw).strip() or "empty response")))
        results = (body or {}).get("results")
        if not isinstance(results, list) or not results or not isinstance(results[0], dict):
            raise UnknownOutcome("unexpected response from InfluxDB: %s"
                                 % shorten(text(raw).strip() or "empty response"))
        result = results[0]
        if "error" in result:
            raise InfluxDBError(result["error"])
        return result


def shorten(value, limit=200):
    text = value if isinstance(value, str) else repr(value)
    return text if len(text) <= limit else text[:limit] + "..."


def text(raw):
    return raw.decode("utf-8", "replace") if isinstance(raw, bytes) else (raw or "")


def json_object(raw):
    """A response body's JSON object, or None if it holds something else."""
    try:
        data = json.loads(text(raw)) if raw else None
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def not_sent(error):
    """Whether a request failed before anything was sent."""
    reason = getattr(error, "reason", error)
    return isinstance(reason, (ConnectionRefusedError, socket.gaierror))


def valid_result(body):
    """The result of a well-formed, successful response body, or None."""
    results = body.get("results")
    if isinstance(results, list) and results and isinstance(results[0], dict) and "error" not in results[0]:
        return results[0]
    return None


def apply(client, statements, applied):
    """Run (description, query, login user, login password) statements in
    order, appending each description to applied once InfluxDB has run it."""
    for description, query, user, password in statements:
        try:
            client.query(query, user, password)
        except UnknownOutcome as e:
            raise MayHaveApplied(description, e)
        applied.append(description)


def records(result):
    """The first series of a query result as a list of dicts."""
    series = (result.get("series") or [{}])[0]
    return [dict(zip(series.get("columns", []), row)) for row in series.get("values") or []]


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
            admin_user=dict(type="str", required=True),
            admin_password=dict(type="str", required=True, no_log=True),
            admin_password_previous=dict(type="str", no_log=True),
            databases=dict(type="list", elements="raw", default=[]),
            users=dict(type="list", elements="dict", default=[], options=user_spec),
            exclusive=dict(type="bool", default=False),
            allow_retention_decrease=dict(type="bool", default=False),
        ),
        supports_check_mode=True,
    )
    p = module.params
    admin, password = p["admin_user"], p["admin_password"]
    changes = []  # applied or, in check mode, planned
    applied = []  # reported on failure
    # Admin changes found while reading, applied with the plan so that a
    # refused plan changes nothing: (description, query, login user, login password)
    admin_queries = []

    def fail(msg, **extra):
        module.fail_json(msg=msg, changed=bool(applied), changes=applied, **extra)

    def finish(**extra):
        diff = {"prepared": "\n".join(changes) + "\n"} if changes else {}
        module.exit_json(changed=bool(changes), changes=changes, diff=diff, **extra)

    try:
        for option in ("admin_password", "admin_password_previous"):
            if p[option] is not None and line_break(p[option]):
                raise ValueError("%s contains a line break (a password file's trailing newline?)" % option)
        users = normalize_users(admin, p["users"])
        databases = normalize_databases(p["databases"])
        client = Client(module)

        # Admin credentials
        status, body = client.request("/query", "SHOW USERS", admin, password)
        error = body.get("error", "")
        users_result = valid_result(body) if status == 200 else None
        admin_created = False
        if status == 403 and BOOTSTRAP_ERROR in error:
            changes.append("create user %s (admin)" % admin)
            admin_created = True
            if module.check_mode:
                # Nothing else can be read until the admin exists
                module.warn("InfluxDB has no admin user yet, so its databases, users and retention cannot be "
                            "read: check mode lists all of them as new. Existing ones are kept.")
                changes.extend(desc for desc, _ in plan(admin, {}, [], {}, databases, users, set(),
                                                        check_grants=False, allow_retention_decrease=True))
                finish()
            apply(client, [("create user %s (admin)" % admin,
                            "CREATE USER %s WITH PASSWORD %s WITH ALL PRIVILEGES" % (ident(admin), string(password)),
                            None, None)], applied)
        elif status == 401:
            previous = p["admin_password_previous"]
            if previous is None:
                fail("InfluxDB rejected the password for %s. To change the admin password, set "
                     "influxdb_admin_password_previous (the module's admin_password_previous) to the current one."
                     % admin)
            status, body = client.request("/query", "SHOW USERS", admin, previous)
            if status == 401:
                fail("InfluxDB rejected both admin_password and admin_password_previous for %s" % admin)
            elif status == 403:
                fail("admin_user %s is not an admin: %s" % (admin, body.get("error", "")))
            elif status != 200:
                raise InfluxDBError("unexpected response from InfluxDB, checking admin_password_previous: HTTP %s: %s"
                                    % (status, shorten(body.get("error", body))))
            users_result = valid_result(body)
            changes.append("set password for %s" % admin)
            admin_queries.append(("set password for %s" % admin,
                                  "SET PASSWORD FOR %s = %s" % (ident(admin), string(p["admin_password"])),
                                  admin, previous))
            password = previous  # read the rest with the password that works now
        elif status == 403:
            # Logged in, but SHOW USERS needs admin privilege
            fail("admin_user %s is not an admin: %s" % (admin, error))
        elif status != 200:
            fail("unexpected response from InfluxDB: HTTP %s: %s" % (status, shorten(error or body)))

        # Current state
        if users_result is None:
            users_result = client.query("SHOW USERS", admin, password)
        existing_users = dict(rows(users_result))
        if admin in existing_users and not existing_users[admin]:
            fail("admin_user %s is not an admin" % admin)
        if admin not in existing_users and not admin_created:
            # Authentication disabled: credentials are not checked, so the
            # admin may not exist yet
            changes.append("create user %s (admin)" % admin)
            admin_queries.append(("create user %s (admin)" % admin,
                                  "CREATE USER %s WITH PASSWORD %s WITH ALL PRIVILEGES"
                                  % (ident(admin), string(password)), admin, password))
        existing_databases = [r[0] for r in rows(client.query("SHOW DATABASES", admin, password))]

        auth_status, auth_body = client.request("/query", "SHOW DATABASES")
        if auth_status == 401:
            auth_enabled = True
        elif auth_status == 200 and isinstance(auth_body.get("results"), list):
            auth_enabled = False
        else:
            # Not "disabled": that would skip the password checks
            raise InfluxDBError("unexpected response from InfluxDB, checking whether authentication is enabled: "
                                "HTTP %s: %s" % (auth_status, shorten(auth_body.get("error", auth_body))))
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
        if not auth_enabled:
            warnings.append("InfluxDB authentication is disabled: passwords of existing users, the admin's "
                            "included, cannot be checked and are set only when a user is created.")
            if p["admin_password_previous"] is not None:
                warnings.append("influxdb_admin_password_previous is ignored while authentication is disabled.")

        current_retention = {}
        for name, retention in databases.items():
            if name in existing_databases and retention is not None:
                result = client.query("SHOW RETENTION POLICIES ON %s" % ident(name), admin, password)
                for policy in records(result):
                    if policy.get("default"):
                        current_retention[name] = (policy["name"], parse_duration(policy["duration"]),
                                                   parse_duration(policy["shardGroupDuration"]))
                if name not in current_retention:
                    raise InfluxDBError("database %s has no default retention policy" % name)

        current_grants = {}
        for name, user in users.items():
            if name in existing_users and not user["admin"] and user["grants"] is not None:
                current_grants[name] = dict(rows(client.query("SHOW GRANTS FOR %s" % ident(name), admin, password)))

        args = (admin, existing_users, existing_databases, current_grants, databases, users, bad_passwords,
                p["exclusive"], current_retention)
        try:
            actions = plan(*args, allow_retention_decrease=p["allow_retention_decrease"])
        except RetentionDecrease as e:
            if not module.check_mode:
                raise
            # Show the decrease, so that it can be checked before allowing it
            warnings.append("A run that is not in check mode fails: %s" % e)
            actions = plan(*args, allow_retention_decrease=True)
        changes.extend(description for description, _ in actions)

        # Apply
        if not module.check_mode:
            password = p["admin_password"]
            apply(client, admin_queries + [(description, query, admin, password) for description, query in actions],
                  applied)
        for warning in warnings:
            module.warn(warning)
        finish()
    except MayHaveApplied as e:
        fail(str(e), uncertain=[e.description])
    except (InfluxDBError, ValueError) as e:
        fail(str(e))
    except Exception as e:  # a response of an unexpected shape, or a bug: still report what was applied
        fail("unexpected error: %s: %s" % (type(e).__name__, e), exception=traceback.format_exc())


if __name__ == "__main__":
    main()
