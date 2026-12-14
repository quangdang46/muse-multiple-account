"""Account registry: several muse.ai logins side by side.

The legacy single-account layout stays put as the ``default`` account:
``config.json``/``cookies.txt``/``tokens.json``/``chat.json`` in the config
root. Every other account gets the same files under ``accounts/<id>/``.
Nothing here talks to the network, and cookie values never enter the
registry (only a vm_id fingerprint, once a login is verified).
"""
import calendar
import json
import os
import re
import shutil
import threading
import time

STATUSES = ("signed_in", "signed_out", "unknown")
# Opt-in approval automation. Each account either sets its own policy
# (off|safe|all) or leaves it unset (None in the registry) and inherits
# the registry-wide auto_approve_default, which itself defaults to off
# and is never implicit: a fresh install and a freshly imported account
# both stay off until the user sets a policy somewhere. Distinguishing
# "unset" from an explicit "off" is what lets a global default reach
# accounts imported later without overriding accounts the user turned
# off on purpose.
AUTO_APPROVE_POLICIES = ("off", "safe", "all")
# Spellings that clear a per-account policy back to the global default.
AUTO_APPROVE_INHERIT = (None, "default", "inherit", "global")
# Every account runtime persists health from its own thread; registry
# read-modify-write must not interleave or accounts.json corrupts.
_REGISTRY_LOCK = threading.RLock()
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")


class AccountError(ValueError):
    pass


def registry_path(config_dir):
    return os.path.join(config_dir, "accounts.json")


def slugify(label):
    slug = re.sub(r"[^a-z0-9]+", "-", str(label).strip().lower()).strip("-")
    return slug or "account"


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _default_account():
    at = _now()
    return {"id": "default", "label": "default", "path": ".", "status": "unknown",
            "created_at": at, "last_used_at": None, "last_checked_at": None,
            "vm_id": None, "identity_name": None, "auto_approve": None,
            "login_browser": None, "login_profile": None,
            "login_profile_name": None, "login_email": None}


def _normalize(entry):
    if not isinstance(entry, dict) or not _ID_RE.match(str(entry.get("id") or "")):
        return None
    account = _default_account()
    account.update({k: entry[k] for k in account if k in entry})
    account["label"] = str(entry.get("label") or account["id"])
    if account["status"] not in STATUSES:
        account["status"] = "unknown"
    # Missing/None means "never set": inherit the global default. A
    # present-but-invalid value is treated as an explicit off rather
    # than silently inheriting a possibly permissive global default.
    if account.get("auto_approve") is not None \
            and account.get("auto_approve") not in AUTO_APPROVE_POLICIES:
        account["auto_approve"] = "off"
    for key in ("login_browser", "login_profile", "login_profile_name",
                "login_email"):
        value = account.get(key)
        account[key] = value.strip() if isinstance(value, str) \
            and value.strip() else None
    # Only two shapes are trusted: the legacy root, or accounts/<own id>.
    if account["path"] not in (".", os.path.join("accounts", account["id"])):
        account["path"] = "." if account["id"] == "default" else os.path.join("accounts", account["id"])
    return account


def load_registry(config_dir):
    """The registry, synthesizing the legacy default account when absent.

    Reading never writes: a single-account install sees one ``default``
    account and its files stay exactly where they were.
    """
    try:
        with open(registry_path(config_dir)) as fh:
            parsed = json.load(fh)
    except (OSError, ValueError):
        parsed = None
    accounts = []
    if isinstance(parsed, dict) and isinstance(parsed.get("accounts"), list):
        seen = set()
        for entry in parsed["accounts"]:
            account = _normalize(entry)
            if account and account["id"] not in seen:
                seen.add(account["id"])
                accounts.append(account)
    if not accounts:
        accounts = [_default_account()]
    active = parsed.get("active_account") if isinstance(parsed, dict) else None
    if active not in {a["id"] for a in accounts}:
        active = accounts[0]["id"]
    # Registries written before the global default existed have no such
    # key: off, exactly the behavior those installs already had. Their
    # per-account values (including an "off" an older build wrote for
    # every account) stay explicit, so nothing starts auto-approving
    # after an upgrade; clearing an account to `default` opts it in.
    default = parsed.get("auto_approve_default") \
        if isinstance(parsed, dict) else None
    if default not in AUTO_APPROVE_POLICIES:
        default = "off"
    return {"version": 1, "active_account": active, "accounts": accounts,
            "auto_approve_default": default}


