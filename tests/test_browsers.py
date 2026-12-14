import ctypes
import hashlib
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import json
import unittest
from unittest.mock import patch

from muse_cli import browsers

KEY = b"k" * 16


def fake_decrypt(key, iv, data):
    return data


def blob(host, value, prefix=True):
    digest = hashlib.sha256(host.encode()).digest() if prefix else b""
    return b"v10" + digest + value.encode()


def make_db(path, rows):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE cookies (host_key TEXT, name TEXT, path TEXT, is_secure INTEGER, "
               "expires_utc INTEGER, value TEXT, encrypted_value BLOB)")
    db.executemany("INSERT INTO cookies VALUES (?,?,?,?,?,?,?)", rows)
    db.commit()
    db.close()


def row(host, name, value, expires=13400000000000000, plain=None):
    return (host, name, "/", 1, expires, plain or "", b"" if plain else blob(host, value))


class ReadCookiesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = patch.object(browsers, "SUPPORT", self.tmp.name)
        p.start()
        self.addCleanup(p.stop)
        p = patch.object(browsers, "supported", return_value=True)
        p.start()
        self.addCleanup(p.stop)
        p = patch("time.time", return_value=1700000000)
        p.start()
        self.addCleanup(p.stop)
        # Never fall back to the real Firefox profiles of whoever runs the tests.
        self.ff_root = os.path.join(self.tmp.name, "firefox")
        p = patch.object(browsers, "firefox_roots", return_value=[self.ff_root])
        p.start()
        self.addCleanup(p.stop)
        self.asked = []

    def firefox(self, profile, rows, origin=""):
        path = os.path.join(self.ff_root, profile, "cookies.sqlite")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        db = sqlite3.connect(path)
        db.execute("CREATE TABLE IF NOT EXISTS moz_cookies (originAttributes TEXT NOT NULL DEFAULT '', "
                   "name TEXT, value TEXT, host TEXT, path TEXT, expiry INTEGER, isSecure INTEGER)")
        db.executemany("INSERT INTO moz_cookies VALUES (?,?,?,?,?,?,?)",
                       [(origin, n, v, h, "/", e, 1) for h, n, v, e in rows])
        db.commit()
        db.close()

    def key_for(self, service, account):
        self.asked.append(service)
        return KEY

    def read(self, browser="auto"):
        return browsers.read_cookies(browser, key_for=self.key_for, decrypt=fake_decrypt)

    def chrome(self, profile, rows, network=True):
        sub = "Network/Cookies" if network else "Cookies"
        make_db(os.path.join(self.tmp.name, "Google/Chrome", profile, sub), rows)

    def test_decrypts_muse_cookies_and_strips_host_hash(self):
        self.chrome("Default", [
            row(".muse.ai", "hatch_sess", "SESS"),
            row("muse.ai", "hatch_native_auth_device", "DEV"),
            row(".example.com", "other", "NOPE"),
            row(".notmuse.ai", "other", "NOPE"),
            row("other.muse.ai", "hatch_sess", "SUBDOMAIN"),
            row(".other.muse.ai", "subdomain_only", "NOPE"),
        ])
        jar, source = self.read()
        self.assertEqual(source, "chrome (Default)")
        self.assertEqual({c["name"]: c["value"] for c in jar},
                         {"hatch_sess": "SESS", "hatch_native_auth_device": "DEV"})
        sess = next(c for c in jar if c["name"] == "hatch_sess")
        self.assertEqual((sess["domain"], sess["path"], sess["secure"]), (".muse.ai", "/", True))
        self.assertEqual(sess["expires"], 13400000000 - 11644473600)

    def test_value_without_host_hash_prefix_and_plaintext_rows(self):
        self.chrome("Default", [
            ("muse.ai", "hatch_sess", "/", 0, 0, "", blob("muse.ai", "OLD", prefix=False)),
            ("muse.ai", "theme", "/", 0, 0, "dark", b""),
        ], network=False)
        jar, _ = self.read()
        self.assertEqual({c["name"]: c["value"] for c in jar}, {"hatch_sess": "OLD", "theme": "dark"})
        self.assertEqual(jar[0]["expires"], 0)

    def test_picks_the_logged_in_profile_and_asks_keychain_once(self):
        self.chrome("Profile 1", [row(".muse.ai", "theme", "x")])
        self.chrome("Profile 2", [row(".muse.ai", "hatch_sess", "P2", expires=13360000000000000)])
        self.chrome("Profile 3", [row(".muse.ai", "hatch_sess", "P3", expires=13400000000000000)])
        jar, source = self.read()
        self.assertEqual(source, "chrome (Profile 3)")
        self.assertEqual(next(c["value"] for c in jar if c["name"] == "hatch_sess"), "P3")
        self.assertEqual(self.asked, ["Chrome Safe Storage"])

    def test_read_all_logins_every_profile_keychain_once_expired_skipped(self):
        self.chrome("Profile 4", [row(".muse.ai", "hatch_sess", "P4")])
        self.chrome("Profile 7", [row(".muse.ai", "hatch_sess", "P7")])
        # Expired before the patched now=1700000000.
        self.chrome("Profile 9", [row(".muse.ai", "hatch_sess", "OLD",
                                      expires=13300000000000000)])
        self.firefox("work.default",
                     [(".muse.ai", "hatch_sess", "FF", 9999999999)])
        # Display names: Chromium Local State / Preferences, Firefox
        # profiles.ini — what the user sees in the browser itself.
        chrome_dir = os.path.join(self.tmp.name, "Google/Chrome")
        with open(os.path.join(chrome_dir, "Local State"), "w") as fh:
            json.dump({"profile": {"info_cache": {
                "Profile 4": {"name": "Trading VN"},
                "Profile 9": {"name": "Old VN"}}}}, fh)
        with open(os.path.join(chrome_dir, "Profile 7", "Preferences"),
                  "w") as fh:
            json.dump({"profile": {"name": "Work VN"}}, fh)
        with open(os.path.join(self.ff_root, "profiles.ini"), "w") as fh:
            fh.write("[Profile0]\nName=Work FF\nIsRelative=1\n"
                     "Path=work.default\n")
        found = browsers.read_all_logins(key_for=self.key_for,
                                         decrypt=fake_decrypt)
        self.assertEqual(
            [(r["browser"], r["profile"],
              next(c["value"] for c in r["jar"]
                   if c["name"] == "hatch_sess"))
             for r in found["logins"]],
            [("chrome", "Profile 4", "P4"), ("chrome", "Profile 7", "P7"),
             ("firefox", "work.default", "FF")])
        self.assertEqual(self.asked, ["Chrome Safe Storage"])
        self.assertEqual(
            [(r["browser_label"], r["profile"], r["profile_name"])
             for r in found["logins"]],
            [("Chrome", "Profile 4", "Trading VN"),
             ("Chrome", "Profile 7", "Work VN"),
             ("Firefox", "work.default", "Work FF")])
        self.assertEqual(found["skipped"], [{
            "browser": "chrome", "browser_label": "Chrome",
            "profile": "Profile 9", "profile_name": "Old VN",
            "reason": "muse.ai login has expired"}])

    def test_login_profiles_carry_display_name_and_browser_label(self):
        self.chrome("Profile 4", [row(".muse.ai", "hatch_sess", "P4")])
        with open(os.path.join(self.tmp.name, "Google/Chrome",
                               "Local State"), "w") as fh:
            json.dump({"profile": {"info_cache": {
                "Profile 4": {"name": "Trading VN"}}}}, fh)
        self.firefox("work.default",
                     [(".muse.ai", "hatch_sess", "FF", 9999999999)])
        with open(os.path.join(self.ff_root, "profiles.ini"), "w") as fh:
            fh.write("[Profile0]\nName=Work FF\nIsRelative=1\n"
                     "Path=work.default\n")
        rows = browsers.login_profiles()
        self.assertEqual(
            [(r["browser"], r["browser_label"], r["profile"],
              r["profile_name"]) for r in rows],
            [("chrome", "Chrome", "Profile 4", "Trading VN"),
             ("firefox", "Firefox", "work.default", "Work FF")])

    def test_no_login_never_touches_the_keychain(self):
        self.chrome("Default", [row(".muse.ai", "theme", "x")])
        with self.assertRaisesRegex(browsers.BrowserCookieError, "no muse.ai login"):
            self.read()
        self.assertEqual(self.asked, [])

    def test_subdomain_login_does_not_authenticate_muse_ai(self):
        self.chrome("Default", [row("other.muse.ai", "hatch_sess", "SUBDOMAIN")])
        with self.assertRaisesRegex(browsers.BrowserCookieError, "no muse.ai login"):
            self.read()
        self.assertEqual(self.asked, [])

    def test_subdomain_login_does_not_hide_a_usable_profile(self):
        self.chrome("Default", [row(".other.muse.ai", "hatch_sess", "SUBDOMAIN")])
        self.chrome("Profile 1", [row("muse.ai", "hatch_sess", "LIVE", expires=0)])
        jar, source = self.read()
        self.assertEqual(source, "chrome (Profile 1)")
        self.assertEqual(jar[0]["value"], "LIVE")
        self.assertEqual(self.asked, ["Chrome Safe Storage"])

    def test_expired_login_never_touches_the_keychain(self):
        self.chrome("Default", [row(".muse.ai", "hatch_sess", "OLD",
                                    expires=13300000000000000)])
        with self.assertRaisesRegex(browsers.BrowserCookieError, "no muse.ai login"):
            self.read()
        self.assertEqual(self.asked, [])

    def test_expired_cookies_are_not_exported_or_decrypted(self):
        self.chrome("Default", [
            row(".muse.ai", "hatch_sess", "LIVE", expires=0),
            (".muse.ai", "old", "/", 1, 13300000000000000, "", b"v99bad"),
        ])
        jar, _ = self.read()
        self.assertEqual([c["name"] for c in jar], ["hatch_sess"])

    def test_empty_session_does_not_hide_a_usable_profile(self):
        self.chrome("Default", [row(".muse.ai", "hatch_sess", "")])
        self.chrome("Profile 1", [row(".muse.ai", "hatch_sess", "LIVE", expires=0)])
        jar, source = self.read()
        self.assertEqual(source, "chrome (Profile 1)")
        self.assertEqual(jar[0]["value"], "LIVE")
        self.assertEqual(self.asked, ["Chrome Safe Storage"])

    def test_empty_session_is_not_a_login(self):
        self.chrome("Default", [row(".muse.ai", "hatch_sess", "")])
        with self.assertRaisesRegex(browsers.BrowserCookieError, "no muse.ai login"):
            self.read()

    def test_broken_database_does_not_hide_a_usable_profile(self):
        self.chrome("Default", [row(".muse.ai", "hatch_sess", "BROKEN")])
        path = os.path.join(self.tmp.name, "Google/Chrome/Default/Network/Cookies")
        with open(path, "wb") as fh:
            fh.write(b"not sqlite")
        self.chrome("Profile 1", [row(".muse.ai", "hatch_sess", "LIVE")])
        jar, source = self.read()
        self.assertEqual(source, "chrome (Profile 1)")
        self.assertEqual(jar[0]["value"], "LIVE")

    def test_bad_ciphertext_does_not_hide_a_usable_profile(self):
        self.chrome("Default", [(".muse.ai", "hatch_sess", "/", 1,
                                 13500000000000000, "", b"v99bad")])
        self.chrome("Profile 1", [row(".muse.ai", "hatch_sess", "LIVE")])
        jar, source = self.read()
        self.assertEqual(source, "chrome (Profile 1)")
        self.assertEqual(jar[0]["value"], "LIVE")
        self.assertEqual(self.asked, ["Chrome Safe Storage"])

    def test_keychain_denial_is_not_repeated_for_each_profile(self):
        self.chrome("Default", [row(".muse.ai", "hatch_sess", "A")])
        self.chrome("Profile 1", [row(".muse.ai", "hatch_sess", "B")])
        with patch.object(browsers, "_safe_storage_key",
                          side_effect=browsers.BrowserCookieError("denied")) as key:
            with self.assertRaisesRegex(browsers.BrowserCookieError, "denied"):
                browsers.read_cookies(key_for=key, decrypt=fake_decrypt)
        key.assert_called_once()

    def test_copy_permission_error_is_a_browser_error(self):
        self.chrome("Default", [row(".muse.ai", "hatch_sess", "X")])
        with patch.object(browsers.shutil, "copy", side_effect=PermissionError("denied")):
            with self.assertRaisesRegex(browsers.BrowserCookieError, "denied"):
                self.read()
        self.assertEqual(self.asked, [])

    def test_unreadable_profile_does_not_hide_another_browser(self):
        self.chrome("Default", [row(".muse.ai", "hatch_sess", "CHROME")])
        make_db(os.path.join(self.tmp.name, "BraveSoftware/Brave-Browser/Default/Cookies"),
                [row(".muse.ai", "hatch_sess", "BRAVE")])
        copy = shutil.copy

        def deny_chrome(src, dst):
            if "Google/Chrome" in src:
                raise PermissionError("denied")
            return copy(src, dst)

        with patch.object(browsers.shutil, "copy", side_effect=deny_chrome):
            jar, source = self.read()
        self.assertEqual(source, "brave (Default)")
        self.assertEqual(jar[0]["value"], "BRAVE")
        self.assertEqual(self.asked, ["Brave Safe Storage"])

    def test_keeps_changing_database_has_bounded_retries_and_cleans_up(self):
        self.chrome("Default", [row(".muse.ai", "hatch_sess", "X")])
        stamp = browsers._file_stamp
        copies = []
        copy = shutil.copy

        def changing_stamp(path):
            original = stamp(path)
            return (*original, len(copies)) if original else None

        def record_copy(src, dst):
            copies.append(dst)
            return copy(src, dst)

        with patch.object(browsers, "_file_stamp", side_effect=changing_stamp), \
                patch.object(browsers.shutil, "copy", side_effect=record_copy):
            with self.assertRaisesRegex(browsers.BrowserCookieError, "close the browser"):
                self.read()
        self.assertEqual(len(copies), 3)
        self.assertTrue(all(not os.path.exists(os.path.dirname(p)) for p in copies))
        self.assertEqual(self.asked, [])

    def test_retries_a_database_changed_during_copy(self):
        self.chrome("Default", [row(".muse.ai", "hatch_sess", "OLD")])
        path = os.path.join(self.tmp.name, "Google/Chrome/Default/Network/Cookies")
        db = sqlite3.connect(path)
        self.addCleanup(db.close)
        db.execute("PRAGMA journal_mode=WAL")
        copy = shutil.copy
        changed = []

        def copy_then_checkpoint(src, dst):
            result = copy(src, dst)
            if src == path and not changed:
                changed.append(True)
                db.execute("UPDATE cookies SET encrypted_value=?", (blob(".muse.ai", "NEW"),))
                db.commit()
                db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            return result

        with patch.object(browsers.shutil, "copy", side_effect=copy_then_checkpoint):
            jar, _ = self.read()
        self.assertEqual(jar[0]["value"], "NEW")

    def test_reads_committed_wal_rows_but_not_uncommitted_changes(self):
        self.chrome("Default", [row(".muse.ai", "hatch_sess", "OLD")])
        path = os.path.join(self.tmp.name, "Google/Chrome/Default/Network/Cookies")
        db = sqlite3.connect(path)
        self.addCleanup(db.close)
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("UPDATE cookies SET encrypted_value=?", (blob(".muse.ai", "LIVE"),))
        db.commit()
        db.execute("UPDATE cookies SET encrypted_value=?", (blob(".muse.ai", "UNCOMMITTED"),))
        jar, _ = self.read()
        self.assertEqual(jar[0]["value"], "LIVE")

    def test_unknown_browser_name_is_a_browser_error(self):
        with self.assertRaisesRegex(browsers.BrowserCookieError, "unknown browser"):
            browsers.cookie_stores(["safari"])
        with self.assertRaisesRegex(browsers.BrowserCookieError, "unknown browser"):
            self.read("safari")

    def test_missing_browser_and_unknown_profiles(self):
        with self.assertRaisesRegex(browsers.BrowserCookieError, "no Chromium-based browser"):
            self.read()
        with self.assertRaisesRegex(browsers.BrowserCookieError, "no brave profile"):
            self.read("brave")
        self.chrome("Guest Profile", [row(".muse.ai", "hatch_sess", "X")])
        with self.assertRaisesRegex(browsers.BrowserCookieError, "no Chromium-based browser"):
            self.read()

    def test_other_browsers_use_their_own_keychain_entry(self):
        make_db(os.path.join(self.tmp.name, "BraveSoftware/Brave-Browser/Default/Cookies"),
                [row(".muse.ai", "hatch_sess", "B")])
        jar, source = self.read()
        self.assertEqual(source, "brave (Default)")
        self.assertEqual(self.asked, ["Brave Safe Storage"])

    def test_bad_encryption_format_and_garbage_are_errors(self):
        self.chrome("Default", [("muse.ai", "hatch_sess", "/", 1, 0, "", b"v99abc")])
        with self.assertRaisesRegex(browsers.BrowserCookieError, "unknown cookie encryption"):
            self.read()
        os.remove(os.path.join(self.tmp.name, "Google/Chrome/Default/Network/Cookies"))
        self.chrome("Default", [("muse.ai", "hatch_sess", "/", 1, 0, "", b"v10\xff\xfe\xfd")])
        with self.assertRaisesRegex(browsers.BrowserCookieError, "garbage"):
            self.read()

    def test_refuses_chromium_off_macos(self):
        with patch.object(browsers, "supported", return_value=False):
            with self.assertRaisesRegex(browsers.BrowserCookieError, "macOS-only"):
                self.read("chrome")

    def test_firefox_reads_plain_values_with_ms_or_s_expiry(self):
        self.firefox("abc.default", [
            (".muse.ai", "hatch_sess", "SESS", 1800000000000),   # milliseconds
            ("muse.ai", "hatch_native_auth_device", "DEV", 1800000000),   # seconds
            ("muse.ai", "old", "X", 1600000000000),
            ("www.muse.ai", "sub", "Y", 1800000000),
            ("other.com", "hatch_sess", "NO", 1800000000),
        ])
        for browser, platform_ok in (("firefox", True), ("auto", False)):
            with self.subTest(browser=browser), \
                    patch.object(browsers, "supported", return_value=platform_ok):
                jar, source = self.read(browser)
                self.assertEqual(source, "firefox (abc.default)")
                self.assertEqual({c["name"]: (c["value"], c["expires"]) for c in jar},
                                 {"hatch_sess": ("SESS", 1800000000),
                                  "hatch_native_auth_device": ("DEV", 1800000000)})
        self.assertEqual(self.asked, [])

    def test_firefox_picks_newest_login_and_skips_containers(self):
        self.firefox("a.old", [(".muse.ai", "hatch_sess", "OLD", 1750000000)])
        self.firefox("b.new", [(".muse.ai", "hatch_sess", "NEW", 1800000000)])
        self.firefox("c.box", [(".muse.ai", "hatch_sess", "BOX", 1900000000)],
                     origin="^userContextId=1")
        jar, source = self.read("firefox")
        self.assertEqual((jar[0]["value"], source), ("NEW", "firefox (b.new)"))

    def test_firefox_without_login_or_profile(self):
        with self.assertRaisesRegex(browsers.BrowserCookieError, "no Firefox profile"):
            self.read("firefox")
        self.firefox("a.default", [(".muse.ai", "hatch_sess", "", 1800000000)])
        with self.assertRaisesRegex(browsers.BrowserCookieError, "no muse.ai login .* Firefox"):
            self.read("firefox")

    def test_auto_on_macos_falls_back_to_firefox(self):
        self.firefox("a.default", [(".muse.ai", "hatch_sess", "FF", 1800000000)])
        jar, source = self.read()
        self.assertEqual((jar[0]["value"], source), ("FF", "firefox (a.default)"))
        with self.assertRaisesRegex(browsers.BrowserCookieError, "no brave profile"):
            self.read("brave")


