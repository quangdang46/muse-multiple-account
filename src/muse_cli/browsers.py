"""Read the muse.ai login straight from a browser's cookie store.

Firefox, on every system: cookies.sqlite holds plain values, so nothing needs
decrypting.

Chromium browsers, macOS only: values are AES-128-CBC encrypted with a key
derived from the browser's "Safe Storage" password in the login keychain, so
macOS asks the user once before `security` may read it. (Windows Chromium uses
app-bound encryption that only the browser itself can undo.)

Nothing here needs Node.js or a debugging port, and the browser can stay closed.
"""
import configparser
import ctypes
import glob
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

SUPPORT = os.path.expanduser("~/Library/Application Support")

# name -> (data dir under Application Support, keychain service, keychain account)
BROWSERS = {
    "chrome": ("Google/Chrome", "Chrome Safe Storage", "Chrome"),
    "brave": ("BraveSoftware/Brave-Browser", "Brave Safe Storage", "Brave"),
    "arc": ("Arc/User Data", "Arc Safe Storage", "Arc"),
    "edge": ("Microsoft Edge", "Microsoft Edge Safe Storage", "Microsoft Edge"),
    "chromium": ("Chromium", "Chromium Safe Storage", "Chromium"),
}

BROWSER_LABELS = {
    "chrome": "Chrome", "chromium": "Chromium", "brave": "Brave",
    "edge": "Edge", "arc": "Arc", "firefox": "Firefox",
}

KEYCHAIN_WAIT = 120   # seconds; macOS shows an Allow dialog the first time

CHROMIUM_SQL = ("SELECT host_key, name, path, is_secure, expires_utc, value, encrypted_value "
                "FROM cookies WHERE host_key IN ('muse.ai', '.muse.ai')")
# Default container only: container tabs keep a second copy of each cookie.
FIREFOX_SQL = ("SELECT host, name, path, isSecure, expiry, value FROM moz_cookies "
               "WHERE host IN ('muse.ai', '.muse.ai') AND originAttributes = ''")


class BrowserCookieError(RuntimeError):
    pass


def supported():
    return sys.platform == "darwin"


def cookie_stores(names=None):
    """(browser, profile, path) for every cookie database that exists."""
    found = []
    for name in names or BROWSERS:
        try:
            data_dir = BROWSERS[name][0]
        except KeyError:
            raise BrowserCookieError(
                f"unknown browser '{name}'; choose from: "
                + ", ".join(["auto", *BROWSERS])
            ) from None
        base = os.path.join(SUPPORT, data_dir)
        try:
            profiles = sorted(os.listdir(base))
        except OSError:
            continue
        for profile in profiles:
            if profile != "Default" and not profile.startswith("Profile "):
                continue
            for rel in ("Network/Cookies", "Cookies"):
                path = os.path.join(base, profile, rel)
                if os.path.isfile(path):
                    found.append((name, profile, path))
                    break
    return found


def _file_stamp(path):
    try:
        s = os.stat(path)
    except FileNotFoundError:
        return None
    return s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns


def firefox_roots():
    """Directories that hold Firefox profile folders on this system."""
    if sys.platform == "win32":
        return [os.path.join(os.environ.get("APPDATA", ""), "Mozilla", "Firefox", "Profiles")]
    if sys.platform == "darwin":
        return [os.path.join(SUPPORT, "Firefox", "Profiles")]
    home = os.path.expanduser("~")
    return [os.path.join(home, rel) for rel in (
        ".mozilla/firefox", "snap/firefox/common/.mozilla/firefox",
        ".var/app/org.mozilla.firefox/.mozilla/firefox")]


def _firefox_expires(expiry):
    # Newer Firefox stores milliseconds, older seconds; 0 marks a session cookie.
    return int(expiry / 1000 if expiry > 1e11 else expiry or 0)


def _firefox_paths(profile=None):
    paths = sorted(p for root in firefox_roots()
                   for p in glob.glob(os.path.join(glob.escape(root), "*", "cookies.sqlite")))
    if profile:
        paths = [p for p in paths
                 if os.path.basename(os.path.dirname(p)) == profile]
    return paths


def read_firefox_cookies(profile=None):
    """(jar, source) from the Firefox profile with the newest muse.ai login.

    With `profile`, only that profile folder is read: the way to export a
    second account instead of whichever login happens to be newest.
    """
    paths = _firefox_paths(profile)
    if not paths:
        raise BrowserCookieError(
            f"no Firefox profile named '{profile}'" if profile else "no Firefox profile found")
    now = time.time()
    best, errors = None, []
    for path in paths:
        try:
            rows = _muse_rows(path, FIREFOX_SQL)
        except BrowserCookieError as e:
            errors.append(str(e))
            continue
        jar = [{"name": name, "domain": host, "path": cpath or "/", "secure": bool(secure),
                "expires": _firefox_expires(expiry), "value": value or ""}
               for host, name, cpath, secure, expiry, value in rows]
        jar = [c for c in jar if not c["expires"] or c["expires"] > now]
        sess = [c["expires"] or float("inf") for c in jar if c["name"] == "hatch_sess" and c["value"]]
        if sess and (best is None or max(sess) > best[0]):
            best = (max(sess), jar, path)
    if best:
        return best[1], f"firefox ({os.path.basename(os.path.dirname(best[2]))})"
    if errors:
        raise BrowserCookieError("; ".join(errors))
    raise BrowserCookieError(
        f"no muse.ai login (hatch_sess) in Firefox profile '{profile}'" if profile
        else "no muse.ai login (hatch_sess) in Firefox")


def _muse_rows(path, sql=CHROMIUM_SQL):
    """muse.ai rows from a copy of the database (the browser locks the original)."""
    paths = [path, path + "-wal", path + "-journal"]
    try:
        for _ in range(3):
            before = [_file_stamp(p) for p in paths]
            with tempfile.TemporaryDirectory(prefix="muse-cli-") as tmp:  # mode 0700
                copy = os.path.join(tmp, "Cookies")
                try:
                    shutil.copy(path, copy)
                    for src, stamp in zip(paths[1:], before[1:]):
                        if stamp is not None:
                            shutil.copy(src, copy + src[len(path):])
                except FileNotFoundError:
                    continue
                # A checkpoint between copying the DB and WAL can silently lose cookies.
                if before != [_file_stamp(p) for p in paths]:
                    continue
                db = sqlite3.connect(copy)
                try:
                    return db.execute(sql).fetchall()
                finally:
                    db.close()
    except (OSError, sqlite3.Error) as e:
        raise BrowserCookieError(f"cannot read {path}: {e}")
    raise BrowserCookieError(f"cookie database changed while reading {path}; close the browser and retry")


