"""muse-cli: CLI for your personal muse.ai agent. No browser needed after cookie export.

One-time setup:
  1. Log in at https://muse.ai/ in Chrome, Brave, Arc or Edge.
  2. muse-cli auth export   # saves session cookies locally (chmod 600)
On Linux/Windows `auth export` needs agent-browser and Chrome remote debugging
instead; it prints those steps when something is missing.

Then: muse-cli status | muse-cli threads | muse-cli history | muse-cli send "hello" | ...
"""
import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
import unicodedata
import urllib.parse

from . import (__version__, accounts as account_store, browsers,
               build_stamp, export as chat_export, usage as usage_store)
from .gateway import (Gateway, AuthError, GatewayError, RETRYABLE_UPGRADE_STATUS,
                      fetch_access_token, fetch_hatch_token, fetch_session_info, load_cookies)
from .update import cmd_update, finish_update_check, start_update_check

CONFIG_DIR = os.path.expanduser("~/.config/muse-cli")
CONFIG_FILE = os.path.join(CONFIG_DIR, "config.json")
COOKIES_FILE = os.path.join(CONFIG_DIR, "cookies.txt")
TOKENS_FILE = os.path.join(CONFIG_DIR, "tokens.json")
TOKEN_TTL = 15 * 60  # seconds a cached gateway token is tried before refetching
SELECTED_ACCOUNT = None  # --account / MUSE_CLI_ACCOUNT, set by main()


def set_selected_account(account_id):
    global SELECTED_ACCOUNT
    SELECTED_ACCOUNT = account_id or None
    if account_id:
        # The bridge subprocess inherits this, so the TUI opens focused
        # on the same account while still monitoring every account.
        os.environ["MUSE_CLI_ACCOUNT"] = account_id


def selected_account_id():
    return SELECTED_ACCOUNT or os.environ.get("MUSE_CLI_ACCOUNT") or None


def load_config(account=None):
    """Config for one account (default: --account, env, then active account).

    The returned dict carries the account's own paths, so every command
    that goes through load_config/connect is account-scoped for free.
    """
    import secrets
    requested = account or selected_account_id()
    acct, registry = account_store.get_account(CONFIG_DIR, requested)
    paths = account_store.account_paths(CONFIG_DIR, acct)
    cfg = {}
    if os.path.exists(paths["config_file"]):
        with open(paths["config_file"]) as fh:
            cfg = json.load(fh)
    changed = False
    cfg.setdefault("cookies_file", paths["cookies_file"])
    # MUSE_VM_ID pins one VM; applying it to every account would cross wires.
    if "vm_id" not in cfg and os.environ.get("MUSE_VM_ID") \
            and (requested == acct["id"] or acct["id"] == "default"):
        cfg["vm_id"] = os.environ["MUSE_VM_ID"]
        cfg["vm_id_pinned"] = True
    if "node_id" not in cfg:
        if os.environ.get("MUSE_NODE_ID") and acct["id"] == "default":
            cfg["node_id"] = os.environ["MUSE_NODE_ID"]
        else:
            cfg["node_id"] = secrets.token_hex(8)
            changed = True
    if changed:
        os.makedirs(paths["account_dir"], exist_ok=True)
        with open(paths["config_file"], "w") as fh:
            json.dump(cfg, fh, indent=2)
    cfg.update(paths)
    # Effective policy: the account's own, else the global default a
    # newly imported account inherits. Source/set/default ride along so
    # account rows can say where the policy came from.
    default = registry.get("auto_approve_default") or "off"
    policy, source = account_store.effective_auto_approve(acct, default)
    cfg.update({"account_id": acct["id"], "account_label": acct["label"],
                "config_dir": CONFIG_DIR,
                "auto_approve": policy,
                "auto_approve_set": acct.get("auto_approve"),
                "auto_approve_source": source,
                "auto_approve_default": default})
    return cfg

def _gateway_refused_message(cfg, status, vm_id=None):
    """Human diagnosis for a refused gateway upgrade (400/401/403).

    Distinguishes a missing/expired cookie from the case the user
    actually hit: cookie still valid (expiry in 2027), session probe
    fine, but the gateway refuses — a stale VM/token pairing or a VM
    that is not ready after a handoff. Never a raw payload.
    """
    account_id = cfg.get("account_id", "default")
    expires = account_store.cookie_expires_at(cfg.get("cookies_file") or "")
    if expires and expires <= time.time():
        return (f"muse.ai login for account '{account_id}' has expired; "
                "sign in again in its Chrome profile, then rescan/import "
                "that profile (login picker) or run "
                f"`muse-cli accounts refresh {account_id}`.")
    return (
        f"Muse's gateway refused the connection for account "
        f"'{account_id}' (HTTP {status}) even though the saved login "
        "still looks valid. The session/token pairing is stale or the "
        "account's VM is not ready yet. Next: rescan/import its Chrome "
        "profile in the login picker, or open that profile and sign in "
        f"again; `muse-cli accounts refresh {account_id}` re-reads the "
        "profile login. If it persists, the VM may still be starting — "
        "retry in a few minutes.")


def _clear_vm_pin(cfg):
    """Drop a stale vm_id pin from cfg and the account's config.json."""
    cfg.pop("vm_id", None)
    cfg.pop("vm_id_pinned", None)
    path = cfg.get("config_file")
    if not path or not os.path.exists(path):
        return
    try:
        with open(path) as fh:
            saved = json.load(fh)
        if isinstance(saved, dict) and "vm_id" in saved:
            saved.pop("vm_id", None)
            with open(path, "w") as fh:
                json.dump(saved, fh, indent=2)
    except (OSError, ValueError):
        pass


def _fresh_gateway(cfg, cookies):
    """Session rediscovery + fresh tokens + gateway, no caches.

    The VM is always rediscovered from the cookie's own session
    (unless MUSE_VM_ID pinned it): a vm_id left in config.json from a
    previous login pairs the new cookie with the old account's VM and
    the gateway answers HTTP 400.
    """
    info = fetch_session_info(cookies)
    vm_id = info.get("vm_id") if isinstance(info, dict) else None
    if cfg.get("vm_id_pinned") and cfg.get("vm_id"):
        vm_id = cfg["vm_id"]
    elif cfg.get("vm_id") and vm_id and cfg["vm_id"] != vm_id:
        print(f"muse-cli: account '{cfg.get('account_id')}' login now "
              "belongs to a different VM; dropping the stale vm_id pin",
              file=sys.stderr)
        _clear_vm_pin(cfg)
    if not vm_id:
        raise GatewayError(-1, {"error": "muse.ai did not return a "
                                         "vm_id for this login"})
    access_token = fetch_access_token(cookies)
    hatch_token = fetch_hatch_token(cookies, access_token, vm_id)
    gw = Gateway(cookies, vm_id=vm_id, access_token=access_token,
                 hatch_token=hatch_token)
    _save_tokens(cookies, {"vm_id": vm_id, "access_token": access_token,
                           "hatch_token": hatch_token},
                 cfg.get("tokens_file"))
    return gw


def connect(cfg):
    if not os.path.exists(cfg["cookies_file"]):
        raise AuthError(
            f"no cookies at {cfg['cookies_file']}. Run "
            f"`muse-cli accounts login {cfg.get('account_id', 'default')}` "
            "(or `muse-cli auth export`) after logging in at "
            "https://muse.ai/ in your browser, "
            "and follow the setup steps it prints.")
    cookies = load_cookies(cfg["cookies_file"])
    if not cookies.strip():
        raise AuthError(f"cookies file {cfg['cookies_file']} is empty; run "
                        f"`muse-cli accounts login {cfg.get('account_id', 'default')}`")
    if "hatch_sess=" not in cookies:
        raise AuthError(
            f"saved login for account '{cfg.get('account_id', 'default')}' "
            "has no hatch_sess cookie; sign in again in its Chrome "
            "profile, then rescan/import that profile.")
    # Three HTTPS round trips (session, auth/check, hatch/token) are most of a
    # connect, about 2.3 s of 2.8 s, and their answers outlive one command.
    # A stale cached token is refused fast (400/403 on the WebSocket
    # upgrade): drop it and fall through to fresh tokens + VM
    # rediscovery instead of reporting offline. A timeout or a server
    # outage won't be fixed by fetching fresh tokens.
    cached = _cached_tokens(cookies, cfg.get("tokens_file"))
    if cached and cfg.get("vm_id") in (None, cached["vm_id"]):
        try:
            gw = Gateway(cookies, **cached)
            _note_account(cfg, "signed_in", gw.vm_id)
            return gw
        except TimeoutError:
            _note_account(cfg, "unknown")
            raise
        except GatewayError as e:
            if e.status in RETRYABLE_UPGRADE_STATUS:
                _note_account(cfg, "unknown")
                raise
        except Exception:
            pass
        _drop_tokens(cfg.get("tokens_file"))
    last_error = None
    for attempt in range(2):
        try:
            gw = _fresh_gateway(cfg, cookies)
        except AuthError:
            _note_account(cfg, "signed_out")
            raise
        except GatewayError as e:
            last_error = e
            if e.status in (400, 401, 403) and attempt == 0:
                # One recovery pass: clear every cache that can pair
                # this cookie with a stale VM/token, then rediscover.
                _drop_tokens(cfg.get("tokens_file"))
                if not cfg.get("vm_id_pinned"):
                    _clear_vm_pin(cfg)
                continue
            _note_account(cfg, "unknown")
            if e.status in (400, 401, 403):
                raise GatewayError(e.status, {"error":
                    _gateway_refused_message(cfg, e.status)}) from None
            raise
        except Exception:
            # Network/gateway trouble is not a sign-out (connector rule).
            _note_account(cfg, "unknown")
            raise
        _note_account(cfg, "signed_in", gw.vm_id)
        return gw
    _note_account(cfg, "unknown")
    raise last_error


def _note_account(cfg, status, vm_id=None):
    if cfg.get("account_id"):
        account_store.mark_checked(cfg.get("config_dir") or CONFIG_DIR,
                                   cfg["account_id"], status=status,
                                   vm_id=vm_id)


def _token_key(cookies):
    return hashlib.sha256(cookies.encode()).hexdigest()


def _cached_tokens(cookies, path=None):
    """Tokens from an earlier run with the same cookies, if young enough."""
    try:
        with open(path or TOKENS_FILE) as fh:
            d = json.load(fh)
        if d["key"] == _token_key(cookies) and 0 <= time.time() - d["at"] < TOKEN_TTL:
            return {k: str(d[k]) for k in ("vm_id", "access_token", "hatch_token")}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _save_tokens(cookies, tokens, path=None):
    # Same protection as cookies.txt: the tokens are a short-lived login.
    path = path or TOKENS_FILE
    try:
        os.makedirs(os.path.dirname(path) or CONFIG_DIR, exist_ok=True)
        tmp = path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        # The mode above only applies when the tmp file is created. A tmp
        # file left behind by a crashed run keeps its old mode, so enforce
        # it on the open descriptor too.
        try:
            os.fchmod(fd, 0o600)
        except (AttributeError, OSError):
            pass
        with os.fdopen(fd, "w") as fh:
            json.dump(dict(tokens, key=_token_key(cookies), at=time.time()), fh)
        os.replace(tmp, path)
    except OSError:
        pass


def _drop_tokens(path=None):
    try:
        os.remove(path or TOKENS_FILE)
    except OSError:
        pass


def out(obj):
    print(json.dumps(obj, indent=2, ensure_ascii=False))


def _parse_browser_doc(stdout):
    """agent-browser prints a JSON envelope, sometimes after a warning line."""
    text = (stdout or "").strip()
    if not text:
        return None
    blobs = [text]
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("{") and line not in blobs:
            blobs.append(line)
    for blob in blobs:
        try:
            doc = json.loads(blob)
        except json.JSONDecodeError:
            continue
        if isinstance(doc, dict):
            return doc
    return None


def _interpret_browser(returncode, stdout, stderr, require_json):
    """Turn one agent-browser invocation into data, or raise RuntimeError.

    `tab <id>` confirms success with a human line (`✓ Title` plus the URL)
    and exit 0. That is not a failure. A real failure is `success: false`
    or a non-zero exit.
    """
    doc = _parse_browser_doc(stdout) or _parse_browser_doc(stderr)
    if isinstance(doc, dict) and doc.get("success") is False:
        raise RuntimeError(str(doc.get("error") or "unknown error")[:400])
    if isinstance(doc, dict):
        data = doc.get("data")
        if isinstance(data, dict):
            return data
        if isinstance(data, list):
            return {"items": data}
        if "cookies" in doc or "tabs" in doc:
            return doc
        return data if isinstance(data, dict) else (doc if doc.get("success") else {})
    text = (stderr or stdout or "").strip()
    if returncode == 0 and not require_json:
        return {}
    raise RuntimeError(text[:400] or f"exit {returncode}")


def _browser_run(argv, require_json=True):
    """Run agent-browser and return the JSON envelope's data.

    On failure the tool prints {"success": false, "error": ...}. Some versions
    exit 0 anyway, some exit non-zero; trust the envelope when it is there.
    """
    import subprocess
    r = subprocess.run(argv, capture_output=True, text=True)
    return _interpret_browser(r.returncode, r.stdout, r.stderr, require_json)


def _export_error_kind(err):
    e = (err or "").lower()
    if "daemon already running" in e:
        return "daemon"
    if ("no running chrome" in e or "remote-debugging" in e
            or "auto-launch failed" in e or "auto-connect" in e):
        return "debug"
    if err == "no muse.ai tab open in Chrome":
        return "tab"
    # A page title from agent-browser means Chrome already answered.
    if "https://muse.ai" in e or e.startswith("✓") or e.startswith("connected to chrome"):
        return "connected"
    return "other"


def _print_hand_copy(cookies_file=None):
    cookies_file = cookies_file or COOKIES_FILE
    print("Copy the login by hand instead:", file=sys.stderr)
    print("  1. In Chrome, open https://muse.ai/ and log in.", file=sys.stderr)
    print("  2. DevTools (F12) → Application → Cookies → https://muse.ai", file=sys.stderr)
    print(f"  3. Write one line to {cookies_file}", file=sys.stderr)
    print("       hatch_sess=VALUE; other_name=other_value", file=sys.stderr)
    print("     hatch_sess is required. Separate cookies with '; '.", file=sys.stderr)
    print(f"  4. chmod 600 {cookies_file}", file=sys.stderr)
    print("  5. muse-cli status", file=sys.stderr)


def _print_chrome_debug_steps(cookies_file=None):
    print("Turn on remote debugging so muse-cli can read the muse.ai cookies.", file=sys.stderr)
    print("Do this in the Chrome window where you already use muse.ai:", file=sys.stderr)
    print(file=sys.stderr)
    print("  1. Open chrome://inspect/#remote-debugging", file=sys.stderr)
    print("  2. Turn on remote debugging", file=sys.stderr)
    print('     ("Allow remote debugging for this browser instance").', file=sys.stderr)
    print("  3. Open https://muse.ai/ and log in. Leave that tab open.", file=sys.stderr)
    print("  4. Run `muse-cli auth export` again.", file=sys.stderr)
    print("     If Chrome asks to allow the connection, click Allow.", file=sys.stderr)
    print("     If this command already failed, run it again after Allow.", file=sys.stderr)
    print(file=sys.stderr)
    print("Stay in that same window. A second Chrome started with", file=sys.stderr)
    print("--remote-debugging-port is another profile and has no muse.ai login.", file=sys.stderr)
    print(file=sys.stderr)
    print("Success looks like:", file=sys.stderr)
    print(f"  saved N muse.ai cookies to {cookies_file or COOKIES_FILE}", file=sys.stderr)
    print(file=sys.stderr)
    _print_hand_copy(cookies_file)


def _print_need_agent_browser(cookies_file=None):
    print("agent-browser is not installed, so muse-cli cannot read Chrome's cookies.", file=sys.stderr)
    print(file=sys.stderr)
    print("  1. Install Node.js LTS if `node --version` fails: https://nodejs.org", file=sys.stderr)
    print("  2. Open a new terminal, then:", file=sys.stderr)
    print("       npm i -g agent-browser", file=sys.stderr)
    print("       agent-browser --version", file=sys.stderr)
    print("  3. Run `muse-cli auth export` again and follow the Chrome steps it prints.", file=sys.stderr)
    print(file=sys.stderr)
    _print_hand_copy(cookies_file)


def _print_export_failure(err, cookies_file=None):
    kind = _export_error_kind(err)
    print("cookie export failed.", file=sys.stderr)
    if kind == "daemon":
        print("agent-browser is still running from an earlier attempt. Close it, then retry:", file=sys.stderr)
        print("  agent-browser close", file=sys.stderr)
        print("  muse-cli auth export", file=sys.stderr)
        print(file=sys.stderr)
        _print_chrome_debug_steps(cookies_file)
        return
    if kind == "debug":
        _print_chrome_debug_steps(cookies_file)
        return
    if kind == "tab":
        print("Chrome is connected, but no muse.ai tab is open.", file=sys.stderr)
        print("Open https://muse.ai/, log in, leave that tab open, and run", file=sys.stderr)
        print("`muse-cli auth export` again.", file=sys.stderr)
        return
    if kind == "connected":
        print("Chrome is connected and the muse.ai tab is open.", file=sys.stderr)
        print("Remote debugging is already on. The cookie read did not come back.", file=sys.stderr)
        print("Run `muse-cli auth export` again. If Chrome asks, click Allow.", file=sys.stderr)
        print(file=sys.stderr)
        _print_hand_copy(cookies_file)
        return
    print(err, file=sys.stderr)
    print(file=sys.stderr)
    print("Check both of these, then run `muse-cli auth export` again:", file=sys.stderr)
    print("  - chrome://inspect/#remote-debugging has remote debugging on", file=sys.stderr)
    print("  - https://muse.ai/ is open in that same Chrome and you are logged in", file=sys.stderr)
    print(file=sys.stderr)
    _print_hand_copy(cookies_file)


def _browser_cookies():
    """Read muse.ai cookies from the user's Chrome via agent-browser.

    Auto-connect attaches to the real profile. A fresh browser has no login,
    so this never falls back to launching one.
    """
    base = ["agent-browser", "--headed", "--auto-connect"]
    last_err = "unknown error"
    for attempt in range(3):
        try:
            # Cookies follow the active tab: focus a muse.ai tab first,
            # else the export comes back empty even when logged in.
            data = _browser_run(base + ["tab", "list", "--json"])
            tabs = data.get("tabs", []) if isinstance(data, dict) else []
            muse_tabs = [t for t in tabs
                         if isinstance(t, dict) and "muse.ai" in (t.get("url") or "")
                         and (t.get("id") or t.get("tabId"))]
            if not muse_tabs:
                return None, "no muse.ai tab open in Chrome"
            tab_id = (muse_tabs[0].get("id") or muse_tabs[0].get("tabId")
                      or muse_tabs[0].get("targetId"))
            # Switching tabs prints a human confirmation unless --json is set.
            # Exit 0 is success either way; the cookies read is the next call.
            _browser_run(base + ["tab", tab_id, "--json"], require_json=False)
            data = _browser_run(base + ["cookies", "get", "--json"])
            raw = []
            if isinstance(data, list):
                raw = data
            elif isinstance(data, dict):
                for key in ("cookies", "items"):
                    if isinstance(data.get(key), list):
                        raw = data[key]
                        break
            jar = [c for c in raw if isinstance(c, dict) and "muse.ai" in (c.get("domain") or c.get("url") or "")]
            return jar, None
        except RuntimeError as e:
            last_err = str(e)
            # Missing debug port and a stuck daemon will not change on retry.
            if _export_error_kind(last_err) in ("debug", "daemon") or attempt == 2:
                return None, last_err
            time.sleep(2)
    return None, last_err