class KeychainTest(unittest.TestCase):
    def test_denied_keychain_is_a_browser_error(self):
        result = subprocess.CompletedProcess([], 1, "", "access denied")
        with patch.object(browsers.subprocess, "run", return_value=result):
            with self.assertRaisesRegex(browsers.BrowserCookieError, "access denied"):
                browsers._safe_storage_key("Chrome Safe Storage", "Chrome")

    def test_keychain_timeout_does_not_print_captured_password(self):
        error = subprocess.TimeoutExpired("security", 120, output="private-password")
        with patch.object(browsers.subprocess, "run", side_effect=error):
            with self.assertRaisesRegex(browsers.BrowserCookieError, "timed out") as cm:
                browsers._safe_storage_key("Chrome Safe Storage", "Chrome")
        self.assertNotIn("private-password", str(cm.exception))

    def test_keychain_launch_error_is_a_browser_error(self):
        with patch.object(browsers.subprocess, "run", side_effect=OSError("cannot launch")):
            with self.assertRaisesRegex(browsers.BrowserCookieError, "cannot launch"):
                browsers._safe_storage_key("Chrome Safe Storage", "Chrome")


@unittest.skipUnless(sys.platform == "darwin", "CommonCrypto is macOS-only")
class AesTest(unittest.TestCase):
    def encrypt(self, key, iv, data):
        lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        lib.CCCrypt.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
                                ctypes.c_char_p, ctypes.c_size_t, ctypes.c_char_p,
                                ctypes.c_char_p, ctypes.c_size_t,
                                ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
        out = ctypes.create_string_buffer(len(data) + 16)
        moved = ctypes.c_size_t()
        self.assertEqual(lib.CCCrypt(0, 0, 1, key, len(key), iv, data, len(data), out, len(out),
                                     ctypes.byref(moved)), 0)
        return out.raw[:moved.value]

    def test_chromium_value_round_trip(self):
        key = hashlib.pbkdf2_hmac("sha1", b"password", b"saltysalt", 1003, 16)
        host = ".muse.ai"
        plain = hashlib.sha256(host.encode()).digest() + "sess-é".encode()
        stored = b"v10" + self.encrypt(key, b" " * 16, plain)
        self.assertEqual(browsers._decrypt(stored, key, host), "sess-é")

    def test_wrong_key_is_an_error_not_garbage(self):
        stored = b"v10" + self.encrypt(b"a" * 16, b" " * 16, b"secret value here")
        with self.assertRaises(browsers.BrowserCookieError):
            browsers._decrypt(stored, b"b" * 16, "muse.ai")