def _safe_storage_key(service, account):
    try:
        r = subprocess.run(["security", "find-generic-password", "-w", "-s", service, "-a", account],
                           capture_output=True, text=True, timeout=KEYCHAIN_WAIT)
    except subprocess.TimeoutExpired:
        raise BrowserCookieError("timed out waiting for the macOS keychain prompt")
    except OSError as e:
        raise BrowserCookieError(f"could not read '{service}' from the keychain ({e})")
    if r.returncode != 0:
        why = (r.stderr or "").strip().splitlines()[-1:] or [f"exit {r.returncode}"]
        raise BrowserCookieError(f"could not read '{service}' from the keychain ({why[0]})")
    # 1003 rounds, fixed salt: Chromium's own derivation on macOS.
    return hashlib.pbkdf2_hmac("sha1", r.stdout.strip().encode(), b"saltysalt", 1003, 16)


def _aes_cbc_decrypt(key, iv, data):
    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    lib.CCCrypt.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
                            ctypes.c_char_p, ctypes.c_size_t, ctypes.c_char_p,
                            ctypes.c_char_p, ctypes.c_size_t,
                            ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
    out = ctypes.create_string_buffer(len(data) + 16)
    moved = ctypes.c_size_t()
    # op 1 = decrypt, algorithm 0 = AES, options 1 = PKCS7 padding
    rc = lib.CCCrypt(1, 0, 1, key, len(key), iv, data, len(data), out, len(out), ctypes.byref(moved))
    if rc != 0:
        raise BrowserCookieError(f"cookie decryption failed (CCCrypt {rc}); wrong keychain key?")
    return out.raw[:moved.value]


def _decrypt(blob, key, host, decrypt=_aes_cbc_decrypt):
    if blob[:3] not in (b"v10", b"v11"):
        raise BrowserCookieError("unknown cookie encryption format")
    plain = decrypt(key, b" " * 16, bytes(blob[3:]))
    # Chromium 130+ (cookie DB version 24) prefixes the value with SHA-256 of the host.
    if plain[:32] == hashlib.sha256(host.encode()).digest():
        plain = plain[32:]
    try:
        return plain.decode("utf-8")
    except UnicodeDecodeError:
        raise BrowserCookieError("cookie decrypted to garbage; wrong keychain key?")


def _expires(chrome_us):
    # Chromium counts microseconds from 1601-01-01; 0 marks a session cookie.
    return int(chrome_us / 1e6 - 11644473600) if chrome_us else 0


def read_cookies(browser="auto", profile=None, key_for=_safe_storage_key, decrypt=_aes_cbc_decrypt):
    """Return (jar, source) with the muse.ai cookies of the profile that is logged in.

    jar entries match what `auth export` writes: name, value, domain, path,
    secure, expires. The keychain is asked only once a profile with an
    unexpired `hatch_sess` row is found, so a browser without a muse.ai login never
    triggers a prompt. `auto` tries Chromium browsers first on macOS, then
    Firefox. Raises BrowserCookieError with a reason otherwise.
    """
    if browser == "firefox" or (browser == "auto" and not supported()):
        return read_firefox_cookies(profile)
    if not supported():
        raise BrowserCookieError("reading Chromium browsers directly is macOS-only; "
                                 "use --browser firefox or agent-browser")
    try:
        return _read_chromium(browser, key_for, decrypt, profile)
    except BrowserCookieError as e:
        if browser != "auto" or profile:
            raise
        try:
            return read_firefox_cookies()
        except BrowserCookieError as ff:
            raise BrowserCookieError(f"{e}; {ff}") from None


def _read_chromium(browser, key_for, decrypt, profile=None):
    names = None if browser == "auto" else [browser]
    stores = cookie_stores(names)
    if profile:
        stores = [s for s in stores if s[1] == profile]
    if not stores:
        raise BrowserCookieError(
            f"no browser profile named '{profile}'" if profile else
            "no Chromium-based browser profile found"
            if names is None else f"no {browser} profile found")
    logged_in, errors = [], []
    now = time.time()
    for name, profile, path in stores:
        try:
            rows = [r for r in _muse_rows(path) if not r[4] or _expires(r[4]) > now]
        except BrowserCookieError as e:
            errors.append(str(e))
            continue
        sess = [r for r in rows if r[1] == "hatch_sess"]
        if sess:
            logged_in.append((max(r[4] for r in sess), name, profile, rows))
    keys = {}
    for _, name, profile, rows in sorted(logged_in, key=lambda t: t[0], reverse=True):
        try:
            if name not in keys:
                _, service, account = BROWSERS[name]
                try:
                    keys[name] = key_for(service, account)
                except BrowserCookieError as e:
                    keys[name] = e
            key = keys[name]
            if isinstance(key, BrowserCookieError):
                raise key
            jar = []
            for host, cname, cpath, secure, expires, value, blob in rows:
                jar.append({"name": cname, "domain": host, "path": cpath or "/",
                            "secure": bool(secure), "expires": _expires(expires),
                            "value": _decrypt(blob, key, host, decrypt) if blob else value})
            if any(c["name"] == "hatch_sess" and c["value"] for c in jar):
                return jar, f"{name} ({profile})"
        except (BrowserCookieError, OSError) as e:
            errors.append(f"{name} ({profile}): {e}")
    if errors:
        raise BrowserCookieError("; ".join(errors))
    raise BrowserCookieError("no muse.ai login (hatch_sess) in " +
                             ", ".join(sorted({f"{n} {p}" for n, p, _ in stores})))


def browser_label(browser):
    return BROWSER_LABELS.get(browser, str(browser or "").title())


def _profile_display_name(browser, profile, firefox_names=None):
    """The name the browser itself shows for a profile directory.

    Chromium keeps it in Local State / the profile's Preferences, Firefox
    in profiles.ini; either beats showing the user "Profile 3" when they
    need to find that profile to sign in again. Falls back to the
    directory name when the browser recorded no display name.
    """
    if not profile:
        return None
    if browser == "firefox":
        names = firefox_names if firefox_names is not None \
            else _firefox_profile_names()
        return names.get(profile, profile)
    if browser in BROWSERS:
        return _chromium_profile_name(
            os.path.join(SUPPORT, BROWSERS[browser][0]), profile)
    return profile


