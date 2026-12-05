"""Unit tests for library/influxdb_objects.py (no server needed).

Run from the role directory: python -m unittest discover -s tests/unit
"""
import io
import os
import socket
import sys
import unittest
from types import SimpleNamespace
from unittest import mock
from urllib.error import HTTPError, URLError

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "library"))

import influxdb_objects  # noqa: E402
from influxdb_objects import (  # noqa: E402
    Client, InfluxDBError, MayHaveApplied, UnknownOutcome, apply, default_shard_duration, ident,
    normalize_databases, normalize_users, parse_duration, plan, string)

H = 3600 * 10**9
D = 24 * H


def user(name, password="pw", admin=False, grants=None):
    return {"user_name": name, "user_password": password, "admin": admin, "grants": grants}


def queries(actions):
    return [query for _, query in actions]


class TestQuoting(unittest.TestCase):
    def test_ident(self):
        self.assertEqual(ident('o\'brien "q" \\'), '"o\'brien \\"q\\" \\\\"')

    def test_string(self):
        self.assertEqual(string('p\'w "q" \\'), "'p\\'w \"q\" \\\\'")


class TestNormalizeUsers(unittest.TestCase):
    def test_defaults(self):
        users = normalize_users("admin", [user("telegraf")])
        self.assertEqual(users, {"telegraf": {"password": "pw", "admin": False, "grants": None}})

    def test_privileges(self):
        grants = [{"database": "a", "privilege": "read"}, {"database": "b", "privilege": "All"}]
        users = normalize_users("admin", [user("u", grants=grants)])
        self.assertEqual(users["u"]["grants"], {"a": "READ", "b": "ALL PRIVILEGES"})

    def test_empty_grants_is_managed(self):
        self.assertEqual(normalize_users("admin", [user("u", grants=[])])["u"]["grants"], {})

    def assertRejected(self, admin, users, fragment):
        with self.assertRaises(ValueError) as cm:
            normalize_users(admin, users)
        self.assertIn(fragment, str(cm.exception))

    def test_colon_in_name(self):
        self.assertRejected("admin", [user("a:b")], "':' is not allowed")

    def test_colon_in_admin_name(self):
        self.assertRejected("ad:min", [], "':' is not allowed")

    def test_duplicate_user(self):
        self.assertRejected("admin", [user("u"), user("u")], "more than once")

    def test_admin_listed(self):
        self.assertRejected("admin", [user("admin")], "is admin_user")

    def test_bad_privilege(self):
        self.assertRejected("admin", [user("u", grants=[{"database": "a", "privilege": "ADMIN"}])], "not READ")

    def test_duplicate_grant(self):
        grants = [{"database": "a", "privilege": "READ"}, {"database": "a", "privilege": "WRITE"}]
        self.assertRejected("admin", [user("u", grants=grants)], "more than once")

    def test_line_break_in_name(self):
        self.assertRejected("admin", [user("a\nb")], "line break")

    def test_line_break_in_admin_name(self):
        self.assertRejected("ad\rmin", [], "line break")

    def test_line_break_in_password_not_shown(self):
        # e.g. a password file's trailing newline
        with self.assertRaises(ValueError) as cm:
            normalize_users("admin", [user("u", "s3cret\n")])
        self.assertIn("password of user 'u' contains a line break", str(cm.exception))
        self.assertNotIn("s3cret", str(cm.exception))

    def test_empty_name(self):
        self.assertRejected("admin", [user("")], "empty user name")

    def test_empty_admin_name(self):
        self.assertRejected("", [], "admin_user is empty")

    def test_empty_grant_database(self):
        self.assertRejected("admin", [user("u", grants=[{"database": "", "privilege": "READ"}])], "empty database")