def _print_need_browser_login(err, cookies_file=None):
    print(f"Could not read a muse.ai login from your browser: {err}", file=sys.stderr)
    print(file=sys.stderr)
    if browsers.supported():
        print("Log in at https://muse.ai/ in Firefox, Chrome, Brave, Arc or Edge, then run", file=sys.stderr)
        print("`muse-cli auth export` again. macOS may ask to let `security` use", file=sys.stderr)
        print("the browser's Safe Storage key; click Allow.", file=sys.stderr)
    else:
        print("Log in at https://muse.ai/ in Firefox, then run `muse-cli auth export` again.",
              file=sys.stderr)
        print("Firefox can stay open, and nothing else needs installing.", file=sys.stderr)
    print(file=sys.stderr)
    _print_hand_copy(cookies_file)


def _str_arg(args, name):
    value = getattr(args, name, None)
    return value if isinstance(value, str) and value else None


def cmd_auth_export(args):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    target = _str_arg(args, "account_target") or _str_arg(args, "account") \
        or selected_account_id()
    acct, registry = account_store.get_account(CONFIG_DIR, target)
    cookies_file = account_store.account_paths(CONFIG_DIR, acct)["cookies_file"]
    # Tests and legacy installs may point COOKIES_FILE elsewhere for default.
    if acct["id"] == "default" and COOKIES_FILE != os.path.join(CONFIG_DIR, "cookies.txt"):
        cookies_file = COOKIES_FILE
    choice = _str_arg(args, "browser") or "auto"
    profile = _str_arg(args, "profile")
    jar, source = None, "Chrome"
    if choice == "refresh":
        # Re-export from the account's dedicated profile as it stands now
        # (session-keeper style); no window, no other profile is read.
        profile_dir = os.path.join(
            account_store.account_paths(CONFIG_DIR, acct)["account_dir"],
            "browser-profile")
        try:
            jar, source = browsers.read_dedicated_profile(profile_dir)
        except browsers.BrowserCookieError as e:
            print(f"cookie export failed: {e}", file=sys.stderr)
            print(f"Left {cookies_file} unchanged.", file=sys.stderr)
            sys.exit(1)
    elif choice == "dedicated":
        # A browser window on this account's own profile (kept under the
        # account dir, reused next time); the user signs in there and we
        # export once the login lands. Never reads another account's profile.
        profile_dir = os.path.join(
            account_store.account_paths(CONFIG_DIR, acct)["account_dir"],
            "browser-profile")
        print(f"Opening Chrome window for account '{acct['id']}' "
              f"({acct['label']}): sign in at muse.ai in the window that "
              "opens and this connects itself "
              "(waiting up to 10 minutes)...", file=sys.stderr, flush=True)
        try:
            jar, source = browsers.dedicated_login(profile_dir)
        except browsers.BrowserCookieError as e:
            print(f"cookie export failed: {e}", file=sys.stderr)
            print(f"Left {cookies_file} unchanged.", file=sys.stderr)
            sys.exit(1)
    elif choice == "default":
        # Fallback when the dedicated window will not open: sign in in
        # the ordinary default browser; we poll for the login to appear
        # or change, then the duplicate-VM check below still applies.
        print(f"Opening {browsers.LOGIN_URL} in your default browser "
              f"for account '{acct['id']}' ({acct['label']}): sign in "
              "there (switch accounts first if another one is signed "
              "in) and this connects itself. If no window appears, "
              f"copy {browsers.LOGIN_URL} into your browser "
              "(waiting up to 10 minutes)...", file=sys.stderr, flush=True)
        try:
            jar, source = browsers.default_browser_login()
        except browsers.BrowserCookieError as e:
            print(f"cookie export failed: {e}", file=sys.stderr)
            print(f"Left {cookies_file} unchanged.", file=sys.stderr)
            sys.exit(1)
    elif choice != "agent-browser":
        print("Reading muse.ai cookies from your browser...", file=sys.stderr)
        try:
            jar, source = browsers.read_cookies(choice, profile=profile)
        except browsers.BrowserCookieError as e:
            if choice != "auto":
                print(f"cookie export failed: {e}", file=sys.stderr)
                sys.exit(1)
            if shutil.which("agent-browser") is None:
                _print_need_browser_login(e, cookies_file)
                sys.exit(1)
            print(f"({e}; trying agent-browser)", file=sys.stderr)
    if jar is None:
        if shutil.which("agent-browser") is None:
            _print_need_agent_browser(cookies_file)
            sys.exit(1)
        print("Reading muse.ai cookies from Chrome...", file=sys.stderr)
        jar, err = _browser_cookies()
        if jar is None:
            _print_export_failure(err, cookies_file)
            sys.exit(1)
    # Never clobber a working login with an empty or logged-out jar.
    now = time.time()
    if not any(c["name"] == "hatch_sess" and c.get("value")
               and (float(c.get("expires") or 0) <= 0 or float(c["expires"]) > now)
               for c in jar):
        print(f"{source} answered, but the cookies do not include a valid hatch_sess "
              "(non-empty and unexpired).", file=sys.stderr)
        print("That cookie is set only after you log in at https://muse.ai/.", file=sys.stderr)
        print("Log in, leave the muse.ai tab open, and run `muse-cli auth export` again.",
              file=sys.stderr)
        print(f"Left {cookies_file} unchanged.", file=sys.stderr)
        sys.exit(1)
    account_store.write_cookie_jar(cookies_file, jar)
    usage_store.clear_usage_cache(acct["id"])
    _drop_tokens(account_store.account_paths(CONFIG_DIR, acct)["tokens_file"])
    print(f"saved {len(jar)} muse.ai cookies to {cookies_file}"
          + (f" (from {source})" if source != "Chrome" else "")
          + f" for account '{acct['id']}'")
    # With several accounts, prove this login is not one we already have:
    # exporting the newest browser profile into the wrong account is the
    # classic multi-account footgun. Single-account installs skip the probe.
    if len(registry["accounts"]) > 1 or getattr(args, "verify", False) is True:
        _verify_exported_login(acct, cookies_file)

def _probe_vm_id(cookies_file):
    try:
        return fetch_session_info(load_cookies(cookies_file)).get("vm_id")
    except Exception:
        return None


def _verify_exported_login(acct, cookies_file):
    vm_id = _probe_vm_id(cookies_file)
    if not vm_id:
        print("could not verify the login against muse.ai yet; "
              f"run `muse-cli accounts check {acct['id']}`", file=sys.stderr)
        account_store.mark_checked(CONFIG_DIR, acct["id"], status="unknown")
        return
    accounts, _active = account_store.list_accounts(CONFIG_DIR)
    for other in accounts:
        if other["id"] == acct["id"]:
            continue
        other_vm = other.get("vm_id")
        if not other_vm:
            other_file = account_store.account_paths(CONFIG_DIR, other)["cookies_file"]
            if os.path.isfile(other_file):
                other_vm = _probe_vm_id(other_file)
                if other_vm:
                    account_store.touch(CONFIG_DIR, other["id"], status="signed_in",
                                        vm_id=other_vm)
        if other_vm and other_vm == vm_id:
            account_store.restore_cookie_jar(cookies_file)
            print(f"that browser login is already account '{other['id']}' "
                  f"({other['label']}); left account '{acct['id']}' unchanged. "
                  "Log in to the other muse.ai account in another browser "
                  "profile, then export with --profile (see `muse-cli auth profiles`).",
                  file=sys.stderr)
            sys.exit(1)
    account_store.touch(CONFIG_DIR, acct["id"], status="signed_in", vm_id=vm_id)
    print(f"verified account '{acct['id']}' (vm {vm_id})", file=sys.stderr)


def cmd_auth_profiles(_args):
    out(browsers.login_profiles())


def _account_row(acct, active_id, default=None):
    return account_store.public_account(CONFIG_DIR, acct, active_id,
                                        default=default)


def cmd_accounts_list(_args):
    registry = account_store.load_registry(CONFIG_DIR)
    out([_account_row(a, registry["active_account"],
                      registry["auto_approve_default"])
         for a in registry["accounts"]])


def cmd_accounts_add(args):
    acct = account_store.add_account(CONFIG_DIR, args.label)
    print(f"added account '{acct['id']}' ({acct['label']})", file=sys.stderr)
    if getattr(args, "no_login", False):
        out(_account_row(acct, account_store.list_accounts(CONFIG_DIR)[1]))
        return
    export_args = argparse.Namespace(browser=getattr(args, "browser", "auto"),
                                     profile=getattr(args, "profile", None),
                                     account_target=acct["id"], verify=True)
    try:
        cmd_auth_export(export_args)
    except SystemExit:
        print(f"account '{acct['id']}' exists but has no login yet; run "
              f"`muse-cli accounts login {acct['id']} --browser dedicated` "
              "to open a sign-in window for it", file=sys.stderr)
        raise
    acct, _ = account_store.get_account(CONFIG_DIR, acct["id"])
    out(_account_row(acct, account_store.list_accounts(CONFIG_DIR)[1]))


def cmd_accounts_login(args):
    acct, _ = account_store.get_account(CONFIG_DIR, args.id)
    cmd_auth_export(argparse.Namespace(
        browser=getattr(args, "browser", "auto"),
        profile=getattr(args, "profile", None),
        account_target=acct["id"], verify=True))


def _auth_refused(err):
    """AuthError, gateway 401, or an auth-shaped gateway 403.

    A feature-off 403 (email_not_enabled) is not a sign-out.
    """
    if isinstance(err, AuthError):
        return True
    status = getattr(err, "status", None)
    if status == 401:
        return True
    if status != 403:
        return False
    payload = getattr(err, "payload", None)
    if isinstance(payload, (bytes, bytearray)):
        payload = payload.decode("utf-8", "replace")
    code = None
    if isinstance(payload, str):
        try:
            body = json.loads(payload)
        except ValueError:
            body = None
        err_body = body.get("error") if isinstance(body, dict) else None
        if isinstance(err_body, dict):
            code = err_body.get("code")
    return code is None or any(word in str(code).lower() for word in
                               ("auth", "unauth", "forbidden", "token",
                                "session", "login"))


EXPIRY_WARN_SECONDS = 7 * 24 * 3600


def _expiry_warning(row, now=None):
    expires = row.get("cookie_expires_at")
    if not expires:
        return None
    now = time.time() if now is None else now
    if expires <= now:
        return (f"warning: account '{row['id']}' ({row['label']}) login "
                "cookie has expired; sign in again with "
                f"`muse-cli accounts login {row['id']} --browser dedicated`")
    if expires - now < EXPIRY_WARN_SECONDS:
        days = max(1, round((expires - now) / 86400))
        return (f"warning: account '{row['id']}' ({row['label']}) login "
                f"cookie expires in about {days} day(s); refresh it with "
                f"`muse-cli accounts refresh {row['id']}` or sign in again")
    return None


def _check_account(acct):
    public = _account_row(acct, acct["id"])
    row = {"id": acct["id"], "label": acct["label"], "status": "unknown",
           "vm_id": acct.get("vm_id"), "identity": None,
           "identity_name": acct.get("identity_name"),
           "has_cookies": public["has_cookies"],
           "cookie_expires_at": public["cookie_expires_at"],
           "auto_approve": public["auto_approve"],
           "auto_approve_set": public["auto_approve_set"],
           "auto_approve_source": public["auto_approve_source"],
           "auto_approve_default": public["auto_approve_default"],
           "last_used_at": acct.get("last_used_at"),
           "last_checked_at": acct.get("last_checked_at"),
           "error": None}
    try:
        gw = connect(load_config(acct["id"]))
        try:
            row["identity"] = gw.call_json("identity")
            row["vm_id"] = gw.vm_id
            row["status"] = "signed_in"
            name = row["identity"].get("name") if isinstance(row["identity"], dict) else None
            row["identity_name"] = name or row["identity_name"]
            checked = account_store.mark_checked(
                CONFIG_DIR, acct["id"], status="signed_in",
                vm_id=gw.vm_id, identity_name=name)
        finally:
            gw.close()
    except AuthError as e:
        row["status"] = "signed_out"
        row["error"] = str(e)
        checked = account_store.mark_checked(CONFIG_DIR, acct["id"],
                                             status="signed_out")
    except Exception as e:
        # Transient failure: unknown, never a false signed_out.
        row["status"] = "signed_out" if _auth_refused(e) else "unknown"
        row["error"] = f"{type(e).__name__}: {e}"
        checked = account_store.mark_checked(CONFIG_DIR, acct["id"],
                                             status=row["status"])
    if checked:
        row["last_checked_at"] = checked.get("last_checked_at")
    return row


def cmd_accounts_check(args):
    accounts, _active = account_store.list_accounts(CONFIG_DIR)
    if getattr(args, "id", None):
        accounts = [account_store.get_account(CONFIG_DIR, args.id)[0]]
    if len(accounts) == 1:
        rows = [_check_account(accounts[0])]
    else:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(8, len(accounts))) as pool:
            rows = list(pool.map(_check_account, accounts))
    out(rows)
    for row in rows:
        warning = _expiry_warning(row)
        if warning:
            print(warning, file=sys.stderr)
    if any(r["status"] != "signed_in" for r in rows):
        sys.exit(1)


def _cookies_file_for(acct):
    cookies_file = account_store.account_paths(CONFIG_DIR, acct)["cookies_file"]
    if acct["id"] == "default" and COOKIES_FILE != os.path.join(CONFIG_DIR, "cookies.txt"):
        cookies_file = COOKIES_FILE
    return cookies_file


def _usage_row(acct, force_rediscover=False):
    """One accounts-usage row; quota-unknown keeps its plan fallback.

    Row contract: usage (mapped plan/quota, or the quota-unknown
    fallback with quota_known=false), error, error_code,
    error_status, error_stage, error_reason, diagnostics (cookie
    names only, 8-char action-id prefix, never values/full hash).
    """
    public = _account_row(acct, acct["id"])
    row = {"id": acct["id"], "label": acct["label"],
           "status": acct.get("status") or "unknown", "usage": None,
           "error": None, "error_code": None, "error_status": None,
           "error_stage": None, "error_reason": None,
           "diagnostics": None,
           "auto_approve": public["auto_approve"],
           "auto_approve_set": public["auto_approve_set"],
           "auto_approve_source": public["auto_approve_source"],
           "auto_approve_default": public["auto_approve_default"]}
    cookies_file = _cookies_file_for(acct)
    cookies = None
    try:
        try:
            cookies = load_cookies(cookies_file)
        except OSError as e:
            raise usage_store.cookies_error(
                f"no cookies at {cookies_file}; run "
                f"`muse-cli accounts login {acct['id']}`",
                code="missing_cookies",
                force_rediscover=force_rediscover) from e
        except AuthError as e:
            raise usage_store.cookies_error(
                str(e) or "saved login could not be read",
                code="cookies_unreadable",
                force_rediscover=force_rediscover) from e
        usage = usage_store.fetch_account_usage(
            acct["id"], cookies, CONFIG_DIR,
            force_rediscover=force_rediscover)
        if isinstance(usage, dict) and usage.get("quota_known") is False:
            fallback, diag = usage_store.pop_diagnostics(
                usage, cookies, force_rediscover)
            raise usage_store.quota_unknown_error(
                fallback, cookies=cookies,
                force_rediscover=force_rediscover, diagnostics=diag)
        row["usage"], row["diagnostics"] = usage_store.pop_diagnostics(
            usage, cookies, force_rediscover)
        row["status"] = "signed_in"
    except Exception as e:
        fields = usage_store.error_fields(
            e, cookies=cookies, force_rediscover=force_rediscover)
        row["usage"] = fields.pop("usage")
        row.update(fields)
        if isinstance(e, AuthError):
            row["status"] = "signed_out"
            if getattr(e, "code", None) not in (
                    "missing_cookies", "cookies_unreadable"):
                account_store.mark_checked(CONFIG_DIR, acct["id"],
                                           status="signed_out")
        elif row["usage"] is not None:
            # A payload arrived (plan known, quota unknown): the
            # login works, the quota state does not.
            row["status"] = "signed_in"
    return row


def cmd_accounts_usage(args):
    accounts, _active = account_store.list_accounts(CONFIG_DIR)
    if getattr(args, "id", None):
        accounts = [account_store.get_account(CONFIG_DIR, args.id)[0]]
    force = bool(getattr(args, "force_rediscover", False)
                 or getattr(args, "force", False))
    if len(accounts) == 1:
        rows = [_usage_row(accounts[0], force)]
    else:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(8, len(accounts))) as pool:
            rows = list(pool.map(
                lambda a: _usage_row(a, force), accounts))
    out(rows)
    if any(r["error"] for r in rows):
        sys.exit(1)


def cmd_accounts_use(args):
    acct = account_store.set_active(CONFIG_DIR, args.id)
    set_selected_account(acct["id"])
    out(_account_row(acct, acct["id"]))


def cmd_accounts_rename(args):
    acct = account_store.rename_account(CONFIG_DIR, args.id, args.label)
    out(_account_row(acct, account_store.list_accounts(CONFIG_DIR)[1]))


def cmd_accounts_auto_approve(args):
    # --all sets every account plus the global default (the explicit
    # "turn it on everywhere" command); --global sets only the default
    # unset/new accounts inherit; a per-account policy of "default"
    # clears that account back to inheriting it.
    if getattr(args, "all_accounts", False):
        policy = args.policy or args.id
        if args.policy and args.id:
            raise account_store.AccountError(
                "--all takes only a policy, no account id")
        if policy not in account_store.AUTO_APPROVE_POLICIES:
            raise account_store.AccountError(
                "--all policy must be one of "
                + ", ".join(account_store.AUTO_APPROVE_POLICIES))
        applied = account_store.set_auto_approve_all(CONFIG_DIR, policy)
        registry = account_store.load_registry(CONFIG_DIR)
        out({"auto_approve_default": policy,
             "applied_account_ids": applied,
             "accounts": [_account_row(a, registry["active_account"],
                                       policy)
                          for a in registry["accounts"]]})
        return
    if getattr(args, "global_default", False):
        # `--global all` lands the policy in the id slot (id is the
        # first positional); `--global` after it does the same.
        policy = args.policy or args.id
        if args.policy and args.id:
            raise account_store.AccountError(
                "--global takes only a policy, no account id")
        if policy not in account_store.AUTO_APPROVE_POLICIES:
            raise account_store.AccountError(
                "--global policy must be one of "
                + ", ".join(account_store.AUTO_APPROVE_POLICIES))
        default = account_store.set_auto_approve_default(
            CONFIG_DIR, policy)
        registry = account_store.load_registry(CONFIG_DIR)
        out({"auto_approve_default": default,
             "accounts": [_account_row(a, registry["active_account"],
                                       default)
                          for a in registry["accounts"]]})
        return
    if not args.id or not args.policy:
        raise account_store.AccountError(
            "usage: accounts auto-approve <id> off|safe|all|default, or "
            "accounts auto-approve --global off|safe|all, or "
            "accounts auto-approve --all off|safe|all")
    acct = account_store.set_auto_approve(CONFIG_DIR, args.id, args.policy)
    out(_account_row(acct, account_store.list_accounts(CONFIG_DIR)[1]))