def login_profiles():
    """Browser profiles holding a muse.ai login, without decrypting anything.

    Rows: {"browser", "browser_label", "profile", "profile_name",
    "expires"} where profile is the directory, profile_name the name the
    browser shows for it, and expires the hatch_sess expiry (0 = session
    cookie). This is how a user finds the --profile value that holds
    their second account.
    """
    now = time.time()
    rows = []
    firefox_names = _firefox_profile_names()
    for path in _firefox_paths():
        try:
            jar = _muse_rows(path, FIREFOX_SQL)
        except BrowserCookieError:
            continue
        sess = [_firefox_expires(e) for _h, name, _p, _s, e, value in jar
                if name == "hatch_sess" and value]
        sess = [e for e in sess if not e or e > now]
        if sess:
            profile = os.path.basename(os.path.dirname(path))
            rows.append({"browser": "firefox",
                         "browser_label": browser_label("firefox"),
                         "profile": profile,
                         "profile_name": _profile_display_name(
                             "firefox", profile, firefox_names),
                         "expires": max(sess)})
    if supported():
        for name, profile, path in cookie_stores():
            try:
                jar = _muse_rows(path)
            except BrowserCookieError:
                continue
            sess = [_expires(r[4]) for r in jar
                    if r[1] == "hatch_sess" and (r[5] or r[6])]
            sess = [e for e in sess if not e or e > now]
            if sess:
                rows.append({"browser": name,
                             "browser_label": browser_label(name),
                             "profile": profile,
                             "profile_name": _profile_display_name(
                                 name, profile),
                             "expires": max(sess)})
    return sorted(rows, key=lambda r: (r["browser"], r["profile"]))


def read_all_logins(key_for=_safe_storage_key, decrypt=_aes_cbc_decrypt):
    """Every browser profile's muse.ai login, decrypted, for auto-import.

    Returns {"logins": [...], "skipped": [...]}. A login row carries
    browser/browser_label/profile/profile_name/expires plus the cookie
    jar (values stay in memory; callers must never print them). Profiles
    whose hatch_sess expired or cannot be read land in skipped with the
    reason and, when the profile is known, its display name too. The
    keychain is asked at most once per Chromium browser, and only for
    browsers that hold an unexpired login.
    """
    now = time.time()
    logins, skipped = [], []
    firefox_names = _firefox_profile_names()

    def note(browser, profile, reason):
        skipped.append({"browser": browser,
                        "browser_label": browser_label(browser),
                        "profile": profile,
                        "profile_name": _profile_display_name(
                            browser, profile, firefox_names),
                        "reason": reason})

    for path in _firefox_paths():
        profile = os.path.basename(os.path.dirname(path))
        try:
            rows = _muse_rows(path, FIREFOX_SQL)
        except BrowserCookieError as e:
            note("firefox", profile, str(e))
            continue
        jar = [{"name": name, "domain": host, "path": cpath or "/",
                "secure": bool(secure), "expires": _firefox_expires(expiry),
                "value": value or ""}
               for host, name, cpath, secure, expiry, value in rows]
        sess = [c for c in jar if c["name"] == "hatch_sess" and c["value"]]
        if not sess:
            continue
        jar = [c for c in jar if not c["expires"] or c["expires"] > now]
        live = [c["expires"] for c in jar if c["name"] == "hatch_sess"]
        if not live:
            note("firefox", profile, "muse.ai login has expired")
            continue
        logins.append({"browser": "firefox",
                       "browser_label": browser_label("firefox"),
                       "profile": profile,
                       "profile_name": _profile_display_name(
                           "firefox", profile, firefox_names),
                       "expires": max(live), "jar": jar})

    if not supported():
        note("chrome", None,
             "reading Chromium profiles directly is macOS-only; "
             "log in with Firefox or use `accounts login`")
        return {"logins": logins, "skipped": skipped}

    keys = {}
    for name, profile, path in cookie_stores():
        try:
            rows = _muse_rows(path)
        except BrowserCookieError as e:
            note(name, profile, str(e))
            continue
        sess = [r for r in rows if r[1] == "hatch_sess" and (r[5] or r[6])]
        if not sess:
            continue
        live_rows = [r for r in rows if not r[4] or _expires(r[4]) > now]
        live = [_expires(r[4]) for r in live_rows
                if r[1] == "hatch_sess" and (r[5] or r[6])]
        if not live:
            note(name, profile, "muse.ai login has expired")
            continue
        try:
            if name not in keys:
                _, service, account = BROWSERS[name]
                try:
                    keys[name] = key_for(service, account)
                except BrowserCookieError as e:
                    keys[name] = e
            key = keys[name]
            if isinstance(key, BrowserCookieError):
                raise key
            jar = [{"name": cname, "domain": host, "path": cpath or "/",
                    "secure": bool(secure), "expires": _expires(expires),
                    "value": _decrypt(blob, key, host, decrypt) if blob else value}
                   for host, cname, cpath, secure, expires, value, blob
                   in live_rows]
        except (BrowserCookieError, OSError) as e:
            note(name, profile, str(e))
            continue
        if not any(c["name"] == "hatch_sess" and c["value"] for c in jar):
            note(name, profile, "no valid hatch_sess cookie")
            continue
        logins.append({"browser": name,
                       "browser_label": browser_label(name),
                       "profile": profile,
                       "profile_name": _profile_display_name(name, profile),
                       "expires": max(live), "jar": jar})
    logins.sort(key=lambda r: (r["browser"], r["profile"]))
    return {"logins": logins, "skipped": skipped}


# -- dedicated sign-in window -------------------------------------------------
# Like muse-ai-connector (playwright-core + persistent Chrome profile): each
# account gets its own Chrome profile, the user signs in at muse.ai in a
# window opened for that account alone, and we poll the cookies over the
# DevTools protocol until the login lands. No browser profile is scanned, no
# cookie database is decrypted, and another account's profile can never be
# read by mistake. Works the same on macOS, Linux and Windows.

LOGIN_URL = "https://muse.ai/"
DEDICATED_TIMEOUT = 600   # seconds to finish signing in, as in the connector
DEDICATED_POLL = 1.0
DEDICATED_STARTUP = 30    # seconds for Chrome + DevTools to come up at all


def _sign_in_log(kind, message):
    """Progress to the real stderr, bypassing the bridge's capture buffer.

    The bridge captures cmd_auth_export output to return in the login
    result, which only surfaces at the end; sign-in steps must land in
    tui.log live so a window that never opens is diagnosable. Never log
    cookie values.
    """
    try:
        fh = sys.__stderr__ or sys.stderr
        fh.write(f"{kind} sign-in: {message}\n")
        fh.flush()
    except Exception:
        pass


def _dedicated_log(message):
    _sign_in_log("dedicated", message)


def _app_paths(app, exe):
    # Apps may live in /Applications or the per-user ~/Applications.
    return (f"/Applications/{app}/Contents/MacOS/{exe}",
            os.path.expanduser(f"~/Applications/{app}/Contents/MacOS/{exe}"))