def auto_approve_default(config_dir):
    """The registry-wide policy unset accounts inherit (off if unset)."""
    return load_registry(config_dir)["auto_approve_default"]


def effective_auto_approve(account, default="off"):
    """(policy, source) for one account: its own, else the global default.

    source is "account" when the account set a policy itself (an
    explicit off included) and "global_default" when it inherits.
    """
    own = (account or {}).get("auto_approve")
    if own in AUTO_APPROVE_POLICIES:
        return own, "account"
    if default not in AUTO_APPROVE_POLICIES:
        default = "off"
    return default, "global_default"


def save_registry(config_dir, registry):
    os.makedirs(config_dir, exist_ok=True)
    path = registry_path(config_dir)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
    except (AttributeError, OSError):
        pass
    with os.fdopen(fd, "w") as fh:
        json.dump(registry, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def list_accounts(config_dir):
    registry = load_registry(config_dir)
    return registry["accounts"], registry["active_account"]


def get_account(config_dir, account_id=None):
    """Resolve an account id (or the active account) to (account, registry)."""
    registry = load_registry(config_dir)
    wanted = account_id or registry["active_account"]
    for account in registry["accounts"]:
        if account["id"] == wanted:
            return account, registry
    known = ", ".join(a["id"] for a in registry["accounts"])
    raise AccountError(f"unknown account '{wanted}' (known: {known}); "
                       "add it with `muse-cli accounts add <label>`")


def account_dir(config_dir, account):
    return os.path.normpath(os.path.join(config_dir, account["path"]))


def account_paths(config_dir, account):
    base = account_dir(config_dir, account)
    return {
        "account_dir": base,
        "config_file": os.path.join(base, "config.json"),
        "cookies_file": os.path.join(base, "cookies.txt"),
        "tokens_file": os.path.join(base, "tokens.json"),
        "chat_file": os.path.join(base, "chat.json"),
        "history_file": os.path.join(base, "chat_history"),
    }


def cookie_expires_at(cookies_file):
    """Epoch seconds when the saved hatch_sess expires, or None.

    None means no saved login, a session cookie, or a hand-copied
    ``hatch_sess=...`` line (which carries no expiry). Only the expiry
    column is read; the value never leaves this function.
    """
    try:
        with open(cookies_file) as fh:
            lines = fh.read().splitlines()
    except OSError:
        return None
    expiries = []
    for line in lines:
        cols = line.removeprefix("#HttpOnly_").split("\t")
        if len(cols) >= 7 and cols[0].lower() in ("muse.ai", ".muse.ai") \
                and cols[5] == "hatch_sess" and cols[6]:
            try:
                expiries.append(int(float(cols[4])))
            except ValueError:
                pass
    future = [e for e in expiries if e > 0]
    return max(future) if future else None


def public_account(config_dir, account, active_id, default=None):
    paths = account_paths(config_dir, account)
    if default is None:
        default = auto_approve_default(config_dir)
    policy, source = effective_auto_approve(account, default)
    return {
        "id": account["id"],
        "label": account["label"],
        "status": account["status"],
        "active": account["id"] == active_id,
        "vm_id": account.get("vm_id"),
        "identity_name": account.get("identity_name"),
        "has_cookies": os.path.isfile(paths["cookies_file"])
                       and os.path.getsize(paths["cookies_file"]) > 0,
        "cookie_expires_at": cookie_expires_at(paths["cookies_file"]),
        "created_at": account.get("created_at"),
        "last_used_at": account.get("last_used_at"),
        "last_checked_at": account.get("last_checked_at"),
        # auto_approve is the effective policy (what the decider uses);
        # _set is the account's own value (None = never set, inheriting)
        # and _source/_default say where the effective value came from,
        # so "off because I set it" never looks like "off by default".
        "auto_approve": policy,
        "auto_approve_set": account.get("auto_approve"),
        "auto_approve_source": source,
        "auto_approve_default": default,
        "login_browser": account.get("login_browser"),
        "login_profile": account.get("login_profile"),
        "login_profile_name": account.get("login_profile_name"),
        "login_email": account.get("login_email"),
    }


def add_account(config_dir, label):
    with _REGISTRY_LOCK:
        return _add_account(config_dir, label)


def _add_account(config_dir, label):
    if not str(label or "").strip():
        raise AccountError("account label is required")
    registry = load_registry(config_dir)
    used = {a["id"] for a in registry["accounts"]}
    base = slugify(label)
    account_id, n = base, 2
    while account_id in used:
        account_id = f"{base}-{n}"
        n += 1
    account = _default_account()
    account.update({"id": account_id, "label": str(label).strip(),
                    "path": os.path.join("accounts", account_id)})
    os.makedirs(account_dir(config_dir, account), exist_ok=True)
    try:
        os.chmod(account_dir(config_dir, account), 0o700)
    except OSError:
        pass
    registry["accounts"].append(account)
    save_registry(config_dir, registry)
    return account


def remove_account(config_dir, account_id, purge=False):
    with _REGISTRY_LOCK:
        return _remove_account(config_dir, account_id, purge)


def _purge_tree(path):
    """Remove a tree, retrying read-only files; raise with the remedy."""
    errors = []

    def on_error(fn, target, _exc):
        try:
            os.chmod(target, 0o700)
            fn(target)
        except OSError as e:
            errors.append(f"{target}: {e}")

    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path, onerror=on_error)
    elif os.path.lexists(path):
        try:
            os.remove(path)
        except OSError as e:
            errors.append(f"{path}: {e}")
    if errors or os.path.lexists(path):
        raise AccountError(
            "could not delete " + "; ".join(errors or [path]) +
            "; close the dedicated browser window for this account and "
            "retry the removal")