class FakeProc:
    def __init__(self, exited=False):
        self.exited = exited
        self.terminated = False
        self.killed = False

    def poll(self):
        return 0 if (self.exited or self.terminated or self.killed) else None

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True

    def wait(self, timeout=None):
        return 0


class FakeCdpWs:
    """DevTools websocket double: answers Storage.getCookies from a queue."""

    def __init__(self, cookie_batches):
        self.batches = list(cookie_batches)
        self.requests = []
        self.closed = False

    def send_bytes(self, data, timeout=None):
        self.requests.append(json.loads(data))

    def recv(self, timeout=None):
        cookies = self.batches.pop(0) if len(self.batches) > 1 else self.batches[0]
        reply = {"id": self.requests[-1]["id"],
                 "result": {"cookies": cookies}}
        return json.dumps(reply).encode(), 1

    def close(self):
        self.closed = True


def cdp_cookie(name, value, domain=".muse.ai", expires=4102444800):
    return {"name": name, "value": value, "domain": domain, "path": "/",
            "secure": True, "expires": expires}


class DedicatedLoginTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.profile_dir = os.path.join(self.tmp.name, "browser-profile")
        self.launched = []
        self.proc = FakeProc()
        self.ws = FakeCdpWs([[cdp_cookie("hatch_sess", "sess-1")]])

    def launch(self, argv, **kw):
        self.launched.append(argv)
        os.makedirs(self.profile_dir, exist_ok=True)
        with open(os.path.join(self.profile_dir, "DevToolsActivePort"),
                  "w") as fh:
            fh.write("9222\n/devtools/browser/abc\n")
        return self.proc

    def ws_connect(self, url, timeout):
        self.ws_url = url
        return self.ws

    def login(self, **kw):
        kw.setdefault("timeout", 5)
        kw.setdefault("poll", 0.01)
        kw.setdefault("launch", self.launch)
        kw.setdefault("ws_connect", self.ws_connect)
        with patch.object(browsers, "_dedicated_browser",
                          return_value=("chrome", "/usr/bin/google-chrome")):
            return browsers.dedicated_login(self.profile_dir, **kw)

    def test_chrome_cdp_exports_after_sign_in(self):
        self.ws = FakeCdpWs([
            [],   # not signed in yet; keep polling
            [cdp_cookie("hatch_sess", "sess-1"),
             cdp_cookie("other", "x", domain="example.com"),
             cdp_cookie("stale", "y", expires=1000)],
        ])
        jar, source = self.login()
        self.assertEqual(source, "dedicated chrome profile")
        self.assertEqual([(c["name"], c["value"]) for c in jar],
                         [("hatch_sess", "sess-1")])
        argv = self.launched[0]
        self.assertIn(f"--user-data-dir={self.profile_dir}", argv)
        self.assertIn("--remote-debugging-port=0", argv)
        self.assertIn("--new-window", argv)
        self.assertEqual(argv[-1], "https://muse.ai/")
        self.assertEqual(self.ws_url, "ws://127.0.0.1:9222/devtools/browser/abc")
        self.assertEqual([r["method"] for r in self.ws.requests],
                         ["Storage.getCookies"] * 2)
        self.assertTrue(self.proc.terminated)
        self.assertTrue(self.ws.closed)
        if sys.platform != "win32":
            self.assertEqual(os.stat(self.profile_dir).st_mode & 0o777, 0o700)

    def test_timeout_without_sign_in_saves_nothing(self):
        self.ws = FakeCdpWs([[]])
        with self.assertRaises(browsers.BrowserCookieError) as cm:
            self.login(timeout=0.05)
        self.assertIn("timed out", str(cm.exception))
        self.assertTrue(self.proc.terminated)

    def test_window_closed_before_sign_in(self):
        self.proc = FakeProc(exited=True)
        self.ws = FakeCdpWs([[]])
        with self.assertRaises(browsers.BrowserCookieError) as cm:
            self.login(timeout=60)
        self.assertIn("closed before sign-in", str(cm.exception))

    def test_no_devtools_endpoint_fails_fast_not_silent(self):
        def launch(argv, **kw):
            self.launched.append(argv)
            return self.proc   # alive, but never writes DevToolsActivePort
        with self.assertRaises(browsers.BrowserCookieError) as cm:
            self.login(timeout=60, startup_timeout=0.05, launch=launch)
        self.assertIn("did not open a DevTools endpoint", str(cm.exception))
        self.assertTrue(self.proc.terminated)

    def test_early_exit_reports_chrome_stderr(self):
        self.proc = FakeProc(exited=True)
        def launch(argv, **kw):
            self.launched.append(argv)
            kw["stderr"].write(b"Failed to create a ProcessSingleton\n")
            kw["stderr"].flush()
            return self.proc
        with patch.object(browsers.sys, "platform", "linux"):
            with self.assertRaises(browsers.BrowserCookieError) as cm:
                self.login(timeout=60, launch=launch)
        self.assertIn("exited with code 0", str(cm.exception))
        self.assertIn("ProcessSingleton", str(cm.exception))

    def test_macos_tries_open_na_first(self):
        # Direct exec is forwarded into the already-running Chrome and
        # exits without a window, so LaunchServices goes first.
        calls = []
        def launch(argv, **kw):
            calls.append(argv)
            os.makedirs(self.profile_dir, exist_ok=True)
            with open(os.path.join(self.profile_dir,
                                   "DevToolsActivePort"), "w") as fh:
                fh.write("9222\n/devtools/browser/abc\n")
            return FakeProc(exited=True)   # `open` returns at once
        with patch.object(browsers.sys, "platform", "darwin"), \
                patch.object(browsers, "_dedicated_browser", return_value=(
                    "chrome",
                    "/Applications/Google Chrome.app/Contents/MacOS/"
                    "Google Chrome")):
            jar, source = browsers.dedicated_login(
                self.profile_dir, timeout=5, poll=0.01, launch=launch,
                ws_connect=self.ws_connect)
        self.assertEqual(jar[0]["value"], "sess-1")
        self.assertEqual(len(calls), 1)   # no direct exec at all
        self.assertEqual(calls[0][:3],
                         ["open", "-na", "/Applications/Google Chrome.app"])
        self.assertIn("--args", calls[0])
        self.assertIn(f"--user-data-dir={self.profile_dir}", calls[0])
        self.assertIn("Browser.close",
                      [r["method"] for r in self.ws.requests])

    def test_macos_open_without_devtools_falls_back_to_direct_exec(self):
        calls = []
        def launch(argv, **kw):
            calls.append(argv)
            if argv[0] != "open":
                os.makedirs(self.profile_dir, exist_ok=True)
                with open(os.path.join(self.profile_dir,
                                       "DevToolsActivePort"), "w") as fh:
                    fh.write("9222\n/devtools/browser/abc\n")
                return self.proc
            return FakeProc(exited=True)   # open ran, DevTools never came
        with patch.object(browsers.sys, "platform", "darwin"), \
                patch.object(browsers, "_dedicated_browser", return_value=(
                    "chrome",
                    "/Applications/Google Chrome.app/Contents/MacOS/"
                    "Google Chrome")):
            jar, source = browsers.dedicated_login(
                self.profile_dir, timeout=5, poll=0.01, startup_timeout=0.05,
                launch=launch, ws_connect=self.ws_connect)
        self.assertEqual(jar[0]["value"], "sess-1")
        self.assertEqual(calls[0][0], "open")
        self.assertEqual(calls[1][0],
                         "/Applications/Google Chrome.app/Contents/MacOS/"
                         "Google Chrome")

    def test_stale_singleton_lock_cleared_live_lock_refused(self):
        if sys.platform == "win32":
            self.skipTest("symlink lock is POSIX")
        os.makedirs(self.profile_dir)
        lock = os.path.join(self.profile_dir, "SingletonLock")
        os.symlink("myhost-424242", lock)
        with patch.object(browsers.os, "kill",
                          side_effect=ProcessLookupError):
            jar, _ = self.login()
        self.assertEqual(jar[0]["value"], "sess-1")
        self.assertFalse(os.path.lexists(lock))
        os.symlink("myhost-424242", lock)
        with patch.object(browsers.os, "kill", return_value=None):
            with self.assertRaisesRegex(browsers.BrowserCookieError,
                                        "already open"):
                self.login()

    def test_no_chrome_is_a_clear_error(self):
        with patch.object(browsers, "_find_dedicated_browser",
                          return_value=None):
            with self.assertRaises(browsers.BrowserCookieError) as cm:
                browsers.dedicated_login(self.profile_dir, launch=self.launch)
        self.assertIn("install Google Chrome", str(cm.exception))
        self.assertEqual(self.launched, [])

    def test_macos_apps_found_in_user_applications(self):
        home_app = os.path.expanduser(
            "~/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        with patch.object(browsers.os.path, "isfile",
                          side_effect=lambda p: p == home_app), \
                patch.object(browsers.os, "access", return_value=True), \
                patch.object(browsers.shutil, "which", return_value=None):
            self.assertEqual(browsers._find_dedicated_browser(),
                             ("chrome", home_app))

    def test_read_dedicated_profile_headless(self):
        os.makedirs(self.profile_dir)
        with patch.object(browsers, "_dedicated_browser",
                          return_value=("chrome", "/usr/bin/google-chrome")):
            jar, source = browsers.read_dedicated_profile(
                self.profile_dir, launch=self.launch,
                ws_connect=self.ws_connect, poll=0.01)
        self.assertEqual(source, "dedicated chrome profile")
        self.assertEqual(jar[0]["value"], "sess-1")
        self.assertIn("--headless=new", self.launched[0])
        self.assertTrue(self.proc.terminated)

    def test_read_dedicated_profile_not_signed_in_yet(self):
        os.makedirs(self.profile_dir)
        self.ws = FakeCdpWs([[]])
        with patch.object(browsers, "_dedicated_browser",
                          return_value=("chrome", "/usr/bin/google-chrome")):
            with self.assertRaisesRegex(browsers.BrowserCookieError,
                                        "no muse.ai sign-in yet"):
                browsers.read_dedicated_profile(
                    self.profile_dir, launch=self.launch,
                    ws_connect=self.ws_connect, poll=0.01)
            with self.assertRaisesRegex(browsers.BrowserCookieError,
                                        "no dedicated browser profile"):
                browsers.read_dedicated_profile(
                    os.path.join(self.tmp.name, "missing"))

    def test_dedicated_browser_info(self):
        with patch.object(browsers, "_find_dedicated_browser",
                          return_value=("chrome", "/usr/bin/google-chrome")):
            self.assertEqual(browsers.dedicated_browser_info(),
                             {"available": True, "browser": "chrome",
                              "kind": "chromium", "error": None})
        with patch.object(browsers, "_find_dedicated_browser",
                          return_value=None):
            info = browsers.dedicated_browser_info()
            self.assertFalse(info["available"])
            self.assertIn("Chrome", info["error"])