# Chromium-family executables, in preference order, per platform.
CHROMIUM_APPS = {
    "chrome": _app_paths("Google Chrome.app", "Google Chrome") + (
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
    "brave": _app_paths("Brave Browser.app", "Brave Browser") + (
        r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe",),
    "edge": _app_paths("Microsoft Edge.app", "Microsoft Edge") + (
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    "arc": _app_paths("Arc.app", "Arc"),
    "chromium": _app_paths("Chromium.app", "Chromium"),
}
CHROMIUM_COMMANDS = {
    "chrome": ("google-chrome", "google-chrome-stable", "chrome"),
    "brave": ("brave-browser", "brave"),
    "edge": ("microsoft-edge", "microsoft-edge-stable"),
    "chromium": ("chromium", "chromium-browser"),
}


def _find_dedicated_browser():
    """(name, executable) of a Chrome/Chromium-family browser, or None."""
    for name, paths in CHROMIUM_APPS.items():
        for exe in paths:
            if os.path.isfile(exe) and os.access(exe, os.X_OK):
                return name, exe
        for command in CHROMIUM_COMMANDS.get(name, ()):
            exe = shutil.which(command)
            if exe:
                return name, exe
    return None


def dedicated_browser_info():
    """Which browser a dedicated sign-in would open, for `doctor`."""
    found = _find_dedicated_browser()
    if found:
        return {"available": True, "browser": found[0], "kind": "chromium",
                "error": None}
    return {"available": False, "browser": None, "kind": None,
            "error": "no Chrome or Chromium browser found; install Google "
                     "Chrome to sign in with a dedicated window"}


def _dedicated_browser():
    found = _find_dedicated_browser()
    if found:
        return found
    raise BrowserCookieError(
        "no Chrome or Chromium browser found to open a sign-in window; "
        "install Google Chrome and try again")


def _valid_sess(jar, now=None):
    now = time.time() if now is None else now
    return any(c["name"] == "hatch_sess" and c.get("value")
               and (not c.get("expires") or c["expires"] > now) for c in jar)


def _close_browser(proc):
    try:
        if proc.poll() is not None:
            return
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
    finally:
        fh = getattr(proc, "_muse_log_fh", None)
        if fh is not None:
            try:
                fh.close()
            except Exception:
                pass


def _chrome_log_tail(profile_dir, limit=1500):
    try:
        with open(os.path.join(profile_dir, "chrome.log"),
                  errors="replace") as fh:
            tail = fh.read()[-limit:].strip()
    except OSError:
        return ""
    return f" Chrome said: {tail}" if tail else ""


def _clear_stale_singleton(profile_dir):
    """Drop a dead Chrome's singleton lock; refuse a live one's profile.

    A leftover SingletonLock from a killed window can make the next
    launch forward to a dead endpoint and exit silently. A live lock
    means this account's window is already open somewhere.
    """
    lock = os.path.join(profile_dir, "SingletonLock")
    try:
        target = os.readlink(lock)
    except OSError:
        return
    pid = target.rsplit("-", 1)[-1]
    if pid.isdigit():
        try:
            os.kill(int(pid), 0)
        except ProcessLookupError:
            pass   # dead: fall through and clear
        except (PermissionError, OSError):
            raise BrowserCookieError(
                "a Chrome window for this account is already open "
                f"(pid {pid}); sign in there, or close it and try again")
        else:
            raise BrowserCookieError(
                "a Chrome window for this account is already open "
                f"(pid {pid}); sign in there, or close it and try again")
    for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        try:
            os.remove(os.path.join(profile_dir, name))
        except OSError:
            pass
    _dedicated_log(f"cleared stale Chrome singleton lock in {profile_dir}")


def _cdp_ws_connect(url, timeout):
    from curl_cffi.requests import WebSocket
    ws = WebSocket()
    ws.connect(url, timeout=timeout)
    return ws


class _Cdp:
    """One DevTools-protocol connection; only cookie reads are used."""

    def __init__(self, ws):
        self.ws = ws
        self.next_id = 0

    def cookies(self, timeout):
        self.next_id += 1
        request_id = self.next_id
        self.ws.send_bytes(json.dumps(
            {"id": request_id, "method": "Storage.getCookies",
             "params": {}}).encode(), timeout=timeout)
        while True:
            data, _flags = self.ws.recv(timeout=timeout)
            message = json.loads(bytes(data).decode("utf-8", "replace"))
            if message.get("id") != request_id:
                continue   # a DevTools event, not our reply
            if "error" in message:
                raise BrowserCookieError(
                    f"DevTools cookie read failed: {message['error']}")
            return message.get("result", {}).get("cookies", [])

    def browser_close(self):
        """Ask Chrome to quit (the macOS `open` launch has no pid)."""
        try:
            self.next_id += 1
            self.ws.send_bytes(json.dumps(
                {"id": self.next_id, "method": "Browser.close",
                 "params": {}}).encode(), timeout=2)
        except Exception:
            pass

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass


def _jar_from_cdp(cookies):
    now = time.time()
    jar = []
    for cookie in cookies or []:
        domain = str(cookie.get("domain") or "").lower()
        if domain not in ("muse.ai", ".muse.ai"):
            continue
        expires = cookie.get("expires") or 0
        expires = int(expires) if expires and expires > 0 else 0
        if expires and expires <= now:
            continue
        jar.append({"name": cookie.get("name") or "", "domain": domain,
                    "path": cookie.get("path") or "/",
                    "secure": bool(cookie.get("secure")),
                    "expires": expires,
                    "value": cookie.get("value") or ""})
    return jar


def _devtools_ws_url(profile_dir):
    """ws:// URL from the DevToolsActivePort file Chrome writes, or None."""
    try:
        with open(os.path.join(profile_dir, "DevToolsActivePort")) as fh:
            lines = fh.read().splitlines()
        port = int(lines[0].strip())
        path = lines[1].strip() if len(lines) > 1 else ""
    except (OSError, ValueError, IndexError):
        return None
    return f"ws://127.0.0.1:{port}{path}"


class _OpenProc:
    """Stand-in for a macOS `open -na` launch: no pid to poll or kill."""

    pid = None

    def poll(self):
        return None

    def terminate(self):
        pass

    def kill(self):
        pass

    def wait(self, timeout=None):
        return 0


def _chrome_args(profile_dir, headless=False):
    argv = [f"--user-data-dir={profile_dir}",
            "--remote-debugging-port=0", "--no-first-run",
            "--no-default-browser-check"]
    argv.append("--headless=new" if headless else "--new-window")
    argv.append(LOGIN_URL)
    return argv


def _launch_dedicated(name, exe, profile_dir, launch, headless=False,
                      via_open=False):
    os.makedirs(profile_dir, mode=0o700, exist_ok=True)
    try:
        os.chmod(profile_dir, 0o700)
    except OSError:
        pass
    _clear_stale_singleton(profile_dir)
    # A stale port file from an earlier window must not be mistaken for
    # this launch's DevTools endpoint.
    try:
        os.remove(os.path.join(profile_dir, "DevToolsActivePort"))
    except OSError:
        pass
    args = _chrome_args(profile_dir, headless)
    if via_open:
        # LaunchServices starts a genuinely new instance even when the
        # same app is already running with the user's default profile;
        # a direct exec can be forwarded and exit without a window.
        app = exe.split(".app/")[0] + ".app"
        argv = ["open", "-na", app, "--args", *args]
    else:
        argv = [exe, *args]
    _dedicated_log(f"launching {name} ({exe}) argv={argv!r}")
    # Chrome's stderr used to go to DEVNULL, so a launch that failed
    # (bad profile, singleton forwarding, missing display) looked like
    # nothing happening at all. Keep it in the profile for the error.
    log_fh = open(os.path.join(profile_dir, "chrome.log"), "ab")
    try:
        os.chmod(os.path.join(profile_dir, "chrome.log"), 0o600)
    except OSError:
        pass
    try:
        proc = launch(argv, stdout=subprocess.DEVNULL, stderr=log_fh)
    except OSError as e:
        log_fh.close()
        raise BrowserCookieError(
            f"could not open {name} for sign-in: {e}") from None
    proc._muse_log_fh = log_fh
    _dedicated_log(f"{name} launch pid={getattr(proc, 'pid', None)} "
                   f"via_open={via_open}")
    return proc


def dedicated_login(profile_dir, timeout=None, poll=DEDICATED_POLL,
                    launch=subprocess.Popen, ws_connect=_cdp_ws_connect,
                    sleep=time.sleep, clock=time.monotonic,
                    startup_timeout=None):
    """Open Chrome on this account's own profile; wait for sign-in.

    Returns (jar, source) like read_cookies. Cookies are read over the
    DevTools protocol, so nothing is decrypted and no other profile is
    touched. The profile directory is kept (mode 0700) so the next sign-in
    reopens the same profile, already signed in.

    Startup failures (Chrome exits at once, DevTools never comes up)
    fail within seconds with Chrome's own stderr, never as ten silent
    minutes. On macOS LaunchServices (`open -na`) goes first: a direct
    exec is forwarded into the already-running Chrome and exits without
    opening a window, while `open -na` starts a genuinely new instance.
    Direct exec is only the fallback if `open -na` never brings DevTools
    up.
    """
    if timeout is None:
        timeout = float(os.environ.get("MUSE_CLI_LOGIN_TIMEOUT")
                        or DEDICATED_TIMEOUT)
    if startup_timeout is None:
        startup_timeout = float(
            os.environ.get("MUSE_CLI_LOGIN_STARTUP_TIMEOUT")
            or DEDICATED_STARTUP)
    startup_timeout = min(startup_timeout, timeout)
    name, exe = _dedicated_browser()
    _dedicated_log(f"browser={name} exe={exe} profile={profile_dir}")
    # macOS first choice is `open -na` (see docstring); everywhere else,
    # and for a bare executable with no .app bundle, exec directly.
    via_open = sys.platform == "darwin" and ".app/" in exe
    tried_direct = not via_open

    def attempt(open_first):
        proc = _launch_dedicated(name, exe, profile_dir, launch,
                                 via_open=open_first)
        if open_first:
            # `open` itself exits at once; the Chrome it started is
            # tracked through DevTools and closed via Browser.close.
            _close_browser(proc)
            proc = _OpenProc()
        return proc

    try:
        proc = attempt(via_open)
    except BrowserCookieError as e:
        if not via_open:
            raise
        _dedicated_log(f"open -na launch failed ({e}); "
                       "falling back to direct exec")
        via_open = False
        tried_direct = True
        proc = attempt(False)
    started = clock()
    deadline = started + timeout
    cdp = None
    try:
        while True:
            if cdp is None:
                url = _devtools_ws_url(profile_dir)
                if url:
                    try:
                        cdp = _Cdp(ws_connect(url, timeout=10))
                        _dedicated_log(f"DevTools connected at {url}; "
                                       "waiting for sign-in")
                    except Exception as e:
                        _dedicated_log(f"DevTools at {url} not ready: {e}")
                        cdp = None   # DevTools not up yet; keep polling
            if cdp is not None:
                try:
                    jar = _jar_from_cdp(cdp.cookies(timeout=max(poll, 2)))
                except BrowserCookieError:
                    raise
                except Exception:
                    cdp.close()
                    cdp = None   # window may be restarting; reconnect
                    jar = []
                if _valid_sess(jar):
                    _dedicated_log("sign-in detected; exporting cookies")
                    return jar, f"dedicated {name} profile"
            exited = proc.poll()
            if exited is not None and cdp is None:
                raise BrowserCookieError(
                    "the sign-in Chrome window was closed before sign-in "
                    f"finished (browser exited with code {exited}); "
                    "nothing was saved. If a window for this account is "
                    "already open, close it and try again."
                    + _chrome_log_tail(profile_dir))
            if exited is not None:
                raise BrowserCookieError(
                    "the sign-in Chrome window was closed before sign-in "
                    f"finished (browser exited with code {exited}); "
                    "nothing was saved."
                    + _chrome_log_tail(profile_dir))
            if cdp is None and clock() - started >= startup_timeout:
                if via_open and not tried_direct and clock() < deadline:
                    _dedicated_log(
                        f"open -na brought no DevTools endpoint within "
                        f"{int(startup_timeout)}s; falling back to "
                        "direct exec")
                    via_open = False
                    tried_direct = True
                    try:
                        proc = attempt(False)
                    except BrowserCookieError as e:
                        raise BrowserCookieError(
                            f"{name} did not open a DevTools endpoint "
                            f"within {int(startup_timeout)}s via open -na, "
                            f"and direct exec failed too: {e}"
                            + _chrome_log_tail(profile_dir)) from None
                    started = clock()
                    continue
                raise BrowserCookieError(
                    f"{name} did not open a DevTools endpoint within "
                    f"{int(startup_timeout)}s, so no sign-in window could "
                    "be tracked; nothing was saved. Check that Chrome "
                    "can open a new window, close any window for this "
                    "account, and try again."
                    + _chrome_log_tail(profile_dir))
            if clock() >= deadline:
                raise BrowserCookieError(
                    f"timed out after {int(timeout)}s waiting for sign-in "
                    "at muse.ai in the dedicated Chrome window; nothing "
                    "was saved. The profile is kept, so retrying reopens it")
            sleep(poll)
    finally:
        if cdp is not None:
            if via_open:
                cdp.browser_close()
            cdp.close()
        _close_browser(proc)


# -- default-browser sign-in fallback ----------------------------------------
# When the dedicated Chrome window will not open, the user can still sign
# in in their ordinary browser: open muse.ai there with the OS opener,
# then poll the newest readable login until hatch_sess appears or changes.
# The baseline matters: without it, a login that was already sitting in
# the default browser (often another account) would be exported before
# the user had a chance to switch accounts in the window that opened.

DEFAULT_POLL = 3.0   # read_cookies may decrypt; do not hammer it


def _default_browser_argv(platform=None):
    """OS opener argv for LOGIN_URL in the user's default browser."""
    platform = sys.platform if platform is None else platform
    if platform == "darwin":
        return ["open", LOGIN_URL]
    if platform == "win32":
        # Empty title first: `start` treats a quoted first arg as title.
        return ["cmd", "/c", "start", "", LOGIN_URL]
    return ["xdg-open", LOGIN_URL]


def _sess_fingerprint(jar):
    """Identity of the valid hatch_sess in jar, without keeping its value
    around for logging. (hash, expires) or None."""
    now = time.time()
    for cookie in jar or []:
        if cookie.get("name") != "hatch_sess" or not cookie.get("value"):
            continue
        expires = float(cookie.get("expires") or 0)
        if expires and expires <= now:
            continue
        digest = hashlib.sha256(cookie["value"].encode()).hexdigest()
        return digest, expires
    return None


def default_browser_login(timeout=None, poll=DEFAULT_POLL, run=None,
                          read=None, sleep=time.sleep,
                          clock=time.monotonic):
    """Open muse.ai in the default browser; wait for the login to land.

    Returns (jar, source) like read_cookies. Polls read_cookies("auto")
    (the newest readable muse.ai login) until a valid hatch_sess appears
    or changes from the one present before the browser opened, so an
    already-signed-in other account is not exported by mistake. The
    caller still runs the duplicate-VM check before keeping the jar.
    """
    if timeout is None:
        timeout = float(os.environ.get("MUSE_CLI_LOGIN_TIMEOUT")
                        or DEDICATED_TIMEOUT)
    read = read_cookies if read is None else read
    run = subprocess.run if run is None else run

    def log(message):
        _sign_in_log("default-browser", message)

    baseline = None
    try:
        jar, source = read("auto")
        baseline = _sess_fingerprint(jar)
        if baseline:
            log(f"a muse.ai login already exists in {source}; waiting "
                "for it to change (sign in to the other account, or "
                "sign out and back in)")
    except BrowserCookieError as e:
        log(f"no readable muse.ai login yet ({e})")
    argv = _default_browser_argv()
    log(f"opening {LOGIN_URL} in the default browser argv={argv!r}; "
        f"if no window appears, copy {LOGIN_URL} into your browser "
        "and sign in there")
    try:
        result = run(argv, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise BrowserCookieError(
            f"could not open the default browser ({e}); copy "
            f"{LOGIN_URL} into your browser, sign in, then run "
            "`muse-cli auth export`") from None
    if getattr(result, "returncode", 0):
        why = (getattr(result, "stderr", "") or "").strip()
        raise BrowserCookieError(
            f"opening the default browser failed (exit "
            f"{result.returncode}{': ' + why if why else ''}); copy "
            f"{LOGIN_URL} into your browser, sign in, then run "
            "`muse-cli auth export`")
    log("browser opened; waiting for sign-in")
    deadline = clock() + timeout
    last_error = None
    while True:
        try:
            jar, source = read("auto")
            fingerprint = _sess_fingerprint(jar)
            if fingerprint and fingerprint != baseline:
                log(f"sign-in detected in {source}; exporting cookies")
                return jar, f"default browser ({source})"
            last_error = None
        except BrowserCookieError as e:
            if str(e) != last_error:
                log(f"no sign-in yet ({e})")
                last_error = str(e)
        if clock() >= deadline:
            raise BrowserCookieError(
                f"timed out after {int(timeout)}s waiting for sign-in "
                f"at {LOGIN_URL} in the default browser; nothing was "
                "saved. Sign in there (switch accounts if another one "
                "is already signed in), then try again, or run "
                "`muse-cli auth export` to import the login that is "
                "already in your browser")
        sleep(poll)


def read_dedicated_profile(profile_dir, timeout=30, poll=DEDICATED_POLL,
                           launch=subprocess.Popen,
                           ws_connect=_cdp_ws_connect, sleep=time.sleep,
                           clock=time.monotonic):
    """Re-read the login from an account's dedicated profile, no window.

    Headless Chrome on the same profile, cookies over DevTools — the
    connector's session-keeper re-export. Raises BrowserCookieError with
    the remedy when the profile has no usable sign-in yet.
    """
    if not os.path.isdir(profile_dir):
        raise BrowserCookieError(
            f"no dedicated browser profile at {profile_dir} yet; run "
            "`muse-cli accounts login <id> --browser dedicated` to create "
            "one and sign in there")
    name, exe = _dedicated_browser()
    proc = _launch_dedicated(name, exe, profile_dir, launch, headless=True)
    deadline = clock() + timeout
    cdp = None
    try:
        while True:
            if cdp is None:
                url = _devtools_ws_url(profile_dir)
                if url:
                    try:
                        cdp = _Cdp(ws_connect(url, timeout=10))
                    except Exception:
                        cdp = None
            if cdp is not None:
                try:
                    jar = _jar_from_cdp(cdp.cookies(timeout=max(poll, 2)))
                except BrowserCookieError:
                    raise
                except Exception:
                    cdp.close()
                    cdp = None
                    jar = []
                if _valid_sess(jar):
                    return jar, f"dedicated {name} profile"
                raise BrowserCookieError(
                    "the dedicated browser profile has no muse.ai sign-in "
                    "yet; run `muse-cli accounts login <id> --browser "
                    "dedicated` and sign in there first")
            if proc.poll() is not None or clock() >= deadline:
                raise BrowserCookieError(
                    "could not read the dedicated browser profile (its "
                    "Chrome window may still be open); close it and retry, "
                    "or sign in again with `muse-cli accounts login <id> "
                    "--browser dedicated`")
            sleep(poll)
    finally:
        if cdp is not None:
            cdp.close()
        _close_browser(proc)


# -- login picker: every profile, signed in or not ---------------------------
# login_profiles() above only lists profiles already holding a login (the
# old picker's rows). The picker also needs the signed-out profiles so the
# user can pick one, open muse.ai in exactly that profile, sign in there,
# and have the login imported when it lands. Listing never decrypts and
# never returns cookie values; on an OS where a Chromium profile cannot be
# read back (anything but macOS) the row says so instead of guessing.

_BROWSER_ORDER = ("chrome", "chromium", "brave", "edge", "arc", "firefox")

# Chromium user-data dirs off macOS (macOS uses BROWSERS under SUPPORT).
_CHROMIUM_LINUX_DIRS = {
    "chrome": ".config/google-chrome",
    "chromium": ".config/chromium",
    "brave": ".config/BraveSoftware/Brave-Browser",
    "edge": ".config/microsoft-edge",
    "arc": ".config/Arc/User Data",
}
_CHROMIUM_WINDOWS_DIRS = {
    "chrome": r"Google\Chrome\User Data",
    "chromium": r"Chromium\User Data",
    "brave": r"BraveSoftware\Brave-Browser\User Data",
    "edge": r"Microsoft\Edge\User Data",
    "arc": r"Arc\User Data",
}

FIREFOX_APPS = _app_paths("Firefox.app", "firefox") + (
    r"C:\Program Files\Mozilla Firefox\firefox.exe",
    r"C:\Program Files (x86)\Mozilla Firefox\firefox.exe")
FIREFOX_COMMANDS = ("firefox", "firefox-esr")


class LoginWaitCancelled(BrowserCookieError):
    """The user cancelled waiting for a profile sign-in."""


def _chromium_data_dir(browser):
    if supported() or sys.platform == "darwin":
        return os.path.join(SUPPORT, BROWSERS[browser][0])
    if sys.platform == "win32":
        return os.path.join(os.environ.get("LOCALAPPDATA", ""),
                            _CHROMIUM_WINDOWS_DIRS[browser])
    return os.path.join(os.path.expanduser("~"), _CHROMIUM_LINUX_DIRS[browser])


def _json_name(path, *keys):
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            node = json.load(fh)
        for key in keys:
            node = node[key]
        return node.strip() if isinstance(node, str) and node.strip() else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _chromium_profile_name(data_dir, profile):
    # Local State caches every profile's display name; Preferences is the
    # profile's own copy. Either beats showing "Profile 3".
    return (_json_name(os.path.join(data_dir, "Local State"),
                       "profile", "info_cache", profile, "name")
            or _json_name(os.path.join(data_dir, profile, "Preferences"),
                          "profile", "name")
            or profile)


def _firefox_profile_names():
    """{profile dir basename: display name} from profiles.ini, if present."""
    names = {}
    for root in firefox_roots():
        for ini in (os.path.join(root, "profiles.ini"),
                    os.path.join(os.path.dirname(root), "profiles.ini")):
            parser = configparser.ConfigParser(interpolation=None)
            try:
                if not parser.read(ini, encoding="utf-8"):
                    continue
            except (OSError, configparser.Error):
                continue
            for section in parser.sections():
                path = parser.get(section, "Path", fallback=None)
                name = parser.get(section, "Name", fallback=None)
                if path and name:
                    names[os.path.basename(path.rstrip("/\\"))] = name
    return names


def _profile_row(browser, profile, profile_name, path, cookie_path):
    return {"id": f"{browser}:{profile}", "browser": browser,
            "browser_label": BROWSER_LABELS[browser], "profile": profile,
            "profile_dir": profile, "profile_name": profile_name,
            "name": profile_name, "path": path, "_cookie_path": cookie_path}


def _discover_profiles():
    """Every browser profile on disk (internal rows, paths included)."""
    rows = []
    for browser in _BROWSER_ORDER:
        if browser == "firefox":
            names = _firefox_profile_names()
            seen = set()
            for root in firefox_roots():
                try:
                    entries = sorted(os.listdir(root))
                except OSError:
                    continue
                for profile in entries:
                    path = os.path.join(root, profile)
                    if profile in seen or not os.path.isdir(path):
                        continue
                    if not any(os.path.isfile(os.path.join(path, marker))
                               for marker in ("cookies.sqlite", "prefs.js",
                                              "times.json")):
                        continue
                    seen.add(profile)
                    rows.append(_profile_row(
                        browser, profile, names.get(profile, profile), path,
                        os.path.join(path, "cookies.sqlite")))
            continue
        data_dir = _chromium_data_dir(browser)
        try:
            entries = sorted(os.listdir(data_dir))
        except OSError:
            continue
        for profile in entries:
            if profile != "Default" and not profile.startswith("Profile "):
                continue
            path = os.path.join(data_dir, profile)
            if not os.path.isdir(path):
                continue
            cookie_path = None
            for rel in ("Network/Cookies", "Cookies"):
                candidate = os.path.join(path, rel)
                if os.path.isfile(candidate):
                    cookie_path = candidate
                    break
            if cookie_path is None and not os.path.isfile(
                    os.path.join(path, "Preferences")):
                continue   # a stray directory, not a profile
            rows.append(_profile_row(
                browser, profile,
                _chromium_profile_name(data_dir, profile), path, cookie_path))
    return rows


def _login_state(row):
    """(login_state, expires, readable, error) for one discovered profile.

    login_state is signed_in | signed_out | unknown. Unknown means this OS
    cannot read the profile back (Chromium off macOS) or its cookie store
    could not be read; the error says which, so the picker can show it
    instead of offering an import that would fail.
    """
    browser, cookie_path = row["browser"], row["_cookie_path"]
    if browser != "firefox" and not supported():
        return ("unknown", None, False,
                f"reading {BROWSER_LABELS[browser]} profiles directly is "
                f"macOS-only (this is {sys.platform}); sign in with Firefox "
                "or use the dedicated sign-in window instead")
    if not cookie_path or not os.path.isfile(cookie_path):
        return "signed_out", None, True, None
    now = time.time()
    try:
        if browser == "firefox":
            sess = [_firefox_expires(e)
                    for _h, name, _p, _s, e, value
                    in _muse_rows(cookie_path, FIREFOX_SQL)
                    if name == "hatch_sess" and value]
        else:
            sess = [_expires(r[4]) for r in _muse_rows(cookie_path)
                    if r[1] == "hatch_sess" and (r[5] or r[6])]
    except BrowserCookieError as e:
        return "unknown", None, False, str(e)
    live = [e for e in sess if not e or e > now]
    if live:
        return "signed_in", max(live), True, None
    if sess:
        return ("signed_out", max(sess), True,
                "muse.ai login in this profile has expired")
    return "signed_out", None, True, None


def all_browser_profiles():
    """Every Chrome/Chromium/Brave/Edge/Arc/Firefox profile, for the picker.

    Rows carry browser, profile dir + display name, whether a muse.ai
    login is present (signed_in/signed_out/unknown), its expiry, and
    whether this OS can read the profile back (readable/can_import) with
    the reason when it cannot. No cookie values, nothing decrypted.
    """
    rows = []
    for row in _discover_profiles():
        state, expires, readable, error = _login_state(row)
        rows.append({
            "id": row["id"], "browser": row["browser"],
            "browser_label": row["browser_label"], "profile": row["profile"],
            "profile_dir": row["profile_dir"],
            "profile_name": row["profile_name"], "name": row["name"],
            "label": row["profile_name"],
            "signed_in": (True if state == "signed_in"
                          else False if state == "signed_out" else None),
            "has_login": (True if state == "signed_in"
                          else False if state == "signed_out" else None),
            "logged_in": (True if state == "signed_in"
                          else False if state == "signed_out" else None),
            "login_state": state, "expires": expires,
            "readable": readable,
            "can_import": bool(readable and state == "signed_in"),
            "can_open": bool(readable),
            "error": error})
    order = {name: i for i, name in enumerate(_BROWSER_ORDER)}
    rows.sort(key=lambda r: (order[r["browser"]], r["profile_name"].lower(),
                             r["profile_dir"]))
    return rows


def find_browser_profile(browser, profile):
    """The picker row for one profile, or a clear BrowserCookieError."""
    if browser not in BROWSER_LABELS:
        raise BrowserCookieError(
            f"unknown browser '{browser}'; choose from: "
            + ", ".join(_BROWSER_ORDER))
    for row in all_browser_profiles():
        if row["browser"] == browser and row["profile"] == profile:
            return row
    raise BrowserCookieError(
        f"no {BROWSER_LABELS[browser]} profile named '{profile}' on this "
        "machine; rescan the profile list and pick one that exists")


def read_profile_login(browser, profile):
    """(jar, source) for exactly this profile; never prints cookie values."""
    row = find_browser_profile(browser, profile)
    if not row["readable"]:
        raise BrowserCookieError(row["error"] or
                                 f"cannot read {browser} profile '{profile}'")
    if browser == "firefox":
        return read_firefox_cookies(profile)
    return _read_chromium(browser, _safe_storage_key, _aes_cbc_decrypt,
                          profile)


def _browser_executable(browser):
    """Executable for one named browser, or None (never a substitute)."""
    if browser == "firefox":
        apps, commands = FIREFOX_APPS, FIREFOX_COMMANDS
    else:
        apps = CHROMIUM_APPS.get(browser, ())
        commands = CHROMIUM_COMMANDS.get(browser, ())
    for exe in apps:
        if os.path.isfile(exe) and os.access(exe, os.X_OK):
            return exe
    for command in commands:
        exe = shutil.which(command)
        if exe:
            return exe
    return None


def open_browser_profile(browser, profile, url=LOGIN_URL,
                         launch=subprocess.Popen):
    """Open `url` in exactly this browser profile; return what was opened.

    Chromium gets --profile-directory=<dir> (forwarded to the running
    instance, which opens the window in that profile); Firefox gets
    -P <profiles.ini name>, falling back to --profile <path> for a
    profile Firefox does not know by name. Raises BrowserCookieError
    when the profile or the browser executable cannot be found, or the
    launch itself fails.
    """
    row = find_browser_profile(browser, profile)
    exe = _browser_executable(browser)
    if not exe:
        raise BrowserCookieError(
            f"{BROWSER_LABELS[browser]} was not found on this machine, so "
            f"profile '{row['profile_name']}' cannot be opened; install "
            f"{BROWSER_LABELS[browser]} or pick another profile")
    if browser == "firefox":
        internal = next((r for r in _discover_profiles()
                         if r["browser"] == browser
                         and r["profile"] == profile), None)
        if internal and row["profile_name"] != profile:
            argv = [exe, "-P", row["profile_name"], url]
        elif internal:
            argv = [exe, "--profile", internal["path"], url]
        else:
            argv = [exe, "-P", profile, url]
    else:
        argv = [exe, f"--profile-directory={profile}", "--new-window", url]
    _sign_in_log("profile", f"opening {url} in {browser} "
                            f"profile {profile!r} argv={argv!r}")
    try:
        proc = launch(argv, stdout=subprocess.DEVNULL,
                      stderr=subprocess.DEVNULL)
    except OSError as e:
        raise BrowserCookieError(
            f"could not open {BROWSER_LABELS[browser]} profile "
            f"'{row['profile_name']}': {e}") from None
    return {"browser": browser, "profile": profile,
            "profile_name": row["profile_name"], "url": url, "opened": True,
            "pid": getattr(proc, "pid", None)}


def wait_for_profile_login(browser, profile, timeout=600, poll=2.0,
                           cancel=None, sleep=time.sleep,
                           clock=time.monotonic, read=None,
                           baseline_fingerprint=None):
    """Poll one profile until its muse.ai login lands; return (jar, source).

    `cancel` is a threading.Event or a callable returning True. With
    `baseline_fingerprint` (from _sess_fingerprint of a jar read before
    opening) an already-signed-in profile only counts once the login
    changes, so re-signing-in as another account is what gets imported.
    Raises LoginWaitCancelled, or BrowserCookieError on timeout / an
    unreadable profile (immediately, not after the whole timeout).
    """
    row = find_browser_profile(browser, profile)
    if not row["readable"]:
        raise BrowserCookieError(row["error"] or
                                 f"cannot read {browser} profile '{profile}'")
    if read is None:
        # Direct read of the one profile: rediscovering every profile on
        # each poll would copy every browser's cookie DB every 2 s.
        def read(b, p):
            if b == "firefox":
                return read_firefox_cookies(p)
            return _read_chromium(b, _safe_storage_key, _aes_cbc_decrypt, p)
    deadline = clock() + max(0.0, float(timeout))
    while True:
        cancelled = cancel() if callable(cancel) else (
            cancel.is_set() if cancel is not None else False)
        if cancelled:
            raise LoginWaitCancelled(
                f"waiting for sign-in in {BROWSER_LABELS[browser]} profile "
                f"'{row['profile_name']}' was cancelled; nothing was imported")
        try:
            jar, source = read(browser, profile)
        except BrowserCookieError as e:
            if "no muse.ai login" not in str(e) and "has expired" not in str(e):
                raise
        else:
            fingerprint = _sess_fingerprint(jar)
            if fingerprint and fingerprint != baseline_fingerprint:
                _sign_in_log("profile", f"sign-in detected in {source}; "
                                        "importing")
                return jar, source
        remaining = deadline - clock()
        if remaining <= 0:
            raise BrowserCookieError(
                f"timed out after {int(timeout)}s waiting for sign-in at "
                f"{LOGIN_URL} in {BROWSER_LABELS[browser]} profile "
                f"'{row['profile_name']}'; nothing was imported. Sign in "
                "there, then rescan/import the profile")
        sleep(min(float(poll), remaining))