def cmd_accounts_remove(args):
    acct = account_store.remove_account(CONFIG_DIR, args.id,
                                        purge=getattr(args, "purge", False))
    _accounts, active = account_store.list_accounts(CONFIG_DIR)
    out({"removed": acct["id"], "purged": bool(getattr(args, "purge", False)),
         "active_account": active})


def cmd_accounts_import_connector(args):
    rows = account_store.import_connector(
        CONFIG_DIR, getattr(args, "from_dir", None) or "~/.muse-bridge",
        overwrite=getattr(args, "overwrite", False))
    out(rows)


def _clean_imported_cookies(payload):
    """Connector-format cookies from stdin, filtered to a usable muse.ai jar.

    Accepts a bare array or {"cookies": [...]}. Only unexpired muse.ai
    cookies survive; values are never echoed in errors.
    """
    if isinstance(payload, dict):
        payload = payload.get("cookies")
    if not isinstance(payload, list):
        raise account_store.AccountError(
            "invalid cookies JSON on stdin: expected an array of "
            "{name, value, domain, path, secure, expires} objects, "
            "or an object with a \"cookies\" array")
    now = time.time()
    jar = {}
    for entry in payload:
        if not isinstance(entry, dict):
            continue
        name, value = entry.get("name"), entry.get("value")
        domain = str(entry.get("domain") or "").strip().lower()
        path = entry.get("path") or "/"
        expires = entry.get("expires") or 0
        if not isinstance(name, str) or not name \
                or not isinstance(value, str) or not value \
                or domain.lstrip(".") != "muse.ai" \
                or not isinstance(path, str) or not path.startswith("/") \
                or isinstance(expires, bool) \
                or not isinstance(expires, (int, float)):
            continue
        # A tab or newline would corrupt the Netscape jar line.
        if any(ch in name + value + domain + path for ch in "\t\r\n"):
            continue
        if expires and expires <= now:
            continue
        cookie = {"name": name, "value": value, "domain": domain,
                  "path": path, "secure": bool(entry.get("secure")),
                  "expires": int(expires)}
        jar[(name, domain, path)] = cookie
    jar = list(jar.values())
    if not any(c["name"] == "hatch_sess" for c in jar):
        raise account_store.AccountError(
            "no valid hatch_sess cookie for muse.ai in the imported JSON; "
            "nothing was imported")
    return jar


def cmd_accounts_import(args):
    """Import one account's cookies from stdin (connector sync format).

    The mirror image is deliberately missing: cookies are a login, so
    muse-cli never prints them back out.
    """
    label = str(getattr(args, "label", "") or "").strip()
    if not label:
        raise account_store.AccountError("account label is required (--label)")
    if sys.stdin.isatty():
        raise account_store.AccountError(
            "expected a cookies JSON array on stdin, e.g. "
            "`musebridge accounts export <id> | muse-cli accounts import --label work`")
    try:
        payload = json.loads(sys.stdin.read())
    except ValueError:
        raise account_store.AccountError(
            "invalid cookies JSON on stdin: expected an array of "
            "{name, value, domain, path, secure, expires} objects, "
            "or an object with a \"cookies\" array") from None
    # Validate everything before registering anything, so a bad payload
    # never leaves a junk account behind.
    jar = _clean_imported_cookies(payload)
    overwrite = bool(getattr(args, "overwrite", False))
    accounts, _active = account_store.list_accounts(CONFIG_DIR)
    acct = next((a for a in accounts
                 if a["id"] == account_store.slugify(label)), None)
    created = acct is None
    if acct is None:
        acct = account_store.add_account(CONFIG_DIR, label)
    cookies_file = account_store.account_paths(CONFIG_DIR, acct)["cookies_file"]
    if not created and not overwrite and os.path.isfile(cookies_file) \
            and os.path.getsize(cookies_file) > 0:
        raise account_store.AccountError(
            f"account '{acct['id']}' already has a login; "
            "pass --overwrite to replace its cookies")
    try:
        account_store.write_cookie_jar(cookies_file, jar)
        usage_store.clear_usage_cache(acct["id"])
        _drop_tokens(account_store.account_paths(CONFIG_DIR, acct)["tokens_file"])
        print(f"imported {len(jar)} muse.ai cookies for account '{acct['id']}'",
              file=sys.stderr)
        # Same duplicate guard as auth export: a login that already belongs
        # to another account is rolled back, not registered twice.
        _verify_exported_login(acct, cookies_file)
    except BaseException:
        if created:
            account_store.remove_account(CONFIG_DIR, acct["id"], purge=True)
        raise
    acct, _ = account_store.get_account(CONFIG_DIR, acct["id"])
    row = _account_row(acct, account_store.list_accounts(CONFIG_DIR)[1])
    row["imported"] = len(jar)
    out(row)


def cmd_accounts_refresh(args):
    acct, _ = account_store.get_account(CONFIG_DIR, args.id)
    # Keep stdout machine-readable: export's "saved ..." line is a notice.
    with contextlib.redirect_stdout(sys.stderr):
        cmd_auth_export(argparse.Namespace(
            browser="refresh", profile=None,
            account_target=acct["id"], verify=True))
    acct, _ = account_store.get_account(CONFIG_DIR, acct["id"])
    out(_account_row(acct, account_store.list_accounts(CONFIG_DIR)[1]))


def _session_identity(info):
    """(name, email) from an /api/session payload, wherever they hide."""
    if not isinstance(info, dict):
        return None, None
    name = email = None
    for node in (info, info.get("user"), info.get("identity"),
                 info.get("account")):
        if not isinstance(node, dict):
            continue
        name = name or node.get("name") or node.get("identity_name") \
            or node.get("display_name")
        email = email or node.get("email")
    return (name if isinstance(name, str) and name.strip() else None,
            email if isinstance(email, str) and email.strip() else None)


def _jar_header(jar):
    return "; ".join(f"{c['name']}={c['value']}"
                     for c in account_store.dedupe_jar(jar))


def _probe_gateway(jar, vm_id):
    """Prove a login actually reaches its VM gateway, not just session.

    /api/session succeeding is not enough: the failure users hit is a
    valid-looking cookie whose gateway upgrade is refused (HTTP 400,
    stale VM/token pairing or a VM not ready after handoff). Import
    must learn that here, before reporting success. Raises with the
    failing step named; cookie values never appear.
    """
    cookies = _jar_header(jar)
    try:
        access_token = fetch_access_token(cookies)
    except Exception as e:
        raise RuntimeError(f"auth/check probe failed: {e}") from None
    try:
        hatch_token = fetch_hatch_token(cookies, access_token, vm_id)
    except Exception as e:
        raise RuntimeError(f"hatch/token probe failed: {e}") from None
    try:
        gw = Gateway(cookies, vm_id=vm_id, access_token=access_token,
                     hatch_token=hatch_token)
    except GatewayError as e:
        if e.status in (400, 401, 403):
            raise RuntimeError(
                f"gateway probe refused (HTTP {e.status}): the login "
                "session is valid but its VM/token pairing was "
                "refused — the VM may not be ready yet, or this "
                "profile was signed in as a different account. "
                "Sign in again in that profile and retry the import; "
                "if it persists, retry in a few minutes.") from None
        raise RuntimeError(f"gateway probe failed: {e}") from None
    try:
        gw.close()
    except Exception:
        pass


def _login_source_meta(login):
    """Display metadata for one detected login, for summary rows.

    profile_name is the name the browser shows for the profile (the
    directory when it recorded none), so a summary — and later the
    account row — can tell the user exactly which profile to sign in
    again instead of a truncated "Chrome Profile …".
    """
    browser = login.get("browser")
    profile = login.get("profile")
    return {"browser": browser,
            "browser_label": login.get("browser_label")
            or browsers.browser_label(browser),
            "profile": profile,
            "profile_name": login.get("profile_name") or profile,
            "email": login.get("email")}


def _record_login_source(account_id, login):
    """Remember which browser profile an account came from.

    A profile_name that is just the directory adds nothing over
    login_profile and must not overwrite a real display name recorded
    earlier, so only a distinct name is stored.
    """
    meta = _login_source_meta(login)
    name = meta["profile_name"]
    account_store.update_account(
        CONFIG_DIR, account_id, login_browser=meta["browser"],
        login_profile=meta["profile"],
        login_profile_name=name if name and name != meta["profile"] else None,
        login_email=meta["email"])


def sync_chrome_accounts(dry_run=False):
    """Auto-import every browser profile's muse.ai login as an account.

    The user signs each account in once in its own Chrome profile; this
    detects those logins, probes each for its vm_id, dedupes profiles
    holding the same account (newest cookie wins), refreshes the cookies
    of accounts already registered for that vm, and registers the rest.
    Nothing is ever deleted, and cookie values never enter the summary.
    """
    found = browsers.read_all_logins()
    summary = {"imported": [], "updated": [],
               "skipped": [{**_login_source_meta(row), **row}
                           for row in found.get("skipped") or []]}
    if dry_run:
        summary["dry_run"] = True

    # Probe each detected login for the account it belongs to.
    probed = []
    for login in found.get("logins") or []:
        row = _login_source_meta(login)
        try:
            info = fetch_session_info(_jar_header(login["jar"]))
        except Exception as e:
            summary["skipped"].append(
                {**row, "reason": f"could not verify login: {e}"})
            continue
        vm_id = info.get("vm_id") if isinstance(info, dict) else None
        if not vm_id:
            summary["skipped"].append(
                {**row, "reason": "muse.ai did not return a vm_id"})
            continue
        name, email = _session_identity(info)
        probed.append({**login, "vm_id": vm_id, "identity_name": name,
                       "email": email})

    # Several profiles can hold the same account: keep the newest cookie.
    by_vm = {}
    for login in probed:
        current = by_vm.get(login["vm_id"])
        rank = login["expires"] or float("inf")
        if current is None or rank > (current["expires"] or float("inf")):
            if current is not None:
                summary["skipped"].append({
                    **_login_source_meta(current),
                    "reason": "same muse.ai account as "
                              f"{login['browser']} ({login['profile']}); "
                              "kept the newer login"})
            by_vm[login["vm_id"]] = login
        else:
            summary["skipped"].append({
                **_login_source_meta(login),
                "reason": "same muse.ai account as "
                          f"{current['browser']} ({current['profile']}); "
                          "kept the newer login"})

    # Map vm_id -> registered account, probing saved logins whose vm was
    # never recorded (the legacy default) so they refresh instead of
    # registering a duplicate.
    accounts, _active = account_store.list_accounts(CONFIG_DIR)
    known = {a["vm_id"]: a for a in accounts if a.get("vm_id")}
    for acct in accounts:
        if acct.get("vm_id"):
            continue
        cookies_file = account_store.account_paths(
            CONFIG_DIR, acct)["cookies_file"]
        if acct["id"] == "default" and COOKIES_FILE != os.path.join(
                CONFIG_DIR, "cookies.txt"):
            cookies_file = COOKIES_FILE
        if not os.path.isfile(cookies_file):
            continue
        vm_id = _probe_vm_id(cookies_file)
        if vm_id and vm_id not in known:
            known[vm_id] = acct
            if not dry_run:
                account_store.mark_checked(CONFIG_DIR, acct["id"],
                                           status="signed_in", vm_id=vm_id)

    # An account is also matched by its recorded source profile: when
    # the user signs in again in that profile (possibly as an account
    # whose VM changed after a handoff), that account slot gets the
    # fresh login instead of a duplicate new account being created
    # while the old row stays offline forever.
    by_source = {(a.get("login_browser"), a.get("login_profile")): a
                 for a in accounts
                 if a.get("login_browser") and a.get("login_profile")}

    def saved_sess(cookies_file):
        try:
            cookies = load_cookies(cookies_file)
        except Exception:
            return None
        for part in cookies.split(";"):
            name, _, value = part.strip().partition("=")
            if name == "hatch_sess" and value:
                return hashlib.sha256(value.encode()).hexdigest()
        return None

    for login in by_vm.values():
        base = {**_login_source_meta(login), "vm_id": login["vm_id"],
                "identity_name": login["identity_name"]}
        acct = known.get(login["vm_id"]) or by_source.get(
            (login["browser"], login["profile"]))
        vm_changed = bool(acct is not None and acct.get("vm_id")
                          and acct["vm_id"] != login["vm_id"])
        if acct is not None:
            paths = account_store.account_paths(CONFIG_DIR, acct)
            cookies_file = paths["cookies_file"]
            if acct["id"] == "default" and COOKIES_FILE != os.path.join(
                    CONFIG_DIR, "cookies.txt"):
                cookies_file = COOKIES_FILE
            if not dry_run:
                # Probe the gateway with the fresh jar before writing
                # anything: a login whose session verifies but whose
                # gateway refuses (HTTP 400) must not be reported as
                # imported/signed_in, and the previous jar stays put.
                # An unchanged cookie on a signed-in account needs no
                # re-probe on every rescan.
                fresh = next((c["value"] for c in
                              account_store.dedupe_jar(login["jar"])
                              if c["name"] == "hatch_sess"), None)
                unchanged = fresh and saved_sess(cookies_file) == \
                    hashlib.sha256(fresh.encode()).hexdigest() \
                    and acct.get("status") == "signed_in" \
                    and not vm_changed
                if not unchanged:
                    try:
                        _probe_gateway(login["jar"], login["vm_id"])
                    except Exception as e:
                        summary["skipped"].append(
                            {**base, "id": acct["id"],
                             "label": acct["label"],
                             "reason": f"import not applied: {e}"})
                        continue
                account_store.write_cookie_jar(cookies_file, login["jar"])
                usage_store.clear_usage_cache(acct["id"])
                _drop_tokens(paths["tokens_file"])
                _clear_vm_pin({"config_file": paths["config_file"]})
                account_store.mark_checked(
                    CONFIG_DIR, acct["id"], status="signed_in",
                    vm_id=login["vm_id"],
                    identity_name=login["identity_name"])
                # An account registered before source metadata existed
                # (matched here by vm) gains it now, so its row can name
                # the profile to sign in again.
                _record_login_source(acct["id"], login)
            summary["updated"].append(
                {**base, "id": acct["id"], "label": acct["label"],
                 "gateway_ok": True, "vm_changed": vm_changed})
            known[login["vm_id"]] = acct
            continue
        # A real profile display name ("Trading VN") beats the directory
        # ("Chrome Profile 3", which the account list truncates); the
        # directory form stays when the browser recorded no name.
        profile_name = base["profile_name"]
        label = login["identity_name"] or login["email"] or (
            profile_name if profile_name
            and profile_name != login["profile"]
            else f"{base['browser_label']} {login['profile']}")
        if dry_run:
            summary["imported"].append({**base, "id": None, "label": label})
            continue
        try:
            _probe_gateway(login["jar"], login["vm_id"])
        except Exception as e:
            summary["skipped"].append(
                {**base, "label": label,
                 "reason": f"import not applied: {e}"})
            continue
        acct = account_store.add_account(CONFIG_DIR, label)
        paths = account_store.account_paths(CONFIG_DIR, acct)
        account_store.write_cookie_jar(paths["cookies_file"], login["jar"])
        usage_store.clear_usage_cache(acct["id"])
        _drop_tokens(paths["tokens_file"])
        account_store.mark_checked(CONFIG_DIR, acct["id"],
                                   status="signed_in", vm_id=login["vm_id"],
                                   identity_name=login["identity_name"])
        _record_login_source(acct["id"], login)
        known[login["vm_id"]] = acct
        summary["imported"].append(
            {**base, "id": acct["id"], "label": acct["label"],
             "gateway_ok": True})
    return summary


def cmd_accounts_sync_chrome(args):
    out(sync_chrome_accounts(dry_run=bool(getattr(args, "dry_run", False))))


def _doctor_usage(acct):
    """Safe usage diagnostic for the selected account; never raises.

    Returns (usage, diagnostic) where diagnostic is {checked, ok,
    error, error_code, error_status, error_stage, error_reason,
    diagnostics}. Cookie values and the full action hash never
    appear. A quota-unknown plan fallback rides in `usage`.
    """
    cookies = None
    try:
        try:
            cookies = load_cookies(_cookies_file_for(acct))
        except OSError as e:
            raise usage_store.cookies_error(
                f"no cookies at {_cookies_file_for(acct)}",
                code="missing_cookies") from e
        except AuthError as e:
            raise usage_store.cookies_error(
                str(e) or "saved login could not be read",
                code="cookies_unreadable") from e
        usage = usage_store.fetch_account_usage(
            acct["id"], cookies, CONFIG_DIR)
        if isinstance(usage, dict) and usage.get("quota_known") is False:
            fallback, diag = usage_store.pop_diagnostics(usage, cookies)
            raise usage_store.quota_unknown_error(
                fallback, cookies=cookies, diagnostics=diag)
        usage, diag = usage_store.pop_diagnostics(usage, cookies)
        return usage, {"checked": True, "ok": True, "error": None,
                       "error_code": None, "error_status": None,
                       "error_stage": None, "error_reason": None,
                       "diagnostics": diag}
    except Exception as e:
        fields = usage_store.error_fields(e, cookies=cookies)
        usage = fields.pop("usage")
        return usage, {"checked": True, "ok": False, **fields}


