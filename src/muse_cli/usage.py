"""Per-account plan usage/quota, read the way the web app reads it.

Ported from muse-ai-connector's bridge/usage.mjs: POST the Next.js server
action `fetchSubscriptionAction` to https://muse.ai/ with the account's
cookies and parse the RSC (text/x-component) reply. The action id is a
content hash that rotates when the web bundle changes, so a stale id (409,
400, or a 200 we cannot parse / with no quota state) falls back to the
built-in id and then to discovery: scan the page's JS chunks for
ranked action-id candidates (the createServerReference call naming
fetchSubscriptionAction, a semantically renamed read-only action,
manifest/RSC spellings), POST them in order -- each candidate both
unpinned (the connector's proven shape) and pinned to the page's
deployment id, since a wrong pin can itself answer 409 -- and
remember the id that worked in <config>/cache/usage-action.json.
If every candidate 409s, the historical /settings/usage endpoint
is tried, then quota is read straight from the page/settings RSC
payload when the server rendered it there (no action id needed).
A last known-good result is persisted per account and served
marked stale for up to a day when a refresh fails, instead of an
error loop.

Failures raise UsageUnavailable (UsageAuthError for a refused/missing
login) carrying safe diagnostics: a stable `code`, the `stage` that
failed (cookies/http/discovery/parse/quota), the HTTP `status` when one
exists, a short `detail`, and a `diagnostics` dict with cookie *names*
(never values), the action-id source and an 8-char prefix (never the
full hash), whether the cached hash was invalidated, and how much
discovery scanned. A quota-unknown payload raises with the mapped
plan/identity fallback on `.usage`, so callers can show the plan next
to the error instead of dropping it.
"""
import hashlib
import html as html_lib
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import quote, urljoin, urlsplit

from .gateway import AuthError

MUSE_ORIGIN = "https://muse.ai"
USAGE_URL = MUSE_ORIGIN + "/"
# Historical endpoint (connector history: settings moved into the
# root modal, /settings/usage -> /); tried when / answers drift.
ALT_USAGE_URLS = (MUSE_ORIGIN + "/settings/usage",
                  MUSE_ORIGIN + "/settings")
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
DEFAULT_ACTION_ID = "406cd44441421b58cea8309747129141947de9f499"
ACTION_BODY = '[{"includeAgreement":true}]'
CACHE_TTL = 5 * 60          # seconds a usage result is reused per account
CHUNK_BATCH = 8             # chunk downloads in parallel during discovery
MAX_LAZY_HOPS = 3           # lazy chunk references followed from the page
MAX_SCANNED_CHUNKS = 400
DISCOVERY_TIMEOUT = 30      # seconds, whole discovery scan (within the
                            # overall deadline below, less a reserve for
                            # the final action POST)
HTTP_TIMEOUT = 15
USAGE_DEADLINE = 45         # seconds, whole fetch_account_usage call
                            # including candidate POSTs and discovery;
                            # every HTTP timeout shrinks to the time
                            # remaining, so quota cannot load forever
LAST_GOOD_TTL = 24 * 60 * 60  # seconds a persisted known-quota result
                            # may be served stale on refresh failure

_cache = {}                 # (config_dir, account_id) -> (at, usage)
_cache_lock = threading.Lock()
_remembered_action_id = None
_remembered_deployment_id = None  # dpl that paired with the remembered id
_discovery_lock = threading.Lock()
_inflight_discovery = None  # (done Event, box dict) while a scan runs


# -- safe diagnostics -------------------------------------------------------