def _purge_account_files(config_dir, account):
    if account["path"] != ".":
        _purge_tree(account_dir(config_dir, account))
        return
    # The default account shares the config root with the registry and
    # every other account: delete only its own legacy files and its
    # dedicated browser profile, never the root itself.
    paths = account_paths(config_dir, account)
    for path in (paths["config_file"], paths["cookies_file"],
                 paths["cookies_file"] + ".bak", paths["tokens_file"],
                 paths["chat_file"], paths["history_file"]):
        _purge_tree(path)
    _purge_tree(os.path.join(config_dir, "browser-profile"))


def _remove_account(config_dir, account_id, purge=False):
    account, registry = get_account(config_dir, account_id)
    if len(registry["accounts"]) <= 1:
        raise AccountError(
            "cannot remove the last account; add another account first "
            "(`muse-cli accounts add <label>`), then remove this one")
    if purge:
        # Purge first: if a browser still holds the profile open the
        # account stays registered and the removal can simply be retried.
        _purge_account_files(config_dir, account)
    registry["accounts"] = [a for a in registry["accounts"] if a["id"] != account_id]
    if registry["active_account"] == account_id:
        registry["active_account"] = registry["accounts"][0]["id"]
    save_registry(config_dir, registry)
    return account


def rename_account(config_dir, account_id, label):
    with _REGISTRY_LOCK:
        return _rename_account(config_dir, account_id, label)


def _rename_account(config_dir, account_id, label):
    if not str(label or "").strip():
        raise AccountError("account label is required")
    account, registry = get_account(config_dir, account_id)
    account["label"] = str(label).strip()
    save_registry(config_dir, registry)
    return account


def set_auto_approve(config_dir, account_id, policy):
    """Set one account's policy; "default" clears it to inherit global."""
    if policy in AUTO_APPROVE_INHERIT:
        policy = None
    elif policy not in AUTO_APPROVE_POLICIES:
        raise AccountError(
            "auto-approve policy must be one of "
            f"{', '.join(AUTO_APPROVE_POLICIES)}, default")
    with _REGISTRY_LOCK:
        registry = load_registry(config_dir)
        for account in registry["accounts"]:
            if account["id"] == account_id:
                account["auto_approve"] = policy
                save_registry(config_dir, registry)
                return account
        known = ", ".join(a["id"] for a in registry["accounts"])
        raise AccountError(f"unknown account '{account_id}' (known: {known})")