def _doctor_account(acct, active_id, probe, dedicated, usage_probe=False):
    public = _account_row(acct, active_id)
    row = {**public, "identity": None, "error": None, "probed": probe,
           "usage": None, "usage_error": None,
           "usage_error_code": None, "usage_error_status": None,
           "usage_error_stage": None, "usage_error_reason": None,
           "usage_diagnostics": None,
           "usage_diagnostic": {"checked": False, "ok": None,
                                "reason": "no_probe" if not probe
                                else "not_selected"},
           "dedicated_browser": dedicated,
           "dedicated_profile": os.path.isdir(os.path.join(
               account_store.account_paths(CONFIG_DIR, acct)["account_dir"],
               "browser-profile"))}
    problems = []

    def problem(severity, code, message):
        problems.append({"account_id": acct["id"], "severity": severity,
                         "code": code, "message": message})

    if not public["has_cookies"]:
        problem("error", "missing_cookies",
                f"account '{acct['id']}' has no saved login; run "
                f"`muse-cli accounts login {acct['id']} --browser dedicated`")
        if usage_probe and probe:
            row["usage_diagnostic"] = {"checked": False, "ok": None,
                                       "reason": "missing_cookies"}
    warning = _expiry_warning(public)
    if warning:
        problem("warning", "cookie_expiring", warning.removeprefix("warning: "))
    if probe and public["has_cookies"]:
        checked = _check_account(acct)
        row.update({k: checked[k] for k in
                    ("status", "vm_id", "identity", "identity_name",
                     "last_checked_at", "error")})
        if checked["status"] == "signed_out":
            problem("error", "signed_out",
                    f"account '{acct['id']}' sign-in was refused; sign in "
                    f"again with `muse-cli accounts login {acct['id']} "
                    "--browser dedicated`")
        elif checked["status"] != "signed_in":
            problem("warning", "probe_failed",
                    f"account '{acct['id']}' could not be probed "
                    f"({checked['error']}); status is unknown, not signed out")
        # Usage diagnostic only for the selected account (doctor
        # already probes every account's gateway; a usage fetch can
        # scan chunks, so it must not spam all accounts), only with
        # probing on, and only once the gateway says signed_in —
        # quota is meaningless for a refused/offline login, and
        # --no-probe never fetches.
        if usage_probe:
            if checked["status"] != "signed_in":
                row["usage_diagnostic"] = {
                    "checked": False, "ok": None,
                    "reason": "gateway_not_signed_in"}
            else:
                usage, diagnostic = _doctor_usage(acct)
                row["usage"] = usage
                row["usage_diagnostic"] = diagnostic
                row["usage_error"] = diagnostic["error"]
                row["usage_error_code"] = diagnostic["error_code"]
                row["usage_error_status"] = diagnostic["error_status"]
                row["usage_error_stage"] = diagnostic["error_stage"]
                row["usage_error_reason"] = diagnostic["error_reason"]
                row["usage_diagnostics"] = diagnostic["diagnostics"]
                if diagnostic["error"]:
                    problem(
                        "warning", "usage_unavailable",
                        f"account '{acct['id']}' plan usage/quota "
                        f"could not be read "
                        f"(code={diagnostic['error_code']} "
                        f"stage={diagnostic['error_stage']} "
                        f"status={diagnostic['error_status']}): "
                        f"{diagnostic['error_reason']}; retry with "
                        f"`muse-cli accounts usage {acct['id']} "
                        "--force-rediscover` or Ctrl+U in the app")
    elif not probe and public["status"] == "signed_out":
        problem("error", "signed_out",
                f"account '{acct['id']}' is recorded signed out; sign in "
                f"again with `muse-cli accounts login {acct['id']} "
                "--browser dedicated`")
    row["problems"] = problems
    return row, problems


def cmd_doctor(args):
    from . import tui as tui_mod
    accounts, active = account_store.list_accounts(CONFIG_DIR)
    wanted = _str_arg(args, "doctor_account") or selected_account_id()
    if wanted:
        accounts = [account_store.get_account(CONFIG_DIR, wanted)[0]]
    probe = not getattr(args, "no_probe", False)
    dedicated = browsers.dedicated_browser_info()
    # The usage diagnostic runs for the selected account only: the
    # --account/selected one, or the sole account. With several
    # accounts and no selection it fetches for none of them.
    usage_target = accounts[0]["id"] if (wanted or len(accounts) == 1) else None
    if len(accounts) == 1:
        pairs = [_doctor_account(accounts[0], active, probe, dedicated,
                                 usage_probe=accounts[0]["id"] == usage_target)]
    else:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(8, len(accounts))) as pool:
            pairs = list(pool.map(
                lambda a: _doctor_account(
                    a, active, probe, dedicated,
                    usage_probe=a["id"] == usage_target),
                accounts))
    rows = [row for row, _ in pairs]
    problems = [p for _, ps in pairs for p in ps]
    bun_path = tui_mod.find_bun()
    version = tui_mod.bun_version(bun_path) if bun_path else None
    bun = {"available": bool(bun_path), "path": bun_path,
           "version": ".".join(map(str, version)) if version else None,
           "usable": bool(version and version >= tui_mod.MIN_BUN)}
    if not bun["usable"]:
        problems.append({
            "account_id": None, "severity": "warning", "code": "bun_missing",
            "message": "Bun 1.3.14+ not found; the full-screen app cannot "
                       "run (the plain chat still works)"})
    if not dedicated["available"]:
        problems.append({
            "account_id": None, "severity": "warning",
            "code": "dedicated_browser_unavailable",
            "message": f"dedicated sign-in window unavailable: "
                       f"{dedicated['error']}"})
    serious = [p for p in problems if p["severity"] == "error"]
    out({"ok": not serious, "accounts": rows, "bun": bun,
         "auto_approve_default": account_store.auto_approve_default(CONFIG_DIR),
         "dedicated_browser": dedicated, "problems": problems})
    if serious:
        sys.exit(1)


def cmd_status(args):
    if getattr(args, "all", False):
        accounts, _active = account_store.list_accounts(CONFIG_DIR)

        def one(acct):
            row = _check_account(acct)
            if row["status"] == "signed_in":
                try:
                    gw = connect(load_config(acct["id"]))
                    try:
                        row["sessions"] = len(gw.call_json("sessions.list").get("sessions", []))
                        row["unread"] = gw.call_json("chat.unread_count")
                    finally:
                        gw.close()
                except Exception as e:
                    row["error"] = f"{type(e).__name__}: {e}"
            return row

        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(8, len(accounts))) as pool:
            out(list(pool.map(one, accounts)))
        return
    cfg = load_config()
    gw = connect(cfg)
    try:
        sess = gw.call_json("sessions.list")
        unread = gw.call_json("chat.unread_count")
        ident = gw.call_json("identity")
        out({"account_id": cfg["account_id"], "account_label": cfg["account_label"],
             "vm_id": gw.vm_id, "sessions": len(sess.get("sessions", [])),
             "unread": unread, "identity": ident,
             "auto_approve": cfg.get("auto_approve") or "off",
             "auto_approve_set": cfg.get("auto_approve_set"),
             "auto_approve_source": cfg.get("auto_approve_source"),
             "auto_approve_default": cfg.get("auto_approve_default")})
    finally:
        gw.close()


def cmd_threads(args):
    gw = connect(load_config())
    try:
        d = gw.call_json("sessions.list")
        rows = [{
            "session_id": s.get("session_id"),
            "title": s.get("title"),
            "thread": s.get("is_thread"),
            "pinned": s.get("pinned"),
            "archived": s.get("archived"),
            "updated": time.strftime("%Y-%m-%d %H:%M", time.localtime(s.get("updated_at_ms", 0) / 1000)),
        } for s in d.get("sessions", [])]
        if args.archived is False:
            rows = [r for r in rows if not r["archived"]]
        out(rows)
    finally:
        gw.close()


def fmt_event(e):
    p = e.get("payload", {}) if isinstance(e.get("payload"), dict) else {}
    role = p.get("role") or e.get("event_name")
    text = p.get("display_text") or p.get("content") or ""
    return {"seq": e.get("seq"), "role": role,
            "message_id": p.get("message_id") or e.get("message_id"),
            "text": text}


def cmd_history(args):
    gw = connect(load_config())
    try:
        params = {"limit": args.limit}
        if args.thread:
            params["session_id"] = args.thread
        d = gw.call_json("chat.history", body=params)
        events = d.get("chat_events", [])
        if args.download:
            res = []
            for e in events:
                for r in event_resources(e):
                    if r["path"] not in [x["path"] for x in res]:
                        res.append(r)
            d["downloads"] = save_resources(gw, res, args.download)
            if not args.raw:
                rows = [fmt_event(e) for e in events if (e.get("payload", {}) or {}).get("display_text")
                        or (e.get("payload", {}) or {}).get("content")]
                out({"messages": rows, "downloads": d["downloads"]})
                return
        if args.raw:
            out(d)
            return
        out([fmt_event(e) for e in events if (e.get("payload", {}) or {}).get("display_text")
             or (e.get("payload", {}) or {}).get("content")])
    finally:
        gw.close()


# -- files the agent produced -------------------------------------------------
# Assistant messages carry media as payload.data.{videos,images,...}[]
# entries ({path: "sandbox://workspace/...", mime, byte_len, variants:
# {original: "https://<vm>.metaaivm.com/media/raw/..."}}), and as
# sandbox:// links in fallback_text.
_SANDBOX_RE = re.compile(r"sandbox://[^\s)\]\"'>]+")


def event_resources(ev):
    """List the downloadable files referenced by one history event."""
    p = ev.get("payload", {}) if isinstance(ev.get("payload"), dict) else {}
    found = {}

    def add(item, kind):
        if isinstance(item, str):
            item = {"path": item}
        if not isinstance(item, dict):
            return
        path = item.get("path") or (item.get("variants") or {}).get("original")
        if not path or not (path.startswith("sandbox://") or "/media/raw/" in path):
            return
        if item.get("missing"):
            return
        r = found.setdefault(path, {"path": path})
        r.setdefault("kind", kind)
        for k in ("mime", "byte_len", "label", "variants"):
            if item.get(k) is not None:
                r[k] = item[k]

    data = p.get("data") if isinstance(p.get("data"), dict) else {}
    for key, val in data.items():
        if isinstance(val, list):
            for item in val:
                add(item, key.rstrip("s"))
        elif isinstance(val, dict) and val.get("path"):
            add(val, key)
    for src in (ev.get("resources"), p.get("resources")):
        for item in src or []:
            add(item, "resource")
    for text in (p.get("fallback_text"), data.get("fallback_text"),
                 p.get("display_text"), p.get("content")):
        if isinstance(text, str):
            for m in _SANDBOX_RE.findall(text):
                add(m, "link")
    return list(found.values())


def _local_name(path, directory):
    name = os.path.basename(urllib.parse.unquote(path.split("?", 1)[0]).rstrip("/"))
    if name in ("", ".", ".."):
        name = "download"
    return os.path.join(directory, name)


def save_resources(gw, resources, directory, overwrite=False):
    """Download each resource into directory; return one result row each."""
    os.makedirs(directory, exist_ok=True)
    rows = []
    for r in resources:
        dest = _local_name(r["path"], directory)
        row = {"path": r["path"], "file": os.path.abspath(dest)}
        if os.path.exists(dest) and not overwrite:
            row.update(skipped="exists", bytes=os.path.getsize(dest))
            rows.append(row)
            continue
        try:
            data = gw.download_file(r)
        except (GatewayError, TimeoutError, ValueError) as e:
            row["error"] = str(e)
            rows.append(row)
            continue
        tmp = dest + ".part"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, dest)
        row["bytes"] = len(data)
        if r.get("byte_len") and r["byte_len"] != len(data):
            row["warning"] = f"expected {r['byte_len']} bytes"
        rows.append(row)
    return rows


def _history_events(gw, thread, limit):
    params = {"limit": limit}
    if thread:
        params["session_id"] = thread
    return gw.call_json("chat.history", body=params).get("chat_events", [])


def file_rows(events):
    rows = []
    for ev in events:
        p = ev.get("payload", {}) if isinstance(ev.get("payload"), dict) else {}
        for r in event_resources(ev):
            rows.append({"seq": ev.get("seq"),
                         "message_id": p.get("message_id") or ev.get("message_id"), **r})
    return rows


def cmd_files(args):
    gw = connect(load_config())
    try:
        out(file_rows(_history_events(gw, args.thread, args.limit)))
    finally:
        gw.close()


def cmd_download(args):
    gw = connect(load_config())
    try:
        ref = args.ref
        if ref.startswith("sandbox://") or "/media/raw/" in ref:
            resources = [{"path": ref}]
        else:
            # A message id or history seq: collect that message's files.
            resources = []
            for ev in _history_events(gw, args.thread, args.limit):
                p = ev.get("payload", {}) if isinstance(ev.get("payload"), dict) else {}
                ids = {str(ev.get("seq")), str(p.get("message_id") or ""),
                       str(ev.get("message_id") or ""), str(p.get("id") or "")}
                if ref in ids:
                    for r in event_resources(ev):
                        if r["path"] not in [x["path"] for x in resources]:
                            resources.append(r)
            if not resources:
                print(f"no files found for '{ref}' in the last {args.limit} messages"
                      + (f" of thread {args.thread}" if args.thread else " of the main chat")
                      + " (try --thread / --limit)", file=sys.stderr)
                sys.exit(1)
        rows = save_resources(gw, resources, args.output, overwrite=args.force)
        out(rows)
        if any("error" in r for r in rows):
            sys.exit(3)
    finally:
        gw.close()


def reply_relation(ev, payload):
    """Return the quoted message ID and whether the event references itself."""
    target = ev.get("reply_to_message_id") or payload.get("reply_to_message_id") or None
    mid = payload.get("message_id") or ev.get("message_id")
    # Proactive pushes point at themselves; a quote names another message.
    if target and target == mid:
        return None, True
    return target, False


def cmd_export(args):
    """Export one whole conversation (main chat or a side chat) to a file."""
    cfg = load_config(getattr(args, "export_account", None))
    gw = connect(cfg)
    try:
        sid = None if args.chat in (None, "main") else args.chat
        title = "main chat" if sid is None else None
        if sid:
            # Best effort: the export must not fail over a title.
            try:
                for s in gw.call_json("sessions.list").get("sessions", []):
                    if s.get("session_id") == sid:
                        title = s.get("title") or None
                        break
            except (GatewayError, TimeoutError):
                pass

        def fetch_page(limit, before_seq):
            body = {"limit": limit}
            if sid:
                body["session_id"] = sid
            if before_seq is not None:
                body["before_seq"] = before_seq
            events = gw.call_json("chat.history", body=body).get("chat_events", [])
            return sorted(events, key=lambda e: e.get("seq") or 0)

        try:
            result = chat_export.write_export(
                fetch_page, account_id=cfg.get("account_id"),
                account_label=cfg.get("account_label"), chat_title=title,
                session_id=sid, name=args.out, fmt=args.format,
                directory=args.dir, attachments=not args.no_attachments,
                download=gw.download_file)
        except (chat_export.ExportError, OSError) as e:
            print(f"export error: {e}", file=sys.stderr)
            sys.exit(2)
        out(result)
    finally:
        gw.close()


def is_reply(ev, baseline):
    """True for a genuine assistant reply (not a proactive push)."""
    if ev.get("event_name") != "message.assistant":
        return False
    if (ev.get("seq") or 0) <= baseline:
        return False
    p = ev.get("payload", {}) if isinstance(ev.get("payload"), dict) else {}
    _, self_reference = reply_relation(ev, p)
    if self_reference:
        return False
    if not (p.get("display_text") or p.get("content")):
        return False
    # A reply still being written has no status yet (and display_text_ready
    # is already true), so its text is cut short; wait for "completed".
    if not p.get("status"):
        return False
    return True


# How often a waiting send re-reads history. A history read is one small
# unary call; at 4 s a finished reply sat unshown for up to 4 s.
POLL = 1

# With --download, how long the thread must stay quiet after the reply before
# send collects files. Generated media arrives as separate events well after
# the text (an image took ~20 s), so a short fixed sleep missed it.
SETTLE = 15


def cmd_send(args):
    cfg = load_config()
    gw = connect(cfg)
    try:
        params = {"items": [{"type": "text", "text": args.text}],
                  "node_id": cfg["node_id"], "capabilities": {}}
        if args.thread:
            params["session_id"] = args.thread
        # chat.history without session_id reads the main chat; with it, the
        # thread. Either way the scope matches where the reply will land.
        scope = {"session_id": args.thread} if args.thread else {}
        h = gw.call_json("chat.history", body={"limit": 1, **scope})
        baseline = max((e.get("seq") or 0 for e in h.get("chat_events", [])), default=0)
        stream_sid = gw._open("chat.stream", body=params)
        if not args.wait:
            out({"sent": True, "stream": stream_sid,
                 "note": "fire-and-forget; check `muse-cli history` for the reply"})
            return

        # The reply is picked up by polling history, not by watching the
        # live stream: threaded replies never arrive as live events, live
        # chat events use delta.* shapes (not message.*), and only the
        # history shape carries the reply_to discriminator that tells
        # genuine replies apart from proactive pushes. Sequential unary
        # calls also mean a single frame consumer: no Noise races, ever.
        reply, deadline = None, time.time() + args.wait
        while time.time() < deadline and reply is None:
            try:
                h = gw.call_json("chat.history", body={"limit": 10, **scope})
            except (GatewayError, TimeoutError):
                time.sleep(POLL)
                continue
            evs = sorted(h.get("chat_events", []), key=lambda e: e.get("seq", 0))
            for ev in evs:
                if is_reply(ev, baseline):
                    reply = fmt_event(ev)
                    break
            if reply is None:
                time.sleep(POLL)
        result = {"sent": True, "stream": stream_sid}
        if reply and args.download:
            # Media often lands as separate presentation events after the
            # text reply; wait for the thread to go quiet, then save every
            # file newer than the baseline.
            last_seq, quiet_since, settled = reply["seq"] or 0, time.time(), False
            while time.time() < deadline:
                if time.time() - quiet_since >= SETTLE:
                    settled = True
                    break
                time.sleep(POLL)
                try:
                    h = gw.call_json("chat.history", body={"limit": 20, **scope})
                except (GatewayError, TimeoutError):
                    continue
                except AuthError:
                    break
                seq = max([e.get("seq") or 0 for e in h.get("chat_events", [])] or [0])
                if seq > last_seq:
                    last_seq, quiet_since = seq, time.time()
            if not settled:
                result["download_note"] = ("stopped waiting before the thread went quiet; "
                                           "files may be missing, check `muse-cli history --download`")
            try:
                h = gw.call_json("chat.history", body={"limit": 20, **scope})
                res = []
                for ev in h.get("chat_events", []):
                    if (ev.get("seq") or 0) > baseline:
                        for r in event_resources(ev):
                            if r["path"] not in [x["path"] for x in res]:
                                res.append(r)
                result["downloads"] = save_resources(gw, res, args.download)
            except (AuthError, GatewayError, TimeoutError) as e:
                result["download_error"] = str(e)
        if reply:
            result["reply"] = reply
        else:
            result["note"] = f"no assistant reply within {args.wait}s; check `muse-cli history`"
        out(result)
    finally:
        gw.close()


def _print_watch_row(line, show_all):
    try:
        ev = json.loads(line)
    except json.JSONDecodeError:
        return
    et = ev.get("event", ev.get("type"))
    if et in ("agent.status",) and not show_all:
        return
    p = ev.get("payload", {}) if isinstance(ev.get("payload"), dict) else {}
    row = {"event": et, "seq": ev.get("seq")}
    for k in ("display_text", "content", "text", "activity_text", "status"):
        if p.get(k):
            row[k] = str(p[k])[:300]
    print(json.dumps(row, ensure_ascii=False), flush=True)


def cmd_watch(args):
    gw = connect(load_config())
    try:
        # Subscribe the way the web client does: capabilities as a list, and
        # a thread's own session id when watching a side chat.
        body = {"capabilities": ["chat_cancel", "delta_stream"]}
        if args.thread:
            body["session_id"] = args.thread
        # Rows print as each event arrives, not after the stream ends.
        gw.subscribe_raw("chat.subscribe", body=body, max_records=args.n,
                         idle_timeout=args.timeout, overall_timeout=args.timeout,
                         on_record=lambda line: _print_watch_row(line, args.all))
    finally:
        gw.close()