class DefaultBrowserLoginTest(unittest.TestCase):
    def jar(self, value, expires=4102444800):
        return [{"name": "hatch_sess", "value": value, "domain": ".muse.ai",
                 "path": "/", "secure": True, "expires": expires}]

    def run_login(self, reads, platform="darwin", timeout=5):
        opened = []
        def run(argv, **kw):
            opened.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")
        reads = list(reads)
        def read(browser):
            self.assertEqual(browser, "auto")
            item = reads.pop(0) if len(reads) > 1 else reads[0]
            if isinstance(item, Exception):
                raise item
            return item
        with patch.object(browsers.sys, "platform", platform):
            result = browsers.default_browser_login(
                timeout=timeout, poll=0.01, run=run, read=read)
        return result, opened

    def test_opener_argv_per_os(self):
        self.assertEqual(browsers._default_browser_argv("darwin"),
                         ["open", "https://muse.ai/"])
        self.assertEqual(browsers._default_browser_argv("linux"),
                         ["xdg-open", "https://muse.ai/"])
        self.assertEqual(browsers._default_browser_argv("win32"),
                         ["cmd", "/c", "start", "", "https://muse.ai/"])

    def test_waits_for_login_to_appear(self):
        (jar, source), opened = self.run_login([
            browsers.BrowserCookieError("no login"),       # baseline
            browsers.BrowserCookieError("no login"),       # still signing in
            (self.jar("new-sess"), "chrome (Default)"),
        ])
        self.assertEqual(opened, [["open", "https://muse.ai/"]])
        self.assertEqual(jar[0]["value"], "new-sess")
        self.assertEqual(source, "default browser (chrome (Default))")

    def test_existing_login_must_change_before_export(self):
        # Another account already signed in must not be exported before
        # the user switches in the window that opened.
        (jar, source), opened = self.run_login([
            (self.jar("other-account"), "chrome (Default)"),   # baseline
            (self.jar("other-account"), "chrome (Default)"),   # unchanged
            (self.jar("this-account"), "chrome (Default)"),    # switched
        ], platform="linux")
        self.assertEqual(opened, [["xdg-open", "https://muse.ai/"]])
        self.assertEqual(jar[0]["value"], "this-account")

    def test_timeout_saves_nothing_and_names_the_url(self):
        with self.assertRaises(browsers.BrowserCookieError) as cm:
            self.run_login([browsers.BrowserCookieError("no login")],
                           platform="win32", timeout=0.05)
        self.assertIn("timed out", str(cm.exception))
        self.assertIn("https://muse.ai/", str(cm.exception))

    def test_opener_failure_is_a_clear_error(self):
        def run(argv, **kw):
            return subprocess.CompletedProcess(argv, 1, "", "no browser")
        with patch.object(browsers.sys, "platform", "linux"):
            with self.assertRaises(browsers.BrowserCookieError) as cm:
                browsers.default_browser_login(
                    timeout=5, poll=0.01, run=run,
                    read=lambda b: (_ for _ in ()).throw(
                        browsers.BrowserCookieError("no login")))
        self.assertIn("copy https://muse.ai/", str(cm.exception))

