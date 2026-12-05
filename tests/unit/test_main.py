"""Tests of influxdb_objects.main() against a fake InfluxDB (no server needed).

Run from the role directory: python -m unittest discover -s tests/unit
"""
import json
import os
import re
import sys
import unittest
from contextlib import contextmanager
from unittest import mock

from ansible.module_utils import basic

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "library"))

import influxdb_objects  # noqa: E402
from influxdb_objects import UnknownOutcome  # noqa: E402

try:
    from ansible.module_utils.testing import patch_module_args
except ImportError:  # ansible-core < 2.19
    @contextmanager
    def patch_module_args(args):
        old = basic._ANSIBLE_ARGS
        basic._ANSIBLE_ARGS = json.dumps({"ANSIBLE_MODULE_ARGS": args}).encode()
        try:
            yield
        finally:
            basic._ANSIBLE_ARGS = old


BOOTSTRAP = "error authorizing query: create admin user first or disable authentication"
NAME = r'"((?:[^"\\]|\\.)*)"'
VALUE = r"'((?:[^'\\]|\\.)*)'"
DURATION = r"(INF|\d+s)"


def unquote(text):
    return re.sub(r"\\(.)", r"\1", text)


def go_duration(literal):
    """A duration literal of the module's queries as SHOW shows it."""
    if literal == "INF":
        return "0s"
    seconds = int(literal[:-1])
    return "%dh%dm%ds" % (seconds // 3600, seconds % 3600 // 60, seconds % 60)


def series(columns, values):
    return {"results": [{"statement_id": 0, "series": [{"columns": columns, "values": values}]}]}


OK = {"results": [{"statement_id": 0}]}


class FakeInfluxDB(object):
    """Runs the statements the module sends, with InfluxDB 1.x's auth rules."""

    def __init__(self, auth=True):
        self.auth = auth
        self.users = {}  # name -> {"password", "admin"}
        self.databases = {}  # name -> [policy, duration, shard duration], as SHOW shows them
        self.grants = {}  # user -> {database: privilege}
        self.statements = []  # every statement that changed something
        self.queries = []  # every statement
        self.faults = []

    def add_user(self, name, password, admin=False):
        self.users[name] = {"password": password, "admin": admin}

    def add_database(self, name, duration="0s", shard="168h0m0s"):
        self.databases[name] = ["autogen", duration, shard]

    def fault(self, pattern, status=None, body=b"", applied=False, error=None, **login):
        """The next statement matching pattern (and login: user=, password=)
        gets this response instead: (status, body), or error raised.
        applied: run the statement first."""
        self.faults.append((re.compile(pattern), status, body, applied, error, login))

    def send(self, path, query, user, password, method):
        self.queries.append(query)
        for i, (pattern, status, body, applied, error, login) in enumerate(self.faults):
            sent = {"user": user, "password": password}
            if pattern.search(query or "") and all(sent[k] == v for k, v in login.items()):
                del self.faults[i]
                if applied:
                    self.handle(query, user, password)
                if error is not None:
                    raise error
                return status, body
        status, body = self.handle(query, user, password)
        return status, json.dumps(body).encode()

    def handle(self, query, user, password):
        if self.auth:
            if not any(u["admin"] for u in self.users.values()):
                if not re.match(r"CREATE USER .* WITH ALL PRIVILEGES$", query):
                    return 403, {"error": BOOTSTRAP}
            elif user is None:
                return 401, {"error": "unable to parse authentication credentials"}
            elif user not in self.users or self.users[user]["password"] != password:
                return 401, {"error": "authorization failed"}
            elif not self.users[user]["admin"] and query != "SHOW DATABASES":
                return 403, {"error": "error authorizing query: %s not authorized to execute statement '%s', "
                                      "requires admin privilege" % (user, query)}
        return 200, self.run(query)

    def run(self, query):
        m = re.match(r"SHOW USERS$", query)
        if m:
            return series(["user", "admin"], [[n, u["admin"]] for n, u in sorted(self.users.items())])
        if query == "SHOW DATABASES":
            return series(["name"], [[n] for n in sorted(self.databases)])
        m = re.match(r"SHOW GRANTS FOR %s$" % NAME, query)
        if m:
            grants = self.grants.get(unquote(m.group(1)), {})
            return series(["database", "privilege"], [[d, p] for d, p in sorted(grants.items())])
        m = re.match(r"SHOW RETENTION POLICIES ON %s$" % NAME, query)
        if m:
            policy, duration, shard = self.databases[unquote(m.group(1))]
            return series(["name", "duration", "shardGroupDuration", "replicaN", "default"],
                          [[policy, duration, shard, 1, True]])

        self.statements.append(query)
        m = re.match(r"CREATE DATABASE %s(?: WITH DURATION %s SHARD DURATION %s)?$" % (NAME, DURATION, DURATION),
                     query)
        if m:
            if m.group(2):
                self.add_database(unquote(m.group(1)), go_duration(m.group(2)), go_duration(m.group(3)))
            else:
                self.add_database(unquote(m.group(1)))
            return OK
        m = re.match(r"CREATE USER %s WITH PASSWORD %s( WITH ALL PRIVILEGES)?$" % (NAME, VALUE), query)
        if m:
            self.add_user(unquote(m.group(1)), unquote(m.group(2)), bool(m.group(3)))
            return OK
        m = re.match(r"SET PASSWORD FOR %s = %s$" % (NAME, VALUE), query)
        if m:
            self.users[unquote(m.group(1))]["password"] = unquote(m.group(2))
            return OK
        m = re.match(r"(GRANT|REVOKE) ALL PRIVILEGES (?:TO|FROM) %s$" % NAME, query)
        if m:
            self.users[unquote(m.group(2))]["admin"] = m.group(1) == "GRANT"
            return OK
        m = re.match(r"GRANT (READ|WRITE|ALL PRIVILEGES) ON %s TO %s$" % (NAME, NAME), query)
        if m:
            database = unquote(m.group(2))
            if database not in self.databases:
                return {"results": [{"statement_id": 0, "error": "database not found"}]}
            self.grants.setdefault(unquote(m.group(3)), {})[database] = m.group(1)
            return OK
        m = re.match(r"REVOKE ALL ON %s FROM %s$" % (NAME, NAME), query)
        if m:
            self.grants.get(unquote(m.group(2)), {}).pop(unquote(m.group(1)), None)
            return OK
        m = re.match(r"DROP USER %s$" % NAME, query)
        if m:
            del self.users[unquote(m.group(1))]
            self.grants.pop(unquote(m.group(1)), None)
            return OK
        m = re.match(r"ALTER RETENTION POLICY %s ON %s DURATION %s SHARD DURATION %s$"
                     % (NAME, NAME, DURATION, DURATION), query)
        if m:
            self.databases[unquote(m.group(2))][1:] = [go_duration(m.group(3)), go_duration(m.group(4))]
            return OK
        raise AssertionError("statement the fake does not know: %s" % query)


class Exit(SystemExit):
    """What exit_json and fail_json raise here: a SystemExit, as theirs."""

    def __init__(self, failed, result, warnings):
        SystemExit.__init__(self, 1 if failed else 0)
        self.failed, self.result, self.warnings = failed, result, warnings


def run_module(fake, check_mode=False, **params):
    """Run main() against fake; returns Exit (failed, result, warnings)."""
    args = dict(admin_user="admin", admin_password="admin-pw")
    args.update(params)
    if check_mode:
        args["_ansible_check_mode"] = True
    warnings = []

    def exit_json(self, **result):
        raise Exit(False, result, warnings)

    def fail_json(self, msg, **result):
        result["msg"] = msg
        raise Exit(True, result, warnings)

    def send(self, path, query, user, password, method):
        return fake.send(path, query, user, password, method)

    with patch_module_args(args), \
            mock.patch.object(basic.AnsibleModule, "exit_json", exit_json), \
            mock.patch.object(basic.AnsibleModule, "fail_json", fail_json), \
            mock.patch.object(basic.AnsibleModule, "warn", lambda self, warning: warnings.append(warning)), \
            mock.patch.object(influxdb_objects.Client, "send", send):
        try:
            influxdb_objects.main()
        except Exit as e:
            return e
    raise AssertionError("the module did not exit")


def user(name, password="pw", admin=False, grants=None):
    entry = {"user_name": name, "user_password": password, "admin": admin}
    if grants is not None:
        entry["grants"] = [{"database": d, "privilege": p} for d, p in grants]
    return entry


TELEGRAF = user("telegraf", "telegraf-pw", grants=[("telegraf", "WRITE")])


class TestFresh(unittest.TestCase):
    def test_bootstrap(self):
        fake = FakeInfluxDB()
        r = run_module(fake, databases=["telegraf"], users=[TELEGRAF])
        self.assertFalse(r.failed, r.result)
        self.assertEqual(r.result["changes"], ["create user admin (admin)", "create database telegraf",
                                               "create user telegraf", "grant WRITE on telegraf to telegraf"])
        self.assertTrue(r.result["changed"])
        self.assertTrue(fake.users["admin"]["admin"])
        self.assertEqual(fake.grants["telegraf"], {"telegraf": "WRITE"})

    def test_second_run_changes_nothing(self):
        fake = FakeInfluxDB()
        run_module(fake, databases=["telegraf"], users=[TELEGRAF])
        fake.statements = []
        r = run_module(fake, databases=["telegraf"], users=[TELEGRAF])
        self.assertFalse(r.failed, r.result)
        self.assertEqual(r.result["changes"], [])
        self.assertFalse(r.result["changed"])
        self.assertEqual(fake.statements, [])

    def test_check_mode_applies_nothing(self):
        fake = FakeInfluxDB()
        r = run_module(fake, check_mode=True, databases=["telegraf"], users=[TELEGRAF])
        self.assertFalse(r.failed, r.result)
        self.assertIn("create user telegraf", r.result["changes"])
        self.assertEqual(fake.statements, [])

    def test_auth_disabled(self):
        fake = FakeInfluxDB(auth=False)
        r = run_module(fake, databases=["telegraf"], users=[TELEGRAF])
        self.assertFalse(r.failed, r.result)
        self.assertEqual(r.result["changes"][:3], ["create user admin (admin)", "create database telegraf",
                                                   "create user telegraf"])
        self.assertTrue(any("authentication is disabled" in w for w in r.warnings))


class TestExisting(unittest.TestCase):
    def setUp(self):
        self.fake = FakeInfluxDB()
        self.fake.add_user("admin", "admin-pw", admin=True)

    def test_password_change(self):
        self.fake.add_user("telegraf", "old")
        r = run_module(self.fake, users=[user("telegraf", "new")])
        self.assertEqual(r.result["changes"], ["set password for telegraf"])
        self.assertEqual(self.fake.users["telegraf"]["password"], "new")

    def test_admin_password_change(self):
        r = run_module(self.fake, admin_password="new-pw", admin_password_previous="admin-pw")
        self.assertFalse(r.failed, r.result)
        self.assertEqual(r.result["changes"], ["set password for admin"])
        self.assertEqual(self.fake.users["admin"]["password"], "new-pw")

    def test_admin_password_rejected(self):
        r = run_module(self.fake, admin_password="new-pw")
        self.assertTrue(r.failed)
        self.assertIn("set influxdb_admin_password_previous", r.result["msg"])

    def test_users_read_once(self):
        run_module(self.fake)
        self.assertEqual(self.fake.queries.count("SHOW USERS"), 1)

    def test_admin_user_not_admin(self):
        self.fake.add_user("plain", "plain-pw")
        r = run_module(self.fake, admin_user="plain", admin_password="plain-pw")
        self.assertTrue(r.failed)
        self.assertIn("is not an admin", r.result["msg"])

    def test_exclusive(self):
        self.fake.add_user("old", "pw")
        r = run_module(self.fake, users=[TELEGRAF], databases=["telegraf"], exclusive=True)
        self.assertIn("drop user old", r.result["changes"])
        self.assertNotIn("old", self.fake.users)
        self.assertIn("admin", self.fake.users)

    def test_retention(self):
        self.fake.add_database("db1", "720h0m0s", "24h0m0s")
        r = run_module(self.fake, databases=[{"name": "db1", "retention": "60d"}])
        self.assertEqual(r.result["changes"], ["set retention of db1 to 60d, shard 1d"])
        self.assertEqual(self.fake.databases["db1"], ["autogen", "1440h0m0s", "24h0m0s"])

    def test_retention_decrease_refused(self):
        self.fake.add_database("db1", "720h0m0s", "24h0m0s")
        r = run_module(self.fake, databases=[{"name": "db1", "retention": "7d"}, "telegraf"], users=[TELEGRAF])
        self.assertTrue(r.failed)
        self.assertIn("db1 from 30d to 7d", r.result["msg"])
        self.assertEqual(self.fake.statements, [])


class TestCheckModeAndWarnings(unittest.TestCase):
    def test_check_mode_shows_retention_decrease(self):
        # The README: check the decrease with --check --diff, then allow it
        fake = FakeInfluxDB()
        fake.add_user("admin", "admin-pw", admin=True)
        fake.add_database("db1", "720h0m0s", "24h0m0s")
        r = run_module(fake, check_mode=True, databases=[{"name": "db1", "retention": "7d"}])
        self.assertFalse(r.failed, r.result)
        self.assertEqual(r.result["changes"], ["set retention of db1 to 7d, shard 1d"])
        self.assertTrue(any("db1 from 30d to 7d" in w and "influxdb_allow_retention_decrease" in w
                            for w in r.warnings), r.warnings)
        self.assertEqual(fake.statements, [])

    def test_auth_disabled_warning_names_admin(self):
        fake = FakeInfluxDB(auth=False)
        fake.add_user("admin", "admin-pw", admin=True)
        r = run_module(fake)
        self.assertTrue(any("authentication is disabled" in w and "admin" in w for w in r.warnings), r.warnings)

    def test_auth_disabled_previous_password_ignored(self):
        fake = FakeInfluxDB(auth=False)
        fake.add_user("admin", "admin-pw", admin=True)
        r = run_module(fake, admin_password="new-pw", admin_password_previous="admin-pw")
        self.assertFalse(r.failed, r.result)
        self.assertTrue(any("influxdb_admin_password_previous" in w for w in r.warnings), r.warnings)

    def test_bootstrap_check_mode_warns(self):
        # e.g. enabling authentication on an existing InfluxDB: its databases cannot be read yet
        fake = FakeInfluxDB()
        r = run_module(fake, check_mode=True, databases=["telegraf"])
        self.assertFalse(r.failed, r.result)
        self.assertTrue(any("no admin user" in w for w in r.warnings), r.warnings)


class TestInvalidInput(unittest.TestCase):
    def test_admin_password_line_break(self):
        fake = FakeInfluxDB()
        r = run_module(fake, admin_password="s3cret\n")
        self.assertTrue(r.failed)
        self.assertIn("line break", r.result["msg"])
        self.assertNotIn("s3cret", r.result["msg"])
        self.assertEqual(fake.statements, [])

    def test_grant_on_unknown_database_changes_nothing(self):
        fake = FakeInfluxDB()
        fake.add_user("admin", "admin-pw", admin=True)
        fake.add_user("old", "pw")
        r = run_module(fake, users=[TELEGRAF], exclusive=True)
        self.assertTrue(r.failed)
        self.assertIn("telegraf", r.result["msg"])
        self.assertEqual(fake.statements, [])
        self.assertIn("old", fake.users)


class TestResponses(unittest.TestCase):
    def setUp(self):
        self.fake = FakeInfluxDB()
        self.fake.add_user("admin", "admin-pw", admin=True)

    def test_bootstrap_lost_response_uncertain(self):
        fake = FakeInfluxDB()
        fake.fault(r'^CREATE USER "admin"', applied=True, error=UnknownOutcome("no response: timed out"))
        r = run_module(fake)
        self.assertTrue(r.failed)
        self.assertEqual(r.result["uncertain"], ["create user admin (admin)"])

    def test_auth_check_server_error_fails(self):
        # Not taken for "authentication disabled", which skips the password checks
        self.fake.fault(r"^SHOW DATABASES$", status=503, body=b"<html>unavailable</html>", user=None)
        r = run_module(self.fake, users=[user("t", "new")])
        self.assertTrue(r.failed)
        self.assertIn("authentication", r.result["msg"])
        self.assertIn("503", r.result["msg"])

    def test_auth_check_proxy_page_fails(self):
        self.fake.fault(r"^SHOW DATABASES$", status=200, body=b"<html>proxy</html>", user=None)
        r = run_module(self.fake)
        self.assertTrue(r.failed)
        self.assertIn("authentication", r.result["msg"])

    def test_previous_password_server_error(self):
        self.fake.fault(r"^SHOW USERS$", status=503, body=b"<html>unavailable</html>", password="admin-pw")
        r = run_module(self.fake, admin_password="new-pw", admin_password_previous="admin-pw")
        self.assertTrue(r.failed)
        self.assertNotIn("rejected both", r.result["msg"])
        self.assertIn("503", r.result["msg"])

    def test_partial_failure_is_changed(self):
        self.fake.fault(r'^CREATE USER "telegraf"', status=400, body=b'{"error": "boom"}')
        r = run_module(self.fake, databases=["telegraf"], users=[TELEGRAF])
        self.assertTrue(r.failed)
        self.assertEqual(r.result["changes"], ["create database telegraf"])
        self.assertTrue(r.result["changed"])


class TestLostResponse(unittest.TestCase):
    def test_change_reported_uncertain(self):
        fake = FakeInfluxDB()
        fake.add_user("admin", "admin-pw", admin=True)
        fake.fault(r"^CREATE USER \"telegraf\"", applied=True, error=UnknownOutcome("no response: timed out"))
        r = run_module(fake, databases=["telegraf"], users=[TELEGRAF])
        self.assertTrue(r.failed)
        self.assertEqual(r.result["changes"], ["create database telegraf"])
        self.assertEqual(r.result["uncertain"], ["create user telegraf"])
        # Rerunning picks up where it stopped
        r = run_module(fake, databases=["telegraf"], users=[TELEGRAF])
        self.assertFalse(r.failed, r.result)
        self.assertEqual(r.result["changes"], ["grant WRITE on telegraf to telegraf"])


if __name__ == "__main__":
    unittest.main()