def feed_units(d):
    for day in d.get("days", []):
        for ed in day.get("editions", []):
            for u in ed.get("units", []):
                yield day, ed, u


def feed_row(day, ed, u):
    return {"id": u.get("unit_id"), "title": u.get("title"),
            "date": day.get("local_date"), "edition": ed.get("kind")}


def cmd_feed(args):
    gw = connect(load_config())
    try:
        d = gw.call_json("feed.list", query={"limit": args.limit} if args.limit else None)
        if args.raw:
            out(d); return
        rows = [feed_row(day, ed, u) for day, ed, u in feed_units(d)]
        out(rows[:args.limit] if args.limit else rows)
    finally:
        gw.close()


def cmd_feed_status(_args):
    gw = connect(load_config())
    try:
        out(gw.call_json("feed.status"))
    finally:
        gw.close()


def cmd_feed_react(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("feed.unit.reaction", path_params={"unit_id": args.unit},
                         body={"reaction": args.reaction}))
    finally:
        gw.close()


def cmd_feed_prompt(_args):
    gw = connect(load_config())
    try:
        out(gw.call_json("feed.prompt.get"))
    finally:
        gw.close()


def goal_row(g):
    return {"id": g.get("id") or g.get("goal_id"), "title": g.get("title"),
            "status": g.get("status"), "subtitle": g.get("subtitle") or g.get("summary")}


def cmd_goals(_args):
    gw = connect(load_config())
    try:
        d = gw.call_json("goals.list")
        out([goal_row(g) for g in d.get("goals", [])])
    finally:
        gw.close()


def cmd_goal(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("goals.get", path_params={"id": args.id}))
    finally:
        gw.close()


def idea_cards(d):
    for s in d.get("sections", []):
        for c in s.get("cards", s.get("ideas", [])):
            yield s, c


def idea_row(s, c):
    return {"id": c.get("id") or c.get("ideaCardId"),
            "title": c.get("title"), "section": s.get("title")}


def cmd_ideas(_args):
    gw = connect(load_config())
    try:
        d = gw.call_json("api.idea-cards.list")
        out([idea_row(s, c) for s, c in idea_cards(d)])
    finally:
        gw.close()


def cmd_idea(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("api.idea-cards.detail", path_params={"ideaCardId": args.id}))
    finally:
        gw.close()


def cmd_idea_exec(args):
    gw = connect(load_config())
    try:
        body = {"ideaCardId": args.id, "mode": "full"}
        if args.thread:
            body["session_id"] = args.thread
        out(gw.call_json("api.idea-cards.execute", path_params={"ideaCardId": args.id}, body=body))
    finally:
        gw.close()


def _when(ts):
    """Local 'YYYY-MM-DD HH:MM' for a unix time in seconds or milliseconds."""
    if not isinstance(ts, (int, float)) or ts <= 0:
        return None
    if ts > 1e11:
        ts = ts / 1000
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


def task_row(s):
    return {"id": s.get("id"), "title": s.get("title"), "mode": s.get("mode"),
            "enabled": s.get("enabled"), "pausable": bool(s.get("pausable")),
            "schedule": s.get("schedule_key"),
            "next_run": _when(s.get("next_run_at_utc")), "timezone": s.get("timezone")}


def task_run_row(r):
    return {"run_id": r.get("run_id"), "job_id": r.get("job_id"), "status": r.get("status"),
            "trigger": r.get("trigger_reason"), "scheduled": _when(r.get("scheduled_for_utc")),
            "summary": r.get("result_summary"), "error": r.get("error_text")}


def cmd_tasks(args):
    gw = connect(load_config())
    try:
        d = gw.call_json("tasks.list")
        if args.raw:
            out(d); return
        out([task_row(s) for s in d.get("schedules", [])])
    finally:
        gw.close()


def cmd_task_runs(args):
    gw = connect(load_config())
    try:
        body = {"limit": args.limit}
        if args.job:
            body["job_id"] = args.job
        d = gw.call_json("tasks.runs", body=body)
        if args.raw:
            out(d); return
        out([task_run_row(r) for r in d.get("runs", [])])
    finally:
        gw.close()


def cmd_task_run(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("tasks.run", path_params={"job_id": args.id}, body={"job_id": args.id}))
    finally:
        gw.close()


def cmd_voices(args):
    gw = connect(load_config())
    try:
        query = {"source": "library", "limit": args.limit, "offset": args.offset}
        if args.search:
            query["query"] = args.search
        for key in ("gender", "accent", "tone"):
            if getattr(args, key):
                query[key] = [getattr(args, key)]
        d = gw.call_json("voice.catalog", query=query)
        if args.raw:
            out(d); return
        out({"total": d.get("total"), "offset": d.get("offset"), "current": d.get("current"),
             "voices": [{"id": v.get("id"), "name": v.get("name"),
                         "description": v.get("description"), "selected": v.get("is_selected")}
                        for v in d.get("voices", [])]})
    finally:
        gw.close()


def cmd_voice(_args):
    gw = connect(load_config())
    try:
        out(gw.call_json("voice.active_voice"))
    finally:
        gw.close()


def _email_message(m):
    who = m.get("header_from")
    if m.get("header_from_name") and who:
        who = f"{m['header_from_name']} <{who}>"
    return {"id": m.get("id"), "thread_id": m.get("thread_id"), "direction": m.get("direction"),
            "from": who, "to": m.get("header_to"), "cc": m.get("header_cc"),
            "subject": m.get("subject"), "date": _when(m.get("created_at")),
            "text": m.get("text_body") or m.get("extracted_text") or m.get("preview") or "",
            "authentication": (m.get("sender_authentication") or {}).get("verdict"),
            "attachments": [{"index": a.get("index", i), "filename": a.get("filename"),
                             "mime": a.get("mime_type"), "size": a.get("size")}
                            for i, a in enumerate(m.get("attachments") or [])
                            if isinstance(a, dict)]}


def email_thread_row(t):
    last = t.get("last_message") or {}
    return {"id": t.get("id"), "subject": t.get("subject"),
            "messages": t.get("message_count"), "participants": t.get("participants"),
            "last_from": last.get("header_from"), "last_date": _when(last.get("created_at")),
            "preview": last.get("preview")}


def cmd_email(args):
    gw = connect(load_config())
    try:
        mailbox = gw.call_json("email.mailbox.get")
        d = gw.call_json("email.threads.list", body={"cursor": args.cursor} if args.cursor else {})
        if args.raw:
            out({"mailbox": mailbox, "threads": d}); return
        rows = [email_thread_row(t) for t in d.get("data", [])]
        out({"mailbox": mailbox, "threads": rows,
             "next_cursor": ((d.get("paging") or {}).get("cursors") or {}).get("after")})
    finally:
        gw.close()


def cmd_email_thread(args):
    gw = connect(load_config())
    try:
        d = gw.call_json("email.threads.get", path_params={"thread_id": args.id})
        if args.raw:
            out(d); return
        out([_email_message(m) for m in d.get("messages", []) if isinstance(m, dict)])
    finally:
        gw.close()


def cmd_email_message(args):
    gw = connect(load_config())
    try:
        d = gw.call_json("email.messages.get", path_params={"message_id": args.id})
        out(d if args.raw else _email_message(d.get("message", d)))
    finally:
        gw.close()


def cmd_email_attachment(args):
    import base64
    gw = connect(load_config())
    try:
        d = gw.call_json("email.attachment.get",
                         path_params={"message_id": args.message, "index": args.index})
    finally:
        gw.close()
    if not d.get("content_base64"):
        raise GatewayError(-1, "attachment response carried no content")
    meta = d.get("metadata") or {}
    name = meta.get("filename") or d.get("filename") or f"attachment-{args.index}"
    dest = _local_name(name, args.output)
    if os.path.exists(dest) and not args.force:
        out({"file": os.path.abspath(dest), "skipped": "exists"}); return
    data = base64.b64decode(d["content_base64"])
    os.makedirs(args.output, exist_ok=True)
    with open(dest, "wb") as fh:
        fh.write(data)
    out({"file": os.path.abspath(dest), "bytes": len(data),
         "mime": meta.get("mime_type") or d.get("mime_type")})


def cmd_peers(args):
    gw = connect(load_config())
    try:
        st = gw.call_json("peers.status")
        if args.raw:
            out(st); return
        res = {"muse_id": (st.get("identity") or {}).get("muse_id"),
               "supported": st.get("supported"), "availability": st.get("availability"),
               "features": sorted(k for k, v in (st.get("features") or {}).items() if v)}
        if st.get("availability") == "disabled":
            res["note"] = "Trusted Network (peer connections) is turned off for this agent"
        else:
            try:
                res["peers"] = gw.call_json("peers.list", body={"limit": args.limit})
            except GatewayError as e:
                res["peers_error"] = str(e)
        out(res)
    finally:
        gw.close()


_FILENAME_RE = re.compile(r"filename\*?\s*=\s*(?:UTF-8'[^']*')?\"?([^\";]+)", re.I)


def _export_name(headers):
    m = _FILENAME_RE.search(headers.get("content-disposition", ""))
    name = os.path.basename(urllib.parse.unquote(m.group(1)).strip()) if m else ""
    name = re.sub(r'[<>:"|?*\x00-\x1f]', "_", name).strip(". ") or "Agent Data.zip"
    return name if name.lower().endswith(".zip") else name + ".zip"


def cmd_export_data(args):
    target = args.output
    to_dir = os.path.isdir(target) or target.endswith(("/", os.sep))
    if not to_dir and os.path.exists(target) and not args.force:
        print(f"{target} exists; pass -f to overwrite", file=sys.stderr)
        sys.exit(2)
    directory = target if to_dir else (os.path.dirname(target) or ".")
    os.makedirs(directory, exist_ok=True)
    part = os.path.join(directory, ".muse-cli-export.part")
    show = sys.stderr.isatty()
    last = [0.0]

    def progress(n):
        if show and time.time() - last[0] > 0.5:
            last[0] = time.time()
            print(f"\rdownloaded {n / 1e6:.1f} MB", end="", file=sys.stderr, flush=True)

    print("Preparing your data export; large agents can take a few minutes...", file=sys.stderr)
    gw = connect(load_config())
    try:
        with open(part, "wb") as fh:
            headers = gw.request_to(fh, "dyi.export", timeout=args.timeout, on_progress=progress)
    except BaseException:
        if os.path.exists(part):
            os.remove(part)
        raise
    finally:
        gw.close()
        if show:
            print(file=sys.stderr)
    size = os.path.getsize(part)
    ctype = headers.get("content-type", "").split(";", 1)[0].strip().lower()
    expected = headers.get("content-length")
    if ctype != "application/zip" or (expected and expected.isdigit() and int(expected) != size):
        os.remove(part)
        raise GatewayError(-1, f"data export was not a complete ZIP (content-type {ctype!r}, "
                               f"{size} of {expected or '?'} bytes)")
    dest = os.path.join(directory, _export_name(headers)) if to_dir else target
    if os.path.exists(dest) and not args.force:
        stem, ext = os.path.splitext(dest)
        dest = f"{stem} {time.strftime('%Y%m%d-%H%M%S')}{ext}"
    os.replace(part, dest)
    out({"file": os.path.abspath(dest), "bytes": size})

def cmd_unread(_args):
    gw = connect(load_config())
    try:
        out(gw.call_json("chat.unread_count"))
    finally:
        gw.close()


def cmd_seen(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("chat.mark_seen", path_params={"thread_id": args.thread}))
    finally:
        gw.close()


CHAT_TITLE_LIMIT = 120   # server rejects longer session titles (400)


def chat_title(title, limit=CHAT_TITLE_LIMIT):
    """A session title the server accepts: at most `limit` characters.

    Titles often come from a long first message. Cut at a word boundary
    when one is near, never inside a combining/ZWJ emoji sequence, and
    mark the cut with an ellipsis inside the limit.
    """
    title = " ".join(str(title or "").split())
    if len(title) <= limit:
        return title
    cut = title[:limit - 1]
    space = cut.rfind(" ")
    if space >= limit // 2:
        cut = cut[:space]
    # Do not end inside an emoji/combining sequence.
    while cut and (unicodedata.combining(cut[-1])
                   or cut[-1] in "\u200d\ufe0f"
                   or (len(title) > len(cut)
                       and (unicodedata.combining(title[len(cut)])
                            or title[len(cut)] in "\u200d\ufe0f"))):
        cut = cut[:-1]
    return cut.rstrip(" ,;:.-") + "\u2026"


def start_session(gw, title=None):
    res = gw.call_json("session.start",
                       body={"method": "/api/session/start",
                             "params": {"origin": "fresh", "lifecycle": "persistent"}})
    # The server ignores a title on start, so name the chat afterwards.
    sid = res.get("session_id") or res.get("id")
    title = chat_title(title) if title else None
    if title and sid:
        # The chat already exists, so a failed rename must not hide its id.
        try:
            gw.call_json("session.rename", body={"session_id": sid, "title": title})
            res["title"] = title
        except (GatewayError, TimeoutError) as e:
            res["title_error"] = str(e)
            print(f"could not set the chat title: {e}", file=sys.stderr)
    return res


def cmd_session_start(args):
    gw = connect(load_config())
    try:
        out(start_session(gw, args.title))
    finally:
        gw.close()


def session_op(gw, kind, session_id, title=None):
    if kind == "rename":
        body = {"session_id": session_id, "title": chat_title(title)}
    else:
        body = {"method": f"/api/session/{kind}", "session_id": session_id}
    return gw.call_json(f"session.{kind}", body=body)


def cmd_session_op(kind):
    def run(args):
        gw = connect(load_config())
        try:
            out(session_op(gw, kind, args.id, getattr(args, "title", None)))
        finally:
            gw.close()
    return run


def cmd_wake(_args):
    cfg = load_config()
    from .gateway import fetch_access_token, fetch_session_info, wake_vm
    cookies = load_cookies(cfg["cookies_file"])
    at = fetch_access_token(cookies)
    vm_id = cfg.get("vm_id") or fetch_session_info(cookies)["vm_id"]
    status, body = wake_vm(cookies, at, vm_id)
    out({"status": status, "body": body})


def _plain_text(s):
    return s.replace("\u2068", "").replace("\u2069", "").strip() if isinstance(s, str) else s


def search_hit_row(h):
    ev = h.get("chat_event") if isinstance(h.get("chat_event"), dict) else {}
    p = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
    sess = h.get("session") if isinstance(h.get("session"), dict) else {}
    return {
        "seq": ev.get("seq"),
        "message_id": p.get("message_id") or ev.get("message_id"),
        "role": p.get("role") or ev.get("role") or ev.get("event_name"),
        "session_id": ev.get("session_id") or sess.get("session_id"),
        "thread": ev.get("is_thread"),
        "at": _when(ev.get("occurred_at_ms") or ev.get("display_text_updated_at_ms")),
        "snippet": h.get("snippet"),
        "text": ev.get("display_text") or p.get("display_text") or p.get("content") or "",
    }


def cmd_search(args):
    gw = connect(load_config())
    try:
        query = {"query": args.query, "limit": args.limit}
        if args.thread:
            query["session_id"] = args.thread
        d = gw.call_json("chat.search", query=query)
        if args.raw:
            out(d); return
        out({"has_more": bool(d.get("has_more")),
             "hits": [search_hit_row(h) for h in d.get("hits", []) if isinstance(h, dict)]})
    finally:
        gw.close()


def cmd_delete_message(args):
    gw = connect(load_config())
    try:
        body = {"message_id": args.message_id}
        if args.thread:
            body["session_id"] = args.thread
        out(gw.call_json("chat.delete_message", body=body))
    finally:
        gw.close()


def cmd_delete_turn(args):
    gw = connect(load_config())
    try:
        body = {"message_id": args.message_id}
        if args.thread:
            body["session_id"] = args.thread
        out(gw.call_json("chat.delete_turn", body=body))
    finally:
        gw.close()


def activity_rows(d):
    rows = []
    for day in d.get("days", []):
        date = day.get("date")
        for a in day.get("activities", []):
            rows.append({
                "date": date,
                "timestamp": a.get("timestamp"),
                "type": a.get("type"),
                "title": _plain_text(a.get("title")),
                "status": a.get("status"),
                "message_id": a.get("message_id"),
                "subtitle": _plain_text(a.get("subtitle")),
                "task_label": a.get("task_label"),
            })
    return rows


def cmd_activity(args):
    gw = connect(load_config())
    try:
        d = gw.call_json("activity.list")
        if args.raw:
            out(d); return
        rows = activity_rows(d)
        out(rows[:args.limit] if args.limit else rows)
    finally:
        gw.close()


def cmd_goal_actions(args):
    gw = connect(load_config())
    try:
        query = {"limit": args.limit} if args.limit else None
        out(gw.call_json("activity.goal_actions", path_params={"goal_id": args.id}, query=query))
    finally:
        gw.close()


def cmd_task_pause(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("tasks.pause", path_params={"job_id": args.id}))
    finally:
        gw.close()


def cmd_task_resume(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("tasks.resume", path_params={"job_id": args.id}))
    finally:
        gw.close()


def cmd_task_delete(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("tasks.delete", path_params={"job_id": args.id}))
    finally:
        gw.close()


def connector_row(c):
    return {
        "id": c.get("id"),
        "name": c.get("name"),
        "state": c.get("state"),
        "needs_reauth": bool(c.get("needs_reauth")),
        "supports_multiple_accounts": bool(c.get("supports_multiple_accounts")),
        "is_custom": bool(c.get("is_custom")),
        "description": c.get("description"),
    }


def cmd_connectors(args):
    gw = connect(load_config())
    try:
        d = gw.call_json("connectors.list")
        if args.raw:
            out(d); return
        rows = [connector_row(c) for c in d.get("connectors", []) if isinstance(c, dict)]
        if args.connected:
            rows = [r for r in rows if r["state"] == "connected"]
        if args.search:
            q = args.search.lower()
            rows = [r for r in rows if q in (r["id"] or "").lower()
                    or q in (r["name"] or "").lower()
                    or q in (r["description"] or "").lower()]
        out(rows)
    finally:
        gw.close()


def cmd_connector(args):
    gw = connect(load_config())
    try:
        d = gw.call_json("connectors.get", path_params={"id": args.id})
        if args.raw:
            out(d); return
        res = connector_row(d)
        res["management_kind"] = d.get("management_kind")
        if d.get("supports_multiple_accounts"):
            try:
                acc = gw.call_json("connectors.accounts", path_params={"id": args.id})
                res["accounts"] = acc.get("accounts", acc) if isinstance(acc, dict) else acc
            except GatewayError as e:
                res["accounts_error"] = str(e)
        out(res)
    finally:
        gw.close()


def cmd_connector_webhooks(args):
    gw = connect(load_config())
    try:
        query = {"account_id": args.account} if args.account else None
        out(gw.call_json("connectors.webhooks", path_params={"id": args.id}, query=query))
    finally:
        gw.close()