def _cookie_pairs(cookies):
    pairs = []
    for part in str(cookies or "").split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, value = part.split("=", 1)
        name = name.strip()
        if re.fullmatch(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+", name):
            pairs.append((name, value.strip()))
    return pairs


def cookie_diagnostics(cookies):
    """Cookie names/count/has_hatch_sess only; never a value."""
    pairs = _cookie_pairs(cookies)
    names = []
    for name, _value in pairs:
        if name not in names:
            names.append(name)
    return {"cookie_names": names, "cookie_count": len(pairs),
            "has_hatch_sess": any(name == "hatch_sess" and value
                                  for name, value in pairs)}


def _scrub(text, cookies=None):
    out = str(text or "")
    for _name, value in _cookie_pairs(cookies):
        if len(value) >= 3:
            out = out.replace(value, "[redacted]")
    return re.sub(r"\s+", " ", out).strip()[:300]


def _new_diagnostics(cookies=None, force_rediscover=False):
    diag = cookie_diagnostics(cookies)
    diag.update({
        "force_rediscover": bool(force_rediscover),
        "action_source": None,       # cache | builtin | discovery
        "action_id_prefix": None,    # first 8 chars, never the full hash
        "cache_invalidated": False,
        "discovery_attempted": False,
        "chunks_scanned": 0,
        "candidates_found": 0,     # action-id candidates discovery ranked
        "server_references_found": 0,  # all server-reference calls seen
        "named_references_found": 0,   # ...carrying an export name
        "reference_names": [],     # sanitized export names seen (cap)
        "exact_action_name_seen": False,
        "pages_scanned": [],       # discovery source paths
        "action_name": None,       # export name the id was found under
        "deployment_pinned": False,  # POST carried x-deployment-id (dpl)
        "script_count": 0,
        "discovery_status": None,
        "discovery_code": None,
        "attempts": [],
    })
    return diag


def basic_diagnostics(cookies=None, force_rediscover=False):
    """Diagnostics for a success row (no fetch detail to report)."""
    return _new_diagnostics(cookies, force_rediscover)


def pop_diagnostics(usage, cookies=None, force_rediscover=False):
    """(usage copy without diagnostics, diagnostics dict).

    fetch_account_usage attaches real fetch diagnostics to a
    successful usage dict; bridge/CLI lift them to the row so the
    usage object itself stays the plain plan/quota shape.
    """
    if not isinstance(usage, dict):
        return usage, basic_diagnostics(cookies, force_rediscover)
    usage = dict(usage)
    diag = usage.pop("diagnostics", None)
    if not isinstance(diag, dict):
        diag = basic_diagnostics(cookies, force_rediscover)
    return usage, diag


def _snapshot(diag):
    if not isinstance(diag, dict):
        return _new_diagnostics()
    out = dict(diag)
    out["cookie_names"] = list(diag.get("cookie_names") or [])
    out["attempts"] = [dict(a) for a in diag.get("attempts") or []]
    out["reference_names"] = list(diag.get("reference_names") or [])
    out["pages_scanned"] = list(diag.get("pages_scanned") or [])
    for key in ("payload_keys", "subscription_keys", "usage_keys"):
        if isinstance(diag.get(key), list):
            out[key] = list(diag[key])
    return out


def _action_prefix(action_id):
    return str(action_id)[:8] if action_id else None


class UsageUnavailable(RuntimeError):
    """Usage could not be read; carries safe, structured diagnostics."""

    def __init__(self, message, code="usage_unavailable", stage="quota",
                 status=None, detail=None, diagnostics=None, usage=None):
        super().__init__(message)
        self.code = code
        self.stage = stage
        self.status = status
        self.detail = detail or str(message)
        self.diagnostics = _snapshot(diagnostics) if diagnostics else None
        # Mapped plan/identity fallback when a payload arrived but its
        # quota state did not (or a later attempt failed fatally).
        self.usage = usage


class UsageAuthError(UsageUnavailable, AuthError):
    """The saved login is missing hatch_sess or was refused (401/403)."""


def error_fields(error, cookies=None, force_rediscover=False):
    """Bridge/CLI row fields for a usage failure; safe to serialize.

    Returns error/error_code/error_status/error_stage/error_reason/
    diagnostics plus `usage` (the plan fallback, or None). Cookie
    values are scrubbed from every string; diagnostics carry names only.
    """
    diag = _new_diagnostics(cookies, force_rediscover)
    if isinstance(getattr(error, "diagnostics", None), dict):
        diag.update(_snapshot(error.diagnostics))
        if cookies is not None:
            diag.update(cookie_diagnostics(cookies))
        if force_rediscover:
            diag["force_rediscover"] = True
    code = getattr(error, "code", None)
    stage = getattr(error, "stage", None)
    status = getattr(error, "status", None)
    detail = getattr(error, "detail", None)
    if not isinstance(error, UsageUnavailable):
        if isinstance(error, AuthError):
            code, stage = code or "auth_refused", stage or "http"
            detail = detail or "login refused by muse.ai"
        else:
            code = code or "usage_unavailable"
            stage = stage or "quota"
            detail = detail or type(error).__name__
    usage = getattr(error, "usage", None)
    return {
        "error": _scrub(str(error) or type(error).__name__, cookies),
        "error_code": code,
        "error_status": status if isinstance(status, int) else None,
        "error_stage": stage,
        "error_reason": _scrub(detail or str(error), cookies),
        "diagnostics": diag,
        "usage": dict(usage) if isinstance(usage, dict) else None,
    }


def quota_unknown_error(usage, cookies=None, force_rediscover=False,
                        diagnostics=None):
    """The quota-unknown error for a returned quota_known=False dict."""
    diag = diagnostics or _new_diagnostics(cookies, force_rediscover)
    return UsageUnavailable(
        "quota unknown in usage response", code="quota_unknown",
        stage="quota", status=200,
        detail="subscription payload carried no percent and no explicit "
               "unlimited state",
        diagnostics=diag, usage=usage)


def cookies_error(message, code="missing_cookies", cookies=None,
                  force_rediscover=False):
    """A stage=cookies auth error (missing/unreadable saved login)."""
    return UsageAuthError(
        message, code=code, stage="cookies", status=None,
        detail="saved login could not be read; sign in again and "
               "rescan/import the account",
        diagnostics=_new_diagnostics(cookies, force_rediscover))


def _default_http(method, url, headers, body, timeout):
    from curl_cffi import requests as rq
    r = rq.request(method, url, headers=headers, data=body,
                   impersonate="chrome", timeout=timeout)
    return r.status_code, r.text


def clear_usage_cache(account_id=None):
    """Drop cached usage (one account, or all); called after a fresh login."""
    with _cache_lock:
        if account_id is None:
            _cache.clear()
        else:
            for key in [k for k in _cache if k[1] == account_id]:
                del _cache[key]


def cached_usage(account_id, config_dir):
    """Fresh cached usage for an account, or None; never fetches."""
    with _cache_lock:
        hit = _cache.get((config_dir, account_id))
    if hit and time.time() - hit[0] < CACHE_TTL \
            and not (isinstance(hit[1], dict)
                     and hit[1].get("quota_known") is False):
        return hit[1]
    return None


def _last_good_path(config_dir, account_id):
    digest = hashlib.sha256(str(account_id).encode()).hexdigest()[:16]
    return os.path.join(config_dir, "cache", f"usage-last-{digest}.json")


def _remember_last_good(config_dir, account_id, usage):
    """Persist a known-quota result (no cookies) for stale serving."""
    if not isinstance(usage, dict) or not usage.get("quota_known"):
        return
    try:
        path = _last_good_path(config_dir, account_id)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump({"saved_at": time.time(),
                       "usage": {k: v for k, v in usage.items()
                                 if k != "diagnostics"}}, fh)
        os.replace(tmp, path)
    except OSError:
        pass  # best effort


def _last_good(config_dir, account_id):
    """(usage, age_seconds) of the persisted known-quota result."""
    try:
        with open(_last_good_path(config_dir, account_id)) as fh:
            saved = json.load(fh)
        usage = saved["usage"]
        age = time.time() - float(saved["saved_at"])
    except (OSError, ValueError, KeyError, TypeError):
        return None, None
    if not isinstance(usage, dict) or not usage.get("quota_known") \
            or age < 0 or age > LAST_GOOD_TTL:
        return None, None
    return usage, age


def _action_id_path(config_dir):
    return os.path.join(config_dir, "cache", "usage-action.json")


def _cached_action_id(config_dir):
    """Remembered/file action id, or None (no built-in fallback)."""
    global _remembered_action_id, _remembered_deployment_id
    if _remembered_action_id:
        return _remembered_action_id
    try:
        with open(_action_id_path(config_dir)) as fh:
            saved = json.load(fh)
        if isinstance(saved, dict) and isinstance(saved.get("actionId"), str) \
                and saved["actionId"]:
            _remembered_action_id = saved["actionId"]
            deployment = saved.get("deploymentId")
            _remembered_deployment_id = deployment \
                if isinstance(deployment, str) and deployment else None
    except (OSError, ValueError):
        pass  # unreadable cache; caller falls back to the built-in id
    return _remembered_action_id


def _cached_deployment_id(config_dir):
    """Deployment id remembered with the cached action id, or None."""
    _cached_action_id(config_dir)
    return _remembered_deployment_id


def _current_action_id(config_dir):
    return _cached_action_id(config_dir) or DEFAULT_ACTION_ID


def _remember_action_id(config_dir, action_id, deployment_id=None):
    global _remembered_action_id, _remembered_deployment_id
    _remembered_action_id = action_id
    _remembered_deployment_id = deployment_id or None
    try:
        path = _action_id_path(config_dir)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        saved = {"actionId": action_id}
        if deployment_id:
            saved["deploymentId"] = deployment_id
        with open(tmp, "w") as fh:
            json.dump(saved, fh)
        os.replace(tmp, path)
    except OSError:
        pass  # best effort


def _forget_action_id(config_dir, action_id):
    """Drop one cached id (memory + file); True when something went."""
    global _remembered_action_id, _remembered_deployment_id
    forgotten = False
    if _remembered_action_id == action_id:
        _remembered_action_id = None
        _remembered_deployment_id = None
        forgotten = True
    try:
        with open(_action_id_path(config_dir)) as fh:
            saved = json.load(fh)
        if isinstance(saved, dict) and saved.get("actionId") == action_id:
            os.unlink(_action_id_path(config_dir))
            forgotten = True
    except (OSError, ValueError):
        pass  # best effort
    return forgotten


def _invalidate_action_cache(config_dir):
    """Drop the remembered/file action id whatever it holds (force)."""
    global _remembered_action_id, _remembered_deployment_id
    existed = _remembered_action_id is not None
    _remembered_action_id = None
    _remembered_deployment_id = None
    try:
        os.unlink(_action_id_path(config_dir))
        existed = True
    except OSError:
        pass
    return existed


def _headers(cookies, action_id=None, deployment_id=None, url=None):
    headers = {
        "User-Agent": UA,
        "Referer": url or USAGE_URL,
        "Origin": MUSE_ORIGIN,
        "sec-fetch-site": "same-origin",
        "sec-fetch-mode": "cors",
        "sec-fetch-dest": "empty",
    }
    if action_id:
        headers.update({"Accept": "text/x-component",
                        "Content-Type": "text/plain;charset=UTF-8",
                        "Next-Action": action_id})
        deployment_id = _safe_deployment_id(deployment_id)
        if deployment_id:
            # Skew pinning: the id was discovered in this deployment's
            # chunks; an unpinned POST can land on a newer deployment
            # that has never heard of it and answer 409.
            headers["x-deployment-id"] = deployment_id
    else:
        headers["Accept"] = "text/html,application/xhtml+xml"
    if cookies:
        headers["Cookie"] = cookies
    return headers


# -- payload parsing / mapping ----------------------------------------------
# The server action's shape drifts with the web bundle: wrappers
# (data/result/...), renamed fields (percent_used, resets_at, ...), and
# quota nested under usage/quota/limits objects all show up. Map them
# all, but never invent "unlimited": percent null is unlimited only
# with an explicit UNLIMITED state/status/flag.

_WRAPPER_KEYS = ("data", "result", "payload", "response", "value",
                 "body", "item", "subscriptionData", "billingData")
_SUB_KEYS = ("subscription", "currentSubscription", "planSubscription",
             "billingSubscription", "accountSubscription",
             "userSubscription", "membership", "billing")
_USAGE_KEYS = ("usage", "quota", "limits", "limit", "usageInfo",
               "quotaInfo", "billingUsage", "currentUsage", "planUsage",
               "usageSummary", "quotaSummary")
_PERCENT_KEYS = ("percentUsed", "percent_used", "usagePercent",
                 "usage_percent", "percentageUsed", "usedPercent",
                 "percentUsage", "percent")
_REMAINING_KEYS = ("percentRemaining", "remainingPercent",
                   "percent_remaining", "remaining_percent")
_RESET_KEYS = ("resetsAt", "resetAt", "periodEnd", "resets_at",
               "reset_at", "period_end", "periodEndsAt", "resetTime",
               "resetsOn", "currentPeriodEnd", "renewsAt", "renewalAt")
_STATE_KEYS = ("state", "quotaState", "usageState", "status", "mode")
_QUOTA_STATUS_KEYS = ("quotaStatus", "quota_status", "status", "health",
                      "level")
_UNLIMITED_WORDS = ("UNLIMITED", "UNLIMITED_PLAN", "NO_LIMIT", "INFINITE")


def _dicts(obj, depth=0, seen=None, budget=None):
    """Dicts inside obj, wrapper/subscription keys first, bounded."""
    if seen is None:
        seen, budget = set(), [200]
    if depth > 8 or budget[0] <= 0 or not isinstance(obj, (dict, list)):
        return
    if isinstance(obj, list):
        for item in obj[:20]:
            yield from _dicts(item, depth + 1, seen, budget)
        return
    if id(obj) in seen:
        return
    seen.add(id(obj))
    budget[0] -= 1
    yield obj
    keys = [k for k in (*_WRAPPER_KEYS, *_SUB_KEYS, *_USAGE_KEYS)
            if k in obj]
    keys += [k for k in obj if k not in keys]
    for key in keys:
        yield from _dicts(obj.get(key), depth + 1, seen, budget)


def _is_usage_like(d):
    return isinstance(d, dict) and any(
        k in d for k in (*_PERCENT_KEYS, *_REMAINING_KEYS, *_RESET_KEYS,
                         "quotaStatus", "quota_status", "quotaState",
                         "isUnlimited", "unlimited"))


def _is_subscription_like(d):
    if not isinstance(d, dict):
        return False
    keys = ("tier", "plan", "tierCode", "planCode", "plan_code",
            "statusSubtitle", "periodLabel", "topupTotal",
            "topupBalance", *_USAGE_KEYS)
    return any(k in d for k in keys) or _is_usage_like(d)


def _find_subscription(payload):
    if not isinstance(payload, dict):
        return {}
    for d in _dicts(payload):
        for key in _SUB_KEYS:
            if isinstance(d.get(key), dict) and d[key]:
                return d[key]
    for d in _dicts(payload):
        if _is_subscription_like(d):
            return d
    return {}


def _usage_dicts(sub, payload):
    """Usage/quota/limits dicts, most specific first, deduplicated."""
    out, seen = [], set()

    def add(d, depth=0):
        if not isinstance(d, dict) or id(d) in seen or depth > 3:
            return
        seen.add(id(d))
        # A nested current/weekly/quota object is more specific than
        # its container; both stay readable for field lookup.
        for key in ("current", "weekly", "monthly", "period", *_USAGE_KEYS):
            if isinstance(d.get(key), dict):
                add(d[key], depth + 1)
        if _is_usage_like(d) or any(k in d for k in _STATE_KEYS):
            out.append(d)

    for context in (sub, payload):
        if isinstance(context, dict):
            for key in _USAGE_KEYS:
                if isinstance(context.get(key), dict):
                    add(context[key])
    if not out:
        for d in _dicts(payload):
            if _is_usage_like(d):
                add(d)
                break
    if isinstance(sub, dict) and _is_usage_like(sub):
        add(sub)
    return out


def _first(dicts, keys):
    """(found, value) for the first key present in any dict."""
    for d in dicts:
        if not isinstance(d, dict):
            continue
        for key in keys:
            if key in d and d[key] is not None:
                return True, d[key]
    # Present-but-null still counts as found (explicit null percent).
    for d in dicts:
        if isinstance(d, dict) and any(k in d for k in keys):
            return True, None
    return False, None


def _number(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        text = value.strip().rstrip("%").strip()
        try:
            return float(text) if "." in text else int(text)
        except ValueError:
            return None
    return None


def _epoch(value):
    number = _number(value)
    if number is not None:
        # Milliseconds since epoch read as seconds would land in 55000.
        return number / 1000 if number > 10_000_000_000 else number
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(
                value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    return None


def _text(value):
    return value.strip() if isinstance(value, str) and value.strip() else None


def _bool(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in ("true", "false"):
        return value.strip().lower() == "true"
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    return None


def _normalize_word(value):
    text = _text(value)
    if not text:
        return None
    word = re.sub(r"[\s-]+", "_", text).upper()
    return word if re.fullmatch(r"[A-Z0-9_]+", word) else text


def _payload_error_info(payload):
    """Classify a success=false / error payload, or None if not one.

    Only the sanitized server code is reported; the raw message is
    used for classification and never surfaced (it can echo input).
    """
    if not isinstance(payload, dict):
        return None
    contexts = [payload]
    for key in _WRAPPER_KEYS:
        if isinstance(payload.get(key), dict):
            contexts.append(payload[key])
    failed = any(d.get("success") is False or d.get("ok") is False
                 for d in contexts)
    error_obj = None
    for d in contexts:
        for key in ("error", "errors"):
            if d.get(key):
                error_obj = d[key]
                break
        if error_obj:
            break
    if not failed and not error_obj:
        return None
    if isinstance(error_obj, list):
        error_obj = error_obj[0] if error_obj else None
    code = message = None
    status = None
    if isinstance(error_obj, dict):
        code = _text(error_obj.get("code")) or _text(error_obj.get("type"))
        message = _text(error_obj.get("message")) or _text(
            error_obj.get("detail"))
        status = _number(error_obj.get("status")) or _number(
            error_obj.get("statusCode"))
    elif isinstance(error_obj, str):
        message = error_obj
    for d in contexts:
        code = code or _text(d.get("code")) or _text(d.get("errorCode"))
        status = status or _number(d.get("status")) or _number(
            d.get("statusCode"))
    safe_code = code if code and re.fullmatch(
        r"[A-Za-z0-9_.\-]{1,64}", code) else None
    haystack = f"{code or ''} {message or ''}".lower()
    status = int(status) if status else None
    if status in (401, 403) or re.search(
            r"unauth|forbidden|login|session.*(expired|invalid)|"
            r"invalid.*(cookie|token|session)|\bauth\b", haystack):
        return {"code": "payload_auth_refused", "stage": "http",
                "status": status, "auth": True,
                "detail": "server action refused the login"
                          + (f" ({safe_code})" if safe_code else "")}
    if status == 429 or re.search(r"rate.?limit|too many", haystack):
        return {"code": "payload_rate_limited", "stage": "http",
                "status": 429, "rate_limited": True,
                "detail": "server action rate-limited the usage read"}
    if re.search(r"server.?action|action.*(not found|stale|invalid)|"
                 r"stale|not.?found|unknown action", haystack):
        return {"code": "payload_stale_action", "stage": "parse",
                "status": status or 200,
                "detail": "server action reported a stale/unknown action"
                          + (f" ({safe_code})" if safe_code else "")}
    return {"code": "payload_error", "stage": "parse",
            "status": status or 200,
            "detail": "server action returned success=false"
                      + (f" ({safe_code})" if safe_code else "")}


def map_usage(payload):
    if not isinstance(payload, dict):
        payload = {}
    sub = _find_subscription(payload)
    usage_dicts = _usage_dicts(sub, payload)
    contexts = [sub, payload, *usage_dicts]

    tier = {}
    tier_text = None
    for context in (sub, payload):
        if not isinstance(context, dict):
            continue
        for key in ("tier", "plan", "planInfo", "tierInfo", "product",
                    "package"):
            value = context.get(key)
            if isinstance(value, dict) and value:
                tier = value
                break
            if _text(value):
                tier_text = _text(value)
                break
        if tier or tier_text:
            break
    _found, plan = _first([tier], ("name", "displayName", "label", "title"))
    plan = _text(plan) or tier_text
    if not plan:
        _found, plan = _first([sub, payload],
                              ("planName", "plan_name", "tierName",
                               "subscriptionName"))
        plan = _text(plan)
    _found, plan_code = _first(
        [tier, sub, payload],
        ("tierCode", "planCode", "plan_code", "code", "sku", "tierId",
         "planId", "id"))
    plan_code = _text(plan_code) if isinstance(plan_code, str) else None
    if not plan_code and tier_text and re.fullmatch(r"[A-Z0-9_]+", tier_text):
        plan_code = tier_text
    _found, is_paid = _first([tier, sub, payload],
                             ("isPaid", "is_paid", "paid", "isPremium"))
    is_paid = _bool(is_paid)

    _found, percent_raw = _first(usage_dicts + [sub], _PERCENT_KEYS)
    percent = _number(percent_raw)
    if percent is None:
        _found, remaining = _first(usage_dicts + [sub], _REMAINING_KEYS)
        remaining = _number(remaining)
        if remaining is not None:
            percent = 100 - remaining
    _found, state_raw = _first(usage_dicts + [sub], _STATE_KEYS)
    state = _normalize_word(state_raw)
    _found, quota_raw = _first(usage_dicts + [sub], _QUOTA_STATUS_KEYS)
    quota_status = _normalize_word(quota_raw)
    # A lone status=SUFFICIENT is a quota status, not a state; a lone
    # status=UNLIMITED/METERED is a state. Keep both fields honest.
    if state and state not in ("UNLIMITED", "METERED", "LIMITED",
                               "EXHAUSTED", "ACTIVE", "TRIALING",
                               "PAST_DUE", "CANCELLED", "CANCELED") \
            and quota_status == state:
        state = None
    _found, unlimited_raw = _first(
        usage_dicts + [sub], ("isUnlimited", "unlimited", "noLimit"))
    explicit_unlimited = _bool(unlimited_raw) is True \
        or state in _UNLIMITED_WORDS or quota_status in _UNLIMITED_WORDS
    if explicit_unlimited and percent is None:
        state = state or "UNLIMITED"
        quota_status = quota_status or "UNLIMITED"
    # Known only with a real percent or an explicit unlimited marker:
    # METERED/SUFFICIENT with percent null is unknown, not unlimited.
    quota_known = percent is not None or explicit_unlimited

    _found, resets_raw = _first(usage_dicts + [sub], _RESET_KEYS)
    _found, period_label = _first(
        contexts, ("statusSubtitle", "periodLabel", "period_label",
                   "subtitle", "resetLabel", "usageLabel"))
    topup = {}
    for context in (sub, payload):
        if isinstance(context, dict) and isinstance(
                context.get("topup"), dict):
            topup = context["topup"]
            break
    _found, extra_total = _first(
        [sub, payload],
        ("topupTotal", "extraTokensTotal", "extra_tokens_total"))
    if not _found:
        _found, extra_total = _first([topup], ("total", "topupTotal"))
    _found, extra_balance = _first(
        [sub, payload],
        ("topupBalance", "extraTokensBalance", "extra_tokens_balance"))
    if not _found:
        _found, extra_balance = _first([topup], ("balance", "topupBalance"))
    _found, extra_label = _first(
        [sub, payload], ("topupRowValueLabel", "extraTokensLabel"))
    if not _found:
        _found, extra_label = _first([topup], ("label",))
    identity_name = identity_email = None
    for d in _dicts(payload):
        for key in ("user", "account", "profile", "identity"):
            who = d.get(key)
            if isinstance(who, dict):
                identity_name = identity_name or _text(
                    who.get("name")) or _text(who.get("displayName"))
                identity_email = identity_email or _text(who.get("email"))
    return {
        "plan": plan,
        "plan_code": plan_code,
        "is_paid": is_paid,
        "state": state,
        "percent_used": percent,
        "quota_known": quota_known,
        "resets_at": _epoch(resets_raw),
        "quota_status": quota_status,
        "period_label": _text(period_label),
        "extra_tokens_total": _number(extra_total),
        "extra_tokens_balance": _number(extra_balance),
        "extra_tokens_left_label": _text(extra_label),
        "identity_name": identity_name,
        "identity_email": identity_email,
        "checked_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }


def _safe_keys(d):
    if not isinstance(d, dict):
        return []
    return [k for k in d
            if isinstance(k, str)
            and re.fullmatch(r"[A-Za-z0-9_.\-]{1,64}", k)][:30]


def _payload_shape(payload):
    """Key names only (no values) to diagnose shape drift safely."""
    sub = _find_subscription(payload) if isinstance(payload, dict) else {}
    usage_dicts = _usage_dicts(sub, payload) if isinstance(payload, dict) else []
    return {"payload_keys": _safe_keys(payload),
            "subscription_keys": _safe_keys(sub),
            "usage_keys": _safe_keys(usage_dicts[0]) if usage_dicts else []}


def _candidate_score(payload):
    if not isinstance(payload, dict):
        return -1
    sub = _find_subscription(payload)
    if sub:
        score = 3
        if map_usage(payload).get("quota_known"):
            score += 3
        if payload.get("success") is True or payload.get("ok") is True:
            score += 1
        return score
    if _payload_error_info(payload):
        return 1
    if payload.get("success") is True or payload.get("ok") is True:
        return 2
    return -1


def parse_action_result(text):
    """The subscription payload out of an RSC reply, or None.

    Accepts RSC `N:{...}` lines, a bare JSON body, JSON nested under
    data/result wrappers, a JSON-encoded string, and success=false
    error payloads (returned so the caller can classify them). When
    several lines parse, the one with known quota wins over a
    plan-only or error line.
    """
    best, best_score = None, -1

    def consider(obj, depth=0):
        nonlocal best, best_score
        if depth > 3:
            return
        if isinstance(obj, str):
            stripped = obj.strip()
            if stripped[:1] in "{[":
                try:
                    consider(json.loads(stripped), depth + 1)
                except ValueError:
                    pass
            return
        if isinstance(obj, list):
            for item in obj[:20]:
                consider(item, depth + 1)
            return
        if isinstance(obj, dict):
            score = _candidate_score(obj)
            if score > best_score:
                best, best_score = obj, score

    raw = str(text or "")
    stripped = raw.strip()
    if stripped[:1] in "{[":
        try:
            consider(json.loads(stripped))
        except ValueError:
            pass
    for line in raw.split("\n"):
        line = line.strip()
        match = re.match(r"^[0-9A-Za-z]+:(.*)$", line)
        body = match[1] if match else line
        if body[:1] not in "{[\"":
            continue
        try:
            consider(json.loads(body))
        except ValueError:
            continue
    return best


def _usage_from_page_text(text):
    """Known-quota usage rendered into a page/RSC payload, or None.

    The settings modal's server components can carry the same
    subscription object the action returns, embedded in the flight
    payload (self.__next_f.push strings, __NEXT_DATA__, or plain
    RSC lines). Reading it needs no action id at all, so it is the
    hash-independent fallback when every candidate 409s. Only a
    quota-known mapping counts; a plan-only mention is not quota.
    """
    raw = str(text or "")
    if not raw or not re.search(r"subscription|percentUsed|quota",
                                raw, re.I):
        return None
    variants = [raw, html_lib.unescape(raw)]
    # Flight push strings are JSON-escaped RSC text; decode the
    # quoted strings that follow each push( marker.
    for match in re.finditer(r"__next_f\.push", raw):
        window = raw[match.start():match.start() + 200000]
        for _pos, value in _quoted_strings(window):
            if "subscription" in value or "percentUsed" in value:
                variants.append(value)
                variants.append(value.replace("\\n", "\n"))
                break
    for match in re.finditer(
            r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>',
            raw, re.S | re.I):
        variants.append(match.group(1))
    variants.append(raw.replace('\\"', '"'))
    for variant in variants:
        payload = parse_action_result(variant)
        if payload is None:
            continue
        usage = map_usage(payload)
        if usage.get("quota_known"):
            return usage
    return None


# -- action-id discovery ----------------------------------------------------

def _quoted_strings(text):
    """(offset, value) for single/double/backtick strings in JS text."""
    out = []
    pattern = re.compile(
        r"""'(?:\\.|[^'\\\n])*'|"(?:\\.|[^"\\\n])*"|`(?:\\.|[^`\\])*`""")
    for match in pattern.finditer(text):
        raw = match.group(0)[1:-1]
        value = raw.replace("\\/", "/").replace('\\"', '"') \
            .replace("\\'", "'").replace("\\\\", "\\")
        out.append((match.start(), value))
    return out


def _hash_like(value):
    if not isinstance(value, str) or value == "fetchSubscriptionAction":
        return False
    if re.fullmatch(r"[0-9a-fA-F]{16,64}", value):
        return True
    return bool(re.fullmatch(r"[A-Za-z0-9_\-]{24,64}", value)
                and any(c.isdigit() for c in value)
                and any(c.isalpha() for c in value))


_ACTION_NOUNS = ("subscription", "usage", "quota", "billing", "plan",
                 "entitlement", "membership", "account", "settings",
                 "profile")
_ACTION_READ_VERBS = ("fetch", "get", "load", "read", "query", "check",
                      "refresh", "retrieve")
_ACTION_MUTATIONS = ("cancel", "update", "delete", "create", "purchase",
                     "checkout", "upgrade", "downgrade", "manage", "portal",
                     "change", "toggle", "redeem", "apply", "pause",
                     "resume", "revoke", "remove", "start", "stop", "open",
                     "pay", "subscribe", "unsubscribe")


def _action_name_score(name):
    """How likely an export name is the read-only subscription action.

    The exact historical name wins; a renamed action is recognised
    semantically (read verb + subscription/usage/quota/billing/plan
    noun, e.g. fetchSubscriptionUsageAction). Mutation-shaped names
    (cancelSubscriptionAction, openBillingPortalAction, ...) score 0:
    discovery must never POST to an action that changes anything.
    """
    if not isinstance(name, str) or not name:
        return 0
    if name == "fetchSubscriptionAction":
        return 100
    tokens = [t.lower() for t in re.findall(
        r"[A-Z]+(?![a-z])|[A-Z][a-z0-9]*|[a-z]+|[0-9]+", name)]
    strong = ("subscription", "usage", "quota", "billing", "plan",
              "entitlement", "membership")
    if not any(t in _ACTION_NOUNS for t in tokens):
        return 0
    if any(t in _ACTION_MUTATIONS for t in tokens):
        return 0
    if any(t in _ACTION_READ_VERBS for t in tokens):
        return 80 if any(t in strong for t in tokens) else 60
    if "action" in tokens:
        return 65 if any(t in strong for t in tokens) else 45
    return 0


def _call_spans(js):
    """(start, end) of each server-reference call, paren-balanced.

    Binding the hash to the name inside the same call matters: a
    settings chunk holds many createServerReference calls, and the
    hash nearest the name in a loose window can be the *next*
    action's id, which then 409s when POSTed.
    """
    spans = []
    for match in re.finditer(
            # (0, x.createServerReference)(args) is the usual webpack/
            # turbopack spelling: the call paren follows a close paren.
            r"(?:createServerReference|registerServerReference|"
            r"createBoundServerReference)\s*\)?\s*\(", js):
        start = match.start()
        depth = 0
        quote = None
        i = match.end() - 1
        while i < len(js) and i - start < 4000:
            ch = js[i]
            if quote:
                if ch == "\\":
                    i += 1
                elif ch == quote:
                    quote = None
            elif ch in "\"'`":
                quote = ch
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    spans.append((start, i + 1))
                    break
            i += 1
    return spans


def _id_like(value):
    """Action-id-shaped string inside a named server-reference call.

    Wider than _hash_like: current bundles may use longer ids or a
    base64url-ish charset. Only trusted inside a call that also
    names the action, never as a loose window guess.
    """
    return isinstance(value, str) and 16 <= len(value) <= 128 \
        and bool(re.fullmatch(r"[A-Za-z0-9_.$\-]+", value)) \
        and any(c.isdigit() for c in value)


def _extract_candidates(js, source="chunk", stats=None):
    """Ranked action-id candidates from one chunk/page text.

    Each candidate is {id, name, score, source}: exact-name
    createServerReference calls first, then semantic renames, then
    manifest/RSC spellings ({"name": "hash"}, $ACTION_ID_<hash> near
    subscription wording, an identifier assignment whose call dropped
    the name argument, an unnamed reference next to the
    includeAgreement call site). Callers try them in order, so one
    wrong pick answering 409 no longer ends recovery. `stats`, when
    given, accumulates server_references_found /
    named_references_found / reference_names / exact_action_name_seen
    so a zero-candidate discovery says whether references existed
    at all (parse drift) or the chunk simply was not scanned.
    """
    if not js:
        return []
    found = {}

    def add(action_id, name, score):
        if not action_id or score <= 0:
            return
        old = found.get(action_id)
        if old is None or score > old["score"]:
            found[action_id] = {"id": action_id, "name": name,
                                "score": score, "source": source}

    strings = _quoted_strings(js)
    spans = _call_spans(js)
    if stats is not None:
        stats["server_references_found"] = \
            stats.get("server_references_found", 0) + len(spans)
        if "fetchSubscriptionAction" in js:
            stats["exact_action_name_seen"] = True
    # Concatenated ids: "406cd444" + "41421b58..." inside a call.
    concat = []
    for match in re.finditer(
            r'"([A-Za-z0-9_.$\-]{4,64})"\s*\+\s*"([A-Za-z0-9_.$\-]{4,64})"',
            js):
        joined = match.group(1) + match.group(2)
        if _id_like(joined):
            concat.append((match.start(), joined))
    # 1. Inside a server-reference call: name and hash bound together.
    for start, end in spans:
        inside = [(pos, value) for pos, value in strings
                  if start <= pos < end]
        inside += [(pos, value) for pos, value in concat
                   if start <= pos < end]
        names = [(pos, value, _action_name_score(value))
                 for pos, value in inside if _action_name_score(value)]
        if stats is not None:
            named = [value for _pos, value in inside
                     if re.fullmatch(r"[A-Za-z_$][\w$]*Action", value or "")]
            if named:
                stats["named_references_found"] = \
                    stats.get("named_references_found", 0) + 1
                known = stats.setdefault("reference_names", [])
                for value in named:
                    if value not in known and len(known) < 24:
                        known.append(value)
        hashes = [(pos, value) for pos, value in inside
                  if _hash_like(value) or _id_like(value)]
        # Prefer hash-shaped over merely id-shaped strings.
        hashes.sort(key=lambda item: not _hash_like(item[1]))
        if not hashes:
            continue
        if names:
            pos, name, score = max(names, key=lambda item: item[2])
            hashes.sort(key=lambda item: (not _hash_like(item[1]),
                                          -len(item[1]),
                                          abs(item[0] - pos)))
            add(hashes[0][1], name, score)
            continue
        # The name argument was dropped; the assignment target just
        # before the call still names the action.
        before = js[max(0, start - 200):start]
        idents = [(m.start(), m.group(1)) for m in re.finditer(
            r"([A-Za-z_$][\w$]*)\s*=(?!=)", before)
            if _action_name_score(m.group(1))]
        if idents:
            _pos, name = idents[-1]
            add(hashes[0][1], name, _action_name_score(name) - 10)
            continue
        # Unnamed minified reference: only trusted next to the
        # includeAgreement call-site argument, which is unique to
        # this action's invocation, or as the sole reference in a
        # chunk full of quota vocabulary.
        window = js[max(0, start - 600):end + 600]
        if "includeAgreement" in window:
            add(hashes[0][1], None, 62)
        elif len(spans) == 1 and re.search(
                r"percentUsed|topupBalance|statusSubtitle|quotaStatus",
                js):
            add(hashes[0][1], None, 58)
    # 2. Manifest / object spellings near a recognised name.
    name_hits = [(pos, value) for pos, value in strings
                 if _action_name_score(value)]
    for match in re.finditer(
            r"[A-Za-z_$][\w$]*(?:Subscription|Usage|Quota|Billing|Plan|"
            r"Entitlement|Membership)[\w$]*", js):
        if _action_name_score(match.group(0)):
            name_hits.append((match.start(), match.group(0)))
    for pos, name in name_hits:
        window = js[max(0, pos - 350):pos + 350]
        for hpos, value in strings:
            if abs(hpos - pos) > 350 or not _hash_like(value):
                continue
            if any(start <= hpos < end for start, end in spans):
                continue
            if "ServerReference" not in window \
                    and "$ACTION_ID_" not in window \
                    and not re.fullmatch(r"[0-9a-fA-F]{32,64}", value):
                continue
            add(value, name, _action_name_score(name) - 15
                - abs(hpos - pos) // 100)
    # 3. RSC payload markers near subscription wording.
    for match in re.finditer(r"\$ACTION_ID_([0-9a-fA-F]{16,64})", js):
        window = js[max(0, match.start() - 350):match.start() + 350]
        if re.search(r"subscription|usage|quota|billing", window, re.I):
            add(match.group(1), None, 55)
    return sorted(found.values(), key=lambda c: -c["score"])


def _extract_action_id(js):
    """The best fetchSubscriptionAction id from a chunk, or None."""
    candidates = _extract_candidates(js)
    return candidates[0]["id"] if candidates else None


def _resolve_chunk_url(raw, dpl_suffix=""):
    raw = str(raw or "").replace("\\/", "/").strip().split("#", 1)[0]
    if not raw:
        return None
    if "://" not in raw and not raw.startswith(("//", "/")):
        # A bare Next chunk reference: static/... and chunks/... are
        # relative to /_next/, not to the page path.
        path, sep, query = raw.partition("?")
        bare = path
        while bare.startswith(("./", "../")):
            bare = bare.split("/", 1)[1]
        if bare.startswith("static/"):
            path = "/_next/" + bare
        elif bare.startswith("_next/"):
            path = "/" + bare
        elif bare.startswith("chunks/"):
            path = "/_next/static/" + bare
        raw = path + (sep + query if sep else "")
    url = urljoin(USAGE_URL, raw)
    if urlsplit(url).scheme not in ("http", "https"):
        return None
    if dpl_suffix and "/immutable/" not in url and "dpl=" not in url:
        url += ("&" if "?" in url else "?") + dpl_suffix.lstrip("?")
    return url


def _raw_chunk_paths(text):
    """Chunk paths anywhere in text, incl. RSC-escaped spellings.

    Flight payloads embed chunk URLs escaped (\\/_next\\/static\\/...)
    inside a larger string, where quoted-string extraction sees only
    the outer blob; a raw path scan over the unescaped text finds
    them regardless of quoting.
    """
    plain = (text or "").replace("\\\\/", "/").replace("\\/", "/") \
        .replace("\\u002F", "/").replace("\\u002f", "/") \
        .replace("&amp;", "&")
    out = []
    for match in re.finditer(
            r"(?:/_next/static/|_next/static/|static/|chunks/)"
            r"[A-Za-z0-9._\-/%\[\]()~+]+?\.m?js"
            r"(?:\?[A-Za-z0-9._\-=&%]+)?", plain):
        if match.group(0) not in out:
            out.append(match.group(0))
    return out


def _webpack_chunk_paths(js):
    """Lazy chunk paths a webpack runtime builds from id/name/hash maps.

    The runtime chunk holds no literal lazy filenames, only
    `static/chunks/" + id + "." + {123: "abc"}[id] + ".js"` plus
    name/hash maps; reconstruct the plausible filenames from the
    maps. Only runs on runtime-shaped chunks, and the scan's visited
    cap bounds how many wrong guesses get fetched.
    """
    if "static/chunks/" not in (js or ""):
        return []
    if "__webpack" not in js and ".u=" not in js and ".u =" not in js \
            and 'static/chunks/"+' not in js and "static/chunks/'+ " not in js:
        return []
    by_key = {}
    for key, value in re.findall(
            r'"?(\d+|[A-Za-z0-9_\-/]{1,60})"?\s*:\s*"([A-Za-z0-9_\-/]{2,80})"',
            js):
        if "static" in value or value.endswith((".js", ".css")):
            continue
        by_key.setdefault(key, [])
        if value not in by_key[key]:
            by_key[key].append(value)
    out = []
    for key, values in by_key.items():
        names = [key, *values]
        for name in names:
            for value in values:
                if name == value:
                    continue
                path = f"static/chunks/{name}.{value}.js"
                if path not in out:
                    out.append(path)
        if len(out) >= 160:
            break
    return out[:160]


def _lazy_chunk_urls(js, dpl_suffix):
    out = []
    seen_paths = set()

    def add(raw):
        url = _resolve_chunk_url(raw, dpl_suffix)
        if not url:
            return
        # The raw-path scan re-finds script-tag chunks host-less;
        # one fetch per path is enough.
        parts = urlsplit(url)
        key = parts.path + ("?" + parts.query if parts.query else "")
        if key not in seen_paths:
            seen_paths.add(key)
            out.append(url)

    for _pos, value in _quoted_strings(js or ""):
        path = value.split("?", 1)[0].split("#", 1)[0]
        if not path.endswith((".js", ".mjs")):
            continue
        if not any(marker in path for marker in
                   ("chunks/", "static/", "_next/")):
            continue
        add(value)
    for raw in _raw_chunk_paths(js):
        add(raw)
    for raw in _webpack_chunk_paths(js):
        add(raw)
    return out


def _script_urls(html):
    """Script/preload chunk URLs from the page, resolved and deduped.

    Relative, root-relative, protocol-relative, absolute, query-string
    and RSC-embedded spellings all resolve against the page URL.
    """
    out = []
    seen_paths = set()

    def add(raw):
        if not raw:
            return
        path = raw.split("?", 1)[0].split("#", 1)[0]
        if not path.endswith((".js", ".mjs")):
            return
        url = _resolve_chunk_url(raw)
        if not url:
            return
        parts = urlsplit(url)
        key = parts.path + ("?" + parts.query if parts.query else "")
        if key not in seen_paths:
            seen_paths.add(key)
            out.append(url)

    for match in re.finditer(
            r"""<(?:script|link)\b[^>]*?\b(?:src|href)\s*=\s*"""
            r"""(?:"([^"]+)"|'([^']+)'|([^\s>]+))""", html or "",
            re.IGNORECASE):
        add(next(group for group in match.groups() if group))
    for _pos, value in _quoted_strings(html or ""):
        if "chunks/" in value or "_next/static" in value:
            add(value)
    for raw in _raw_chunk_paths(html):
        add(raw)
    return out


def _safe_deployment_id(value):
    """A deployment id safe to send as a header, or None."""
    if isinstance(value, str) and re.fullmatch(
            r"[A-Za-z0-9._\-]{1,128}", value.strip()):
        return value.strip()
    return None


def _deployment_id(html, srcs):
    """The page's deployment id (dpl), across spellings, or None."""
    from urllib.parse import unquote
    for src in srcs or []:
        match = re.search(r"[?&]dpl=([^&#\"']+)", src)
        if match and _safe_deployment_id(unquote(match.group(1))):
            return _safe_deployment_id(unquote(match.group(1)))
    text = html or ""
    for pattern in (r"""data-dpl-id=["']([^"']+)["']""",
                    r"""data-deployment-id=["']([^"']+)["']""",
                    r'"deploymentId"\s*:\s*"([^"]+)"',
                    r'"deployment_id"\s*:\s*"([^"]+)"',
                    r'"dpl"\s*:\s*"([^"]+)"',
                    r"\b(dpl_[A-Za-z0-9]{8,})\b"):
        match = re.search(pattern, text)
        if match and _safe_deployment_id(match.group(1)):
            return _safe_deployment_id(match.group(1))
    return None


def _usage_timed_out(diag=None, stage="http"):
    return UsageUnavailable(
        "Muse usage request timed out", code="timeout", stage=stage,
        status=None, detail=f"usage {stage} step exceeded the overall "
                            "deadline",
        diagnostics=_snapshot(diag) if diag else None)


def _http_timeout(deadline, diag=None, stage="http", cap=HTTP_TIMEOUT):
    """HTTP timeout shrunk to the overall deadline's remainder."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _usage_timed_out(diag, stage)
    return min(cap, remaining)


def _check_deadline(deadline, diag=None, stage="http"):
    if deadline is not None and time.monotonic() > deadline:
        raise _usage_timed_out(diag, stage)


def _rank_candidates(candidates):
    """Dedupe by id (best score wins), best first."""
    best = {}
    for cand in candidates or []:
        old = best.get(cand["id"])
        if old is None or cand["score"] > old["score"]:
            best[cand["id"]] = cand
    return sorted(best.values(), key=lambda c: -c["score"])


def _scan_chunks(http, urls, visited, lazy_out, dpl_suffix, deadline,
                 stats=None):
    # Settings/billing-shaped chunk names first: with 100+ scripts
    # on the page, an unprioritised scan hits the chunk cap before
    # ever reaching the chunk that holds the subscription action.
    def hint(url):
        path = urlsplit(url).path.lower()
        score = 0
        for word, weight in (("subscription", 50), ("billing", 45),
                             ("settings", 40), ("usage", 35),
                             ("quota", 35), ("account", 25),
                             ("modal", 20), ("plan", 15)):
            if word in path:
                score += weight
        return -score

    queue = []
    for url in sorted(urls, key=hint):
        if len(visited) >= MAX_SCANNED_CHUNKS:
            break
        # One fetch per chunk path: dpl/query variants of the same
        # chunk burned the scan budget on duplicates.
        key = urlsplit(url).path
        if key in visited:
            continue
        visited.add(key)
        queue.append(url)

    def fetch(url):
        timeout = min(HTTP_TIMEOUT, deadline - time.monotonic())
        if timeout <= 0:
            return ""
        if stats is not None:
            stats["chunks_scanned"] = stats.get("chunks_scanned", 0) + 1
        try:
            status, text = http("GET", url,
                                {"User-Agent": UA, "Referer": USAGE_URL},
                                None, timeout)
            return text if status == 200 else ""
        except Exception:
            return ""

    candidates = []
    for i in range(0, len(queue), CHUNK_BATCH):
        if time.monotonic() >= deadline:
            break
        batch = queue[i:i + CHUNK_BATCH]
        with ThreadPoolExecutor(max_workers=len(batch)) as pool:
            texts = list(pool.map(fetch, batch))
        for js in texts:
            if not js:
                continue
            candidates.extend(_extract_candidates(js, stats=stats))
            if lazy_out is not None:
                lazy_out.extend(_lazy_chunk_urls(js, dpl_suffix))
        # An exact-name candidate ends the scan (the rest of the
        # batch still contributed fallbacks); semantic-only hits
        # keep scanning, an exact one may sit in a later chunk.
        if any(c["score"] >= 100 for c in candidates):
            break
    return _rank_candidates(candidates)


def _discovery_error(code, stage, status, detail, auth=False,
                     rate_limited=False):
    return {"action_id": None, "candidates": [], "deployment_id": None,
            "code": code, "stage": stage,
            "status": status, "detail": detail, "auth": auth,
            "rate_limited": rate_limited}


def _discover_uncached(http, cookies, deadline, hard_deadline=None,
                       stats=None):
    """One discovery scan; returns a result dict, never raises for
    HTTP/auth/network outcomes (the caller builds its own error with
    its own cookie diagnostics, so a shared scan leaks nothing)."""
    stats = stats if stats is not None else {}
    stats.setdefault("chunks_scanned", 0)
    stats.setdefault("script_count", 0)
    stats.setdefault("page_status", None)
    stats.setdefault("page_usage", None)

    def result(payload):
        return {**payload, "chunks_scanned": stats["chunks_scanned"],
                "script_count": stats["script_count"],
                "page_status": stats["page_status"],
                "page_usage": stats.get("page_usage"),
                "page_usage_path": stats.get("page_usage_path"),
                "server_references_found":
                    stats.get("server_references_found", 0),
                "named_references_found":
                    stats.get("named_references_found", 0),
                "reference_names": list(stats.get("reference_names") or []),
                "exact_action_name_seen":
                    bool(stats.get("exact_action_name_seen")),
                "pages_scanned": list(stats.get("pages_scanned") or [])}

    if hard_deadline is not None and time.monotonic() > hard_deadline:
        return result(_discovery_error(
            "timeout", "discovery", None,
            "usage discovery exceeded the overall deadline"))
    timeout = min(HTTP_TIMEOUT, deadline - time.monotonic())
    if hard_deadline is not None:
        timeout = min(timeout, hard_deadline - time.monotonic())
    if timeout <= 0:
        code = "timeout" if hard_deadline is not None \
            and time.monotonic() > hard_deadline else "discovery_timeout"
        return result(_discovery_error(
            code, "discovery", None, "no time left for usage discovery"))
    # The subscription UI may live on its own route whose chunks
    # the home page never lists (117 scripts scanned, 0 candidates
    # on a real account). Load the settings/billing pages too and
    # scan their scripts first.
    page_urls = [USAGE_URL, *ALT_USAGE_URLS,
                 MUSE_ORIGIN + "/settings/billing"]
    srcs = []
    page_candidates = []
    dpl = None
    status = None
    for page_url in page_urls:
        remaining = deadline - time.monotonic()
        if hard_deadline is not None:
            remaining = min(remaining, hard_deadline - time.monotonic())
        if remaining <= 0:
            break
        try:
            page_status, html = http(
                "GET", page_url, _headers(cookies, url=page_url), None,
                min(8, remaining))
        except Exception as e:
            if page_url == USAGE_URL:
                if hard_deadline is not None and \
                        time.monotonic() > hard_deadline:
                    return result(_discovery_error(
                        "timeout", "discovery", None,
                        "usage discovery exceeded the overall deadline"))
                return result(_discovery_error(
                    "network_error", "discovery", None,
                    f"{type(e).__name__} while loading the page for "
                    "discovery"))
            continue
        if page_url == USAGE_URL:
            status = page_status
            stats["page_status"] = status
            if status in (401, 403):
                return result(_discovery_error(
                    "http_unauthorized" if status == 401
                    else "http_forbidden",
                    "discovery", status,
                    "login refused while loading the page for action "
                    "discovery", auth=True))
            if status == 429:
                return result(_discovery_error(
                    "http_rate_limited", "discovery", status,
                    "rate-limited while loading the page for action "
                    "discovery", rate_limited=True))
            if status != 200:
                code = "http_server_error" if status >= 500 else \
                    "discovery_http_error"
                return result(_discovery_error(
                    code, "discovery", status,
                    "page load for action discovery failed with "
                    f"HTTP {status}"))
        if page_status != 200:
            continue
        stats.setdefault("pages_scanned", []).append(
            urlsplit(page_url).path or "/")
        if stats.get("page_usage") is None:
            stats["page_usage"] = _usage_from_page_text(html)
            if stats["page_usage"] is not None:
                stats["page_usage_path"] = urlsplit(page_url).path or "/"
        page_srcs = _script_urls(html)
        # Settings-route scripts ahead of the home page's hundred.
        if page_url == USAGE_URL:
            srcs.extend(page_srcs)
        else:
            srcs = page_srcs + srcs
        dpl = dpl or _deployment_id(html, page_srcs)
        page_candidates.extend(
            {**c, "score": c["score"] - 5}
            for c in _extract_candidates(html, source="page",
                                         stats=stats))
        if stats.get("page_usage") is not None:
            break  # quota already in hand; no chunk scan needed
    stats["script_count"] = len(srcs)
    dpl_suffix = "?dpl=" + quote(dpl, safe="") if dpl else ""
    if stats.get("page_usage") is not None:
        return result({"action_id": None, "candidates": [],
                       "deployment_id": dpl, "code": None,
                       "stage": "discovery", "status": status,
                       "detail": None, "auth": False,
                       "rate_limited": False})

    visited = set()
    frontier = srcs
    candidates = []
    for hop in range(MAX_LAZY_HOPS + 1):
        if not frontier or len(visited) >= MAX_SCANNED_CHUNKS:
            break
        next_lazy = [] if hop < MAX_LAZY_HOPS else None
        candidates.extend(_scan_chunks(http, frontier, visited, next_lazy,
                                       dpl_suffix, deadline, stats))
        if hard_deadline is not None and time.monotonic() > hard_deadline:
            return result(_discovery_error(
                "timeout", "discovery", status,
                "usage discovery exceeded the overall deadline"))
        if any(c["score"] >= 100 for c in candidates):
            break
        frontier = next_lazy or []
    candidates = _rank_candidates([*candidates, *page_candidates])
    if candidates:
        return result({"action_id": candidates[0]["id"],
                       "candidates": candidates,
                       "deployment_id": dpl, "code": None,
                       "stage": "discovery", "status": status,
                       "detail": None, "auth": False,
                       "rate_limited": False})
    if time.monotonic() >= deadline:
        return result(_discovery_error(
            "discovery_timeout", "discovery", status,
            f"action discovery timed out after scanning "
            f"{stats['chunks_scanned']} chunks"))
    return result(_discovery_error(
        "action_not_found", "discovery", status,
        f"no subscription/usage action candidate found in "
        f"{stats['chunks_scanned']} scanned chunks "
        f"({stats['script_count']} scripts, "
        f"{stats.get('server_references_found', 0)} server references, "
        f"exact name seen: "
        f"{bool(stats.get('exact_action_name_seen'))})"))


def _discover_result(http, cookies, deadline, diag):
    """Singleflight discovery: concurrent accounts share one chunk scan.

    Bounded by the caller's overall deadline: a waiter whose own
    deadline passes raises a timeout instead of waiting out the
    owner's scan, and the scan itself leaves a reserve for the final
    action POST. Returns the result dict; auth/rate-limit outcomes
    are reported in it, not raised, so each caller raises with its
    own diagnostics.
    """
    global _inflight_discovery
    with _discovery_lock:
        if _inflight_discovery is not None:
            done, box = _inflight_discovery
            owner = False
        else:
            done, box = threading.Event(), {}
            _inflight_discovery = (done, box)
            owner = True
    if not owner:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not done.wait(remaining):
            raise _usage_timed_out(diag, "discovery")
        result = dict(box.get("result") or _discovery_error(
            "discovery_failed", "discovery", None,
            "shared action discovery produced no result"))
    else:
        try:
            now = time.monotonic()
            remaining = deadline - now
            if remaining <= 0:
                raise _usage_timed_out(diag, "discovery")
            reserve = min(5, remaining / 5)
            scan_deadline = min(now + DISCOVERY_TIMEOUT, deadline - reserve)
            result = _discover_uncached(
                http, cookies, scan_deadline, hard_deadline=deadline,
                stats={})
            box["result"] = result
        except UsageUnavailable as e:
            box["result"] = _discovery_error(
                e.code, "discovery", e.status, e.detail)
            raise
        except BaseException as e:  # never strand the waiters
            box["result"] = _discovery_error(
                "discovery_failed", "discovery", None,
                f"{type(e).__name__} during action discovery")
            raise
        finally:
            with _discovery_lock:
                _inflight_discovery = None
            done.set()
    diag["chunks_scanned"] = max(diag.get("chunks_scanned", 0),
                                 result.get("chunks_scanned") or 0)
    diag["script_count"] = result.get("script_count") or 0
    diag["discovery_status"] = result.get("page_status")
    diag["discovery_code"] = result.get("code")
    candidates = result.get("candidates") or []
    diag["candidates_found"] = len(candidates)
    diag["server_references_found"] = \
        result.get("server_references_found", 0)
    diag["named_references_found"] = \
        result.get("named_references_found", 0)
    diag["reference_names"] = list(result.get("reference_names") or [])
    diag["exact_action_name_seen"] = \
        bool(result.get("exact_action_name_seen"))
    diag["pages_scanned"] = list(result.get("pages_scanned") or [])
    if candidates and candidates[0].get("name"):
        diag["action_name"] = candidates[0]["name"]
    return result


def _discover(http, cookies, deadline=None):
    """Compat wrapper: the discovered id or None; AuthError if refused."""
    if deadline is None:
        deadline = time.monotonic() + USAGE_DEADLINE
    diag = _new_diagnostics(cookies)
    result = _discover_result(http, cookies, deadline, diag)
    if result.get("auth"):
        raise UsageAuthError(
            "Muse API unauthorized", code=result["code"],
            stage="discovery", status=result.get("status"),
            detail=result.get("detail"), diagnostics=diag)
    return result.get("action_id")


# -- the fetch itself --------------------------------------------------------

_DRIFT_CODES = {400: "http_bad_request", 404: "action_not_found",
                409: "stale_action_id", 410: "stale_action_id",
                422: "http_bad_request"}


def _fallback_score(usage):
    if not isinstance(usage, dict):
        return -1
    return sum(bool(usage.get(key)) for key in
               ("plan", "plan_code", "identity_name", "identity_email",
                "period_label", "quota_status", "state"))


def _read_usage(http, cookies, config_dir, deadline, diag,
                force_rediscover=False):
    tried = set()
    last_error = None
    fallback = None

    def note_fallback(usage):
        nonlocal fallback
        if isinstance(usage, dict) and (
                fallback is None
                or _fallback_score(usage) >= _fallback_score(fallback)):
            fallback = usage

    def finish(error):
        error.diagnostics = _snapshot(diag)
        if error.usage is None and fallback is not None:
            error.usage = fallback
        return error

    def attempt(action_id, source, deployment_id=None, name=None,
                url=USAGE_URL):
        """(usage, error): usage on known quota, else a drift error to
        retry past; fatal outcomes (auth/429/5xx/network/timeout)
        raise, with any earlier plan fallback attached."""
        nonlocal last_error
        tried.add(action_id)
        diag["action_source"] = source
        diag["action_id_prefix"] = _action_prefix(action_id)
        if name:
            diag["action_name"] = name
        diag["deployment_pinned"] = bool(
            _safe_deployment_id(deployment_id))
        record = {"source": source,
                  "action_id_prefix": _action_prefix(action_id),
                  "path": urlsplit(url).path or "/",
                  "deployment_pinned": bool(
                      _safe_deployment_id(deployment_id)),
                  "status": None, "outcome": None}
        if name:
            record["action_name"] = name
        diag["attempts"].append(record)
        try:
            timeout = _http_timeout(deadline, diag, "http")
            try:
                status, text = http(
                    "POST", url,
                    _headers(cookies, action_id, deployment_id, url=url),
                    ACTION_BODY, timeout)
            except UsageUnavailable:
                raise
            except Exception as e:
                _check_deadline(deadline, diag, "http")
                record["outcome"] = "network_error"
                raise UsageUnavailable(
                    "Muse usage request failed (network error)",
                    code="network_error", stage="http", status=None,
                    detail=f"{type(e).__name__} during the usage request",
                    diagnostics=_snapshot(diag))
            _check_deadline(deadline, diag, "http")
            record["status"] = status
            if status in (401, 403):
                record["outcome"] = "auth_refused"
                raise UsageAuthError(
                    "Muse API unauthorized",
                    code="http_unauthorized" if status == 401
                    else "http_forbidden",
                    stage="http", status=status,
                    detail=f"login refused by the usage action "
                           f"(HTTP {status}); sign in again and "
                           "rescan/import the account",
                    diagnostics=_snapshot(diag))
            if status == 429:
                record["outcome"] = "rate_limited"
                raise UsageUnavailable(
                    "Muse usage request failed (429)",
                    code="http_rate_limited", stage="http", status=429,
                    detail="rate-limited; wait before retrying quota",
                    diagnostics=_snapshot(diag))
            if status == 408:
                record["outcome"] = "http_timeout"
                raise UsageUnavailable(
                    "Muse usage request failed (408)",
                    code="http_timeout", stage="http", status=408,
                    detail="usage action timed out on the server side",
                    diagnostics=_snapshot(diag))
            if status >= 500:
                record["outcome"] = "server_error"
                raise UsageUnavailable(
                    f"Muse usage request failed ({status})",
                    code="http_server_error", stage="http", status=status,
                    detail=f"server error from the usage action "
                           f"(HTTP {status})",
                    diagnostics=_snapshot(diag))
            if status != 200:
                # 400/404/409/410/422/3xx and friends: the hash or the
                # request shape drifted. Invalidate and move on to the
                # next candidate / discovery, once.
                record["outcome"] = f"http_{status}"
                if _forget_action_id(config_dir, action_id):
                    diag["cache_invalidated"] = True
                code = _DRIFT_CODES.get(
                    status, "http_redirect" if 300 <= status < 400
                    else "http_error")
                error = UsageUnavailable(
                    f"Muse usage request failed ({status})",
                    code=code, stage="http", status=status,
                    detail=f"usage action answered HTTP {status}; the "
                           "action id may be stale",
                    diagnostics=_snapshot(diag))
                last_error = error
                return None, error
            payload = parse_action_result(text)
            if payload is None:
                record["outcome"] = "parse_failed"
                diag["response_kind"] = (
                    "html" if str(text).lstrip().startswith("<")
                    else "empty" if not str(text).strip() else "rsc")
                if _forget_action_id(config_dir, action_id):
                    diag["cache_invalidated"] = True
                error = UsageUnavailable(
                    "Muse usage response was not readable",
                    code="response_unreadable", stage="parse", status=200,
                    detail="HTTP 200 response carried no subscription "
                           "payload; the action id or payload shape "
                           "may have drifted",
                    diagnostics=_snapshot(diag))
                last_error = error
                return None, error
            diag.update(_payload_shape(payload))
            usage = map_usage(payload)
            problem = _payload_error_info(payload)
            if problem:
                record["outcome"] = problem["code"]
                if _fallback_score(usage) > 0:
                    note_fallback(usage)
                if problem.get("auth"):
                    raise UsageAuthError(
                        "Muse API unauthorized", code=problem["code"],
                        stage=problem["stage"], status=problem["status"],
                        detail=problem["detail"],
                        diagnostics=_snapshot(diag), usage=fallback)
                if problem.get("rate_limited"):
                    raise UsageUnavailable(
                        "Muse usage request failed (429)",
                        code=problem["code"], stage=problem["stage"],
                        status=429, detail=problem["detail"],
                        diagnostics=_snapshot(diag), usage=fallback)
                if _forget_action_id(config_dir, action_id):
                    diag["cache_invalidated"] = True
                error = UsageUnavailable(
                    "Muse usage response reported an error",
                    code=problem["code"], stage=problem["stage"],
                    status=problem["status"], detail=problem["detail"],
                    diagnostics=_snapshot(diag), usage=fallback)
                last_error = error
                return None, error
            if usage.get("quota_known"):
                record["outcome"] = "ok"
                # Only a known-quota success earns remembering; a
                # parse/quota-unknown hash must never be cached.
                _remember_action_id(config_dir, action_id, deployment_id)
                return usage, None
            record["outcome"] = "quota_unknown"
            note_fallback(usage)
            if _forget_action_id(config_dir, action_id):
                diag["cache_invalidated"] = True
            error = quota_unknown_error(usage, diagnostics=_snapshot(diag))
            last_error = error
            return None, error
        except UsageUnavailable as e:
            raise finish(e)

    def attempt_variants(action_id, source, deployment_id=None,
                         name=None, url=USAGE_URL):
        """Try one id unpinned, then pinned to the deployment.

        The connector never pins and works; a pin with the wrong
        deployment value can itself answer 409, so pinned-only
        attempts (the previous behaviour) could fail a good id.
        Conversely an unpinned POST can land on a newer deployment
        that dropped the id, so the pin stays as the second try.
        """
        pins = [None]
        if _safe_deployment_id(deployment_id):
            pins.append(deployment_id)
        for pin in pins:
            usage, _error = attempt(action_id, source,
                                    deployment_id=pin, name=name,
                                    url=url)
            if usage is not None:
                return usage
        return None

    def try_alt_paths(action_ids):
        """Historical endpoints, when / answered drift (404/409/405).

        The action lived on /settings/usage before settings moved
        into the root modal; if it moves back (or the root POST
        shape changes), the same id may answer there. Bounded:
        the best two ids, unpinned, only after drift statuses.
        """
        if last_error is None or last_error.status not in (404, 405, 409):
            return None
        seen = []
        for action_id, name in action_ids:
            if action_id and action_id not in seen:
                seen.append(action_id)
                for url in ALT_USAGE_URLS:
                    usage = attempt_variants(
                        action_id, "alt_path", name=name, url=url)
                    if usage is not None:
                        return usage
            if len(seen) >= 2:
                break
        return None

    def try_settings_page():
        """Quota from the settings RSC payload; no action id needed."""
        for url in ALT_USAGE_URLS:
            record = {"source": "page_rsc", "action_id_prefix": None,
                      "path": urlsplit(url).path or "/",
                      "deployment_pinned": False,
                      "status": None, "outcome": None}
            diag["attempts"].append(record)
            try:
                timeout = _http_timeout(deadline, diag, "http")
                headers = _headers(cookies, url=url)
                headers["Accept"] = "text/x-component"
                headers["RSC"] = "1"
                status, text = http("GET", url, headers, None, timeout)
            except UsageUnavailable:
                raise
            except Exception:
                record["outcome"] = "network_error"
                continue
            record["status"] = status
            if status in (401, 403):
                record["outcome"] = "auth_refused"
                raise finish(UsageAuthError(
                    "Muse API unauthorized",
                    code="http_unauthorized" if status == 401
                    else "http_forbidden",
                    stage="http", status=status,
                    detail="login refused by the settings page "
                           f"(HTTP {status}); sign in again and "
                           "rescan/import the account",
                    diagnostics=_snapshot(diag)))
            if status != 200:
                record["outcome"] = f"http_{status}"
                continue
            usage = _usage_from_page_text(text)
            if usage is not None:
                record["outcome"] = "ok"
                diag["action_source"] = "page_rsc"
                diag["action_id_prefix"] = None
                diag["deployment_pinned"] = False
                return usage
            record["outcome"] = "no_quota_in_payload"
        return None

    def discover():
        diag["discovery_attempted"] = True
        try:
            result = _discover_result(http, cookies, deadline, diag)
        except UsageUnavailable as e:
            raise finish(e)
        if result.get("auth") or result.get("rate_limited"):
            error_cls = UsageAuthError if result.get("auth") \
                else UsageUnavailable
            message = "Muse API unauthorized" if result.get("auth") \
                else f"Muse usage request failed ({result.get('status')})"
            raise finish(error_cls(
                message, code=result.get("code") or "discovery_failed",
                stage="discovery", status=result.get("status"),
                detail=result.get("detail"),
                diagnostics=_snapshot(diag)))
        return result

    def discovery_error(result):
        return UsageUnavailable(
            "Muse usage action id could not be discovered",
            code=result.get("code") or "action_not_found",
            stage="discovery", status=result.get("status"),
            detail=result.get("detail")
            or "fetchSubscriptionAction not found in the page chunks",
            diagnostics=_snapshot(diag))

    def try_discovered(result):
        """Try discovery's ranked candidates in order (bounded).

        One wrong pick answering 409 (a neighbouring action, a
        renamed export, deployment skew) moves to the next
        candidate instead of ending recovery.
        """
        deployment_id = result.get("deployment_id")
        # Quota rendered into the page payload needs no action id;
        # it outranks POSTing candidates that may all 409.
        page_usage = result.get("page_usage")
        if isinstance(page_usage, dict) and page_usage.get("quota_known"):
            diag["action_source"] = "page_rsc"
            diag["action_id_prefix"] = None
            diag["deployment_pinned"] = False
            diag["attempts"].append(
                {"source": "page_rsc", "action_id_prefix": None,
                 "path": result.get("page_usage_path") or "/",
                 "deployment_pinned": False,
                 "status": result.get("page_status"),
                 "outcome": "ok"})
            return page_usage
        attempts = 0
        for cand in result.get("candidates") or []:
            if cand["id"] in tried or attempts >= 6:
                continue
            attempts += 1
            usage = attempt_variants(cand["id"], "discovery",
                                     deployment_id=deployment_id,
                                     name=cand.get("name"))
            if usage is not None:
                return usage
        if result.get("candidates") and not attempts:
            diag["discovery_code"] = diag.get("discovery_code") \
                or "already_tried"
        return None

    if force_rediscover:
        # Ctrl+U: never try the possibly-rotten cached hash. Drop it,
        # discover first, and only then fall back to the built-in id.
        if _invalidate_action_cache(config_dir):
            diag["cache_invalidated"] = True
        result = discover()
        usage = try_discovered(result)
        if usage is not None:
            return usage
        if DEFAULT_ACTION_ID not in tried:
            usage = attempt_variants(
                DEFAULT_ACTION_ID, "builtin",
                deployment_id=result.get("deployment_id"))
            if usage is not None:
                return usage
        alt_ids = [(c["id"], c.get("name"))
                   for c in result.get("candidates") or []]
        alt_ids.append((DEFAULT_ACTION_ID, None))
        usage = try_alt_paths(alt_ids) or try_settings_page()
        if usage is not None:
            return usage
        raise finish(last_error or discovery_error(result))

    candidates = []
    cached_id = _cached_action_id(config_dir)
    if cached_id:
        candidates.append((cached_id, "cache",
                           _cached_deployment_id(config_dir)))
    if DEFAULT_ACTION_ID not in [c[0] for c in candidates]:
        candidates.append((DEFAULT_ACTION_ID, "builtin", None))
    for action_id, source, deployment_id in candidates:
        usage = attempt_variants(action_id, source,
                                 deployment_id=deployment_id)
        if usage is not None:
            return usage
    result = discover()
    usage = try_discovered(result)
    if usage is not None:
        return usage
    alt_ids = [(c["id"], c.get("name"))
               for c in result.get("candidates") or []]
    alt_ids += [(action_id, None) for action_id, _src, _dep in candidates]
    usage = try_alt_paths(alt_ids) or try_settings_page()
    if usage is not None:
        return usage
    # Surface the most specific failure (quota unknown with its plan
    # fallback, the drift status, the parse failure) enriched with
    # the discovery diagnostics, not a generic discovery miss.
    raise finish(last_error or discovery_error(result))


def fetch_account_usage(account_id, cookies, config_dir, http=None,
                        cache=True, timeout=None, force_rediscover=False):
    """Plan usage for one account; AuthError if the login was refused.

    Bounded by USAGE_DEADLINE seconds overall (candidate POSTs plus
    action-id discovery included): HTTP timeouts shrink to the time
    remaining and expiry raises UsageUnavailable(code="timeout").
    `cookies` is the account's cookie header string, kept whole; a
    missing/empty hatch_sess raises UsageAuthError(stage="cookies")
    before any fetch or cache read. `http` is injectable for tests:
    http(method, url, headers, body, timeout) -> (status, text).

    A quota-unknown payload is never cached and its hash is never
    remembered: other candidates/discovery are tried, and if quota
    stays unknown this raises UsageUnavailable(code="quota_unknown")
    with the mapped plan/identity fallback on `.usage`.
    `force_rediscover=True` (Ctrl+U) bypasses the usage cache and
    the remembered/file action hash, invalidates that hash cache,
    and discovers the current action id before any POST.
    """
    diag = _new_diagnostics(cookies, force_rediscover)
    if not diag["has_hatch_sess"]:
        raise UsageAuthError(
            "saved login has no hatch_sess cookie",
            code="missing_hatch_sess", stage="cookies", status=None,
            detail="saved login has no hatch_sess cookie; sign in "
                   "again in the account's Chrome profile, then "
                   "rescan/import it",
            diagnostics=diag)
    key = (config_dir, account_id)
    if cache and not force_rediscover:
        hit = cached_usage(account_id, config_dir)
        if hit is not None:
            diag["action_source"] = "usage_cache"
            diag["attempts"] = [{"source": "usage_cache",
                                 "action_id_prefix": None,
                                 "status": None,
                                 "outcome": "cache_hit"}]
            return {**hit, "diagnostics": _snapshot(diag)}
    deadline = time.monotonic() + (
        USAGE_DEADLINE if timeout is None else timeout)
    try:
        usage = _read_usage(http or _default_http, cookies, config_dir,
                            deadline, diag,
                            force_rediscover=force_rediscover)
    except UsageUnavailable as error:
        # A refresh failure (drift/network/quota-unknown, never a
        # refused login) serves the persisted last known-good
        # result marked stale for up to a day, instead of an error
        # loop. A forced rediscover still surfaces the real error
        # so Ctrl+U/doctor diagnostics stay honest.
        if force_rediscover or isinstance(error, UsageAuthError):
            raise
        stale, age = _last_good(config_dir, account_id)
        if stale is None:
            raise
        diag = error.diagnostics or diag
        diag["stale_last_good"] = True
        diag["stale_error_code"] = error.code
        diag["stale_error_status"] = error.status
        return {**stale, "stale": True,
                "stale_age_seconds": int(age),
                "diagnostics": _snapshot(diag)}
    _check_deadline(deadline, diag, "http")
    _remember_last_good(config_dir, account_id, usage)
    if cache and not (isinstance(usage, dict)
                      and usage.get("quota_known") is False):
        with _cache_lock:
            _cache[key] = (time.time(), dict(usage))
    # Real fetch diagnostics ride along on success (action source,
    # discovery scan, attempts); the cached copy stays plain.
    return {**usage, "diagnostics": _snapshot(diag)}