class TestPlan(unittest.TestCase):
    def plan(self, existing_users=None, existing_databases=(), current_grants=None, databases=(), users=(),
             bad_passwords=(), exclusive=False, current_retention=None, allow_retention_decrease=False):
        return plan("admin", existing_users or {"admin": True}, list(existing_databases), current_grants or {},
                    normalize_databases(list(databases)), normalize_users("admin", list(users)), set(bad_passwords),
                    exclusive, current_retention or {}, allow_retention_decrease)

    def test_nothing_to_do(self):
        actions = self.plan(
            existing_users={"admin": True, "t": False},
            existing_databases=["db"],
            current_grants={"t": {"db": "WRITE"}},
            databases=["db"],
            users=[user("t", grants=[{"database": "db", "privilege": "WRITE"}])],
        )
        self.assertEqual(actions, [])

    def test_new_everything(self):
        actions = self.plan(databases=["db"],
                            users=[user("t", grants=[{"database": "db", "privilege": "WRITE"}]),
                                   user("ops", admin=True)])
        self.assertEqual(queries(actions), [
            'CREATE DATABASE "db"',
            "CREATE USER \"t\" WITH PASSWORD 'pw'",
            "CREATE USER \"ops\" WITH PASSWORD 'pw' WITH ALL PRIVILEGES",
            'GRANT WRITE ON "db" TO "t"',
        ])

    def test_password_change(self):
        actions = self.plan(existing_users={"admin": True, "t": False}, users=[user("t", "new")],
                            bad_passwords=["t"])
        self.assertEqual(queries(actions), ["SET PASSWORD FOR \"t\" = 'new'"])

    def test_admin_flag(self):
        actions = self.plan(existing_users={"admin": True, "a": False, "b": True},
                            users=[user("a", admin=True), user("b")])
        self.assertEqual(queries(actions), ['GRANT ALL PRIVILEGES TO "a"', 'REVOKE ALL PRIVILEGES FROM "b"'])

    def test_grant_moved(self):
        actions = self.plan(existing_users={"admin": True, "t": False},
                            existing_databases=["db1", "db2"],
                            current_grants={"t": {"db1": "WRITE", "db2": "NO PRIVILEGES"}},
                            users=[user("t", grants=[{"database": "db2", "privilege": "WRITE"}])])
        self.assertEqual(queries(actions), ['GRANT WRITE ON "db2" TO "t"', 'REVOKE ALL ON "db1" FROM "t"'])

    def test_grant_changed(self):
        actions = self.plan(existing_users={"admin": True, "t": False},
                            existing_databases=["db"], current_grants={"t": {"db": "READ"}},
                            users=[user("t", grants=[{"database": "db", "privilege": "ALL"}])])
        self.assertEqual(queries(actions), ['GRANT ALL PRIVILEGES ON "db" TO "t"'])

    def test_unmanaged_grants_left_alone(self):
        actions = self.plan(existing_users={"admin": True, "t": False},
                            current_grants={"t": {"db": "READ"}}, users=[user("t")])
        self.assertEqual(actions, [])

    def test_empty_grants_revokes_all(self):
        actions = self.plan(existing_users={"admin": True, "t": False},
                            current_grants={"t": {"a": "READ", "b": "NO PRIVILEGES"}},
                            users=[user("t", grants=[])])
        self.assertEqual(queries(actions), ['REVOKE ALL ON "a" FROM "t"'])

    def test_admin_grants_ignored(self):
        actions = self.plan(existing_users={"admin": True, "a": True},
                            users=[user("a", admin=True, grants=[{"database": "db", "privilege": "READ"}])])
        self.assertEqual(actions, [])

    def test_unlisted_users_left_alone(self):
        actions = self.plan(existing_users={"admin": True, "stray": False})
        self.assertEqual(actions, [])

    def test_exclusive_drops_unlisted_users(self):
        actions = self.plan(existing_users={"admin": True, "t": False, "stray": False, "old-admin": True},
                            users=[user("t")], exclusive=True)
        self.assertEqual(queries(actions), ['DROP USER "old-admin"', 'DROP USER "stray"'])

    def test_exclusive_never_drops_admin_user(self):
        actions = self.plan(existing_users={"admin": True}, exclusive=True)
        self.assertEqual(actions, [])

    def test_exclusive_drops_before_grants(self):
        actions = self.plan(existing_users={"admin": True, "t": False, "stray": False},
                            existing_databases=["db"],
                            users=[user("t", grants=[{"database": "db", "privilege": "READ"}])], exclusive=True)
        self.assertEqual(queries(actions), ['DROP USER "stray"', 'GRANT READ ON "db" TO "t"'])

    def test_new_database_with_retention(self):
        actions = self.plan(databases=[{"name": "db", "retention": "30d"}])
        self.assertEqual(actions, [("create database db (retention 30d, shard 1d)",
                                    'CREATE DATABASE "db" WITH DURATION 2592000s SHARD DURATION 86400s')])

    def test_new_database_infinite_retention(self):
        actions = self.plan(databases=[{"name": "db", "retention": "INF", "shard_duration": "1d"}])
        self.assertEqual(queries(actions), ['CREATE DATABASE "db" WITH DURATION INF SHARD DURATION 86400s'])

    def test_retention_unchanged(self):
        actions = self.plan(existing_databases=["db"], databases=[{"name": "db", "retention": "30d"}],
                            current_retention={"db": ("autogen", 30 * D, 1 * D)})
        self.assertEqual(actions, [])

    def test_retention_changed(self):
        # shard duration is always set: ALTER with DURATION only keeps the old
        # shard duration, and shrinking below it fails
        actions = self.plan(existing_databases=["db"], databases=[{"name": "db", "retention": "1d"}],
                            current_retention={"db": ("autogen", 0, 7 * D)}, allow_retention_decrease=True)
        self.assertEqual(actions, [("set retention of db to 1d, shard 1h",
                                    'ALTER RETENTION POLICY "autogen" ON "db" DURATION 86400s SHARD DURATION 3600s')])

    def test_only_shard_changed(self):
        actions = self.plan(existing_databases=["db"],
                            databases=[{"name": "db", "retention": "30d", "shard_duration": "2d"}],
                            current_retention={"db": ("autogen", 30 * D, 1 * D)})
        self.assertEqual(queries(actions),
                         ['ALTER RETENTION POLICY "autogen" ON "db" DURATION 2592000s SHARD DURATION 172800s'])

    def test_retention_decrease_refused(self):
        with self.assertRaises(ValueError) as cm:
            self.plan(existing_databases=["db"], databases=[{"name": "db", "retention": "7d"}],
                      current_retention={"db": ("autogen", 30 * D, 1 * D)})
        self.assertIn("db from 30d to 7d", str(cm.exception))
        self.assertIn("set influxdb_allow_retention_decrease", str(cm.exception))
        self.assertEqual(cm.exception.decreases, ["db from 30d to 7d"])

    def test_retention_decrease_from_infinite_refused(self):
        with self.assertRaises(ValueError) as cm:
            self.plan(existing_databases=["db"], databases=[{"name": "db", "retention": "3650d"}],
                      current_retention={"db": ("autogen", 0, 7 * D)})
        self.assertIn("db from INF to 3650d", str(cm.exception))

    def test_retention_decreases_listed_together(self):
        with self.assertRaises(ValueError) as cm:
            self.plan(existing_databases=["a", "b"],
                      databases=[{"name": "a", "retention": "7d"}, {"name": "b", "retention": "1d"}],
                      current_retention={"a": ("autogen", 30 * D, 1 * D), "b": ("autogen", 0, 7 * D)})
        self.assertIn("a from 30d to 7d", str(cm.exception))
        self.assertIn("b from INF to 1d", str(cm.exception))

    def test_retention_decrease_allowed(self):
        actions = self.plan(existing_databases=["db"], databases=[{"name": "db", "retention": "7d"}],
                            current_retention={"db": ("autogen", 30 * D, 1 * D)}, allow_retention_decrease=True)
        self.assertEqual(queries(actions),
                         ['ALTER RETENTION POLICY "autogen" ON "db" DURATION 604800s SHARD DURATION 86400s'])

    def test_retention_increase_not_refused(self):
        for target, current in (("90d", 30 * D), ("INF", 30 * D)):
            actions = self.plan(existing_databases=["db"], databases=[{"name": "db", "retention": target}],
                                current_retention={"db": ("autogen", current, 1 * D)})
            self.assertEqual(len(actions), 1, target)

    def test_shard_decrease_not_refused(self):
        # a shorter shard duration deletes nothing
        actions = self.plan(existing_databases=["db"],
                            databases=[{"name": "db", "retention": "30d", "shard_duration": "1h"}],
                            current_retention={"db": ("autogen", 30 * D, 1 * D)})
        self.assertEqual(len(actions), 1)

    def test_new_database_short_retention_not_refused(self):
        actions = self.plan(databases=[{"name": "db", "retention": "1d"}])
        self.assertEqual(len(actions), 1)

    def test_retention_unmanaged(self):
        actions = self.plan(existing_databases=["db"], databases=["db"],
                            current_retention={"db": ("autogen", 30 * D, 1 * D)})
        self.assertEqual(actions, [])

    def test_grant_on_unknown_database_refused(self):
        with self.assertRaises(ValueError) as cm:
            self.plan(users=[user("t", grants=[{"database": "nodb", "privilege": "WRITE"}])])
        self.assertIn("nodb", str(cm.exception))
        self.assertIn("influxdb_databases", str(cm.exception))

    def test_grant_on_database_being_created(self):
        actions = self.plan(databases=["newdb"], users=[user("t", grants=[{"database": "newdb", "privilege": "READ"}])])
        self.assertIn('GRANT READ ON "newdb" TO "t"', queries(actions))

    def test_grant_on_existing_database(self):
        actions = self.plan(existing_databases=["olddb"],
                            users=[user("t", grants=[{"database": "olddb", "privilege": "READ"}])])
        self.assertIn('GRANT READ ON "olddb" TO "t"', queries(actions))

    def test_descriptions_have_no_passwords(self):
        actions = self.plan(existing_users={"admin": True, "t": False},
                            users=[user("t", "s3cret"), user("n", "s3cret")], bad_passwords=["t"])
        for description, _ in actions:
            self.assertNotIn("s3cret", description)