def cmd_connector_reconnect(args):
    gw = connect(load_config())
    try:
        body = {"session_id": args.thread} if args.thread else {}
        if args.account:
            res = gw.call_json("connectors.accounts_reconnect",
                               path_params={"id": args.id, "account_id": args.account},
                               body=body)
        else:
            res = gw.call_json("connectors.reconnect", path_params={"id": args.id}, body=body)
        out(res)
    finally:
        gw.close()


_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


def _resolve_space_id(gw, space):
    if _UUID_RE.match(space):
        return space
    d = gw.call_json("spaces.list")
    for s in d.get("spaces", []):
        if isinstance(s, dict) and space in (s.get("slug"), s.get("space_id")):
            if s.get("space_id"):
                return s["space_id"]
    raise GatewayError(404, f"space not found: {space}")


def space_row(s):
    return {
        "slug": s.get("slug"),
        "space_id": s.get("space_id"),
        "name": s.get("name"),
        "runtime": s.get("runtime"),
        "status": s.get("construction_status"),
        "shared": bool(s.get("is_shared")),
        "published": s.get("is_current_build_published"),
        "updated": _when(s.get("updated_at_ms")),
    }


def cmd_spaces(args):
    gw = connect(load_config())
    try:
        d = gw.call_json("spaces.list")
        if args.raw:
            out(d); return
        out([space_row(s) for s in d.get("spaces", []) if isinstance(s, dict)])
    finally:
        gw.close()


def cmd_space_rename(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("spaces.rename", body={"slug": args.slug, "name": args.name}))
    finally:
        gw.close()


def cmd_space_side_chat(args):
    gw = connect(load_config())
    try:
        space_id = _resolve_space_id(gw, args.space)
        if args.set is not None or args.clear:
            side_chat_id = None if args.clear else args.set
            # Server rejects space_id inside the PUT body; send only side_chat_id.
            out(gw.call_json("spaces.side_chat.set", path_params={"space_id": space_id},
                             body={"side_chat_id": side_chat_id}))
            return
        out(gw.call_json("spaces.side_chat.get", path_params={"space_id": space_id}))
    finally:
        gw.close()


def cmd_space_share(args):
    gw = connect(load_config())
    try:
        if args.settings:
            method = "spaces.share.settings"
        elif args.review:
            method = "spaces.share.review"
        else:
            method = "spaces.share.status"
        out(gw.call_json(method, path_params={"slug": args.slug}))
    finally:
        gw.close()


def _write_atomic(dest, data):
    parent = os.path.dirname(os.path.abspath(dest)) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".muse-cli-", suffix=".part", dir=parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, dest)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def cmd_space_export(args):
    target = args.output
    to_dir = os.path.isdir(target) or target.endswith(("/", os.sep))
    if to_dir:
        dest = _local_name(f"{args.slug}.html", target)
    else:
        dest = target
    if os.path.exists(dest) and not args.force:
        print(f"{dest} exists; pass -f to overwrite", file=sys.stderr)
        sys.exit(2)
    gw = connect(load_config())
    try:
        data = gw.request("spaces.export_html", path_params={"slug": args.slug})
    finally:
        gw.close()
    _write_atomic(dest, data)
    out({"slug": args.slug, "file": os.path.abspath(dest), "bytes": len(data)})


def cmd_space_template(args):
    body = {}
    if getattr(args, "body", None):
        try:
            body = json.loads(args.body)
        except json.JSONDecodeError as e:
            print(f"invalid --body JSON: {e}", file=sys.stderr)
            sys.exit(2)
        if not isinstance(body, dict):
            print("invalid --body JSON: expected an object", file=sys.stderr)
            sys.exit(2)
    gw = connect(load_config())
    try:
        if args.op == "publish":
            if args.confirmation_token:
                body["confirmation_token"] = args.confirmation_token
            out(gw.call_json("spaces.share.template.publish",
                             path_params={"slug": args.slug}, body=body))
        elif args.op == "withdraw":
            out(gw.call_json("spaces.share.template.withdraw", path_params={"slug": args.slug}))
        elif args.op == "tables":
            # Uses the route's own requestTimeoutMs (110 s) when --timeout is omitted.
            out(gw.call_json("spaces.share.template.tables",
                             path_params={"slug": args.slug}, body={}, timeout=args.timeout))
        elif args.op == "card":
            out(gw.call_json("spaces.templates.card", body={"link": args.link}))
    finally:
        gw.close()


def cmd_peers_suggestions(args):
    gw = connect(load_config())
    try:
        if args.search:
            body = {"query": args.search, "purpose": args.purpose or "add_connection"}
            out(gw.call_json("peers.suggestions.search", body=body))
        else:
            query = {"purpose": args.purpose} if args.purpose else None
            out(gw.call_json("peers.suggestions", query=query))
    finally:
        gw.close()


def cmd_peers_inbox(_args):
    gw = connect(load_config())
    try:
        out(gw.call_json("peers.inbox.list"))
    finally:
        gw.close()


def cmd_peers_accept(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("peers.inbox.acceptById", path_params={"delivery_id": args.delivery_id}))
    finally:
        gw.close()


def cmd_peers_connect(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("peers.connections.connect",
                         path_params={"connection_id": args.connection_id}))
    finally:
        gw.close()


def cmd_peers_confirm(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("peers.requests.confirm",
                         path_params={"relationship_generation_id": args.id}))
    finally:
        gw.close()


def cmd_peers_invite_link(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("peers.invites.link", path_params={"invite_id": args.invite_id}))
    finally:
        gw.close()


def node_row(n):
    caps = n.get("capabilities") if isinstance(n.get("capabilities"), dict) else {}
    return {
        "node_id": n.get("node_id"),
        "name": n.get("display_name"),
        "platform": n.get("platform"),
        "model": n.get("model_id") or n.get("device_family"),
        "state": n.get("connection_state"),
        "online": bool(n.get("online")),
        "last_seen": n.get("last_seen_at"),
        "can_rename": bool(caps.get("can_rename")),
        "can_disconnect": bool(caps.get("can_disconnect")),
    }


def cmd_nodes(args):
    gw = connect(load_config())
    try:
        d = gw.call_json("node.list", body={})
        if args.raw:
            out(d); return
        out([node_row(n) for n in d.get("nodes", []) if isinstance(n, dict)])
    finally:
        gw.close()


def cmd_node_rename(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("node.rename", body={"node_id": args.id, "name": args.name}))
    finally:
        gw.close()


def cmd_travelers(_args):
    gw = connect(load_config())
    try:
        out(gw.call_json("travelers.list"))
    finally:
        gw.close()


def cmd_avatar(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("avatar.videos" if args.videos else "avatar.assets"))
    finally:
        gw.close()

def cmd_raw(args):
    from .gateway import ROUTES
    if args.method not in ROUTES:
        print(f"unknown method '{args.method}' (see routes.json for the {len(ROUTES)} known methods)",
              file=sys.stderr)
        sys.exit(2)
    try:
        body = json.loads(args.body) if args.body else None
    except json.JSONDecodeError as e:
        print(f"invalid --body JSON: {e}", file=sys.stderr)
        sys.exit(2)
    pp = {}
    for kv in (args.param or []):
        if "=" not in kv:
            print(f"bad --param '{kv}': expected k=v", file=sys.stderr)
            sys.exit(2)
        k, v = kv.split("=", 1)
        pp[k] = v
    qp = {}
    for kv in (getattr(args, "query", None) or []):
        if "=" not in kv:
            print(f"bad --query '{kv}': expected k=v", file=sys.stderr)
            sys.exit(2)
        k, v = kv.split("=", 1)
        if k in qp:
            qp[k] = qp[k] + [v] if isinstance(qp[k], list) else [qp[k], v]
        else:
            qp[k] = v
    gw = connect(load_config())
    try:
        try:
            data = gw.request(args.method, path_params=pp or None, body=body,
                              query=qp or None, timeout=args.timeout)
        except ValueError as e:
            print(f"bad arguments: {e} (pass --param k=v)", file=sys.stderr)
            sys.exit(2)
        output = getattr(args, "output", None)
        if output:
            _write_atomic(output, data)
            out({"file": os.path.abspath(output), "bytes": len(data)})
            return
        try:
            out(json.loads(data) if data else {})
        except json.JSONDecodeError:
            print(data.decode("utf-8", "replace"))
    finally:
        gw.close()


def _chat(args):
    from .chat import cmd_chat
    cmd_chat(args)


def validate_selected_account(demo=False):
    """Fail fast on a typo'd --account / MUSE_CLI_ACCOUNT before launching.

    The bridge supervisor would otherwise silently focus the registry's
    active account, so the app would open on a different Muse than asked.
    """
    wanted = selected_account_id()
    if not wanted:
        return
    if demo:
        from .demo import DEMO_ACCOUNTS
        known = [a["id"] for a in DEMO_ACCOUNTS]
        if wanted not in known:
            raise account_store.AccountError(
                f"unknown demo account '{wanted}' (known: {', '.join(known)})")
        return
    account_store.get_account(CONFIG_DIR, wanted)  # raises AccountError


def cmd_tui(args):
    from . import tui
    demo = getattr(args, "demo", False) or os.environ.get("MUSE_CLI_DEMO") == "1"
    validate_selected_account(demo=demo)
    code = tui.launch(args, demo=demo, bun=getattr(args, "bun", None),
                      ask=getattr(args, "ask", True))
    if code:
        sys.exit(code)


def cmd_mcp(args):
    from . import mcp
    demo = getattr(args, "demo", False) or os.environ.get("MUSE_CLI_DEMO") == "1"
    validate_selected_account(demo=demo)
    mcp.main(demo=demo)


# -- orchestrator: one account directs the others through a local board --
#
# The board (muse_cli.orchestrator.Board, persisted under CONFIG_DIR) is
# the source of truth: every task is pinned to one worker account and one
# side-chat session, and snapshots carry open tasks only, so a finished
# task is never nudged or re-reported. orchestrator.py imports the bridge,
# which imports this module, so it is only ever imported lazily here.

_ORCH_GOAL_STATUSES = ("pursuing", "paused", "achieved", "unmet",
                       "budget_limited")
_ORCH_CLOSED_TASK_STATUSES = ("done", "failed")


def _orch_fail(message):
    print(f"orchestrate error: {message}", file=sys.stderr)
    sys.exit(2)


def _orch_board():
    """(board, BoardError) for the board under CONFIG_DIR."""
    try:
        from .orchestrator import Board, BoardError
    except ImportError as e:
        _orch_fail(f"orchestrator module unavailable: {e}")
    return Board(CONFIG_DIR), BoardError


def _orch(fn):
    """Run fn(board); a BoardError is a clean exit 2, not a traceback."""
    board, board_error = _orch_board()
    try:
        return fn(board)
    except board_error as e:
        _orch_fail(str(e) or type(e).__name__)


def _orch_account_id(wanted, what="account"):
    """Canonical account id for an id or label; clear error if unknown."""
    if not isinstance(wanted, str) or not wanted.strip():
        _orch_fail(f"{what} is required (see `muse accounts list`)")
    wanted = wanted.strip()
    accounts, _active = account_store.list_accounts(CONFIG_DIR)
    for acct in accounts:
        if acct["id"] == wanted:
            return acct["id"]
    matches = [a for a in accounts
               if (a.get("label") or "").lower() == wanted.lower()]
    if len(matches) == 1:
        return matches[0]["id"]
    known = ", ".join(a["id"] for a in accounts)
    if len(matches) > 1:
        _orch_fail(f"{what} '{wanted}' is ambiguous; use an id: "
                   + ", ".join(a["id"] for a in matches))
    _orch_fail(f"unknown {what} '{wanted}' (known: {known}); "
               "add it with `muse accounts add <label>` or import it "
               "with `muse accounts sync-chrome`")


def _orch_text(value, what):
    if not isinstance(value, str) or not value.strip():
        _orch_fail(f"{what} must be a non-empty string")
    return value.strip()


def _orch_supervisor():
    """The real bridge Supervisor, with its log events on stderr."""
    from .bridge import Supervisor

    def emit(name, data):
        if name in ("log", "accounts_updated", "auto_approved",
                    "orchestrator", "orchestrate"):
            print(f"orchestrate: {name}: {data}", file=sys.stderr,
                  flush=True)

    return Supervisor(emit)


def _orch_new_chat(account_id, title):
    """Start a side chat on a worker account; returns its session_id."""
    supervisor = _orch_supervisor()
    try:
        result = supervisor.dispatch(
            "new_chat", {"account_id": account_id, "title": title})
    finally:
        close = getattr(supervisor, "close", None)
        if close is not None:
            close()
    chat = result.get("chat") if isinstance(result, dict) else None
    session_id = (chat or {}).get("session_id") \
        or (result.get("session_id") if isinstance(result, dict) else None)
    if not session_id:
        _orch_fail(f"new_chat on account '{account_id}' returned no "
                   "session_id; the task was not added")
    return session_id


def cmd_orchestrate_goal_add(args):
    title = _orch_text(args.title, "--title")
    objective = _orch_text(args.objective, "--objective")
    criteria = getattr(args, "criteria", None) or ""
    orchestrator = None
    if getattr(args, "orch_orchestrator", None):
        orchestrator = _orch_account_id(args.orch_orchestrator,
                                        "orchestrator account")
    budget = {}
    for flag, key in (("max_nudges", "max_nudges"),
                      ("max_rounds", "max_rounds"),
                      ("max_minutes", "max_minutes"),
                      ("quota", "quota_percent")):
        value = getattr(args, flag, None)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int) \
                or value <= 0:
            _orch_fail(f"--{flag.replace('_', '-')} must be a positive "
                       "integer")
        if key == "quota_percent" and value > 100:
            _orch_fail("--quota must be a percent from 1 to 100")
        budget[key] = value

    def add(board):
        goal = board.add_goal(title, objective, done_criteria=criteria,
                              orchestrator_account=orchestrator,
                              budget=budget or None)
        if orchestrator:
            board.set_orchestrator(orchestrator)
        return goal

    out(_orch(add))


def cmd_orchestrate_goal_list(args):
    status = getattr(args, "status", None)
    if status is not None and status not in _ORCH_GOAL_STATUSES:
        _orch_fail("--status must be one of: "
                   + ", ".join(_ORCH_GOAL_STATUSES))

    def listing(board):
        rows = []
        for goal in board.list_goals(status=status):
            tasks = board.list_tasks(goal_id=goal["id"])
            open_count = sum(1 for t in tasks
                             if t.get("status")
                             not in _ORCH_CLOSED_TASK_STATUSES)
            done_count = sum(1 for t in tasks
                             if t.get("status") == "done")
            failed_count = sum(1 for t in tasks
                               if t.get("status") == "failed")
            rows.append({**goal, "open_tasks": open_count,
                         "done_tasks": done_count,
                         "tasks": {"open": open_count, "done": done_count,
                                   "failed": failed_count,
                                   "total": len(tasks)}})
        return {"goals": rows}

    out(_orch(listing))


def cmd_orchestrate_goal_show(args):
    def show(board):
        goal = board.get_goal(args.id)
        return {"goal": goal,
                "tasks": board.list_tasks(goal_id=goal["id"])}

    out(_orch(show))


def _cmd_orchestrate_goal_status(args, status):
    def change(board):
        goal = board.set_goal_status(args.id, status)
        return goal or board.get_goal(args.id)

    out(_orch(change))


def cmd_orchestrate_goal_pause(args):
    _cmd_orchestrate_goal_status(args, "paused")


def cmd_orchestrate_goal_resume(args):
    _cmd_orchestrate_goal_status(args, "pursuing")


def cmd_orchestrate_task_add(args):
    goal_id = _orch_text(args.goal, "--goal")
    title = _orch_text(args.title, "--title")
    account_id = _orch_account_id(args.orch_account, "worker account")
    session_id = getattr(args, "session", None)
    new_chat = bool(getattr(args, "new_chat", False))
    if session_id and new_chat:
        _orch_fail("use either --session SID or --new-chat, not both")
    if session_id is not None:
        session_id = _orch_text(session_id, "--session")
    if not session_id and not new_chat:
        # Never fall back to the main chat: that is how a task ends up
        # pinned to the wrong conversation and nudged forever.
        _orch_fail("a task must be pinned to one side chat: pass "
                   "--session SID (from `muse --account "
                   f"{account_id} threads`) or --new-chat to start one "
                   "on the worker. Tasks are never attached to the "
                   "main chat by default.")

    def add(board):
        board.get_goal(goal_id)  # fail before creating an orphan chat
        sid = session_id or _orch_new_chat(account_id, title)
        return board.add_task(goal_id, account_id, sid, title)

    out(_orch(add))


def cmd_orchestrate_task_list(args):
    goal_id = getattr(args, "goal", None)
    open_only = bool(getattr(args, "open", False))
    out(_orch(lambda board: {
        "tasks": board.list_tasks(goal_id=goal_id, open_only=open_only)}))


def cmd_orchestrate_task_close(args):
    evidence = getattr(args, "evidence", None)
    if not isinstance(evidence, str) or not evidence.strip():
        _orch_fail("closing a task requires --evidence: quote the "
                   "proof it is done (a result, a link, a test run), "
                   "not just a claim")
    status = "failed" if getattr(args, "failed", False) else "done"

    def close(board):
        task = board.close_task(args.id, evidence.strip(), status=status)
        return task or board.get_task(args.id)

    out(_orch(close))


def cmd_orchestrate_status(_args):
    """Board summary only; never connects to an account."""

    def status(board):
        public = board.public()
        counts = {name: 0 for name in _ORCH_GOAL_STATUSES}
        for goal in board.list_goals():
            if goal.get("status") in counts:
                counts[goal["status"]] += 1
            elif goal.get("status"):
                counts[goal["status"]] = 1
        inbox = board.list_inbox(unresolved_only=True)
        return {
            "paused": bool(public.get("paused")),
            "orchestrator_account": public.get("orchestrator_account"),
            "orchestrator_session_id":
                public.get("orchestrator_session_id"),
            "goals": counts,
            "goal_counts": counts,
            "open_tasks": len(board.list_tasks(open_only=True)),
            "inbox": inbox,
            "inbox_unresolved": len(inbox),
        }

    out(_orch(status))


def _cmd_orchestrate_set_paused(paused):
    def change(board):
        board.set_paused(paused)
        return {"paused": paused}

    out(_orch(change))


def cmd_orchestrate_pause(_args):
    _cmd_orchestrate_set_paused(True)


def cmd_orchestrate_resume(_args):
    _cmd_orchestrate_set_paused(False)


