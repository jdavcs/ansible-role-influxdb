"""Unit tests for library/influxdb_objects.py (no server needed).

Run from the role directory: python -m unittest discover -s tests/unit
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "library"))

from influxdb_objects import ident, normalize_users, plan, string  # noqa: E402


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


class TestPlan(unittest.TestCase):
    def plan(self, existing_users=None, existing_databases=(), current_grants=None, databases=(), users=(),
             bad_passwords=(), exclusive=False):
        return plan("admin", existing_users or {"admin": True}, list(existing_databases), current_grants or {},
                    list(databases), normalize_users("admin", list(users)), set(bad_passwords), exclusive)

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
                            current_grants={"t": {"db1": "WRITE", "db2": "NO PRIVILEGES"}},
                            users=[user("t", grants=[{"database": "db2", "privilege": "WRITE"}])])
        self.assertEqual(queries(actions), ['GRANT WRITE ON "db2" TO "t"', 'REVOKE ALL ON "db1" FROM "t"'])

    def test_grant_changed(self):
        actions = self.plan(existing_users={"admin": True, "t": False},
                            current_grants={"t": {"db": "READ"}},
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

    def test_descriptions_have_no_passwords(self):
        actions = self.plan(existing_users={"admin": True, "t": False},
                            users=[user("t", "s3cret"), user("n", "s3cret")], bad_passwords=["t"])
        for description, _ in actions:
            self.assertNotIn("s3cret", description)


if __name__ == "__main__":
    unittest.main()