class LoginPickerProfilesTest(unittest.TestCase):
    """all_browser_profiles / open / wait: signed-in and signed-out."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for target, value in (("SUPPORT", self.tmp.name),):
            patcher = patch.object(browsers, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(browsers, "supported", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch("time.time", return_value=1700000000)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.ff_root = os.path.join(self.tmp.name, "firefox")
        patcher = patch.object(browsers, "firefox_roots",
                               return_value=[self.ff_root])
        patcher.start()
        self.addCleanup(patcher.stop)
        self.chrome("Default", [row(".muse.ai", "hatch_sess", "MAIN")])
        # Signed-out profile: Preferences but no cookie store.
        guest = os.path.join(self.tmp.name, "Google/Chrome/Profile 1")
        os.makedirs(guest, exist_ok=True)
        with open(os.path.join(guest, "Preferences"), "w") as fh:
            json.dump({"profile": {"name": "Guest"}}, fh)
        # Expired login.
        self.chrome("Profile 2", [row(".muse.ai", "hatch_sess", "OLD",
                                      expires=13300000000000000)])
        with open(os.path.join(self.tmp.name, "Google/Chrome/Local State"),
                  "w") as fh:
            json.dump({"profile": {"info_cache": {
                "Default": {"name": "Personal"},
                "Profile 2": {"name": "Old Work"}}}}, fh)
        self.firefox("work.default",
                     [(".muse.ai", "hatch_sess", "FFSECRET", 9999999999)])
        os.makedirs(os.path.join(self.ff_root, "plain.default"),
                    exist_ok=True)
        with open(os.path.join(self.ff_root, "plain.default", "prefs.js"),
                  "w") as fh:
            fh.write("")
        with open(os.path.join(self.ff_root, "profiles.ini"), "w") as fh:
            fh.write("[Profile0]\nName=Work FF\nPath=work.default\n")

    def chrome(self, profile, rows):
        make_db(os.path.join(self.tmp.name, "Google/Chrome", profile,
                             "Network/Cookies"), rows)

    def firefox(self, profile, rows):
        path = os.path.join(self.ff_root, profile, "cookies.sqlite")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        db = sqlite3.connect(path)
        db.execute("CREATE TABLE moz_cookies (originAttributes TEXT NOT NULL DEFAULT '', "
                   "name TEXT, value TEXT, host TEXT, path TEXT, expiry INTEGER, isSecure INTEGER)")
        db.executemany("INSERT INTO moz_cookies VALUES ('',?,?,?,?,?,1)",
                       [(n, v, h, "/", e) for h, n, v, e in rows])
        db.commit()
        db.close()

    def test_lists_every_profile_with_login_state_and_name(self):
        rows = browsers.all_browser_profiles()
        by_id = {r["id"]: r for r in rows}
        self.assertEqual(
            {k: (r["profile_name"], r["login_state"], r["can_import"])
             for k, r in by_id.items()},
            {"chrome:Default": ("Personal", "signed_in", True),
             "chrome:Profile 1": ("Guest", "signed_out", False),
             "chrome:Profile 2": ("Old Work", "signed_out", False),
             "firefox:work.default": ("Work FF", "signed_in", True),
             "firefox:plain.default": ("plain.default", "signed_out",
                                       False)})
        self.assertIn("expired", by_id["chrome:Profile 2"]["error"])
        self.assertTrue(all(r["readable"] and r["can_open"] for r in rows))
        self.assertNotIn("MAIN", json.dumps(rows))
        self.assertNotIn("FFSECRET", json.dumps(rows))

    def test_chromium_unknown_off_macos_firefox_still_readable(self):
        with patch.object(browsers, "supported", return_value=False):
            rows = {r["id"]: r for r in browsers.all_browser_profiles()}
        # Off macOS the Chromium data dirs move, so only Firefox rows
        # from the patched root are guaranteed; any Chromium row that
        # does appear must be unknown/unreadable with a clear reason.
        self.assertEqual(rows["firefox:work.default"]["login_state"],
                         "signed_in")
        for r in rows.values():
            if r["browser"] != "firefox":
                self.assertEqual(r["login_state"], "unknown")
                self.assertFalse(r["readable"])
                self.assertIn("macOS-only", r["error"])

    def test_open_launches_exact_profile(self):
        launched = []

        class Proc:
            pid = 4242

        def launch(argv, **kw):
            launched.append(argv)
            return Proc()

        with patch.object(browsers, "_browser_executable",
                          return_value="/usr/bin/google-chrome"):
            out = browsers.open_browser_profile(
                "chrome", "Profile 1", launch=launch)
        self.assertEqual(launched, [["/usr/bin/google-chrome",
                                     "--profile-directory=Profile 1",
                                     "--new-window", "https://muse.ai/"]])
        self.assertEqual((out["opened"], out["pid"],
                          out["profile_name"]), (True, 4242, "Guest"))
        with patch.object(browsers, "_browser_executable",
                          return_value="/usr/bin/firefox"):
            browsers.open_browser_profile("firefox", "work.default",
                                          launch=launch)
        self.assertEqual(launched[-1], ["/usr/bin/firefox", "-P", "Work FF",
                                        "https://muse.ai/"])

    def test_open_errors_are_clear(self):
        with self.assertRaisesRegex(browsers.BrowserCookieError,
                                    "no Chrome profile named 'Profile 9'"):
            browsers.open_browser_profile("chrome", "Profile 9")
        with self.assertRaisesRegex(browsers.BrowserCookieError,
                                    "unknown browser 'safari'"):
            browsers.open_browser_profile("safari", "Default")
        with patch.object(browsers, "_browser_executable", return_value=None):
            with self.assertRaisesRegex(browsers.BrowserCookieError,
                                        "Chrome was not found"):
                browsers.open_browser_profile("chrome", "Default")

    def test_wait_polls_until_login_lands_then_cancel_and_timeout(self):
        jar = [{"name": "hatch_sess", "value": "NEW", "domain": ".muse.ai",
                "path": "/", "secure": True, "expires": 9999999999}]
        reads = [browsers.BrowserCookieError(
                     "no muse.ai login (hatch_sess) in chrome Profile 1"),
                 browsers.BrowserCookieError(
                     "no muse.ai login (hatch_sess) in chrome Profile 1"),
                 (jar, "chrome (Profile 1)")]

        def read(browser, profile):
            item = reads.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        out, source = browsers.wait_for_profile_login(
            "chrome", "Profile 1", timeout=10, poll=0.01, read=read,
            sleep=lambda s: None)
        self.assertEqual((out, source), (jar, "chrome (Profile 1)"))

        import threading
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(browsers.LoginWaitCancelled):
            browsers.wait_for_profile_login(
                "chrome", "Profile 1", timeout=10, cancel=cancel,
                read=read, sleep=lambda s: None)

        clock = [0.0]
        with self.assertRaisesRegex(browsers.BrowserCookieError,
                                    "timed out after 5s"):
            browsers.wait_for_profile_login(
                "chrome", "Profile 1", timeout=5, poll=1,
                read=lambda b, p: (_ for _ in ()).throw(
                    browsers.BrowserCookieError("no muse.ai login")),
                sleep=lambda s: clock.__setitem__(0, clock[0] + s),
                clock=lambda: clock[0])

    def test_wait_baseline_requires_a_changed_login(self):
        old = [{"name": "hatch_sess", "value": "OLD", "domain": ".muse.ai",
                "expires": 9999999999}]
        new = [dict(old[0], value="NEW")]
        reads = [(old, "chrome (Default)"), (new, "chrome (Default)")]
        out, _ = browsers.wait_for_profile_login(
            "chrome", "Default", timeout=10, poll=0.01,
            read=lambda b, p: reads.pop(0), sleep=lambda s: None,
            baseline_fingerprint=browsers._sess_fingerprint(old))
        self.assertEqual(out[0]["value"], "NEW")


if __name__ == "__main__":
    unittest.main()