def cmd_orchestrate_run(args):
    interval = getattr(args, "interval", 60)
    idle_minutes = getattr(args, "idle_minutes", 30)
    if isinstance(interval, bool) or not isinstance(interval, (int, float)) \
            or interval <= 0:
        _orch_fail("--interval must be a positive number of seconds")
    if isinstance(idle_minutes, bool) \
            or not isinstance(idle_minutes, (int, float)) \
            or idle_minutes <= 0:
        _orch_fail("--idle-minutes must be a positive number")
    try:
        from .orchestrator import Board, BoardError, Watchdog
    except ImportError as e:
        _orch_fail(f"orchestrator module unavailable: {e}")
    print("orchestrate: this machine must stay on and awake for "
          "coordination to run; closing the lid or quitting this "
          "process pauses the watchdog (the board itself is saved).",
          file=sys.stderr, flush=True)
    if getattr(args, "dry_run", False):
        print("orchestrate: dry run — decisions are reported, "
              "nothing is sent.", file=sys.stderr, flush=True)
    supervisor = _orch_supervisor()
    try:
        try:
            watchdog = Watchdog(supervisor, Board(CONFIG_DIR),
                                dry_run=bool(getattr(args, "dry_run",
                                                     False)),
                                idle_seconds=int(idle_minutes * 60))
            if getattr(args, "once", False):
                out(watchdog.tick())
            else:
                watchdog.run(interval=interval)
        except BoardError as e:
            _orch_fail(str(e) or type(e).__name__)
    finally:
        # KeyboardInterrupt propagates to main(), which exits 130.
        close = getattr(supervisor, "close", None)
        if close is not None:
            close()


def build_parser():
    ap = argparse.ArgumentParser(prog=os.path.basename(sys.argv[0]) or "muse", description="CLI for your personal muse.ai agent")
    ap.add_argument("--version", action="version",
                    version=f"muse {__version__}\n"
                            f"{build_stamp()['package_path']}")
    ap.add_argument("--account", dest="muse_account", default=None, metavar="ID",
                    help="muse.ai account to use (see `accounts list`); "
                         "default: $MUSE_CLI_ACCOUNT or the active account. "
                         "The full-screen app still monitors every account")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("auth", help="auth helpers"); a = p.add_subparsers(dest="op", required=True)
    export_help = (
        "Copy your muse.ai login out of your browser into\n"
        "~/.config/muse-cli/cookies.txt (mode 600).\n"
        "\n"
        "Easiest on every system: log in at https://muse.ai/ in Firefox, then run\n"
        "this command. Nothing else needs installing, and Firefox can stay open.\n"
        "\n"
        "On macOS it also reads Chrome, Brave, Arc, Edge or Chromium directly\n"
        "(tried before Firefox). macOS asks once to let `security` use the\n"
        "browser's Safe Storage key; click Allow. No Node.js or debugging port\n"
        "is needed, and the browser can be closed.\n"
        "Unreadable profiles are skipped if another has a usable login.\n"
        "Subdomain-only cookies are not exported.\n"
        "Empty or expired login cookies never replace a saved login.\n"
        "\n"
        "Without a Firefox login (and on macOS no Chromium one), or with\n"
        "--browser agent-browser, it reads Google Chrome through\n"
        "agent-browser. Chrome shares those cookies only after remote debugging is on.\n"
        "In the Chrome window you already use for muse.ai:\n"
        "\n"
        "  1. Open chrome://inspect/#remote-debugging\n"
        "  2. Turn on remote debugging\n"
        '     ("Allow remote debugging for this browser instance")\n'
        "  3. Open https://muse.ai/ and log in. Leave that tab open.\n"
        "  4. Run this command. If Chrome asks to allow the connection,\n"
        "     click Allow, then run it again if it failed before the click.\n"
        "\n"
        "That route requires agent-browser: npm i -g agent-browser\n"
        "(install Node.js LTS from https://nodejs.org first if npm is missing).\n"
        "\n"
        "Stay in that same Chrome. Starting another Chrome with\n"
        "--remote-debugging-port uses a different profile and has no muse.ai login."
    )
    p = a.add_parser(
        "export",
        help="copy the muse.ai login out of your browser",
        description=export_help,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--browser", default="auto",
                   choices=["auto", "dedicated", "default", "firefox", *browsers.BROWSERS,
                            "agent-browser"],
                   help="where to read the login (default: auto = Chromium browsers "
                        "on macOS, then Firefox, then agent-browser; dedicated = open "
                        "a browser window on this account's own profile and wait "
                        "for you to sign in there; default = open muse.ai in your "
                        "default browser and wait for the login to appear/change)")
    p.add_argument("--profile", default=None,
                   help="browser profile folder to read (see `auth profiles`); "
                        "use this to export a second account")
    p.add_argument("--account", dest="account_target", default=None, metavar="ID",
                   help="account to save the login into (default: active account)")
    p.set_defaults(fn=cmd_auth_export)
    a.add_parser("profiles", help="list browser profiles holding a muse.ai login"
                 ).set_defaults(fn=cmd_auth_profiles)

    p = sub.add_parser("accounts", help="manage several muse.ai accounts")
    a = p.add_subparsers(dest="op", required=True)
    a.add_parser("list", help="list accounts and their sign-in status").set_defaults(fn=cmd_accounts_list)
    p = a.add_parser("add", help="add an account and save its browser login")
    p.add_argument("label", help="name for the account, e.g. work")
    p.add_argument("--browser", default="auto",
                   choices=["auto", "dedicated", "default", "firefox", *browsers.BROWSERS,
                            "agent-browser"])
    p.add_argument("--profile", default=None, help="browser profile folder (see `auth profiles`)")
    p.add_argument("--no-login", action="store_true", help="only register the account")
    p.set_defaults(fn=cmd_accounts_add)
    p = a.add_parser("login", help="save a fresh browser login for an account")
    p.add_argument("id"); p.add_argument("--browser", default="auto",
                   choices=["auto", "dedicated", "default", "firefox", *browsers.BROWSERS,
                            "agent-browser"])
    p.add_argument("--profile", default=None, help="browser profile folder (see `auth profiles`)")
    p.set_defaults(fn=cmd_accounts_login)
    p = a.add_parser("check", help="probe sign-in status (all accounts, or one)")
    p.add_argument("id", nargs="?", default=None)
    p.set_defaults(fn=cmd_accounts_check)
    p = a.add_parser("refresh",
                     help="re-read the login from the account's dedicated "
                          "browser profile (no window opens)")
    p.add_argument("id"); p.set_defaults(fn=cmd_accounts_refresh)
    p = a.add_parser("usage", help="plan usage/quota (all accounts, or one); "
                                   "rows carry error_code/error_stage/"
                                   "error_status/diagnostics on failure")
    p.add_argument("id", nargs="?", default=None)
    p.add_argument("--force-rediscover", "--force", dest="force_rediscover",
                   action="store_true",
                   help="bypass the usage cache and cached action hash; "
                        "rediscover the usage action id before fetching")
    p.set_defaults(fn=cmd_accounts_usage)
    p = a.add_parser("use", help="make an account the default")
    p.add_argument("id"); p.set_defaults(fn=cmd_accounts_use)
    p = a.add_parser("rename", help="rename an account")
    p.add_argument("id"); p.add_argument("label"); p.set_defaults(fn=cmd_accounts_rename)
    p = a.add_parser("auto-approve",
                     help="opt-in approval automation: off, safe (read-only "
                          "cards), all (everything except money/delete/send/"
                          "credentials/destructive), or default (inherit the "
                          "global default); --global sets that default for "
                          "unset and newly imported accounts")
    p.add_argument("id", nargs="?", default=None,
                   help="account id (omit with --global)")
    p.add_argument("policy", nargs="?", default=None,
                   choices=[*account_store.AUTO_APPROVE_POLICIES, "default"])
    p.add_argument("--global", dest="global_default", action="store_true",
                   help="set the global default policy instead of one "
                        "account's (accounts with their own policy, "
                        "including an explicit off, are untouched)")
    p.add_argument("--all", "--all-accounts", dest="all_accounts",
                   action="store_true",
                   help="set every account's policy and the global "
                        "default at once (explicit opt-in for all "
                        "current and future accounts)")
    p.set_defaults(fn=cmd_accounts_auto_approve)
    p = a.add_parser("remove", help="remove an account from the registry")
    p.add_argument("id")
    p.add_argument("--purge", action="store_true", help="also delete its saved login files")
    p.set_defaults(fn=cmd_accounts_remove)
    p = a.add_parser("import", help="import one account's cookies JSON from stdin",
                     description="Read a muse-ai-connector cookies JSON array "
                                 "(or {\"cookies\": [...]}) from stdin and save it as "
                                 "an account. Only unexpired muse.ai cookies are "
                                 "kept and a valid hatch_sess is required. Cookie "
                                 "values are never printed.")
    p.add_argument("--label", required=True, help="name for the account, e.g. work")
    p.add_argument("--overwrite", action="store_true",
                   help="replace the cookies of the existing account with this label")
    p.set_defaults(fn=cmd_accounts_import)
    p = a.add_parser("sync-chrome",
                     help="auto-import every Chrome profile's muse.ai "
                          "login as an account (the main way to add "
                          "accounts: sign in once per Chrome profile)")
    p.add_argument("--dry-run", action="store_true",
                   help="report what would be imported/updated, write nothing")
    p.set_defaults(fn=cmd_accounts_sync_chrome)
    p = a.add_parser("import-connector", help="import accounts from muse-ai-connector")
    p.add_argument("--from", dest="from_dir", default="~/.muse-bridge")
    p.add_argument("--overwrite", action="store_true",
                   help="replace cookies of accounts that already have a login")
    p.set_defaults(fn=cmd_accounts_import_connector)

    sub.add_parser("chat", help="plain line-by-line chat (the default with no command "
                   "when the full-screen app can't run)").set_defaults(fn=_chat)
    p = sub.add_parser("tui", help="full-screen app (OpenTUI); `chat` is the plain version",
                       description="Full-screen app built on OpenTUI. Needs Bun 1.3.14 or later "
                                   "(offers to install it). Bare `muse-cli` opens it on a terminal "
                                   "when Bun is there; set MUSE_CLI_UI=plain to keep the plain chat. "
                                   "If it cannot connect, press R to retry or L to read your browser login.")
    p.add_argument("--demo", action="store_true",
                   help="made-up data for screenshots; never touches muse.ai")
    p.set_defaults(fn=cmd_tui)
    p = sub.add_parser(
        "mcp", help="MCP server over stdio: let another coding agent "
                    "manage every account (see docs/MCP.md)",
        description="Model Context Protocol server on stdin/stdout. "
                    "Point Claude Code, Codex, Cursor or another MCP "
                    "client at `muse-cli mcp`; it can then list accounts "
                    "and chats, send messages as you, wait for replies, "
                    "decide approvals and read usage across all accounts. "
                    "Stdout is protocol only; logs go to stderr.")
    p.add_argument("--demo", action="store_true",
                   help="serve the made-up demo accounts; never touches "
                        "muse.ai")
    p.set_defaults(fn=cmd_mcp)
    p = sub.add_parser(
        "orchestrate",
        help="one account orchestrates the others toward a goal "
             "(local board + watchdog; see docs/ORCHESTRATOR.md)",
        description=(
            "Coordinate several muse.ai accounts toward one goal. One "
            "account is the orchestrator (it decides); the others are "
            "workers. A local board under ~/.config/muse-cli is the "
            "source of truth: each task is pinned to one worker account "
            "and one side-chat session, and snapshots carry open tasks "
            "only, so finished work is never nudged or re-reported.\n"
            "\n"
            "`orchestrate run` is the watchdog: it watches the pinned "
            "sessions, asks the orchestrator for decisions, and carries "
            "them out within the goal's budget and the never-list "
            "(money/delete/send/credential approvals always reach a "
            "human). This machine must stay on and awake while it runs; "
            "the board itself is saved, so stopping and resuming is "
            "safe. `orchestrate pause` is the global kill switch.\n"
            "\n"
            "Every subcommand prints JSON. Board-only commands (goal/"
            "task/status/pause/resume) never connect to an account; "
            "only `task add --new-chat` and `run` do."),
        epilog=(
            "examples:\n"
            "  muse orchestrate goal add --title \"Ship the report\" \\\n"
            "      --objective \"Research, draft and verify the Q3 report\" \\\n"
            "      --criteria \"Final doc linked, numbers checked\" \\\n"
            "      --orchestrator personal --max-nudges 40 --quota 80\n"
            "  muse orchestrate task add --goal <goal-id> --account work \\\n"
            "      --title \"Draft section 1\" --new-chat\n"
            "  muse orchestrate task add --goal <goal-id> --account research \\\n"
            "      --title \"Verify the numbers\" --session <session-id>\n"
            "  muse orchestrate status\n"
            "  muse orchestrate run --dry-run --once   # one tick, send nothing\n"
            "  muse orchestrate run                    # watchdog loop (Ctrl-C stops)\n"
            "  muse orchestrate task close <task-id> \\\n"
            "      --evidence \"Doc linked in chat, seq 42; tests pass\"\n"
            "  muse orchestrate pause                  # kill switch; resume undoes it"),
        formatter_class=argparse.RawDescriptionHelpFormatter)
    o = p.add_subparsers(dest="orch_op", required=True)
    p = o.add_parser("goal", help="orchestrator goals on the board")
    g = p.add_subparsers(dest="orch_goal_op", required=True)
    p = g.add_parser("add", help="add a goal the workers pursue",
                     description="Add a goal to the board. --orchestrator "
                                 "names the deciding account (validated "
                                 "against the registry) and makes it the "
                                 "board's orchestrator. Budget flags cap "
                                 "how far the watchdog may go before it "
                                 "stops and asks a human.")
    p.add_argument("--title", required=True, help="short goal title")
    p.add_argument("--objective", required=True,
                   help="what done looks like, in full")
    p.add_argument("--criteria", default="",
                   help="done criteria the orchestrator checks evidence "
                        "against")
    p.add_argument("--orchestrator", dest="orch_orchestrator", default=None,
                   metavar="ACCOUNT",
                   help="orchestrator account id or label "
                        "(see `muse accounts list`)")
    p.add_argument("--max-nudges", type=int, default=None, metavar="N",
                   help="budget: most worker nudges for this goal")
    p.add_argument("--max-rounds", type=int, default=None, metavar="N",
                   help="budget: most orchestrator decision rounds")
    p.add_argument("--max-minutes", type=int, default=None, metavar="N",
                   help="budget: most wall-clock minutes pursuing it")
    p.add_argument("--quota", type=int, default=None, metavar="PERCENT",
                   help="budget: stop at this percent of the "
                        "orchestrator account's plan quota (1-100)")
    p.set_defaults(fn=cmd_orchestrate_goal_add)
    p = g.add_parser("list", help="list goals with open/done task counts")
    p.add_argument("--status", default=None,
                   choices=list(_ORCH_GOAL_STATUSES),
                   help="only goals in this status")
    p.set_defaults(fn=cmd_orchestrate_goal_list)
    p = g.add_parser("show", help="show one goal and all its tasks")
    p.add_argument("id", help="goal id from `orchestrate goal list`")
    p.set_defaults(fn=cmd_orchestrate_goal_show)
    p = g.add_parser("pause", help="pause one goal (others keep running)")
    p.add_argument("id", help="goal id from `orchestrate goal list`")
    p.set_defaults(fn=cmd_orchestrate_goal_pause)
    p = g.add_parser("resume", help="resume a paused goal")
    p.add_argument("id", help="goal id from `orchestrate goal list`")
    p.set_defaults(fn=cmd_orchestrate_goal_resume)
    p = o.add_parser("task", help="worker tasks pinned to account+session")
    t = p.add_subparsers(dest="orch_task_op", required=True)
    p = t.add_parser(
        "add", help="pin a task to a worker account and one side chat",
        description="Add a task for one worker account. It must be "
                    "pinned to a single side chat: --session SID for an "
                    "existing one, or --new-chat to start one on the "
                    "worker. There is no main-chat default — that is "
                    "how tasks used to land in the wrong conversation.")
    p.add_argument("--goal", required=True, metavar="ID",
                   help="goal id from `orchestrate goal list`")
    p.add_argument("--account", dest="orch_account", required=True,
                   metavar="ID",
                   help="worker account id (or label; see "
                        "`muse accounts list`)")
    p.add_argument("--title", required=True, help="short task title")
    session_group = p.add_mutually_exclusive_group()
    session_group.add_argument("--session", default=None, metavar="SID",
                   help="existing side-chat session_id on the worker "
                        "(see `muse --account <id> threads`)")
    session_group.add_argument("--new-chat", action="store_true",
                   help="start a new side chat on the worker and pin "
                        "the task to it (connects to that account)")
    p.set_defaults(fn=cmd_orchestrate_task_add)
    p = t.add_parser("list", help="list tasks (all, one goal, open only)")
    p.add_argument("--goal", default=None, metavar="ID",
                   help="only tasks of this goal")
    p.add_argument("--open", action="store_true",
                   help="only open tasks (not done/failed)")
    p.set_defaults(fn=cmd_orchestrate_task_list)
    p = t.add_parser(
        "close", help="close a task; --evidence is required",
        description="Close a task as done (or --failed). Evidence is "
                    "mandatory: quote the proof — a result, a link, a "
                    "test run — so the orchestrator never has to take "
                    "a bare claim of done.")
    p.add_argument("id", help="task id from `orchestrate task list`")
    p.add_argument("--evidence", required=True, metavar="E",
                   help="proof the task is done (or why it failed)")
    p.add_argument("--failed", action="store_true",
                   help="close as failed instead of done")
    p.set_defaults(fn=cmd_orchestrate_task_close)
    o.add_parser("status",
                 help="board summary (paused, orchestrator, goal "
                      "counts, open tasks, unresolved inbox); "
                      "connects to no account"
                 ).set_defaults(fn=cmd_orchestrate_status)
    o.add_parser("pause",
                 help="global kill switch: watchdog sends nothing "
                      "until `orchestrate resume`"
                 ).set_defaults(fn=cmd_orchestrate_pause)
    o.add_parser("resume",
                 help="clear the kill switch"
                 ).set_defaults(fn=cmd_orchestrate_resume)
    p = o.add_parser(
        "run", help="run the watchdog loop (this machine must stay on)",
        description="Run the watchdog: watch every pinned worker "
                    "session, ask the orchestrator account for "
                    "decisions when something changes or goes idle, "
                    "and carry them out within budget and policy. "
                    "This machine must stay on and awake — closing "
                    "the lid pauses coordination; the board is saved, "
                    "so rerunning resumes where it left off. Ctrl-C "
                    "stops cleanly (exit 130). Logs go to stderr.")
    p.add_argument("--dry-run", action="store_true",
                   help="report decisions without sending anything")
    p.add_argument("--once", action="store_true",
                   help="run one tick, print its report as JSON, exit")
    p.add_argument("--interval", type=int, default=60, metavar="SECONDS",
                   help="seconds between ticks (default 60)")
    p.add_argument("--idle-minutes", type=int, default=30, metavar="N",
                   help="nudge a worker idle this long (default 30)")
    p.set_defaults(fn=cmd_orchestrate_run)
    p = sub.add_parser("doctor",
                       help="diagnose accounts, logins, dedicated browser and Bun; "
                            "the selected account also gets a usage/quota diagnostic")
    p.add_argument("--account", dest="doctor_account", default=None, metavar="ID",
                   help="only diagnose this account (default: every account; "
                        "usage diagnostic runs for the selected/sole account)")
    p.add_argument("--no-probe", action="store_true",
                   help="do not contact muse.ai; report registry state only "
                        "(no usage fetch either)")
    p.set_defaults(fn=cmd_doctor)
    p = sub.add_parser("status", help="VM, session count, unread, identity")
    p.add_argument("--all", action="store_true", help="status of every account, in parallel")
    p.set_defaults(fn=cmd_status)
    p = sub.add_parser("threads", help="list chats and side chats")
    p.add_argument("--all", dest="archived", action="store_true", help="include archived")
    p.set_defaults(fn=cmd_threads)
    p = sub.add_parser("history", help="read chat messages")
    p.add_argument("--thread", default=None); p.add_argument("--limit", type=int, default=10)
    p.add_argument("--raw", action="store_true")
    p.add_argument("--download", metavar="DIR", default=None,
                   help="also save files (images/videos) from these messages into DIR")
    p.set_defaults(fn=cmd_history)
    p = sub.add_parser("send", help="send the agent a message")
    p.add_argument("text"); p.add_argument("--thread", default=None)
    p.add_argument("--wait", type=int, default=90, help="seconds to wait for reply (0 = don't)")
    p.add_argument("--download", metavar="DIR", default=None,
                   help="save files the reply produced into DIR (needs --wait); waits until the "
                        "chat is quiet for 15 s, at most --wait")
    p.set_defaults(fn=cmd_send)
    p = sub.add_parser("files", help="list files (images/videos) in recent messages")
    p.add_argument("--thread", default=None); p.add_argument("--limit", type=int, default=20)
    p.set_defaults(fn=cmd_files)
    p = sub.add_parser("download", help="download a file the agent produced")
    p.add_argument("ref", help="sandbox:// path, media URL, message id, or history seq")
    p.add_argument("-o", "--output", default=".", help="directory to save into (default .)")
    p.add_argument("--thread", default=None, help="side chat to search for a message id/seq")
    p.add_argument("--limit", type=int, default=50, help="messages to search for a message id/seq")
    p.add_argument("-f", "--force", action="store_true", help="overwrite existing files")
    p.set_defaults(fn=cmd_download)
    p = sub.add_parser(
        "export", help="export a whole conversation to a Markdown/JSON/HTML file",
        description="Export the full history of one chat (main chat by default, "
                    "or a side chat with --chat) to a local file, attachments "
                    "included in a sibling folder. Credential-shaped text is "
                    "redacted. Prints the result as JSON: "
                    "{path, dir, format, messages, attachments, bytes}.")
    p.add_argument("--account", dest="export_account", default=None, metavar="ID",
                   help="account to export from (same as the global --account "
                        "before the command; see `accounts list`)")
    p.add_argument("--chat", default=None, metavar="ID|main",
                   help="side chat session id from `threads`, or main "
                        "(default: the main chat)")
    p.add_argument("--out", default=None, metavar="NAME",
                   help="file name (sanitized; the extension is added from "
                        "--format, or the format is inferred from a "
                        ".md/.json/.html suffix). Default: "
                        "muse-export-YYYYMMDD-HHMM-<chat title>. "
                        "Existing files are never overwritten (-2, -3, ...)")
    p.add_argument("--format", default=None, choices=["md", "json", "html"],
                   help="export format (default: md, or inferred from --out)")
    p.add_argument("--dir", default=None, metavar="DIR",
                   help="directory to write into (created if needed; default: "
                        "$MUSE_CLI_EXPORT_DIR, else ~/Downloads if it exists, "
                        "else the current directory)")
    p.add_argument("--no-attachments", action="store_true",
                   help="do not download attachments; only reference them")
    p.set_defaults(fn=cmd_export)
    p = sub.add_parser("watch", help="tail live agent events")
    p.add_argument("--timeout", type=int, default=60); p.add_argument("--n", type=int, default=50)
    p.add_argument("--all", action="store_true"); p.add_argument("--thread", default=None)
    p.set_defaults(fn=cmd_watch)
    p = sub.add_parser("feed", help="list feed units")
    p.add_argument("--limit", type=int, default=None); p.add_argument("--raw", action="store_true")
    p.set_defaults(fn=cmd_feed)
    sub.add_parser("feed-status", help="feed refresh status").set_defaults(fn=cmd_feed_status)
    p = sub.add_parser("feed-react", help="react to a feed unit")
    p.add_argument("unit"); p.add_argument("reaction", nargs="?", default="love",
                   choices=["like", "love", "dislike"], help="default: love")
    p.set_defaults(fn=cmd_feed_react)
    sub.add_parser("feed-prompt", help="show feed prompt").set_defaults(fn=cmd_feed_prompt)
    sub.add_parser("goals", help="list goals").set_defaults(fn=cmd_goals)
    p = sub.add_parser("goal", help="show one goal"); p.add_argument("id"); p.set_defaults(fn=cmd_goal)
    sub.add_parser("ideas", help="list idea cards").set_defaults(fn=cmd_ideas)
    p = sub.add_parser("idea", help="show one idea"); p.add_argument("id"); p.set_defaults(fn=cmd_idea)
    p = sub.add_parser("idea-exec", help="execute an idea (agent acts on it)")
    p.add_argument("id")
    p.add_argument("--thread", default=None,
                   help="side chat to run it in (the server may ignore this and use the main chat)")
    p.set_defaults(fn=cmd_idea_exec)
    p = sub.add_parser("tasks", help="list scheduled tasks (reminders, recurring jobs)")
    p.add_argument("--raw", action="store_true"); p.set_defaults(fn=cmd_tasks)
    p = sub.add_parser("task-runs", help="recent runs of scheduled tasks")
    p.add_argument("--job", default=None, help="only runs of this task id")
    p.add_argument("--limit", type=int, default=10); p.add_argument("--raw", action="store_true")
    p.set_defaults(fn=cmd_task_runs)
    p = sub.add_parser("task-run", help="run a scheduled task now (agent does the work)")
    p.add_argument("id", help="task id from `tasks`"); p.set_defaults(fn=cmd_task_run)
    p = sub.add_parser("voices", help="browse the voice catalog")
    p.add_argument("--search", default=None, help="free-text search (name, accent, tone)")
    p.add_argument("--gender", default=None, choices=["F", "M", "N"])
    p.add_argument("--accent", default=None, help="e.g. American, British, Indian")
    p.add_argument("--tone", default=None, help="e.g. Warm, Friendly, Calm")
    p.add_argument("--limit", type=int, default=50); p.add_argument("--offset", type=int, default=0)
    p.add_argument("--raw", action="store_true"); p.set_defaults(fn=cmd_voices)
    sub.add_parser("voice", help="show the agent's current voice").set_defaults(fn=cmd_voice)
    p = sub.add_parser("email", help="the agent's Muse Mail inbox: mailbox and threads")
    p.add_argument("--cursor", default=None, help="next_cursor from a previous page")
    p.add_argument("--raw", action="store_true"); p.set_defaults(fn=cmd_email)
    p = sub.add_parser("email-thread", help="read one Muse Mail thread")
    p.add_argument("id"); p.add_argument("--raw", action="store_true")
    p.set_defaults(fn=cmd_email_thread)
    p = sub.add_parser("email-message", help="read one Muse Mail message")
    p.add_argument("id"); p.add_argument("--raw", action="store_true")
    p.set_defaults(fn=cmd_email_message)
    p = sub.add_parser("email-attachment", help="save a Muse Mail attachment")
    p.add_argument("message", help="message id"); p.add_argument("index", type=int,
                   help="attachment index from email-thread / email-message")
    p.add_argument("-o", "--output", default=".", help="directory to save into (default .)")
    p.add_argument("-f", "--force", action="store_true", help="overwrite an existing file")
    p.set_defaults(fn=cmd_email_attachment)
    p = sub.add_parser("peers", help="Trusted Network status and connected Muse agents")
    p.add_argument("--limit", type=int, default=50); p.add_argument("--raw", action="store_true")
    p.set_defaults(fn=cmd_peers)
    p = sub.add_parser("export-data", help="download all your agent's data as a ZIP")
    p.add_argument("-o", "--output", default=".",
                   help="directory (file name comes from the server) or .zip path (default .)")
    p.add_argument("-f", "--force", action="store_true", help="overwrite an existing file")
    p.add_argument("--timeout", type=int, default=None,
                   help="seconds to wait (default: the web app's limit, 65 minutes)")
    p.set_defaults(fn=cmd_export_data)
    sub.add_parser("unread", help="unread counts").set_defaults(fn=cmd_unread)
    p = sub.add_parser("seen", help="mark a thread seen"); p.add_argument("thread")
    p.set_defaults(fn=cmd_seen)
    p = sub.add_parser("session-start", help="start a new side chat")
    p.add_argument("--title", default=None); p.set_defaults(fn=cmd_session_start)
    for kind, help_text in [("rename", "rename a session"), ("pin", "pin a session"),
                            ("unpin", "unpin a session"), ("archive", "archive a session"),
                            ("unarchive", "unarchive a session"), ("delete", "delete a session")]:
        p = sub.add_parser(f"session-{kind}", help=help_text)
        p.add_argument("id")
        if kind == "rename":
            p.add_argument("title")
        p.set_defaults(fn=cmd_session_op(kind))
    sub.add_parser("wake", help="request a VM wake").set_defaults(fn=cmd_wake)
    p = sub.add_parser("update", help="upgrade this install and its agent skill to the latest release")
    p.add_argument("--skill", action="store_true",
                   help="only install or refresh the agent skill (no package upgrade)")
    p.set_defaults(fn=cmd_update)
    p = sub.add_parser("search", help="search messages across chats")
    p.add_argument("query", help="search query")
    p.add_argument("--thread", default=None, help="limit search to one side chat")
    p.add_argument("--limit", type=int, default=20); p.add_argument("--raw", action="store_true")
    p.set_defaults(fn=cmd_search)
    p = sub.add_parser("delete-message", help="delete one message from a chat")
    p.add_argument("message_id", help="message id from `history`")
    p.add_argument("--thread", default=None, help="side chat id (omit for main chat)")
    p.set_defaults(fn=cmd_delete_message)
    p = sub.add_parser("delete-turn", help="delete a conversation turn by message id")
    p.add_argument("message_id", help="message id from `history`")
    p.add_argument("--thread", default=None, help="side chat id (omit for main chat)")
    p.set_defaults(fn=cmd_delete_turn)
    p = sub.add_parser("activity", help="list recent agent activity")
    p.add_argument("--limit", type=int, default=20); p.add_argument("--raw", action="store_true")
    p.set_defaults(fn=cmd_activity)
    p = sub.add_parser("goal-actions", help="list recorded activity actions for a goal")
    p.add_argument("id", help="goal id from `goals`")
    p.add_argument("--limit", type=int, default=None)
    p.set_defaults(fn=cmd_goal_actions)
    p = sub.add_parser("task-pause", help="pause a scheduled task")
    p.add_argument("id", help="task id from `tasks`"); p.set_defaults(fn=cmd_task_pause)
    p = sub.add_parser("task-resume", help="resume a paused scheduled task")
    p.add_argument("id", help="task id from `tasks`"); p.set_defaults(fn=cmd_task_resume)
    p = sub.add_parser("task-delete", help="delete a scheduled task")
    p.add_argument("id", help="task id from `tasks`"); p.set_defaults(fn=cmd_task_delete)
    p = sub.add_parser("connectors", help="list integrations and connection states")
    p.add_argument("--connected", action="store_true", help="only connected integrations")
    p.add_argument("--search", default=None, help="filter by id, name, or description")
    p.add_argument("--raw", action="store_true"); p.set_defaults(fn=cmd_connectors)
    p = sub.add_parser("connector", help="show one connector (and its accounts if multi-account)")
    p.add_argument("id", help="connector id from `connectors`")
    p.add_argument("--raw", action="store_true"); p.set_defaults(fn=cmd_connector)
    p = sub.add_parser("connector-webhooks", help="show webhook sources for a connector")
    p.add_argument("id", help="connector id from `connectors`")
    p.add_argument("--account", default=None, help="account id for multi-account connectors")
    p.set_defaults(fn=cmd_connector_webhooks)
    p = sub.add_parser("connector-reconnect", help="get a reconnect URL for a connector or account")
    p.add_argument("id", help="connector id from `connectors`")
    p.add_argument("--account", default=None, help="account id for multi-account connectors")
    p.add_argument("--thread", default=None, help="optional chat session id")
    p.set_defaults(fn=cmd_connector_reconnect)
    p = sub.add_parser("spaces", help="list your Muse Spaces")
    p.add_argument("--raw", action="store_true"); p.set_defaults(fn=cmd_spaces)
    p = sub.add_parser("space-rename", help="rename a Space")
    p.add_argument("slug", help="space slug from `spaces`")
    p.add_argument("name", help="new display name")
    p.set_defaults(fn=cmd_space_rename)
    p = sub.add_parser("space-side-chat", help="get or set the side chat linked to a Space")
    p.add_argument("space", help="space UUID or slug from `spaces`")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--set", metavar="SESSION_ID", default=None, help="link this side chat id")
    g.add_argument("--clear", action="store_true", help="unlink the side chat")
    p.set_defaults(fn=cmd_space_side_chat)
    p = sub.add_parser("space-share", help="show sharing status, settings, or safety review for a Space")
    p.add_argument("slug", help="space slug from `spaces`")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--settings", action="store_true", help="show share settings and disclosure")
    g.add_argument("--review", action="store_true", help="show safety review")
    p.set_defaults(fn=cmd_space_share)
    p = sub.add_parser("space-export", help="download a Space as standalone HTML")
    p.add_argument("slug", help="space slug from `spaces`")
    p.add_argument("-o", "--output", default=".", help="directory (end with / to create) or .html file path (default .)")
    p.add_argument("-f", "--force", action="store_true", help="overwrite an existing file")
    p.set_defaults(fn=cmd_space_export)
    p = sub.add_parser("space-template", help="publish, withdraw, inspect tables, or preview card for Space templates")
    st = p.add_subparsers(dest="op", required=True)
    sp = st.add_parser("publish", help="publish a Space as a template")
    sp.add_argument("slug", help="space slug from `spaces`")
    sp.add_argument("--confirmation-token", default=None, help="optional confirmation token")
    sp.add_argument("--body", default=None, help="extra JSON object body fields")
    sp.set_defaults(fn=cmd_space_template)
    sp = st.add_parser("withdraw", help="unpublish a shared Space template")
    sp.add_argument("slug", help="space slug from `spaces`")
    sp.set_defaults(fn=cmd_space_template)
    sp = st.add_parser("tables", help="prepare or inspect tables for a Space template (110 s default timeout)")
    sp.add_argument("slug", help="space slug from `spaces`")
    sp.add_argument("--timeout", type=int, default=None, help="seconds to wait (default: 110)")
    sp.set_defaults(fn=cmd_space_template)
    sp = st.add_parser("card", help="preview a template gallery card from its link")
    sp.add_argument("link", help="template share URL")
    sp.set_defaults(fn=cmd_space_template)
    p = sub.add_parser("peers-suggestions", help="list or search Trusted Network peer suggestions")
    p.add_argument("--purpose", default=None, help="optional suggestion purpose (default: add_connection on search)")
    p.add_argument("--search", default=None, help="search people by query")
    p.set_defaults(fn=cmd_peers_suggestions)
    sub.add_parser("peers-inbox", help="list pending Trusted Network invitations").set_defaults(fn=cmd_peers_inbox)
    p = sub.add_parser("peers-accept", help="accept a Trusted Network inbox invitation by delivery id")
    p.add_argument("delivery_id", help="delivery id from `peers-inbox`")
    p.set_defaults(fn=cmd_peers_accept)
    p = sub.add_parser("peers-connect", help="connect with a peer connection id")
    p.add_argument("connection_id", help="connection id")
    p.set_defaults(fn=cmd_peers_connect)
    p = sub.add_parser("peers-confirm", help="confirm a pending peer relationship request")
    p.add_argument("id", help="relationship_generation_id")
    p.set_defaults(fn=cmd_peers_confirm)
    p = sub.add_parser("peers-invite-link", help="fetch the share link for a peer invite")
    p.add_argument("invite_id", help="invite id")
    p.set_defaults(fn=cmd_peers_invite_link)
    p = sub.add_parser("nodes", help="list paired devices (nodes)")
    p.add_argument("--raw", action="store_true"); p.set_defaults(fn=cmd_nodes)
    p = sub.add_parser("node-rename", help="rename a paired device (node)")
    p.add_argument("id", help="node id from `nodes`")
    p.add_argument("name", help="new display name")
    p.set_defaults(fn=cmd_node_rename)
    sub.add_parser("travelers", help="list saved traveler profiles").set_defaults(fn=cmd_travelers)
    p = sub.add_parser("avatar", help="show the agent's avatar assets or videos")
    p.add_argument("--videos", action="store_true", help="list avatar videos instead of assets")
    p.set_defaults(fn=cmd_avatar)
    p = sub.add_parser("raw", help="call any gateway method (escape hatch)")
    p.add_argument("method"); p.add_argument("--body", default=None)
    p.add_argument("--param", action="append", default=[], help="path param k=v (repeatable)")
    p.add_argument("--query", action="append", default=[], help="query param k=v (repeatable)")
    p.add_argument("-o", "--output", default=None, help="save raw response bytes to FILE")
    p.add_argument("--timeout", type=int, default=None,
                   help="seconds to wait (default: the method's own limit, else 30)")
    p.set_defaults(fn=cmd_raw)
    return ap