def set_auto_approve_all(config_dir, policy):
    """Set every account's own policy and the global default at once.

    The explicit "turn it on everywhere" command: existing accounts
    (including ones previously set off) and future imports all get
    `policy`. Only ever called on the user's explicit request.
    Returns the account ids updated.
    """
    if policy not in AUTO_APPROVE_POLICIES:
        raise AccountError(
            f"auto-approve policy must be one of {', '.join(AUTO_APPROVE_POLICIES)}")
    with _REGISTRY_LOCK:
        registry = load_registry(config_dir)
        for account in registry["accounts"]:
            account["auto_approve"] = policy
        registry["auto_approve_default"] = policy
        save_registry(config_dir, registry)
        return [a["id"] for a in registry["accounts"]]


def set_auto_approve_default(config_dir, policy):
    """Set the global default unset (incl. newly imported) accounts use.

    Accounts with their own policy — an explicit off included — are
    untouched. Returns the new default.
    """
    if policy not in AUTO_APPROVE_POLICIES:
        raise AccountError(
            f"auto-approve policy must be one of {', '.join(AUTO_APPROVE_POLICIES)}")
    with _REGISTRY_LOCK:
        registry = load_registry(config_dir)
        registry["auto_approve_default"] = policy
        save_registry(config_dir, registry)
        return policy


def set_active(config_dir, account_id):
    with _REGISTRY_LOCK:
        return _set_active(config_dir, account_id)


def _set_active(config_dir, account_id):
    account, registry = get_account(config_dir, account_id)
    registry["active_account"] = account["id"]
    save_registry(config_dir, registry)
    return account


def update_account(config_dir, account_id, **fields):
    with _REGISTRY_LOCK:
        return _update_account(config_dir, account_id, **fields)


def _update_account(config_dir, account_id, **fields):
    """Persist status/vm/last-used changes; writes only when something moved."""
    allowed = {"status", "vm_id", "identity_name", "last_used_at",
               "last_checked_at", "login_browser", "login_profile",
               "login_profile_name", "login_email"}
    fields = {k: v for k, v in fields.items() if k in allowed}
    if fields.get("status") is not None and fields["status"] not in STATUSES:
        raise AccountError(f"invalid account status: {fields['status']}")
    try:
        account, registry = get_account(config_dir, account_id)
    except AccountError:
        return None
    changed = False
    for key, value in fields.items():
        if key.startswith("login_") and isinstance(value, str):
            value = value.strip() or None
        if value is not None and account.get(key) != value:
            account[key] = value
            changed = True
    if changed:
        try:
            save_registry(config_dir, registry)
        except OSError:
            pass
    return account


def _checked_age(account):
    raw = account.get("last_checked_at")
    if not raw:
        return None
    try:
        then = calendar.timegm(time.strptime(raw, "%Y-%m-%dT%H:%M:%SZ"))
    except (ValueError, OverflowError):
        return None
    return time.time() - then


def mark_checked(config_dir, account_id, status=None, vm_id=None,
                 identity_name=None):
    with _REGISTRY_LOCK:
        return _mark_checked(config_dir, account_id, status=status,
                             vm_id=vm_id, identity_name=identity_name)


def _mark_checked(config_dir, account_id, status=None, vm_id=None,
                 identity_name=None):
    """Persist a health verdict (connector account-health, lite).

    Auth refusals land as signed_out, transient failures as unknown; the
    registry is only rewritten when a field moved or the last check is
    over a minute old, so a polling bridge does not churn accounts.json.
    """
    if status is not None and status not in STATUSES:
        raise AccountError(f"invalid account status: {status}")
    try:
        account, _registry = get_account(config_dir, account_id)
    except AccountError:
        return None
    fields = {}
    if status:
        fields["status"] = status
    if vm_id:
        fields["vm_id"] = vm_id
    if identity_name:
        fields["identity_name"] = identity_name
    age = _checked_age(account)
    if not any(account.get(k) != v for k, v in fields.items()) \
            and age is not None and age < 60:
        return account
    return update_account(config_dir, account_id,
                          last_checked_at=_now(), **fields)


def touch(config_dir, account_id, status=None, vm_id=None, identity_name=None):
    fields = {"last_used_at": _now(), "last_checked_at": _now()}
    if status:
        fields["status"] = status
    if vm_id:
        fields["vm_id"] = vm_id
    if identity_name:
        fields["identity_name"] = identity_name
    # last_used_at changes every connect; only persist it when the
    # meaningful fields moved, so plain commands do not rewrite the registry.
    account, _ = get_account(config_dir, account_id)
    if (status and account["status"] != status) or (vm_id and account.get("vm_id") != vm_id) \
            or (identity_name and account.get("identity_name") != identity_name):
        return update_account(config_dir, account_id, **fields)
    return account