class TestDurations(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(parse_duration("30d"), 30 * D)
        self.assertEqual(parse_duration("1w2d"), 9 * D)
        self.assertEqual(parse_duration("90m"), 90 * 60 * 10**9)
        self.assertEqual(parse_duration("INF"), 0)
        self.assertEqual(parse_duration("inf"), 0)

    def test_parse_show_format(self):
        # SHOW RETENTION POLICIES prints Go durations
        self.assertEqual(parse_duration("720h0m0s"), 30 * D)
        self.assertEqual(parse_duration("0s"), 0)

    def test_parse_rejects(self):
        for value in ("", "30", "d", "30 d", "30days", "-1d", "1.5h"):
            with self.assertRaises(ValueError, msg=value):
                parse_duration(value)

    def test_default_shard_duration(self):
        # InfluxDB's rule, as observed on 1.13
        self.assertEqual(default_shard_duration(0), 7 * D)
        self.assertEqual(default_shard_duration(1 * H), 1 * H)
        self.assertEqual(default_shard_duration(47 * H), 1 * H)
        self.assertEqual(default_shard_duration(2 * D), 1 * D)
        self.assertEqual(default_shard_duration(179 * D), 1 * D)
        self.assertEqual(default_shard_duration(180 * D), 7 * D)


class TestNormalizeDatabases(unittest.TestCase):
    def test_forms(self):
        dbs = normalize_databases(["a", {"name": "b"}, {"name": "c", "retention": "30d"},
                                  {"name": "d", "retention": "INF", "shard_duration": "1d"}])
        self.assertEqual(dbs["a"], None)
        self.assertEqual(dbs["b"], None)
        self.assertEqual(dbs["c"], {"duration": 30 * D, "shard": 1 * D, "text": "30d, shard 1d"})
        self.assertEqual(dbs["d"], {"duration": 0, "shard": 1 * D, "text": "INF, shard 1d"})

    def assertRejected(self, databases, fragment):
        with self.assertRaises(ValueError) as cm:
            normalize_databases(databases)
        self.assertIn(fragment, str(cm.exception))

    def test_duplicate(self):
        self.assertRejected(["a", {"name": "a"}], "more than once")

    def test_bad_duration(self):
        self.assertRejected([{"name": "a", "retention": "30 days"}], "not a duration")

    def test_too_short(self):
        self.assertRejected([{"name": "a", "retention": "30m"}], "at least 1h")

    def test_shard_longer_than_retention(self):
        self.assertRejected([{"name": "a", "retention": "1d", "shard_duration": "7d"}], "longer than")

    def test_shard_without_retention(self):
        self.assertRejected([{"name": "a", "shard_duration": "1d"}], "without retention")

    def test_unknown_key(self):
        self.assertRejected([{"name": "a", "retension": "1d"}], "unknown")

    def test_line_break_in_name(self):
        self.assertRejected(["a\nb"], "line break")

    def test_shard_infinite(self):
        self.assertRejected([{"name": "a", "retention": "30d", "shard_duration": "INF"}], "at least 1h")

    def test_shard_zero(self):
        self.assertRejected([{"name": "a", "retention": "30d", "shard_duration": "0s"}], "at least 1h")

    def test_shard_too_short(self):
        # InfluxDB would round it up to 1h, and the role would change it on every run
        self.assertRejected([{"name": "a", "retention": "30d", "shard_duration": "30m"}], "at least 1h")


class FakeResponse(object):
    def __init__(self, status, body):
        self.status, self.body = status, body

    def getcode(self):
        return self.status

    def read(self):
        return self.body


class TestClient(unittest.TestCase):
    """Responses as InfluxDB, a proxy in front of it or a degraded server may send them."""

    def client(self, status, body):
        def fake_open_url(url, **kwargs):
            if status != 200:
                raise HTTPError(url, status, "error", {}, io.BytesIO(body))
            return FakeResponse(status, body)
        patcher = mock.patch.object(influxdb_objects, "open_url", fake_open_url)
        patcher.start()
        self.addCleanup(patcher.stop)
        return Client(SimpleNamespace(params={"url": "http://influxdb:8086"}))

    def assertQueryFails(self, status, body, fragment):
        with self.assertRaisesRegex(InfluxDBError, fragment) as cm:
            self.client(status, body).query("SHOW USERS", "admin", "pw")
        return str(cm.exception)

    def test_result(self):
        result = self.client(200, b'{"results": [{"statement_id": 0}]}').query("SHOW USERS", "admin", "pw")
        self.assertEqual(result, {"statement_id": 0})

    def test_statement_error(self):
        self.assertQueryFails(200, b'{"results": [{"error": "boom"}]}', "^boom$")

    def test_http_error(self):
        self.assertQueryFails(400, b'{"error": "bad query"}', "^HTTP 400: bad query$")

    def test_http_error_not_json(self):
        self.assertQueryFails(502, b"<html>Bad Gateway</html>", "HTTP 502: .*Bad Gateway")

    def test_http_error_json_not_object(self):
        self.assertQueryFails(500, b'"oops"', "HTTP 500: .*oops")

    def test_not_json(self):
        self.assertQueryFails(200, b"<html>hello</html>", "unexpected response.*hello")

    def test_json_not_object(self):
        self.assertQueryFails(200, b"[]", "unexpected response")

    def test_empty_body(self):
        self.assertQueryFails(200, b"", "unexpected response")

    def test_no_results(self):
        self.assertQueryFails(200, b'{"foo": 1}', "unexpected response")

    def test_empty_results(self):
        self.assertQueryFails(200, b'{"results": []}', "unexpected response")

    def test_result_not_object(self):
        self.assertQueryFails(200, b'{"results": ["x"]}', "unexpected response")

    def test_long_body_shortened(self):
        message = self.assertQueryFails(502, b"x" * 5000, "HTTP 502")
        self.assertLess(len(message), 400)

    def assertOutcome(self, status, body, unknown):
        with self.assertRaises(InfluxDBError) as cm:
            self.client(status, body).query("CREATE DATABASE a", "admin", "pw")
        self.assertEqual(isinstance(cm.exception, UnknownOutcome), unknown, str(cm.exception))

    def test_influxdb_errors_are_definite(self):
        self.assertOutcome(200, b'{"results": [{"error": "boom"}]}', False)
        self.assertOutcome(400, b'{"error": "bad query"}', False)
        self.assertOutcome(401, b'{"error": "authorization failed"}', False)

    def test_server_errors_are_unknown(self):
        # A 5xx may come after the statement ran (a timeout behind a proxy)
        self.assertOutcome(500, b'{"error": "timeout"}', True)
        self.assertOutcome(503, b'{"error": "unavailable"}', True)

    def test_errors_without_a_message_are_unknown(self):
        self.assertOutcome(400, b'{"error": null}', True)
        self.assertOutcome(400, b'{"error": ""}', True)
        self.assertOutcome(400, b'{}', True)

    def test_unreadable_responses_are_unknown(self):
        # A proxy timed out waiting for InfluxDB, or something else answered
        self.assertOutcome(504, b"<html>Gateway Timeout</html>", True)
        self.assertOutcome(502, b"", True)
        self.assertOutcome(200, b"<html>hello</html>", True)
        self.assertOutcome(200, b'{"results": []}', True)

    def test_no_response_is_unknown(self):
        def fake_open_url(url, **kwargs):
            raise TimeoutError("timed out")
        with mock.patch.object(influxdb_objects, "open_url", fake_open_url):
            client = Client(SimpleNamespace(params={"url": "http://influxdb:8086"}))
            with self.assertRaisesRegex(UnknownOutcome, "timed out"):
                client.query("CREATE DATABASE a", "admin", "pw")

    def open_url_raising(self, error):
        def fake_open_url(url, **kwargs):
            raise error
        patcher = mock.patch.object(influxdb_objects, "open_url", fake_open_url)
        patcher.start()
        self.addCleanup(patcher.stop)
        return Client(SimpleNamespace(params={"url": "http://influxdb:8086"}))

    def test_lost_error_body_is_unknown(self):
        class BrokenBody(io.BytesIO):
            def read(self, *args):
                raise ConnectionResetError("connection reset")
        client = self.open_url_raising(HTTPError("http://influxdb:8086/query", 500, "error", {}, BrokenBody()))
        with self.assertRaisesRegex(UnknownOutcome, "connection reset"):
            client.query("CREATE DATABASE a", "admin", "pw")

    def test_not_sent_is_definite(self):
        # Nothing reached InfluxDB: not an unknown outcome
        for error in (URLError(ConnectionRefusedError(111, "Connection refused")),
                      URLError(socket.gaierror(-2, "Name or service not known")),
                      ConnectionRefusedError(111, "Connection refused")):
            client = self.open_url_raising(error)
            with self.assertRaises(InfluxDBError) as cm:
                client.query("CREATE DATABASE a", "admin", "pw")
            self.assertNotIsInstance(cm.exception, UnknownOutcome, error)
            self.assertIn("cannot reach", str(cm.exception))

    def test_no_proxy_no_redirects(self):
        # The API is on this host; a proxy from the environment would see the credentials
        calls = []

        def fake_open_url(url, **kwargs):
            calls.append(kwargs)
            return FakeResponse(200, b'{"results": [{}]}')
        with mock.patch.object(influxdb_objects, "open_url", fake_open_url):
            Client(SimpleNamespace(params={"url": "http://influxdb:8086"})).query("SHOW USERS", "admin", "pw")
        self.assertIs(calls[0]["use_proxy"], False)
        self.assertEqual(calls[0]["follow_redirects"], "none")

    def test_request_body_is_always_an_object(self):
        # Callers read the "error" key of any response
        for body in (b"[]", b'"x"', b"null", b"not json", b""):
            status, parsed = self.client(403, body).request("/query", "SHOW USERS", "admin", "pw")
            self.assertEqual(status, 403)
            self.assertIsInstance(parsed, dict)
            self.assertIsInstance(parsed.get("error", ""), str)


class FakeClient(object):
    def __init__(self, fail_at=None, error=None):
        self.sent, self.fail_at, self.error = [], fail_at, error

    def query(self, query, user, password):
        self.sent.append((query, user, password))
        if len(self.sent) == self.fail_at:
            raise self.error
        return {}


class TestApply(unittest.TestCase):
    statements = [("create a", "A", "admin", "old"), ("create b", "B", "admin", "new"),
                  ("create c", "C", "admin", "new")]

    def test_all_applied(self):
        client, applied = FakeClient(), []
        apply(client, self.statements, applied)
        self.assertEqual(applied, ["create a", "create b", "create c"])
        self.assertEqual(client.sent, [("A", "admin", "old"), ("B", "admin", "new"), ("C", "admin", "new")])

    def test_refused_statement_not_applied(self):
        client, applied = FakeClient(2, InfluxDBError("database exists")), []
        with self.assertRaises(InfluxDBError) as cm:
            apply(client, self.statements, applied)
        self.assertNotIsInstance(cm.exception, MayHaveApplied)
        self.assertEqual(str(cm.exception), "database exists")
        self.assertEqual(applied, ["create a"])
        self.assertEqual(len(client.sent), 2)

    def test_unknown_outcome_named(self):
        client, applied = FakeClient(2, UnknownOutcome("no response from InfluxDB: timed out")), []
        with self.assertRaises(MayHaveApplied) as cm:
            apply(client, self.statements, applied)
        self.assertEqual(cm.exception.description, "create b")
        self.assertIn("create b may have been applied", str(cm.exception))
        self.assertIn("timed out", str(cm.exception))
        self.assertEqual(applied, ["create a"])
        self.assertEqual(len(client.sent), 2)


if __name__ == "__main__":
    unittest.main()
