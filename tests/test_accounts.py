import argparse
import contextlib
import io
import json
import os
import stat
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from muse_cli import accounts, bridge, browsers, cli
from muse_cli.gateway import AuthError, GatewayError


class RegistryTest(unittest.TestCase):
    def test_legacy_install_is_default_account_without_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            rows, active = accounts.list_accounts(tmp)
            self.assertEqual([r["id"] for r in rows], ["default"])
            self.assertEqual(active, "default")
            self.assertFalse(os.path.exists(os.path.join(tmp, "accounts.json")))
            paths = accounts.account_paths(tmp, rows[0])
            self.assertEqual(paths["cookies_file"], os.path.join(tmp, "cookies.txt"))

    def test_add_slugifies_dedupes_and_isolates_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = accounts.add_account(tmp, "Work Account!")
            again = accounts.add_account(tmp, "Work Account!")
            self.assertEqual(work["id"], "work-account")
            self.assertEqual(again["id"], "work-account-2")
            paths = accounts.account_paths(tmp, work)
            self.assertEqual(paths["cookies_file"],
                             os.path.join(tmp, "accounts", "work-account", "cookies.txt"))
            self.assertEqual(stat.S_IMODE(os.stat(paths["account_dir"]).st_mode), 0o700)
            rows, _ = accounts.list_accounts(tmp)
            self.assertEqual([r["id"] for r in rows],
                             ["default", "work-account", "work-account-2"])

    def test_remove_active_account_moves_active_and_purges(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = accounts.add_account(tmp, "work")
            accounts.set_active(tmp, "work")
            accounts.remove_account(tmp, "work", purge=True)
            rows, active = accounts.list_accounts(tmp)
            self.assertEqual([r["id"] for r in rows], ["default"])
            self.assertEqual(active, "default")
            self.assertFalse(os.path.exists(accounts.account_dir(tmp, work)))

    def test_remove_default_when_other_accounts_remain(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = accounts.add_account(tmp, "work")
            for name in ("config.json", "cookies.txt", "tokens.json",
                         "chat.json", "chat_history"):
                with open(os.path.join(tmp, name), "w") as fh:
                    fh.write("legacy")
            os.makedirs(os.path.join(tmp, "browser-profile"))
            with open(os.path.join(tmp, "browser-profile", "lock"), "w") as fh:
                fh.write("x")
            with open(os.path.join(accounts.account_dir(tmp, work),
                                   "cookies.txt"), "w") as fh:
                fh.write("work-login")
            accounts.remove_account(tmp, "default", purge=True)
            rows, active = accounts.list_accounts(tmp)
            self.assertEqual([r["id"] for r in rows], ["work"])
            self.assertEqual(active, "work")
            for name in ("config.json", "cookies.txt", "tokens.json",
                         "chat.json", "chat_history", "browser-profile"):
                self.assertFalse(os.path.exists(os.path.join(tmp, name)), name)
            # Registry and the other account survive the default purge.
            self.assertTrue(os.path.isfile(
                os.path.join(tmp, "accounts.json")))
            self.assertTrue(os.path.isfile(os.path.join(
                accounts.account_dir(tmp, work), "cookies.txt")))

    def test_remove_last_account_refused_with_remedy(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(accounts.AccountError,
                                        "last account.*accounts add"):
                accounts.remove_account(tmp, "default", purge=True)

    def test_remove_purge_readonly_profile_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = accounts.add_account(tmp, "work")
            profile = os.path.join(accounts.account_dir(tmp, work),
                                   "browser-profile")
            os.makedirs(profile)
            locked = os.path.join(profile, "SingletonLock")
            with open(locked, "w") as fh:
                fh.write("x")
            os.chmod(locked, 0o400)
            os.chmod(profile, 0o500)
            try:
                accounts.remove_account(tmp, "work", purge=True)
            finally:
                if os.path.exists(profile):
                    os.chmod(profile, 0o700)
            self.assertFalse(os.path.exists(accounts.account_dir(tmp, work)))

    def test_unknown_account_names_known_ones(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(accounts.AccountError, "known: default"):
                accounts.get_account(tmp, "nope")

    def test_login_source_metadata_roundtrip_and_rename_keeps_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            accounts.add_account(tmp, "Trading")
            accounts.update_account(
                tmp, "trading", login_browser="chrome",
                login_profile="Profile 3", login_profile_name="Trading VN",
                login_email="t@example.com")
            acct, _ = accounts.get_account(tmp, "trading")
            self.assertEqual(
                (acct["login_browser"], acct["login_profile"],
                 acct["login_profile_name"], acct["login_email"]),
                ("chrome", "Profile 3", "Trading VN", "t@example.com"))
            row = accounts.public_account(tmp, acct, "trading")
            self.assertEqual(
                (row["login_browser"], row["login_profile"],
                 row["login_profile_name"], row["login_email"]),
                ("chrome", "Profile 3", "Trading VN", "t@example.com"))
            # Renaming the account alias must not lose where its login
            # lives; blank updates must not erase it either.
            accounts.rename_account(tmp, "trading", "Trading 2")
            accounts.update_account(tmp, "trading", login_profile_name=" ",
                                    login_email=None)
            acct, _ = accounts.get_account(tmp, "trading")
            self.assertEqual(acct["label"], "Trading 2")
            self.assertEqual(
                (acct["login_profile_name"], acct["login_email"]),
                ("Trading VN", "t@example.com"))
            # Garbage in the registry file normalizes to None.
            with open(os.path.join(tmp, "accounts.json")) as fh:
                registry = json.load(fh)
            registry["accounts"][1]["login_profile_name"] = 42
            registry["accounts"][1]["login_email"] = "  "
            with open(os.path.join(tmp, "accounts.json"), "w") as fh:
                json.dump(registry, fh)
            acct, _ = accounts.get_account(tmp, "trading")
            self.assertIsNone(acct["login_profile_name"])
            self.assertIsNone(acct["login_email"])

    def test_import_connector_copies_only_muse_cookies(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as src:
            os.makedirs(os.path.join(src, "accounts", "work"))
            with open(os.path.join(src, "accounts.json"), "w") as fh:
                json.dump({"version": 1, "accounts": [
                    {"id": "work", "label": "Work", "status": "signed_in"}]}, fh)
            with open(os.path.join(src, "accounts", "work", "cookies.json"), "w") as fh:
                json.dump([
                    {"name": "hatch_sess", "value": "secret", "domain": ".muse.ai",
                     "path": "/", "secure": True, "expires": 9999999999},
                    {"name": "other", "value": "nope", "domain": "auth.meta.com",
                     "path": "/", "secure": True, "expires": 9999999999},
                ], fh)
            rows = accounts.import_connector(tmp, src)
            self.assertEqual(rows, [{"id": "work", "label": "Work", "imported": True}])
            dest = os.path.join(tmp, "accounts", "work", "cookies.txt")
            self.assertEqual(stat.S_IMODE(os.stat(dest).st_mode), 0o600)
            with open(dest) as fh:
                body = fh.read()
            self.assertIn("hatch_sess\tsecret", body)
            self.assertNotIn("nope", body)
            # A second import does not clobber the login without --overwrite.
            rows = accounts.import_connector(tmp, src)
            self.assertFalse(rows[0]["imported"])


class AccountsImportStdinTest(unittest.TestCase):
    def cookie(self, name="hatch_sess", value="import-secret", domain=".muse.ai",
               expires=9999999999):
        return {"name": name, "value": value, "domain": domain, "path": "/",
                "secure": True, "expires": expires}

    def run_import(self, tmp, payload, label="Work", overwrite=False,
                   fetch=None):
        text = payload if isinstance(payload, str) else json.dumps(payload)
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(cli, "CONFIG_DIR", tmp), \
                patch.object(cli.sys, "stdin", io.StringIO(text)), \
                patch.object(cli, "fetch_session_info",
                             fetch or (lambda cookies: {"vm_id": "vm-imported"})), \
                contextlib.redirect_stdout(stdout), \
                contextlib.redirect_stderr(stderr):
            cli.cmd_accounts_import(argparse.Namespace(
                label=label, overwrite=overwrite))
        return stdout.getvalue(), stderr.getvalue()

    def test_import_array_creates_account_without_printing_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            stdout, stderr = self.run_import(tmp, [self.cookie()])
            row = json.loads(stdout)
            self.assertEqual((row["id"], row["status"], row["vm_id"],
                              row["has_cookies"], row["imported"]),
                             ("work", "signed_in", "vm-imported", True, 1))
            self.assertNotIn("import-secret", stdout + stderr)
            dest = os.path.join(tmp, "accounts", "work", "cookies.txt")
            self.assertEqual(stat.S_IMODE(os.stat(dest).st_mode), 0o600)
            with open(dest) as fh:
                self.assertIn("hatch_sess\timport-secret", fh.read())

    def test_import_object_format_and_filters_foreign_and_expired(self):
        with tempfile.TemporaryDirectory() as tmp:
            stdout, _ = self.run_import(tmp, {"id": "x", "label": "ignored",
                                              "cookies": [
                self.cookie(),
                self.cookie(name="other", value="nope", domain="auth.meta.com"),
                self.cookie(name="stale", value="old", expires=1),
                self.cookie(name="sub", value="sub", domain="api.muse.ai"),
            ]})
            self.assertEqual(json.loads(stdout)["imported"], 1)
            with open(os.path.join(tmp, "accounts", "work", "cookies.txt")) as fh:
                body = fh.read()
            self.assertNotIn("nope", body)
            self.assertNotIn("stale", body)
            self.assertNotIn("sub", body)

    def test_bad_input_and_missing_hatch_sess_create_no_account(self):
        for payload in ("not json", {"cookies": "nope"},
                        [self.cookie(name="other")],
                        [self.cookie(expires=1)]):
            with tempfile.TemporaryDirectory() as tmp:
                with self.assertRaises(accounts.AccountError):
                    self.run_import(tmp, payload)
                rows, _ = accounts.list_accounts(tmp)
                self.assertEqual([r["id"] for r in rows], ["default"])
                self.assertFalse(os.path.exists(os.path.join(tmp, "accounts")))

    def test_duplicate_vm_rolls_back_and_removes_new_account(self):
        with tempfile.TemporaryDirectory() as tmp:
            accounts.touch(tmp, "default", status="signed_in", vm_id="vm-same")
            with self.assertRaises(SystemExit):
                self.run_import(tmp, [self.cookie()],
                                fetch=lambda cookies: {"vm_id": "vm-same"})
            rows, _ = accounts.list_accounts(tmp)
            self.assertEqual([r["id"] for r in rows], ["default"])
            self.assertFalse(os.path.exists(
                os.path.join(tmp, "accounts", "work")))

    def test_overwrite_replaces_existing_login(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.run_import(tmp, [self.cookie(value="old-secret")],
                            fetch=lambda cookies: {"vm_id": "vm-old"})
            with self.assertRaisesRegex(accounts.AccountError, "--overwrite"):
                self.run_import(tmp, [self.cookie(value="new-secret")])
            stdout, _ = self.run_import(
                tmp, [self.cookie(value="new-secret")], overwrite=True,
                fetch=lambda cookies: {
                    "vm_id": "vm-new" if "new-secret" in cookies else "vm-old"})
            row = json.loads(stdout)
            self.assertEqual((row["id"], row["vm_id"]), ("work", "vm-new"))
            with open(os.path.join(tmp, "accounts", "work", "cookies.txt")) as fh:
                body = fh.read()
            self.assertIn("hatch_sess\tnew-secret", body)
            self.assertNotIn("old-secret", body)


class AccountConfigTest(unittest.TestCase):
    def test_load_config_isolates_node_and_paths_per_account(self):
        with tempfile.TemporaryDirectory() as tmp:
            accounts.add_account(tmp, "work")
            with patch.object(cli, "CONFIG_DIR", tmp), \
                    patch.dict(os.environ, {}, clear=False):
                os.environ.pop("MUSE_CLI_ACCOUNT", None)
                os.environ.pop("MUSE_NODE_ID", None)
                os.environ.pop("MUSE_VM_ID", None)
                default = cli.load_config("default")
                work = cli.load_config("work")
            self.assertNotEqual(default["node_id"], work["node_id"])
            self.assertTrue(work["cookies_file"].endswith(
                os.path.join("accounts", "work", "cookies.txt")))
            self.assertTrue(work["tokens_file"].endswith(
                os.path.join("accounts", "work", "tokens.json")))
            self.assertEqual(work["account_label"], "work")

    def test_token_cache_is_per_account_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = os.path.join(tmp, "a", "tokens.json")
            b = os.path.join(tmp, "b", "tokens.json")
            tokens = {"vm_id": "vm-a", "access_token": "x", "hatch_token": "y"}
            cli._save_tokens("hatch_sess=a", tokens, a)
            self.assertEqual(cli._cached_tokens("hatch_sess=a", a)["vm_id"], "vm-a")
            self.assertIsNone(cli._cached_tokens("hatch_sess=a", b))
            self.assertEqual(stat.S_IMODE(os.stat(a).st_mode), 0o600)

    def test_export_into_work_leaves_default_login_alone(self):
        jar = [{"name": "hatch_sess", "value": "work-secret", "domain": ".muse.ai"}]
        with tempfile.TemporaryDirectory() as tmp:
            accounts.add_account(tmp, "work")
            default_cookies = os.path.join(tmp, "cookies.txt")
            with open(default_cookies, "w") as fh:
                fh.write("hatch_sess=default-secret")
            args = argparse.Namespace(browser="firefox", profile="work.default",
                                      account_target="work")
            with patch.object(cli, "CONFIG_DIR", tmp), \
                    patch.object(cli, "COOKIES_FILE", default_cookies), \
                    patch.object(cli.browsers, "read_cookies",
                                 return_value=(jar, "firefox (work.default)")) as read, \
                    patch.object(cli, "fetch_session_info",
                                 side_effect=lambda cookies: {
                                     "vm_id": "vm-default" if "default-secret" in cookies
                                     else "vm-work"}):
                cli.cmd_auth_export(args)
            read.assert_called_once_with("firefox", profile="work.default")
            with open(default_cookies) as fh:
                self.assertEqual(fh.read(), "hatch_sess=default-secret")
            with open(os.path.join(tmp, "accounts", "work", "cookies.txt")) as fh:
                self.assertIn("hatch_sess\twork-secret", fh.read())
            rows, _ = accounts.list_accounts(tmp)
            work = next(r for r in rows if r["id"] == "work")
            self.assertEqual((work["status"], work["vm_id"]), ("signed_in", "vm-work"))

    def test_dedicated_export_uses_the_accounts_own_browser_profile(self):
        jar = [{"name": "hatch_sess", "value": "trading-secret", "domain": ".muse.ai"}]
        with tempfile.TemporaryDirectory() as tmp:
            accounts.add_account(tmp, "trading")
            args = argparse.Namespace(browser="dedicated", profile=None,
                                      account_target="trading")
            with patch.object(cli, "CONFIG_DIR", tmp), \
                    patch.object(cli.browsers, "dedicated_login",
                                 return_value=(jar, "dedicated chrome profile")) as login, \
                    patch.object(cli, "fetch_session_info",
                                 return_value={"vm_id": "vm-trading"}):
                cli.cmd_auth_export(args)
            login.assert_called_once_with(
                os.path.join(tmp, "accounts", "trading", "browser-profile"))
            with open(os.path.join(tmp, "accounts", "trading", "cookies.txt")) as fh:
                self.assertIn("hatch_sess\ttrading-secret", fh.read())

    def test_dedicated_timeout_leaves_cookies_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            accounts.add_account(tmp, "trading")
            cookies = os.path.join(tmp, "accounts", "trading", "cookies.txt")
            with open(cookies, "w") as fh:
                fh.write("hatch_sess=old")
            args = argparse.Namespace(browser="dedicated", profile=None,
                                      account_target="trading")
            with patch.object(cli, "CONFIG_DIR", tmp), \
                    patch.object(cli.browsers, "dedicated_login",
                                 side_effect=cli.browsers.BrowserCookieError("timed out")):
                with self.assertRaises(SystemExit):
                    cli.cmd_auth_export(args)
            with open(cookies) as fh:
                self.assertEqual(fh.read(), "hatch_sess=old")

    def test_export_of_duplicate_login_rolls_back(self):
        jar = [{"name": "hatch_sess", "value": "same-secret", "domain": ".muse.ai"}]
        with tempfile.TemporaryDirectory() as tmp:
            accounts.add_account(tmp, "work")
            accounts.touch(tmp, "default", status="signed_in", vm_id="vm-same")
            work_cookies = os.path.join(tmp, "accounts", "work", "cookies.txt")
            with open(work_cookies, "w") as fh:
                fh.write("hatch_sess=old-work")
            args = argparse.Namespace(browser="firefox", profile=None,
                                      account_target="work")
            with patch.object(cli, "CONFIG_DIR", tmp), \
                    patch.object(cli.browsers, "read_cookies",
                                 return_value=(jar, "firefox (x)")), \
                    patch.object(cli, "fetch_session_info",
                                 return_value={"vm_id": "vm-same"}):
                with self.assertRaises(SystemExit):
                    cli.cmd_auth_export(args)
            with open(work_cookies) as fh:
                self.assertEqual(fh.read(), "hatch_sess=old-work")


class BrowserProfileTest(unittest.TestCase):
    def firefox(self, root, profile, value):
        import sqlite3
        path = os.path.join(root, profile, "cookies.sqlite")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        db = sqlite3.connect(path)
        db.execute("CREATE TABLE moz_cookies (originAttributes TEXT NOT NULL DEFAULT '', "
                   "name TEXT, value TEXT, host TEXT, path TEXT, expiry INTEGER, isSecure INTEGER)")
        db.execute("INSERT INTO moz_cookies VALUES ('', 'hatch_sess', ?, '.muse.ai', '/', 9999999999, 1)",
                   (value,))
        db.commit()
        db.close()

    def test_profile_selects_second_account_and_profiles_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.firefox(tmp, "personal.default", "PERSONAL")
            self.firefox(tmp, "work.default", "WORK")
            with patch.object(browsers, "firefox_roots", return_value=[tmp]), \
                    patch.object(browsers, "supported", return_value=False):
                jar, source = browsers.read_cookies("firefox", profile="work.default")
                self.assertEqual(jar[0]["value"], "WORK")
                self.assertIn("work.default", source)
                rows = browsers.login_profiles()
            self.assertEqual([(r["browser"], r["profile"]) for r in rows],
                             [("firefox", "personal.default"),
                              ("firefox", "work.default")])


class FakeGW:
    def __init__(self, vm_id, delay=0):
        self.vm_id = vm_id
        self.delay = delay

    def call_json(self, method, path_params=None, body=None, query=None, timeout=30):
        if self.delay:
            time.sleep(self.delay)
        if method == "identity":
            return {"name": self.vm_id}
        if method == "sessions.list":
            return {"sessions": []}
        if method == "chat.unread_count":
            return {"unread_count": 0}
        if method == "egress.approvals":
            return {"pending_approvals": []}
        if method == "chat.history":
            return {"chat_events": []}
        return {}

    def close(self):
        pass


def make_backend(account_id, gw=None, fail=None):
    def connect(cfg):
        if fail:
            raise fail
        return gw
    backend = bridge.Backend(lambda name, data: None, connect=connect,
                             cfg={"node_id": "n", "cookies_file": "x",
                                  "account_id": account_id,
                                  "account_label": account_id.title()},
                             account_id=account_id,
                             account_label=account_id.title())
    backend.load_state = lambda: {"session_id": None, "title": "main chat"}
    backend.save_state = lambda st: None
    return backend


class TuiAccountValidationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(cli.set_selected_account, None)
        self.addCleanup(os.environ.pop, "MUSE_CLI_ACCOUNT", None)
        cli.set_selected_account(None)
        os.environ.pop("MUSE_CLI_ACCOUNT", None)
        os.environ.pop("MUSE_CLI_DEMO", None)

    def _tui_args(self, demo=False):
        return argparse.Namespace(demo=demo, bun=None, ask=True)

    def test_unknown_account_flag_fails_before_launch(self):
        accounts.add_account(self.tmp.name, "work")
        cli.set_selected_account("wrok")  # typo
        with patch.object(cli, "CONFIG_DIR", self.tmp.name), \
                patch("muse_cli.tui.launch") as launch:
            with self.assertRaisesRegex(accounts.AccountError,
                                        "unknown account 'wrok'.*known: default, work"):
                cli.cmd_tui(self._tui_args())
            launch.assert_not_called()

    def test_unknown_account_env_fails_before_launch(self):
        os.environ["MUSE_CLI_ACCOUNT"] = "nope"
        with patch.object(cli, "CONFIG_DIR", self.tmp.name), \
                patch("muse_cli.tui.launch") as launch:
            with self.assertRaisesRegex(accounts.AccountError, "unknown account 'nope'"):
                cli.cmd_tui(self._tui_args())
            launch.assert_not_called()

    def test_known_account_launches_and_main_exits_2_on_typo(self):
        accounts.add_account(self.tmp.name, "work")
        cli.set_selected_account("work")
        with patch.object(cli, "CONFIG_DIR", self.tmp.name), \
                patch("muse_cli.tui.launch", return_value=0) as launch:
            cli.cmd_tui(self._tui_args())
            launch.assert_called_once()
        with patch.object(cli, "CONFIG_DIR", self.tmp.name), \
                patch.object(cli, "start_update_check", return_value=None), \
                patch("muse_cli.tui.launch") as launch:
            with self.assertRaises(SystemExit) as ctx:
                cli.main(["--account", "wrok", "tui"])
            self.assertEqual(ctx.exception.code, 2)
            launch.assert_not_called()

    def test_demo_account_must_be_a_demo_account(self):
        cli.set_selected_account("default")
        with patch("muse_cli.tui.launch") as launch:
            with self.assertRaisesRegex(accounts.AccountError,
                                        "unknown demo account 'default'.*personal, work, research"):
                cli.cmd_tui(self._tui_args(demo=True))
            launch.assert_not_called()
        cli.set_selected_account("research")
        with patch("muse_cli.tui.launch", return_value=0) as launch:
            cli.cmd_tui(self._tui_args(demo=True))
            launch.assert_called_once()


class SupervisorTest(unittest.TestCase):
    def test_events_are_tagged_and_accounts_route_separately(self):
        events = []
        sup = bridge.Supervisor(lambda n, d: events.append((n, d)), backends=[
            make_backend("personal", FakeGW("vm-personal")),
            make_backend("work", FakeGW("vm-work")),
        ], active_id="personal")
        try:
            res = sup.dispatch("connect", {"account_id": "work"})
            self.assertEqual(res["vm_id"], "vm-work")
            self.assertEqual([a["id"] for a in res["accounts"]], ["personal", "work"])
            self.assertEqual(sup.dispatch("status", {"account_id": "personal"})["vm_id"],
                             "vm-personal")
            tagged = [d for _n, d in events if isinstance(d, dict) and "account_id" in d]
            self.assertTrue(tagged)
            self.assertTrue(all(d["account_id"] in ("personal", "work") for d in tagged))
        finally:
            sup.close()

    def test_one_auth_failure_does_not_hide_other_accounts(self):
        sup = bridge.Supervisor(lambda n, d: None, backends=[
            make_backend("personal", FakeGW("vm-personal")),
            make_backend("work", fail=AuthError("login expired")),
        ], active_id="personal")
        try:
            res = sup.dispatch("connect", {"account_id": "work"})
            self.assertEqual(res["auth_error"], "login expired")
            self.assertEqual(len(res["accounts"]), 2)
            self.assertEqual(sup.dispatch("connect", {"account_id": "personal"})["vm_id"],
                             "vm-personal")
        finally:
            sup.close()

    def test_slow_account_does_not_block_another(self):
        sup = bridge.Supervisor(lambda n, d: None, backends=[
            make_backend("personal", FakeGW("vm-personal", delay=0.4)),
            make_backend("work", FakeGW("vm-work", delay=0.4)),
        ], active_id="personal")
        try:
            start = time.monotonic()
            threads = [threading.Thread(
                target=lambda aid=aid: sup.dispatch("sessions", {"account_id": aid}))
                for aid in ("personal", "work")]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertLess(time.monotonic() - start, 0.75)
        finally:
            sup.close()

    def test_audio_is_a_global_singleton(self):
        sup = bridge.Supervisor(lambda n, d: None, backends=[
            make_backend("personal", FakeGW("vm-personal")),
            make_backend("work", FakeGW("vm-work")),
        ], active_id="personal")
        try:
            sup.audio_owner = "personal"
            with self.assertRaisesRegex(bridge.BadRequest, "audio is busy"):
                sup.dispatch("dictation_start",
                             {"account_id": "work", "recording_id": "r1"})
        finally:
            sup.close()

    def test_slow_request_does_not_block_add_remove_or_ping(self):
        # Regression: serve() used to dispatch serially, so a minutes-long
        # login/usage queued account_add behind it ("account_add took
        # longer than 30 s", account appearing ~2 minutes later).
        with tempfile.TemporaryDirectory() as tmp:
            accounts.add_account(tmp, "work")
            entered = threading.Event()
            slow = make_backend("default", FakeGW("vm-default"))

            def slow_usage(_p):
                entered.set()
                time.sleep(0.8)
                return {"account_id": "default", "usage": None, "error": None}
            slow.m_account_usage = slow_usage
            backends = [slow, make_backend("work", FakeGW("vm-work"))]
            for b in backends:
                b.cfg["config_dir"] = tmp
            with patch.object(cli, "CONFIG_DIR", tmp):
                sup = bridge.Supervisor(lambda n, d: None, backends=backends,
                                        active_id="default")
                try:
                    t = threading.Thread(target=sup.dispatch, args=(
                        "account_usage", {"account_id": "default"}))
                    t.start()
                    self.assertTrue(entered.wait(2))
                    start = time.monotonic()
                    self.assertTrue(sup.dispatch("ping", {})["pong"])
                    self.assertEqual(
                        [r["id"] for r in sup.dispatch("accounts", {})["accounts"]],
                        ["default", "work"])
                    added = sup.dispatch("account_add", {"label": "Trading"})
                    self.assertEqual(added["account"]["id"], "trading")
                    removed = sup.dispatch("account_remove",
                                           {"account_id": "work"})
                    self.assertEqual([r["id"] for r in removed["accounts"]],
                                     ["default", "trading"])
                    self.assertLess(time.monotonic() - start, 0.5)
                    t.join(2)
                    self.assertFalse(t.is_alive())
                finally:
                    sup.close()

    def test_account_usage_bypasses_runtime_queue_and_coalesces(self):
        backend = make_backend("default", FakeGW("vm-default"))
        sup = bridge.Supervisor(lambda n, d: None, backends=[backend],
                                active_id="default")
        try:
            # Occupy the account runtime worker (a slow poll/login).
            entered, release = threading.Event(), threading.Event()

            def slow_status(_p):
                entered.set()
                release.wait(5)
                return {"vm_id": "vm-default"}
            backend.m_status = slow_status
            blocked = threading.Thread(
                target=sup.dispatch, args=("status", {"account_id": "default"}))
            blocked.start()
            self.assertTrue(entered.wait(2))

            calls = []

            def slow_usage(_p):
                calls.append(1)
                time.sleep(0.2)
                return {"account_id": "default", "label": "Default",
                        "usage": {"percent_used": 28}, "error": None}
            backend.m_account_usage = slow_usage
            start = time.monotonic()
            row = sup.dispatch("account_usage", {"account_id": "default"})
            # Answered on the request thread while the runtime is busy.
            self.assertEqual(row["usage"]["percent_used"], 28)
            self.assertLess(time.monotonic() - start, 1)
            self.assertTrue(blocked.is_alive())
            release.set()
            blocked.join(2)
            self.assertFalse(blocked.is_alive())

            # Concurrent duplicates share one fetch.
            calls.clear()
            results = []
            threads = [threading.Thread(
                target=lambda: results.append(sup.dispatch(
                    "account_usage", {"account_id": "default"})))
                for _ in range(3)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(2)
            self.assertEqual(len(calls), 1)
            self.assertEqual(
                [r["usage"]["percent_used"] for r in results], [28, 28, 28])
        finally:
            sup.close()

    def test_after_events_stay_with_their_account(self):
        backends = [make_backend("personal", FakeGW("vm-personal")),
                    make_backend("work", FakeGW("vm-work"))]
        for b in backends:
            def status(_p, b=b):
                time.sleep(0.05 if b.account_id == "personal" else 0.01)
                b.later("thinking", {"session_id": b.account_id})
                return {"vm_id": b.account_id}
            b.m_status = status
        sup = bridge.Supervisor(lambda n, d: None, backends=backends,
                                active_id="personal")
        try:
            results = {}
            threads = [threading.Thread(
                target=lambda aid=aid: results.__setitem__(
                    aid, sup.dispatch_with_after("status", {"account_id": aid})))
                for aid in ("personal", "work")]
            for t in threads:
                t.start()
            for t in threads:
                t.join(2)
            for aid in ("personal", "work"):
                _result, after = results[aid]
                self.assertEqual(after, [("thinking", {
                    "session_id": aid, "account_id": aid})])
        finally:
            sup.close()

    def test_demo_has_four_accounts_and_work_approval(self):
        with patch.dict(os.environ, {"MUSE_CLI_DEMO_SPEED": "20"}):
            sup = bridge.make_backend(True, lambda n, d: None)
        try:
            rows = sup.dispatch("accounts", {})["accounts"]
            self.assertEqual([r["id"] for r in rows],
                             ["personal", "work", "research", "trading"])
            # The offline demo account names its source profile + email
            # so the UI can say exactly where to sign in again.
            deadline = time.monotonic() + 5
            trading = next(r for r in rows if r["id"] == "trading")
            while trading["connection"] != "auth_needed" \
                    and time.monotonic() < deadline:
                time.sleep(0.02)
                trading = next(
                    r for r in sup.dispatch("accounts", {})["accounts"]
                    if r["id"] == "trading")
            self.assertEqual(
                (trading["connection"], trading["status"],
                 trading["login_browser"], trading["login_profile"],
                 trading["login_profile_name"], trading["login_email"]),
                ("auth_needed", "signed_out", "chrome", "Profile 3",
                 "Trading VN", "trading@demo.example"))
            res = sup.dispatch("connect", {"account_id": "work"})
            self.assertEqual(res["vm_id"], "demo-vm-work")
            self.assertEqual(res["identity"]["name"], "Muse Work")
            pending = sup.dispatch("approvals", {"account_id": "work"})["pending"]
            self.assertEqual(len(pending), 6)
            self.assertEqual(sup.dispatch("approvals", {"account_id": "personal"})["pending"], [])
            self.assertEqual(
                [(r["browser"], r["profile"], r["login_state"]) for r in
                 sup.dispatch("login_profiles",
                              {"account_id": "work"})["profiles"]],
                [("chrome", "Default", "signed_in"),
                 ("chrome", "Profile 1", "signed_in"),
                 ("chrome", "Profile 3", "signed_out"),
                 ("firefox", "research.default-release", "signed_out"),
                 ("brave", "Profile 2", "signed_out"),
                 ("edge", "Default", "unknown")])
            usage = {aid: sup.dispatch("account_usage", {"account_id": aid})
                     for aid in ("personal", "work", "research", "trading")}
            self.assertEqual(usage["personal"]["usage"]["percent_used"], 28)
            self.assertIsNone(usage["work"]["usage"]["percent_used"])
            self.assertEqual(usage["work"]["usage"]["state"], "UNLIMITED")
            self.assertEqual(usage["research"]["usage"]["percent_used"], 86)
            self.assertTrue(all(u["error"] is None for u in usage.values()))
            rows = {r["id"]: r for r in sup.dispatch("accounts", {})["accounts"]}
            self.assertEqual(rows["research"]["usage_percent"], 86)
            self.assertIsNone(rows["work"]["usage_percent"])
        finally:
            sup.close()

    def test_demo_send_to_never_opened_account_connects_and_sends(self):
        # Regression: send to an account that was never connect/open'ed (still
        # connecting in the background) used to fail with "no chat is open".
        with patch.dict(os.environ, {"MUSE_CLI_DEMO_SPEED": "20"}):
            sup = bridge.make_backend(True, lambda n, d: None)
        try:
            sup.dispatch("connect", {})
            res = sup.dispatch("send", {"account_id": "research", "text": "hi"})
            self.assertTrue(res["sent"])
            self.assertIn("baseline", res)
        finally:
            sup.close()


class HealthAndOverviewTest(unittest.TestCase):
    def test_cookie_expiry_reads_only_the_expiry_column(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = accounts.add_account(tmp, "work")
            cookies = accounts.account_paths(tmp, work)["cookies_file"]
            self.assertIsNone(accounts.cookie_expires_at(cookies))
            accounts.write_cookie_jar(cookies, [
                {"name": "hatch_sess", "value": "secret", "domain": ".muse.ai",
                 "expires": 4102444800}])
            self.assertEqual(accounts.cookie_expires_at(cookies), 4102444800)
            row = accounts.public_account(tmp, work, "work")
            self.assertTrue(row["has_cookies"])
            self.assertEqual(row["cookie_expires_at"], 4102444800)
            self.assertNotIn("secret", json.dumps(row))
            accounts.write_cookie_jar(cookies, [
                {"name": "hatch_sess", "value": "secret", "domain": ".muse.ai",
                 "expires": 0}])
            self.assertIsNone(accounts.cookie_expires_at(cookies))

    def test_mark_checked_persists_health_without_churning(self):
        with tempfile.TemporaryDirectory() as tmp:
            accounts.add_account(tmp, "work")
            row = accounts.mark_checked(tmp, "work", status="signed_out")
            self.assertEqual(row["status"], "signed_out")
            self.assertIsNotNone(row["last_checked_at"])
            stamp = os.stat(os.path.join(tmp, "accounts.json")).st_mtime_ns
            accounts.mark_checked(tmp, "work", status="signed_out")
            self.assertEqual(
                os.stat(os.path.join(tmp, "accounts.json")).st_mtime_ns, stamp)
            row = accounts.mark_checked(tmp, "work", status="unknown")
            self.assertEqual(row["status"], "unknown")

    def _backend(self, tmp, fail=None):
        def connect(cfg):
            if fail:
                raise fail
            return FakeGW("vm-work")
        return bridge.Backend(
            lambda n, d: None, connect=connect,
            cfg={"node_id": "n", "cookies_file": "x", "config_dir": tmp,
                 "account_id": "work", "account_label": "Work"},
            account_id="work", account_label="Work")

    def test_bridge_health_auth_refused_vs_transient(self):
        cases = [(AuthError("expired"), "signed_out"),
                 (GatewayError(403, {}), "signed_out"),
                 (GatewayError(502, {}), "unknown"),
                 (RuntimeError("network down"), "unknown")]
        for fail, status in cases:
            with tempfile.TemporaryDirectory() as tmp:
                accounts.add_account(tmp, "work")
                accounts.mark_checked(tmp, "work", status="signed_in")
                backend = self._backend(tmp, fail=fail)
                with self.assertRaises(type(fail)):
                    backend.gw()
                row, _ = accounts.get_account(tmp, "work")
                self.assertEqual(row["status"], status, fail)
                self.assertIsNotNone(row["last_checked_at"])

    def test_supervisor_remove_and_rename_real_accounts(self):
        with tempfile.TemporaryDirectory() as tmp:
            accounts.add_account(tmp, "work")
            accounts.add_account(tmp, "research")
            backends = []
            for aid in ("default", "work", "research"):
                b = make_backend(aid, FakeGW(f"vm-{aid}"))
                b.cfg["config_dir"] = tmp
                backends.append(b)
            with patch.object(cli, "CONFIG_DIR", tmp):
                sup = bridge.Supervisor(lambda n, d: None, backends=backends,
                                        active_id="work")
                try:
                    res = sup.dispatch("account_rename",
                                       {"account_id": "work", "label": "Work Muse"})
                    labels = {r["id"]: r["label"] for r in res["accounts"]}
                    self.assertEqual(labels["work"], "Work Muse")
                    work_dir = os.path.join(tmp, "accounts", "work")
                    res = sup.dispatch("account_remove",
                                       {"account_id": "work", "purge": True})
                    self.assertEqual(res["active_account_id"], "default")
                    self.assertEqual([r["id"] for r in res["accounts"]],
                                     ["default", "research"])
                    self.assertFalse(os.path.exists(work_dir))
                    # The default account is removable too, as long as
                    # another account remains (matching the CLI).
                    res = sup.dispatch("account_remove",
                                       {"account_id": "default"})
                    self.assertEqual(res["active_account_id"], "research")
                    self.assertEqual([r["id"] for r in res["accounts"]],
                                     ["research"])
                    with self.assertRaisesRegex(bridge.BadRequest,
                                                "last account"):
                        sup.dispatch("account_remove",
                                     {"account_id": "research"})
                    rows, active = accounts.list_accounts(tmp)
                    self.assertEqual([r["id"] for r in rows], ["research"])
                    self.assertEqual(active, "research")
                    row = res["accounts"][0]
                    for key in ("identity_name", "last_used_at",
                                "last_checked_at", "has_cookies",
                                "cookie_expires_at"):
                        self.assertIn(key, row)
                finally:
                    sup.close()

    def test_auto_approve_policy_per_account(self):
        with tempfile.TemporaryDirectory() as tmp:
            accounts.add_account(tmp, "work")
            rows, _ = accounts.list_accounts(tmp)
            # Unset (None) is not an explicit off: both inherit the
            # global default, which is off until the user sets it.
            self.assertEqual([r["auto_approve"] for r in rows], [None, None])
            self.assertEqual(accounts.auto_approve_default(tmp), "off")
            public = [accounts.public_account(tmp, r, "default")
                      for r in rows]
            self.assertEqual([r["auto_approve"] for r in public],
                             ["off", "off"])
            self.assertEqual([r["auto_approve_source"] for r in public],
                             ["global_default", "global_default"])
            accounts.set_auto_approve(tmp, "work", "safe")
            rows, _ = accounts.list_accounts(tmp)
            by_id = {r["id"]: r["auto_approve"] for r in rows}
            self.assertEqual(by_id, {"default": None, "work": "safe"})
            with self.assertRaises(accounts.AccountError):
                accounts.set_auto_approve(tmp, "work", "everything")
            with self.assertRaises(accounts.AccountError):
                accounts.set_auto_approve(tmp, "nope", "all")
            # Supervisor applies it live to that account's backend only.
            backends = []
            for aid in ("default", "work"):
                b = make_backend(aid, FakeGW(f"vm-{aid}"))
                b.cfg["config_dir"] = tmp
                backends.append(b)
            with patch.object(cli, "CONFIG_DIR", tmp):
                sup = bridge.Supervisor(lambda n, d: None, backends=backends,
                                        active_id="default")
                try:
                    res = sup.dispatch("account_auto_approve",
                                       {"account_id": "work", "policy": "all"})
                    rows = {r["id"]: r["auto_approve"] for r in res["accounts"]}
                    self.assertEqual(rows, {"default": "off", "work": "all"})
                    self.assertEqual(backends[1].auto_approve, "all")
                    self.assertEqual(backends[0].auto_approve, "off")
                    with self.assertRaises(bridge.BadRequest):
                        sup.dispatch("account_auto_approve",
                                     {"account_id": "work", "policy": "yes"})
                finally:
                    sup.close()

    def test_auto_approve_global_default_inherit_and_explicit_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            accounts.add_account(tmp, "work")
            accounts.set_auto_approve(tmp, "work", "off")  # explicit off
            accounts.set_auto_approve_default(tmp, "all")
            # A newly imported/added account inherits the global
            # default; the explicit off is never overridden.
            accounts.add_account(tmp, "research")
            rows, _ = accounts.list_accounts(tmp)
            public = {r["id"]: accounts.public_account(tmp, r, "default")
                      for r in rows}
            self.assertEqual(public["research"]["auto_approve"], "all")
            self.assertIsNone(public["research"]["auto_approve_set"])
            self.assertEqual(public["research"]["auto_approve_source"],
                             "global_default")
            self.assertEqual(public["research"]["auto_approve_default"],
                             "all")
            self.assertEqual(public["work"]["auto_approve"], "off")
            self.assertEqual(public["work"]["auto_approve_set"], "off")
            self.assertEqual(public["work"]["auto_approve_source"],
                             "account")
            self.assertEqual(public["default"]["auto_approve"], "all")
            # Clearing an account back to `default` re-inherits.
            accounts.set_auto_approve(tmp, "work", "default")
            acct, registry = accounts.get_account(tmp, "work")
            self.assertIsNone(acct["auto_approve"])
            self.assertEqual(
                accounts.effective_auto_approve(
                    acct, registry["auto_approve_default"]),
                ("all", "global_default"))
            # Restart: a fresh read of the registry (and load_config)
            # still carries global default + per-account policies.
            accounts.set_auto_approve(tmp, "research", "safe")
            with patch.object(cli, "CONFIG_DIR", tmp):
                cfg = cli.load_config("research")
                self.assertEqual(cfg["auto_approve"], "safe")
                self.assertEqual(cfg["auto_approve_source"], "account")
                self.assertEqual(cfg["auto_approve_default"], "all")
                cfg = cli.load_config("work")
                self.assertEqual(cfg["auto_approve"], "all")
                self.assertEqual(cfg["auto_approve_source"],
                                 "global_default")
                self.assertIsNone(cfg["auto_approve_set"])
            with self.assertRaises(accounts.AccountError):
                accounts.set_auto_approve_default(tmp, "everything")

    def test_auto_approve_old_registry_stays_off(self):
        # A registry written before the global default existed: no
        # top-level key, per-account "off" written by the old build.
        # Nothing may start auto-approving after the upgrade.
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "accounts.json"), "w") as fh:
                json.dump({"version": 1, "active_account": "default",
                           "accounts": [
                               {"id": "default", "label": "default",
                                "path": ".", "auto_approve": "off"},
                               {"id": "work", "label": "work",
                                "path": "accounts/work",
                                "auto_approve": "all"},
                               {"id": "new", "label": "new",
                                "path": "accounts/new"}]}, fh)
            registry = accounts.load_registry(tmp)
            self.assertEqual(registry["auto_approve_default"], "off")
            public = {r["id"]: accounts.public_account(
                tmp, r, "default", default="off")
                for r in registry["accounts"]}
            self.assertEqual(public["default"]["auto_approve"], "off")
            self.assertEqual(public["default"]["auto_approve_source"],
                             "account")
            self.assertEqual(public["work"]["auto_approve"], "all")
            # Missing field = unset, inheriting the (off) default.
            self.assertEqual(public["new"]["auto_approve"], "off")
            self.assertEqual(public["new"]["auto_approve_source"],
                             "global_default")

    def test_auto_approve_global_default_via_supervisor_and_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            accounts.add_account(tmp, "work")
            accounts.set_auto_approve(tmp, "work", "off")
            backends = []
            for aid in ("default", "work"):
                b = make_backend(aid, FakeGW(f"vm-{aid}"))
                b.cfg["config_dir"] = tmp
                backends.append(b)
            with patch.object(cli, "CONFIG_DIR", tmp):
                sup = bridge.Supervisor(lambda n, d: None,
                                        backends=backends,
                                        active_id="default")
                try:
                    res = sup.dispatch("account_auto_approve",
                                       {"global": True, "policy": "all"})
                    self.assertEqual(res["auto_approve_default"], "all")
                    self.assertEqual(res["applied_account_ids"],
                                     ["default"])
                    rows = {r["id"]: r for r in res["accounts"]}
                    self.assertEqual(rows["default"]["auto_approve"], "all")
                    self.assertEqual(
                        rows["default"]["auto_approve_source"],
                        "global_default")
                    self.assertEqual(rows["work"]["auto_approve"], "off")
                    self.assertEqual(backends[0].auto_approve, "all")
                    self.assertEqual(backends[1].auto_approve, "off")
                    self.assertEqual(accounts.auto_approve_default(tmp),
                                     "all")
                    # Per-account clear back to inheriting.
                    res = sup.dispatch(
                        "account_auto_approve",
                        {"account_id": "work", "policy": "default"})
                    rows = {r["id"]: r for r in res["accounts"]}
                    self.assertEqual(rows["work"]["auto_approve"], "all")
                    self.assertIsNone(rows["work"]["auto_approve_set"])
                    # accounts method reports the global default too.
                    res = sup.dispatch("accounts", {})
                    self.assertEqual(res["auto_approve_default"], "all")
                finally:
                    sup.close()
                # CLI: --global and per-account default, list shows it.
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    cli.cmd_accounts_auto_approve(argparse.Namespace(
                        id="safe", policy=None, global_default=True))
                doc = json.loads(out.getvalue())
                self.assertEqual(doc["auto_approve_default"], "safe")
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    cli.cmd_accounts_list(argparse.Namespace())
                rows = {r["id"]: r for r in json.loads(out.getvalue())}
                self.assertEqual(rows["work"]["auto_approve"], "safe")
                self.assertEqual(rows["work"]["auto_approve_default"],
                                 "safe")
                self.assertEqual(rows["work"]["auto_approve_source"],
                                 "global_default")

    def test_needs_you_approval_reply_decides_real_card(self):
        from muse_cli.orchestrator import Board
        with tempfile.TemporaryDirectory() as tmp:
            accounts.add_account(tmp, "work")
            work_gw = FakeGW("vm-work")
            calls = []
            approvals = {"pending": [
                {"approval_id": "money", "reason": "Purchase a plan",
                 "message_revision": 7,
                 "decision_options": ["allow_once", "deny"]},
                {"approval_id": "always", "reason": "Read calendar",
                 "message_revision": 1,
                 "decision_options": ["allow_always", "deny"]}]}
            orig = work_gw.call_json
            def call_json(method, path_params=None, body=None, query=None,
                          timeout=30):
                calls.append((method, body))
                if method == "egress.approvals":
                    return approvals
                return orig(method, path_params, body, query, timeout)
            work_gw.call_json = call_json
            backends = [make_backend("default", FakeGW("vm-default")),
                        make_backend("work", work_gw)]
            for b in backends:
                b.cfg["config_dir"] = tmp
            board = Board(tmp)
            money = board.add_inbox(
                "approval", "Approval needs your decision: Purchase",
                account_id="work", approval_id="money")
            always = board.add_inbox(
                "approval", "Approval needs your decision: Calendar",
                account_id="work", approval_id="always")
            with patch.object(cli, "CONFIG_DIR", tmp):
                sup = bridge.Supervisor(lambda n, d: None,
                                        backends=backends,
                                        active_id="default")
                try:
                    # Even with auto-approve=all the money card stays
                    # manual; the needs-you approve decides it with
                    # the real option kind + revision.
                    sup.dispatch("account_auto_approve",
                                 {"account_id": "work", "policy": "all"})
                    res = sup.dispatch("orchestrate_action", {
                        "action": "reply_inbox", "code": money["code"],
                        "decision": "approve"})
                    self.assertEqual(res["decision_kind"], "allow_once")
                    decide = [body for method, body in calls
                              if method == "egress.approval.decide"]
                    self.assertEqual(decide, [{
                        "approval_id": "money", "decision": "allow_once",
                        "notification_channel": "ui",
                        "expected_message_revision": 7}])
                    self.assertEqual(
                        [i["code"] for i in Board(tmp).list_needs_you()],
                        [always["code"]])
                    # Allow-always-only: no silent permanent grant, and
                    # the item stays unresolved for the F2 picker.
                    with self.assertRaises(bridge.BadRequest):
                        sup.dispatch("orchestrate_action", {
                            "action": "reply_inbox",
                            "code": always["code"], "decision": "approve"})
                    self.assertEqual(
                        [i["code"] for i in Board(tmp).list_needs_you()],
                        [always["code"]])
                finally:
                    sup.close()

    def test_auto_approve_all_accounts_one_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            accounts.add_account(tmp, "work")
            accounts.set_auto_approve(tmp, "work", "off")  # explicit off
            backends = []
            for aid in ("default", "work"):
                b = make_backend(aid, FakeGW(f"vm-{aid}"))
                b.cfg["config_dir"] = tmp
                backends.append(b)
            with patch.object(cli, "CONFIG_DIR", tmp):
                sup = bridge.Supervisor(lambda n, d: None,
                                        backends=backends,
                                        active_id="default")
                try:
                    res = sup.dispatch("account_auto_approve",
                                       {"all_accounts": True,
                                        "policy": "all"})
                    self.assertEqual(sorted(res["applied_account_ids"]),
                                     ["default", "work"])
                    self.assertEqual(res["auto_approve_default"], "all")
                    self.assertEqual([b.auto_approve for b in backends],
                                     ["all", "all"])
                    rows, _ = accounts.list_accounts(tmp)
                    self.assertEqual([r["auto_approve"] for r in rows],
                                     ["all", "all"])
                    # A later import inherits the same policy.
                    accounts.add_account(tmp, "research")
                    acct, registry = accounts.get_account(tmp, "research")
                    self.assertEqual(
                        accounts.effective_auto_approve(
                            acct, registry["auto_approve_default"])[0],
                        "all")
                finally:
                    sup.close()
                # CLI form: accounts auto-approve --all safe
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    cli.cmd_accounts_auto_approve(argparse.Namespace(
                        id="safe", policy=None, global_default=False,
                        all_accounts=True))
                doc = json.loads(out.getvalue())
                self.assertEqual(doc["auto_approve_default"], "safe")
                self.assertEqual(
                    [r["auto_approve"] for r in doc["accounts"]],
                    ["safe", "safe", "safe"])

    def test_gateway_400_refreshes_cookie_from_source_profile(self):
        # Saved jar is stale; the user just signed in again in the
        # source Chrome profile. A 400 connect re-reads that profile
        # once, writes the fresh jar, clears caches and retries.
        with tempfile.TemporaryDirectory() as tmp:
            accounts.add_account(tmp, "RE game")
            accounts.update_account(tmp, "re-game", login_browser="chrome",
                                    login_profile="Profile 20")
            cookies = os.path.join(tmp, "accounts", "re-game",
                                   "cookies.txt")
            with open(cookies, "w") as fh:
                fh.write("hatch_sess=stale")
            attempts = []
            def connect(cfg):
                attempts.append(cfg["cookies_file"])
                if len(attempts) == 1:
                    raise GatewayError(400, {"error": "refused"})
                return FakeGW("vm-new")
            b = bridge.Backend(lambda n, d: None, connect=connect,
                               cfg={"node_id": "n", "cookies_file": cookies,
                                    "config_dir": tmp,
                                    "account_id": "re-game",
                                    "account_label": "RE game"},
                               account_id="re-game",
                               account_label="RE game")
            jar = [{"name": "hatch_sess", "value": "fresh",
                    "domain": ".muse.ai", "path": "/", "secure": True,
                    "expires": 4102444800}]
            with patch.object(bridge.browsers, "read_profile_login",
                              return_value=(jar, "chrome")) as read:
                gw = b.gw()
            self.assertEqual(gw.vm_id, "vm-new")
            self.assertEqual(len(attempts), 2)
            read.assert_called_once_with("chrome", "Profile 20")
            with open(cookies) as fh:
                self.assertIn("fresh", fh.read())
            b.drop_gw()

    def test_dedupe_jar_prefers_freshest_hatch_sess(self):
        jar = [
            {"name": "hatch_sess", "value": "stale", "domain": ".muse.ai",
             "path": "/", "expires": 100},
            {"name": "hatch_sess", "value": "fresh", "domain": "muse.ai",
             "path": "/", "expires": 4102444800},
            {"name": "datr", "value": "x", "domain": ".muse.ai",
             "path": "/", "expires": 4102444800},
        ]
        deduped = accounts.dedupe_jar(jar)
        self.assertEqual(
            {c["name"]: c["value"] for c in deduped},
            {"hatch_sess": "fresh", "datr": "x"})
        self.assertIn("hatch_sess=fresh", cli._jar_header(jar))
        self.assertNotIn("stale", cli._jar_header(jar))

    def test_demo_remove_and_rename_in_memory(self):
        with patch.dict(os.environ, {"MUSE_CLI_DEMO_SPEED": "20"}):
            sup = bridge.make_backend(True, lambda n, d: None)
        try:
            res = sup.dispatch("account_rename",
                               {"account_id": "work", "label": "Trading"})
            row = next(r for r in res["accounts"] if r["id"] == "work")
            self.assertEqual(row["label"], "Trading")
            self.assertTrue(row["has_cookies"])
            self.assertIsNotNone(row["cookie_expires_at"])
            self.assertEqual(row["identity_name"], "Muse Work")
            sup.dispatch("connect", {"account_id": "work"})
            res = sup.dispatch("account_remove", {"account_id": "work"})
            self.assertEqual(res["active_account_id"], "personal")
            sup.dispatch("account_remove", {"account_id": "research"})
            sup.dispatch("account_remove", {"account_id": "trading"})
            with self.assertRaisesRegex(bridge.BadRequest, "last account"):
                sup.dispatch("account_remove", {"account_id": "personal"})
        finally:
            sup.close()

    def test_accounts_refresh_reads_dedicated_profile(self):
        jar = [{"name": "hatch_sess", "value": "fresh", "domain": ".muse.ai",
                "expires": 4102444800}]
        with tempfile.TemporaryDirectory() as tmp:
            accounts.add_account(tmp, "trading")
            out = io.StringIO()
            with patch.object(cli, "CONFIG_DIR", tmp), \
                    patch.object(cli.browsers, "read_dedicated_profile",
                                 return_value=(jar, "dedicated chrome profile")) as read, \
                    patch.object(cli, "fetch_session_info",
                                 return_value={"vm_id": "vm-trading"}), \
                    contextlib.redirect_stdout(out):
                cli.cmd_accounts_refresh(argparse.Namespace(id="trading"))
            read.assert_called_once_with(
                os.path.join(tmp, "accounts", "trading", "browser-profile"))
            row = json.loads(out.getvalue())
            self.assertEqual(row["cookie_expires_at"], 4102444800)
            self.assertEqual(row["status"], "signed_in")

    def test_accounts_refresh_without_profile_login_keeps_cookies(self):
        with tempfile.TemporaryDirectory() as tmp:
            accounts.add_account(tmp, "trading")
            cookies = os.path.join(tmp, "accounts", "trading", "cookies.txt")
            with open(cookies, "w") as fh:
                fh.write("hatch_sess=old")
            with patch.object(cli, "CONFIG_DIR", tmp), \
                    patch.object(cli.browsers, "read_dedicated_profile",
                                 side_effect=cli.browsers.BrowserCookieError(
                                     "no muse.ai sign-in yet")):
                with self.assertRaises(SystemExit):
                    cli.cmd_accounts_refresh(argparse.Namespace(id="trading"))
            with open(cookies) as fh:
                self.assertEqual(fh.read(), "hatch_sess=old")

    def test_check_warns_about_expiring_cookie(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = accounts.add_account(tmp, "work")
            cookies = accounts.account_paths(tmp, work)["cookies_file"]
            accounts.write_cookie_jar(cookies, [
                {"name": "hatch_sess", "value": "x", "domain": ".muse.ai",
                 "expires": int(time.time()) + 3 * 86400}])
            out, err = io.StringIO(), io.StringIO()
            with patch.object(cli, "CONFIG_DIR", tmp), \
                    patch.object(cli, "connect",
                                 return_value=FakeGW("vm-work")), \
                    contextlib.redirect_stdout(out), \
                    contextlib.redirect_stderr(err):
                cli.cmd_accounts_check(argparse.Namespace(id="work"))
            rows = json.loads(out.getvalue())
            self.assertEqual(rows[0]["status"], "signed_in")
            self.assertIsNotNone(rows[0]["cookie_expires_at"])
            self.assertIn("expires in about 3 day", err.getvalue())

    def test_doctor_reports_problems_and_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = accounts.add_account(tmp, "work")
            cookies = accounts.account_paths(tmp, work)["cookies_file"]
            accounts.write_cookie_jar(cookies, [
                {"name": "hatch_sess", "value": "x", "domain": ".muse.ai",
                 "expires": int(time.time()) + 2 * 86400}])
            out = io.StringIO()
            with patch.object(cli, "CONFIG_DIR", tmp), \
                    patch.object(cli.browsers, "dedicated_browser_info",
                                 return_value={"available": True,
                                               "browser": "chrome",
                                               "kind": "chromium",
                                               "error": None}), \
                    patch("muse_cli.tui.find_bun", return_value="/bin/bun"), \
                    patch("muse_cli.tui.bun_version", return_value=(1, 3, 14)), \
                    contextlib.redirect_stdout(out):
                with self.assertRaises(SystemExit) as ctx:
                    cli.cmd_doctor(argparse.Namespace(
                        doctor_account=None, no_probe=True))
            self.assertEqual(ctx.exception.code, 1)   # default has no cookies
            report = json.loads(out.getvalue())
            self.assertFalse(report["ok"])
            codes = {p["code"] for p in report["problems"]}
            self.assertIn("missing_cookies", codes)
            self.assertIn("cookie_expiring", codes)
            self.assertTrue(report["bun"]["usable"])
            self.assertEqual(report["dedicated_browser"]["browser"], "chrome")
            # One healthy account, no probe: ok, expiry warning does not fail.
            out = io.StringIO()
            with patch.object(cli, "CONFIG_DIR", tmp), \
                    patch.object(cli.browsers, "dedicated_browser_info",
                                 return_value={"available": True,
                                               "browser": "chrome",
                                               "kind": "chromium",
                                               "error": None}), \
                    patch("muse_cli.tui.find_bun", return_value="/bin/bun"), \
                    patch("muse_cli.tui.bun_version", return_value=(1, 3, 14)), \
                    contextlib.redirect_stdout(out):
                cli.cmd_doctor(argparse.Namespace(
                    doctor_account="work", no_probe=True))
            self.assertTrue(json.loads(out.getvalue())["ok"])

    def test_doctor_probe_signed_out_is_serious_transient_is_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = accounts.add_account(tmp, "work")
            cookies = accounts.account_paths(tmp, work)["cookies_file"]
            accounts.write_cookie_jar(cookies, [
                {"name": "hatch_sess", "value": "x", "domain": ".muse.ai",
                 "expires": 4102444800}])
            for fail, code in ((AuthError("expired"), 1),
                               (RuntimeError("network down"), None)):
                out = io.StringIO()
                with patch.object(cli, "CONFIG_DIR", tmp), \
                        patch.object(cli, "connect", side_effect=fail), \
                        contextlib.redirect_stdout(out):
                    if code:
                        with self.assertRaises(SystemExit) as ctx:
                            cli.cmd_doctor(argparse.Namespace(
                                doctor_account="work", no_probe=False))
                        self.assertEqual(ctx.exception.code, code)
                    else:
                        cli.cmd_doctor(argparse.Namespace(
                            doctor_account="work", no_probe=False))
                report = json.loads(out.getvalue())
                self.assertEqual(report["accounts"][0]["status"],
                                 "signed_out" if code else "unknown")


class SyncChromeTest(unittest.TestCase):
    """Auto-import: Chrome profiles already signed in become accounts."""

    def setUp(self):
        # Gateway probe is mocked ok by default; failure-path tests
        # override it inside their own patch context.
        probe = patch.object(cli, "_probe_gateway", return_value=None)
        probe.start()
        self.addCleanup(probe.stop)

    def login(self, profile, value, expires=4102444800, browser="chrome",
              profile_name=None):
        return {"browser": browser,
                "browser_label": browser.title(), "profile": profile,
                "profile_name": profile_name or profile,
                "expires": expires,
                "jar": [{"name": "hatch_sess", "value": value,
                         "domain": ".muse.ai", "path": "/", "secure": True,
                         "expires": expires}]}

    def sync(self, tmp, found, sessions, dry_run=False):
        def fetch(cookies):
            for marker, info in sessions.items():
                if marker in cookies:
                    if isinstance(info, Exception):
                        raise info
                    return info
            raise AuthError("api/session -> 401 (cookies expired?)")
        with patch.object(cli, "CONFIG_DIR", tmp), \
                patch.object(cli, "COOKIES_FILE",
                             os.path.join(tmp, "cookies.txt")), \
                patch.object(cli.browsers, "read_all_logins",
                             return_value=found), \
                patch.object(cli, "fetch_session_info", side_effect=fetch):
            return cli.sync_chrome_accounts(dry_run=dry_run)

    def test_imports_new_updates_known_dedupes_and_skips(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = accounts.add_account(tmp, "Work")
            accounts.mark_checked(tmp, "work", status="signed_in",
                                  vm_id="vm-work")
            found = {"logins": [
                        self.login("Profile 4", "new-work", expires=4102444800,
                                   profile_name="Work VN"),
                        self.login("Profile 7", "trading-old", expires=4000000000),
                        self.login("Profile 8", "trading-new", expires=4200000000,
                                   profile_name="Trading VN"),
                        self.login("Profile 9", "dead")],
                     "skipped": [{"browser": "chrome", "profile": "Profile 2",
                                  "profile_name": "Old VN",
                                  "reason": "muse.ai login has expired"}]}
            sessions = {"new-work": {"vm_id": "vm-work",
                                     "email": "w@example.com"},
                        "trading-old": {"vm_id": "vm-trading"},
                        "trading-new": {"vm_id": "vm-trading",
                                        "user": {"name": "Trading Muse",
                                                 "email": "t@example.com"}},
                        "dead": AuthError("api/session -> 401")}
            summary = self.sync(tmp, found, sessions)
            self.assertEqual(
                [(r["id"], r["label"]) for r in summary["imported"]],
                [("trading-muse", "Trading Muse")])
            self.assertEqual(
                [(r["id"], r["profile"]) for r in summary["updated"]],
                [("work", "Profile 4")])
            reasons = {(r["profile"], r["reason"])
                       for r in summary["skipped"]}
            self.assertIn(("Profile 2", "muse.ai login has expired"), reasons)
            self.assertTrue(any(p == "Profile 7" and "same muse.ai account" in r
                                for p, r in reasons))
            self.assertTrue(any(p == "Profile 9" and "401" in r
                                for p, r in reasons))
            # Newest duplicate wins; values never enter the summary.
            with open(os.path.join(tmp, "accounts", "trading-muse",
                                   "cookies.txt")) as fh:
                self.assertIn("hatch_sess\ttrading-new", fh.read())
            with open(os.path.join(tmp, "accounts", "work",
                                   "cookies.txt")) as fh:
                self.assertIn("hatch_sess\tnew-work", fh.read())
            self.assertNotIn("trading-new", json.dumps(summary))
            rows, _ = accounts.list_accounts(tmp)
            trading = next(r for r in rows if r["id"] == "trading-muse")
            self.assertEqual((trading["status"], trading["vm_id"],
                              trading["identity_name"]),
                             ("signed_in", "vm-trading", "Trading Muse"))
            # Summary rows name the source profile + email, and the
            # registry records them for the imported account and for
            # the pre-existing account matched by vm alike.
            imported = summary["imported"][0]
            self.assertEqual(
                (imported["browser_label"], imported["profile_name"],
                 imported["email"]),
                ("Chrome", "Trading VN", "t@example.com"))
            updated = summary["updated"][0]
            self.assertEqual(
                (updated["browser_label"], updated["profile_name"],
                 updated["email"]),
                ("Chrome", "Work VN", "w@example.com"))
            skipped_old = next(r for r in summary["skipped"]
                               if r["profile"] == "Profile 2")
            self.assertEqual(
                (skipped_old["browser_label"], skipped_old["profile_name"],
                 skipped_old["email"]), ("Chrome", "Old VN", None))
            self.assertEqual(
                (trading["login_browser"], trading["login_profile"],
                 trading["login_profile_name"], trading["login_email"]),
                ("chrome", "Profile 8", "Trading VN", "t@example.com"))
            work_row = next(r for r in rows if r["id"] == "work")
            self.assertEqual(
                (work_row["login_browser"], work_row["login_profile"],
                 work_row["login_profile_name"], work_row["login_email"]),
                ("chrome", "Profile 4", "Work VN", "w@example.com"))
            # A second sync updates both, imports nothing, deletes nothing.
            again = self.sync(tmp, found, sessions)
            self.assertEqual(again["imported"], [])
            self.assertEqual({r["id"] for r in again["updated"]},
                             {"work", "trading-muse"})
            self.assertEqual(len(accounts.list_accounts(tmp)[0]), 3)

    def test_legacy_default_refreshes_instead_of_duplicating(self):
        with tempfile.TemporaryDirectory() as tmp:
            accounts.write_cookie_jar(os.path.join(tmp, "cookies.txt"), [
                {"name": "hatch_sess", "value": "old-default",
                 "domain": ".muse.ai", "expires": 4102444800}])
            found = {"logins": [self.login("Default", "fresh-default")],
                     "skipped": []}
            sessions = {"old-default": {"vm_id": "vm-main"},
                        "fresh-default": {"vm_id": "vm-main",
                                          "email": "me@example.com"}}
            summary = self.sync(tmp, found, sessions)
            self.assertEqual(summary["imported"], [])
            self.assertEqual([r["id"] for r in summary["updated"]],
                             ["default"])
            self.assertEqual(len(accounts.list_accounts(tmp)[0]), 1)

    def test_label_falls_back_to_browser_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            found = {"logins": [self.login("Profile 4", "solo")],
                     "skipped": []}
            summary = self.sync(tmp, found, {"solo": {"vm_id": "vm-solo"}})
            self.assertEqual(summary["imported"][0]["label"],
                             "Chrome Profile 4")

    def test_label_falls_back_to_real_profile_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            found = {"logins": [self.login("Profile 3", "solo",
                                           profile_name="Trading VN")],
                     "skipped": []}
            summary = self.sync(tmp, found, {"solo": {"vm_id": "vm-solo"}})
            self.assertEqual(summary["imported"][0]["label"], "Trading VN")
            acct, _ = accounts.get_account(tmp, "trading-vn")
            self.assertEqual(
                (acct["login_profile"], acct["login_profile_name"],
                 acct["login_email"]),
                ("Profile 3", "Trading VN", None))

    def test_dry_run_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            found = {"logins": [self.login("Profile 4", "solo",
                                           profile_name="Solo VN")],
                     "skipped": []}
            summary = self.sync(
                tmp, found,
                {"solo": {"vm_id": "vm-solo", "email": "s@example.com"}},
                dry_run=True)
            self.assertTrue(summary["dry_run"])
            self.assertEqual(summary["imported"][0]["id"], None)
            self.assertEqual(
                (summary["imported"][0]["profile_name"],
                 summary["imported"][0]["email"]),
                ("Solo VN", "s@example.com"))
            self.assertFalse(os.path.exists(os.path.join(tmp, "accounts.json")))
            self.assertFalse(os.path.exists(os.path.join(tmp, "accounts")))

    def test_relogin_in_source_profile_updates_account_vm_changed(self):
        # User signed in again in Profile 20; the login's VM changed
        # (handoff). The account slot that came from that profile gets
        # the fresh jar instead of a duplicate account being created
        # while the old row stays offline.
        with tempfile.TemporaryDirectory() as tmp:
            accounts.add_account(tmp, "RE game")
            accounts.mark_checked(tmp, "re-game", status="unknown",
                                  vm_id="vm-old")
            accounts.update_account(tmp, "re-game", login_browser="chrome",
                                    login_profile="Profile 20",
                                    login_profile_name="RE game")
            found = {"logins": [self.login("Profile 20", "fresh-cookie",
                                           profile_name="RE game")],
                     "skipped": []}
            summary = self.sync(tmp, found,
                                {"fresh-cookie": {"vm_id": "vm-new",
                                                  "name": "RE game"}})
            self.assertEqual(summary["imported"], [])
            self.assertEqual([r["id"] for r in summary["updated"]],
                             ["re-game"])
            self.assertTrue(summary["updated"][0]["vm_changed"])
            self.assertTrue(summary["updated"][0]["gateway_ok"])
            acct, _ = accounts.get_account(tmp, "re-game")
            self.assertEqual(acct["vm_id"], "vm-new")
            self.assertEqual(acct["status"], "signed_in")
            cookies = os.path.join(tmp, "accounts", "re-game",
                                   "cookies.txt")
            with open(cookies) as fh:
                self.assertIn("fresh-cookie", fh.read())

    def test_gateway_probe_failure_is_not_imported(self):
        # Session verifies, gateway refuses (400): nothing is written,
        # the account is not marked signed_in, and the summary says
        # which step failed instead of reporting a false import.
        with tempfile.TemporaryDirectory() as tmp:
            accounts.add_account(tmp, "RE game")
            accounts.mark_checked(tmp, "re-game", status="unknown",
                                  vm_id="vm-old")
            accounts.update_account(tmp, "re-game", login_browser="chrome",
                                    login_profile="Profile 20")
            cookies = os.path.join(tmp, "accounts", "re-game",
                                   "cookies.txt")
            with open(cookies, "w") as fh:
                fh.write("hatch_sess=old-cookie")
            found = {"logins": [self.login("Profile 20", "fresh-cookie")],
                     "skipped": []}
            with patch.object(
                    cli, "_probe_gateway",
                    side_effect=RuntimeError(
                        "gateway probe refused (HTTP 400)")):
                summary = self.sync(tmp, found,
                                    {"fresh-cookie": {"vm_id": "vm-new"}})
            self.assertEqual(summary["updated"], [])
            self.assertEqual(summary["imported"], [])
            self.assertIn("gateway probe refused (HTTP 400)",
                          summary["skipped"][0]["reason"])
            with open(cookies) as fh:
                self.assertIn("old-cookie", fh.read())
            acct, _ = accounts.get_account(tmp, "re-game")
            self.assertEqual(acct["vm_id"], "vm-old")
            self.assertNotEqual(acct["status"], "signed_in")

    def test_bridge_sync_spawns_runtime_and_emits_accounts_updated(self):
        with tempfile.TemporaryDirectory() as tmp:
            events = []
            default = make_backend("default", FakeGW("vm-default"))
            default.cfg["config_dir"] = tmp
            found = {"logins": [self.login("Profile 4", "solo")],
                     "skipped": []}
            with patch.object(cli, "CONFIG_DIR", tmp), \
                    patch.object(cli, "COOKIES_FILE",
                                 os.path.join(tmp, "cookies.txt")), \
                    patch.object(cli.browsers, "read_all_logins",
                                 return_value=found), \
                    patch.object(cli, "fetch_session_info",
                                 return_value={"vm_id": "vm-solo",
                                               "name": "Solo"}), \
                    patch.object(cli, "connect",
                                 return_value=FakeGW("vm-solo")):
                sup = bridge.Supervisor(
                    lambda n, d: events.append((n, d)),
                    backends=[default], active_id="default")
                try:
                    res = sup.dispatch("accounts_sync_chrome", {})
                    self.assertEqual([r["id"] for r in res["summary"]["imported"]],
                                     ["solo"])
                    self.assertEqual([r["id"] for r in res["accounts"]],
                                     ["default", "solo"])
                    self.assertIn("solo", sup.runtimes)
                    updated = [d for n, d in events
                               if n == "accounts_updated"]
                    self.assertEqual(len(updated), 1)
                    self.assertEqual(
                        [r["id"] for r in updated[0]["accounts"]],
                        ["default", "solo"])
                finally:
                    sup.close()

    def test_auto_import_runs_once_in_background_on_first_connect(self):
        with tempfile.TemporaryDirectory() as tmp:
            events = []
            default = make_backend("default", FakeGW("vm-default"))
            default.cfg["config_dir"] = tmp
            found = {"logins": [self.login("Profile 4", "solo")],
                     "skipped": []}
            with patch.object(cli, "CONFIG_DIR", tmp), \
                    patch.object(cli, "COOKIES_FILE",
                                 os.path.join(tmp, "cookies.txt")), \
                    patch.object(cli.browsers, "read_all_logins",
                                 return_value=found) as scan, \
                    patch.object(cli, "fetch_session_info",
                                 return_value={"vm_id": "vm-solo"}), \
                    patch.object(cli, "connect",
                                 return_value=FakeGW("vm-solo")):
                sup = bridge.Supervisor(
                    lambda n, d: events.append((n, d)),
                    backends=[default], active_id="default",
                    auto_import=True)
                try:
                    sup.dispatch("connect", {"account_id": "default"})
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline and not any(
                            n == "accounts_updated" for n, _d in events):
                        time.sleep(0.02)
                    self.assertTrue(any(n == "accounts_updated"
                                        for n, _d in events))
                    self.assertIn("chrome-profile-4", sup.runtimes)
                    sup.dispatch("connect", {"account_id": "default"})
                    time.sleep(0.1)
                    self.assertEqual(scan.call_count, 1)
                finally:
                    sup.close()


class LoginPickerSupervisorTest(unittest.TestCase):
    """login_profiles_list / import / open through the supervisor."""

    def setUp(self):
        probe = patch.object(cli, "_probe_gateway", return_value=None)
        probe.start()
        self.addCleanup(probe.stop)

    def profile(self, browser="chrome", profile="Profile 1", name="Work",
                state="signed_in", readable=True, error=None):
        signed_in = {"signed_in": True, "signed_out": False}.get(state)
        return {"id": f"{browser}:{profile}", "browser": browser,
                "browser_label": browser.title(), "profile": profile,
                "profile_dir": profile, "profile_name": name, "name": name,
                "signed_in": signed_in, "has_login": signed_in,
                "login_state": state,
                "expires": 4102444800 if state == "signed_in" else None,
                "readable": readable,
                "can_import": bool(readable and state == "signed_in"),
                "can_open": readable, "error": error}

    def jar(self, value="secret-value"):
        return [{"name": "hatch_sess", "value": value,
                 "domain": ".muse.ai", "path": "/", "secure": True,
                 "expires": 4102444800}]

    def supervisor(self, tmp, events):
        default = make_backend("default", FakeGW("vm-default"))
        default.cfg["config_dir"] = tmp
        return bridge.Supervisor(lambda n, d: events.append((n, d)),
                                 backends=[default], active_id="default")

    def test_list_matches_by_source_and_vm_probe(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = accounts.add_account(tmp, "Work")
            accounts.mark_checked(tmp, "work", status="signed_in",
                                  vm_id="vm-work")
            accounts.update_account(tmp, "work", login_browser="chrome",
                                    login_profile="Profile 1",
                                    login_email="w@example.com")
            # Registered before source metadata existed: matched by vm
            # on rescan, which must backfill where its login lives.
            accounts.add_account(tmp, "Trading")
            accounts.mark_checked(tmp, "trading", status="signed_in",
                                  vm_id="vm-trading")
            events = []
            rows = [self.profile(),
                    self.profile("chrome", "Profile 7", "Trading"),
                    self.profile("firefox", "plain.default", "Plain",
                                 state="signed_out"),
                    self.profile("edge", "Default", "Default",
                                 state="unknown", readable=False,
                                 error="reading Edge profiles directly "
                                       "is macOS-only")]
            with patch.object(cli, "CONFIG_DIR", tmp), \
                    patch.object(cli, "COOKIES_FILE",
                                 os.path.join(tmp, "cookies.txt")), \
                    patch.object(bridge.browsers, "all_browser_profiles",
                                 return_value=[dict(r) for r in rows]), \
                    patch.object(bridge.browsers, "read_profile_login",
                                 return_value=(self.jar(), "chrome")) as read, \
                    patch.object(cli, "fetch_session_info",
                                 return_value={"vm_id": "vm-trading",
                                               "name": "Trading Muse",
                                               "email": "t@example.com"}):
                sup = self.supervisor(tmp, events)
                try:
                    res = sup.dispatch("login_profiles_list", {})
                    by_id = {r["id"]: r for r in res["profiles"]}
                    # Source match needs no decrypt/probe, carries the
                    # account alias + email, and backfills the display
                    # name the registry was missing.
                    self.assertEqual(
                        (by_id["chrome:Profile 1"]["account_id"],
                         by_id["chrome:Profile 1"]["vm_id"],
                         by_id["chrome:Profile 1"]["imported"],
                         by_id["chrome:Profile 1"]["account_alias"],
                         by_id["chrome:Profile 1"]["identity_email"]),
                        ("work", "vm-work", True, "Work", "w@example.com"))
                    work_acct, _ = accounts.get_account(tmp, "work")
                    self.assertEqual(work_acct["login_profile_name"], "Work")
                    # Signed-in profile matched by vm probe: alias +
                    # email on the row, source metadata backfilled.
                    trading_row = by_id["chrome:Profile 7"]
                    self.assertEqual(
                        (trading_row["vm_id"], trading_row["account_id"],
                         trading_row["account_alias"],
                         trading_row["identity_email"],
                         trading_row["imported"]),
                        ("vm-trading", "trading", "Trading",
                         "t@example.com", True))
                    trading_acct, _ = accounts.get_account(tmp, "trading")
                    self.assertEqual(
                        (trading_acct["login_browser"],
                         trading_acct["login_profile"],
                         trading_acct["login_profile_name"],
                         trading_acct["login_email"],
                         trading_acct["identity_name"]),
                        ("chrome", "Profile 7", "Trading",
                         "t@example.com", "Trading Muse"))
                    # The public account row exposes the same metadata.
                    accounts_row = accounts.public_account(
                        tmp, trading_acct, "default")
                    self.assertEqual(
                        (accounts_row["login_profile_name"],
                         accounts_row["login_email"]),
                        ("Trading", "t@example.com"))
                    self.assertEqual(
                        by_id["firefox:plain.default"]["login_state"],
                        "signed_out")
                    self.assertIn("macOS-only",
                                  by_id["edge:Default"]["error"])
                    self.assertNotIn("secret-value", json.dumps(res))
                    # probe=false is the fast rescan: no profile reads.
                    read.reset_mock()
                    sup.dispatch("login_profiles_list", {"probe": False})
                    read.assert_not_called()
                finally:
                    sup.close()

    def test_import_dedupes_by_vm_and_records_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            accounts.add_account(tmp, "Work")
            accounts.mark_checked(tmp, "work", status="signed_in",
                                  vm_id="vm-work")
            events = []
            rows = [self.profile(),
                    self.profile("chrome", "Profile 7", "Trading")]
            sessions = {"work-secret": {"vm_id": "vm-work", "name": "Work",
                                        "email": "w@example.com"},
                        "trading-secret": {"vm_id": "vm-trading",
                                           "name": "Trading",
                                           "email": "t@example.com"}}
            def fetch(cookies):
                for marker, info in sessions.items():
                    if marker in cookies:
                        return info
                raise AuthError("401")
            def read(browser, profile):
                value = ("work-secret" if profile == "Profile 1"
                         else "trading-secret")
                return self.jar(value), f"{browser} ({profile})"
            with patch.object(cli, "CONFIG_DIR", tmp), \
                    patch.object(cli, "COOKIES_FILE",
                                 os.path.join(tmp, "cookies.txt")), \
                    patch.object(bridge.browsers, "all_browser_profiles",
                                 return_value=[dict(r) for r in rows]), \
                    patch.object(bridge.browsers, "find_browser_profile",
                                 side_effect=lambda b, p: next(
                                     dict(r) for r in rows
                                     if r["browser"] == b
                                     and r["profile"] == p)), \
                    patch.object(bridge.browsers, "read_profile_login",
                                 side_effect=read), \
                    patch.object(cli, "fetch_session_info",
                                 side_effect=fetch), \
                    patch.object(
                        cli, "connect",
                        side_effect=lambda cfg: FakeGW(
                            "vm-" + cfg["account_id"])):
                sup = self.supervisor(tmp, events)
                try:
                    updated = sup.dispatch(
                        "login_profile_import",
                        {"profile_id": "chrome:Profile 1"})
                    self.assertEqual(updated["action"], "updated")
                    self.assertEqual(updated["account"]["id"], "work")
                    self.assertNotIn("work-secret", json.dumps(updated))
                    imported = sup.dispatch(
                        "login_profile_import",
                        {"browser": "chrome", "profile": "Profile 7"})
                    self.assertEqual(imported["action"], "imported")
                    self.assertEqual(imported["account"]["id"], "trading")
                    self.assertIn("trading", sup.runtimes)
                    acct, _ = accounts.get_account(tmp, "trading")
                    self.assertEqual(
                        (acct["login_browser"], acct["login_profile"],
                         acct["login_profile_name"], acct["login_email"],
                         acct["vm_id"]),
                        ("chrome", "Profile 7", "Trading",
                         "t@example.com", "vm-trading"))
                    work_acct, _ = accounts.get_account(tmp, "work")
                    self.assertEqual(
                        (work_acct["login_profile_name"],
                         work_acct["login_email"]),
                        ("Work", "w@example.com"))
                    self.assertEqual(
                        (imported["profile"]["identity_email"],
                         imported["profile"]["account_alias"],
                         imported["summary"]["imported"][0]["profile_name"],
                         imported["summary"]["imported"][0]["email"]),
                        ("t@example.com", "Trading", "Trading",
                         "t@example.com"))
                    self.assertEqual(
                        (imported["account"]["login_profile_name"],
                         imported["account"]["login_email"]),
                        ("Trading", "t@example.com"))
                    # Importing the same profile again updates, never
                    # registers a duplicate.
                    again = sup.dispatch(
                        "login_profile_import",
                        {"browser": "chrome", "profile": "Profile 7"})
                    self.assertEqual(again["action"], "updated")
                    self.assertEqual(len(accounts.list_accounts(tmp)[0]), 3)
                    updated_events = [d for n, d in events
                                      if n == "accounts_updated"]
                    self.assertEqual(len(updated_events), 3)
                finally:
                    sup.close()

    def test_import_signed_out_or_unreadable_is_clear_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            events = []
            rows = [self.profile("firefox", "plain.default", "Plain",
                                 state="signed_out"),
                    self.profile("edge", "Default", "Default",
                                 state="unknown", readable=False,
                                 error="reading Edge profiles directly "
                                       "is macOS-only")]
            with patch.object(cli, "CONFIG_DIR", tmp), \
                    patch.object(bridge.browsers, "find_browser_profile",
                                 side_effect=lambda b, p: next(
                                     dict(r) for r in rows
                                     if r["browser"] == b
                                     and r["profile"] == p)):
                sup = self.supervisor(tmp, events)
                try:
                    with self.assertRaisesRegex(
                            bridge.BadRequest, "no muse.ai login yet"):
                        sup.dispatch("login_profile_import",
                                     {"browser": "firefox",
                                      "profile": "plain.default"})
                    with self.assertRaisesRegex(
                            bridge.BadRequest, "macOS-only"):
                        sup.dispatch("login_profile_open",
                                     {"browser": "edge",
                                      "profile": "Default"})
                finally:
                    sup.close()

    def test_import_gateway_probe_failure_creates_nothing(self):
        # Session verifies but the gateway refuses (400): the import
        # reports the failing step and creates no account.
        with tempfile.TemporaryDirectory() as tmp:
            events = []
            row = self.profile("chrome", "Profile 20", "RE game")
            with patch.object(cli, "CONFIG_DIR", tmp), \
                    patch.object(cli, "COOKIES_FILE",
                                 os.path.join(tmp, "cookies.txt")), \
                    patch.object(bridge.browsers, "find_browser_profile",
                                 return_value=dict(row)), \
                    patch.object(bridge.browsers, "read_profile_login",
                                 return_value=(self.jar("fresh"),
                                               "chrome")), \
                    patch.object(cli, "fetch_session_info",
                                 return_value={"vm_id": "vm-new",
                                               "name": "RE game"}), \
                    patch.object(cli, "_probe_gateway",
                                 side_effect=RuntimeError(
                                     "gateway probe refused (HTTP 400)")):
                sup = self.supervisor(tmp, events)
                try:
                    with self.assertRaisesRegex(
                            bridge.BadRequest,
                            "was not imported: gateway probe refused"):
                        sup.dispatch("login_profile_import",
                                     {"browser": "chrome",
                                      "profile": "Profile 20"})
                    rows, _ = accounts.list_accounts(tmp)
                    self.assertEqual([r["id"] for r in rows], ["default"])
                finally:
                    sup.close()

    def test_open_waits_imports_and_emits(self):
        with tempfile.TemporaryDirectory() as tmp:
            events = []
            row = self.profile("firefox", "plain.default", "Plain",
                               state="signed_out")
            with patch.object(cli, "CONFIG_DIR", tmp), \
                    patch.object(cli, "COOKIES_FILE",
                                 os.path.join(tmp, "cookies.txt")), \
                    patch.object(bridge.browsers, "find_browser_profile",
                                 return_value=dict(row)), \
                    patch.object(bridge.browsers, "open_browser_profile",
                                 return_value={"opened": True,
                                               "url": "https://muse.ai/"}) as opened, \
                    patch.object(bridge.browsers, "wait_for_profile_login",
                                 return_value=(self.jar("fresh"),
                                               "firefox")) as waited, \
                    patch.object(cli, "fetch_session_info",
                                 return_value={"vm_id": "vm-plain",
                                               "name": "Plain"}), \
                    patch.object(cli, "connect",
                                 return_value=FakeGW("vm-plain")):
                sup = self.supervisor(tmp, events)
                try:
                    res = sup.dispatch(
                        "login_profile_open",
                        {"browser": "firefox", "profile": "plain.default",
                         "wait": True, "timeout_s": 120, "poll_s": 1})
                    self.assertEqual((res["action"], res["opened"],
                                      res["waiting"]),
                                     ("imported", True, False))
                    opened.assert_called_once_with("firefox",
                                                   "plain.default")
                    self.assertEqual(waited.call_args.kwargs["timeout"], 120)
                    self.assertIn("accounts_updated",
                                  [n for n, _d in events])
                    self.assertIn("login_profile", [n for n, _d in events])
                finally:
                    sup.close()

    def test_open_async_cancel_and_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            events = []
            row = self.profile("firefox", "plain.default", "Plain",
                               state="signed_out")

            def wait_cancel(browser, profile, timeout=None, poll=None,
                            cancel=None, baseline_fingerprint=None):
                cancel.wait(5)
                raise browsers.LoginWaitCancelled("cancelled by user")

            with patch.object(cli, "CONFIG_DIR", tmp), \
                    patch.object(bridge.browsers, "find_browser_profile",
                                 return_value=dict(row)), \
                    patch.object(bridge.browsers, "open_browser_profile",
                                 return_value={"opened": True,
                                               "url": "https://muse.ai/"}), \
                    patch.object(bridge.browsers, "wait_for_profile_login",
                                 side_effect=wait_cancel):
                sup = self.supervisor(tmp, events)
                try:
                    res = sup.dispatch(
                        "login_profile_open",
                        {"browser": "firefox", "profile": "plain.default"})
                    self.assertTrue(res["waiting"])
                    cancelled = sup.dispatch(
                        "login_profile_open_cancel",
                        {"browser": "firefox", "profile": "plain.default"})
                    self.assertTrue(cancelled["cancelled"])
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline and not any(
                            n == "login_profile"
                            and d.get("state") == "cancelled"
                            for n, d in events):
                        time.sleep(0.02)
                    self.assertTrue(any(
                        n == "login_profile" and d.get("state") == "cancelled"
                        for n, d in events))
                finally:
                    sup.close()

            with patch.object(cli, "CONFIG_DIR", tmp), \
                    patch.object(bridge.browsers, "find_browser_profile",
                                 return_value=dict(row)), \
                    patch.object(bridge.browsers, "open_browser_profile",
                                 return_value={"opened": True,
                                               "url": "https://muse.ai/"}), \
                    patch.object(
                        bridge.browsers, "wait_for_profile_login",
                        side_effect=browsers.BrowserCookieError(
                            "timed out after 5s waiting for sign-in")):
                sup = self.supervisor(tmp, events)
                try:
                    with self.assertRaisesRegex(bridge.BadRequest,
                                                "timed out"):
                        sup.dispatch(
                            "login_profile_open",
                            {"browser": "firefox",
                             "profile": "plain.default", "wait": True,
                             "timeout_s": 5})
                finally:
                    sup.close()

    def test_demo_login_picker(self):
        events = []
        with patch.dict(os.environ, {"MUSE_CLI_DEMO_SPEED": "20"}):
            sup = bridge.make_backend(
                True, lambda n, d: events.append((n, d)))
        try:
            rows = sup.dispatch("login_profiles_list", {})["profiles"]
            self.assertEqual(
                [(r["id"], r["login_state"], r["account_id"]) for r in rows],
                [("chrome:Default", "signed_in", "personal"),
                 ("chrome:Profile 1", "signed_in", "work"),
                 ("chrome:Profile 3", "signed_out", "trading"),
                 ("firefox:research.default-release", "signed_out",
                  "research"),
                 ("brave:Profile 2", "signed_out", None),
                 ("edge:Default", "unknown", None)])
            trading_profile = next(r for r in rows
                                   if r["id"] == "chrome:Profile 3")
            self.assertEqual(
                (trading_profile["browser_label"],
                 trading_profile["profile_name"],
                 trading_profile["identity_email"],
                 trading_profile["account_alias"]),
                ("Chrome", "Trading VN", "trading@demo.example",
                 "Trading"))
            updated = sup.dispatch("login_profile_import",
                                   {"profile_id": "chrome:Default"})
            self.assertEqual((updated["action"],
                              updated["account"]["id"]),
                             ("updated", "personal"))
            opened = sup.dispatch(
                "login_profile_open",
                {"browser": "firefox",
                 "profile": "research.default-release", "wait": True})
            self.assertEqual((opened["action"], opened["account"]["id"]),
                             ("updated", "research"))
            # Signing in again in the offline account's source profile
            # brings it back online.
            opened = sup.dispatch(
                "login_profile_open",
                {"browser": "chrome", "profile": "Profile 3",
                 "wait": True})
            self.assertEqual((opened["action"], opened["account"]["id"],
                              opened["profile"]["login_state"]),
                             ("updated", "trading", "signed_in"))
            deadline = time.monotonic() + 5
            trading = opened["account"]
            while trading["connection"] != "online" \
                    and time.monotonic() < deadline:
                time.sleep(0.02)
                trading = next(
                    r for r in sup.dispatch("accounts", {})["accounts"]
                    if r["id"] == "trading")
            self.assertEqual(trading["connection"], "online")
            with self.assertRaisesRegex(bridge.BadRequest, "macOS-only"):
                sup.dispatch("login_profile_open",
                             {"browser": "edge", "profile": "Default"})
            self.assertIn("accounts_updated", [n for n, _d in events])
        finally:
            sup.close()

    def test_auto_approve_policy_persists_and_applies_to_background(self):
        with tempfile.TemporaryDirectory() as tmp:
            accounts.add_account(tmp, "Work")
            events = []
            work_gw = FakeGW("vm-work")
            work_gw.approvals = {"pending": [
                {"approval_id": "a1",
                 "reason": "Run a shell command: pytest -q",
                 "message_revision": 1}]}
            # FakeGW in this module answers egress.approvals with [].
            orig = work_gw.call_json
            def call_json(method, path_params=None, body=None, query=None,
                          timeout=30):
                if method == "egress.approvals":
                    return work_gw.approvals
                return orig(method, path_params, body, query, timeout)
            work_gw.call_json = call_json
            backends = [make_backend("default", FakeGW("vm-default")),
                        make_backend("work", work_gw)]
            for b in backends:
                b.cfg["config_dir"] = tmp
            with patch.object(cli, "CONFIG_DIR", tmp):
                sup = bridge.Supervisor(
                    lambda n, d: events.append((n, d)), backends=backends,
                    active_id="default")
                try:
                    res = sup.dispatch(
                        "account_auto_approve",
                        {"account_id": "work", "policy": "all"})
                    row = next(r for r in res["accounts"]
                               if r["id"] == "work")
                    self.assertEqual(row["auto_approve"], "all")
                    acct, _ = accounts.get_account(tmp, "work")
                    self.assertEqual(acct["auto_approve"], "all")
                    self.assertTrue(
                        sup.runtimes["work"].backend.background)
                    # The queued approvals refresh decides the waiting
                    # card on the background account.
                    pending = sup.dispatch(
                        "approvals", {"account_id": "work"})["pending"]
                    self.assertEqual(pending, [])
                finally:
                    sup.close()


if __name__ == "__main__":
    unittest.main()