def dedupe_jar(jar):
    """One cookie per name: the freshest, most specific row wins.

    Chrome can hold several hatch_sess rows (muse.ai vs .muse.ai,
    different paths) and a re-login updates only one of them; joining
    them all into a Cookie header lets a stale row shadow the fresh
    login depending on row order. Prefer the latest expiry, then the
    exact host, then the root path.
    """
    best = {}
    for c in jar or []:
        if not isinstance(c, dict) or not c.get("name") \
                or not c.get("value"):
            continue
        rank = (float(c.get("expires") or 0),
                1 if str(c.get("domain") or "").lstrip(".") == "muse.ai"
                and not str(c.get("domain") or "").startswith(".") else 0,
                1 if (c.get("path") or "/") == "/" else 0)
        current = best.get(c["name"])
        if current is None or rank > current[0]:
            best[c["name"]] = (rank, c)
    return [c for _rank, c in best.values()]


def write_cookie_jar(path, jar):
    """Write a Netscape cookie jar at mode 600, keeping a .bak of the old one."""
    lines = ["# Netscape HTTP Cookie File"]
    for c in dedupe_jar(jar):
        dom = c["domain"]
        lines.append("\t".join([
            dom, "TRUE" if dom.startswith(".") else "FALSE", c.get("path", "/"),
            "TRUE" if c.get("secure") else "FALSE",
            str(int(c.get("expires", 0) or 0)), c["name"], c["value"],
        ]))
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    if os.path.exists(path):
        os.replace(path, path + ".bak")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
    except (AttributeError, OSError):
        pass
    with os.fdopen(fd, "w") as fh:
        fh.write("\n".join(lines) + "\n")


def restore_cookie_jar(path):
    """Undo write_cookie_jar after a refused login (duplicate account)."""
    if os.path.exists(path + ".bak"):
        os.replace(path + ".bak", path)
    elif os.path.exists(path):
        os.remove(path)


def import_connector(config_dir, source, overwrite=False):
    """Import accounts registered by muse-ai-connector (~/.muse-bridge).

    Reads its registry plus accounts/<id>/cookies.json arrays and writes
    muse-cli cookie files. Values are copied file-to-file, never returned.
    """
    source = os.path.expanduser(source)
    try:
        with open(os.path.join(source, "accounts.json")) as fh:
            parsed = json.load(fh)
    except (OSError, ValueError) as e:
        raise AccountError(f"no muse-ai-connector registry at {source}: {e}") from None
    rows = []
    now = time.time()
    for entry in parsed.get("accounts", []) if isinstance(parsed, dict) else []:
        if not isinstance(entry, dict) or not entry.get("id"):
            continue
        label = str(entry.get("label") or entry["id"])
        cookies_file = os.path.join(source, "accounts", str(entry["id"]), "cookies.json")
        try:
            with open(cookies_file) as fh:
                jar = json.load(fh)
        except (OSError, ValueError):
            rows.append({"label": label, "imported": False, "reason": "no cookies file"})
            continue
        jar = [c for c in jar if isinstance(c, dict) and c.get("name") and c.get("value")
               and str(c.get("domain") or "").lstrip(".") == "muse.ai"
               and (not c.get("expires") or float(c["expires"]) > now)]
        if not any(c["name"] == "hatch_sess" for c in jar):
            rows.append({"label": label, "imported": False,
                         "reason": "no valid hatch_sess cookie"})
            continue
        accounts, _ = list_accounts(config_dir)
        existing = next((a for a in accounts if a["label"] == label or a["id"] == slugify(label)), None)
        account = existing or add_account(config_dir, label)
        dest = account_paths(config_dir, account)["cookies_file"]
        if existing and os.path.isfile(dest) and os.path.getsize(dest) > 0 and not overwrite:
            rows.append({"id": account["id"], "label": label, "imported": False,
                         "reason": "account already has cookies (use --overwrite)"})
            continue
        write_cookie_jar(dest, jar)
        update_account(config_dir, account["id"], status="unknown", last_checked_at=_now())
        rows.append({"id": account["id"], "label": label, "imported": True})
    return rows