def main(argv=None):
    ap = build_parser()
    args = ap.parse_args(argv)
    if getattr(args, "muse_account", None):
        set_selected_account(args.muse_account)
    if args.cmd is None:
        from . import tui
        bun = tui.should_open()
        if bun:
            args.cmd, args.fn, args.bun, args.ask = "tui", cmd_tui, bun, False
        else:
            args.cmd, args.fn = "chat", _chat
    # A piped command prints JSON. The notice stays off unless both streams
    # are a terminal, and `update` is already doing the upgrade.
    notice = None if args.cmd in ("update", "mcp") else start_update_check()
    if args.cmd == "tui":
        args.update_check = notice
    try:
        try:
            args.fn(args)
            # Flush here: with a block-buffered pipe, a closed reader only
            # surfaces at flush time, which would otherwise be after this handler.
            sys.stdout.flush()
        except (AuthError, account_store.AccountError) as e:
            print(f"auth error: {e}", file=sys.stderr)
            sys.exit(2)
        except GatewayError as e:
            print(f"gateway error: {e}", file=sys.stderr)
            sys.exit(3)
        except TimeoutError as e:
            print(f"timeout: {e}", file=sys.stderr)
            sys.exit(4)
        except BrokenPipeError:
            # The reader (`head`, `jq -e`) closed early. Point stdout at devnull
            # so the interpreter's exit-time flush does not raise again.
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
            sys.exit(141)
        except KeyboardInterrupt:
            print(file=sys.stderr)
            sys.exit(130)
    finally:
        finish_update_check(notice)


if __name__ == "__main__":
    main()
