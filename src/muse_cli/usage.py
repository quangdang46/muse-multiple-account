"""Per-account plan usage/quota, read the way the web app reads it.

Ported from muse-ai-connector's bridge/usage.mjs: POST the Next.js server
action `fetchSubscriptionAction` to https://muse.ai/ with the account's
cookies and parse the RSC (text/x-component) reply. The action id is a
content hash that rotates when the web bundle changes, so a stale id (409,
or a 200 we cannot parse) falls back to the built-in id and then to
discovery: scan the page's JS chunks for the createServerReference call
that names fetchSubscriptionAction, and remember the id that worked in
<config>/cache/usage-action.json.
"""
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from .gateway import AuthError

MUSE_ORIGIN = "https://muse.ai"
USAGE_URL = MUSE_ORIGIN + "/"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
DEFAULT_ACTION_ID = "406cd44441421b58cea8309747129141947de9f499"
ACTION_BODY = '[{"includeAgreement":true}]'
CACHE_TTL = 5 * 60          # seconds a usage result is reused per account
CHUNK_BATCH = 8             # chunk downloads in parallel during discovery
MAX_LAZY_HOPS = 3           # lazy chunk references followed from the page
MAX_SCANNED_CHUNKS = 240
DISCOVERY_TIMEOUT = 30      # seconds, whole discovery scan (within the
                            # overall deadline below, less a reserve for
                            # the final action POST)
HTTP_TIMEOUT = 15
USAGE_DEADLINE = 45         # seconds, whole fetch_account_usage call
                            # including candidate POSTs and discovery;
                            # every HTTP timeout shrinks to the time
                            # remaining, so quota cannot load forever

_cache = {}                 # (config_dir, account_id) -> (at, usage)
_cache_lock = threading.Lock()
_remembered_action_id = None
_discovery_lock = threading.Lock()
_inflight_discovery = None  # (done Event, box dict) while a scan runs


class UsageUnavailable(RuntimeError):
    pass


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


def _action_id_path(config_dir):
    return os.path.join(config_dir, "cache", "usage-action.json")


def _current_action_id(config_dir):
    global _remembered_action_id
    if _remembered_action_id:
        return _remembered_action_id
    try:
        with open(_action_id_path(config_dir)) as fh:
            saved = json.load(fh)
        if isinstance(saved, dict) and isinstance(saved.get("actionId"), str) \
                and saved["actionId"]:
            _remembered_action_id = saved["actionId"]
    except (OSError, ValueError):
        pass  # unreadable cache; fall back to the known id
    return _remembered_action_id or DEFAULT_ACTION_ID


def _remember_action_id(config_dir, action_id):
    global _remembered_action_id
    _remembered_action_id = action_id
    try:
        path = _action_id_path(config_dir)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump({"actionId": action_id}, fh)
        os.replace(tmp, path)
    except OSError:
        pass  # best effort


def _forget_action_id(config_dir, action_id):
    global _remembered_action_id
    if _remembered_action_id == action_id:
        _remembered_action_id = None
    try:
        with open(_action_id_path(config_dir)) as fh:
            saved = json.load(fh)
        if isinstance(saved, dict) and saved.get("actionId") == action_id:
            os.unlink(_action_id_path(config_dir))
    except (OSError, ValueError):
        pass  # best effort


def _headers(cookies, action_id=None):
    headers = {
        "User-Agent": UA,
        "Referer": USAGE_URL,
        "Origin": MUSE_ORIGIN,
        "sec-fetch-site": "same-origin",
        "sec-fetch-mode": "cors",
        "sec-fetch-dest": "empty",
    }
    if action_id:
        headers.update({"Accept": "text/x-component",
                        "Content-Type": "text/plain;charset=UTF-8",
                        "Next-Action": action_id})
    else:
        headers["Accept"] = "text/html,application/xhtml+xml"
    if cookies:
        headers["Cookie"] = cookies
    return headers


def parse_action_result(text):
    """The subscription payload out of an RSC reply, or None."""
    for line in str(text).split("\n"):
        match = re.match(r"^\d+:(.*)$", line.strip())
        if not match:
            continue
        try:
            parsed = json.loads(match[1])
        except ValueError:
            continue
        if isinstance(parsed, dict) and (parsed.get("subscription")
                                         or parsed.get("success") is True):
            return parsed
    return None


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def map_usage(payload):
    sub = payload.get("subscription") or {}
    tier = sub.get("tier") or {}
    usage = sub.get("usage") or {}
    return {
        "plan": tier.get("name"),
        "plan_code": tier.get("tierCode"),
        "is_paid": bool(tier.get("isPaid")),
        "state": usage.get("state"),
        # null means unlimited only when the payload actually carries
        # usage state; a missing/empty usage object is unknown, and
        # quota_known says which one this is.
        "percent_used": _number(usage.get("percentUsed")),
        "quota_known": bool(usage) and (
            "percentUsed" in usage or bool(usage.get("state"))
            or bool(usage.get("quotaStatus"))),
        "resets_at": _number(usage.get("resetsAt")),
        "quota_status": usage.get("quotaStatus"),
        "period_label": sub.get("statusSubtitle") or payload.get("statusSubtitle"),
        "extra_tokens_total": _number(sub.get("topupTotal")
                                      if sub.get("topupTotal") is not None
                                      else payload.get("topupTotal")),
        "extra_tokens_balance": _number(sub.get("topupBalance")
                                        if sub.get("topupBalance") is not None
                                        else payload.get("topupBalance")),
        "extra_tokens_left_label": sub.get("topupRowValueLabel")
        or payload.get("topupRowValueLabel"),
        "checked_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }


def _extract_action_id(js):
    match = re.search(r'createServerReference\)\("([0-9a-fA-F]+)"[^)]*?"fetchSubscriptionAction"', js)
    return match.group(1) if match else None


def _lazy_chunk_urls(js, dpl_suffix):
    out = []
    for match in re.finditer(
            r"""["']((?:/_next/)?static/(?:immutable/)?chunks/[0-9a-zA-Z._-]+\.js)["']""", js):
        raw = match.group(1)
        if not raw.startswith("/_next/"):
            raw = "/_next/" + raw
        suffix = "" if "/immutable/" in raw else dpl_suffix
        out.append(MUSE_ORIGIN + raw + suffix)
    return out


def _usage_timed_out():
    return UsageUnavailable("Muse usage request timed out")


def _http_timeout(deadline, cap=HTTP_TIMEOUT):
    """HTTP timeout shrunk to the overall deadline's remainder."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _usage_timed_out()
    return min(cap, remaining)


def _check_deadline(deadline):
    if deadline is not None and time.monotonic() > deadline:
        raise _usage_timed_out()


def _scan_chunks(http, urls, visited, lazy_out, dpl_suffix, deadline):
    queue = []
    for url in urls:
        if len(visited) >= MAX_SCANNED_CHUNKS:
            break
        if url in visited:
            continue
        visited.add(url)
        queue.append(url)

    def fetch(url):
        timeout = min(HTTP_TIMEOUT, deadline - time.monotonic())
        if timeout <= 0:
            return ""
        try:
            status, text = http("GET", url,
                                {"User-Agent": UA, "Referer": USAGE_URL},
                                None, timeout)
            return text if status == 200 else ""
        except Exception:
            return ""

    for i in range(0, len(queue), CHUNK_BATCH):
        if time.monotonic() >= deadline:
            return None
        batch = queue[i:i + CHUNK_BATCH]
        with ThreadPoolExecutor(max_workers=len(batch)) as pool:
            texts = list(pool.map(fetch, batch))
        for js in texts:
            if not js:
                continue
            hit = _extract_action_id(js)
            if hit:
                return hit
            if lazy_out is not None:
                lazy_out.extend(_lazy_chunk_urls(js, dpl_suffix))
    return None


def _discover_uncached(http, cookies, deadline, hard_deadline=None):
    # deadline bounds the scan itself; hard_deadline is the overall
    # fetch deadline, past which this is a timeout, not a miss.
    _check_deadline(hard_deadline)
    timeout = min(HTTP_TIMEOUT, deadline - time.monotonic())
    if hard_deadline is not None:
        timeout = min(timeout, hard_deadline - time.monotonic())
    if timeout <= 0:
        _check_deadline(hard_deadline)
        return None
    try:
        status, html = http("GET", USAGE_URL, _headers(cookies), None, timeout)
    except Exception:
        _check_deadline(hard_deadline)
        raise
    _check_deadline(hard_deadline)
    if status in (401, 403):
        raise AuthError("Muse API unauthorized")
    if status != 200:
        return None
    srcs = [m if m.startswith("http") else MUSE_ORIGIN + m
            for m in re.findall(r"""<script[^>]+src=["']([^"']+\.js[^"']*)["']""", html)]
    dpl = None
    for src in srcs:
        match = re.search(r"[?&]dpl=([^&#\"']+)", src)
        if match:
            dpl = match.group(1)
            break
    if not dpl:
        match = re.search(r"""data-dpl-id=["']([^"']+)["']""", html)
        dpl = match.group(1) if match else ""
    from urllib.parse import quote
    dpl_suffix = "?dpl=" + quote(dpl, safe="") if dpl else ""

    visited = set()
    frontier = srcs
    for hop in range(MAX_LAZY_HOPS + 1):
        if not frontier or len(visited) >= MAX_SCANNED_CHUNKS:
            break
        next_lazy = [] if hop < MAX_LAZY_HOPS else None
        hit = _scan_chunks(http, frontier, visited, next_lazy, dpl_suffix, deadline)
        _check_deadline(hard_deadline)
        if hit:
            return hit
        frontier = next_lazy or []
    return None


def _discover(http, cookies, deadline=None):
    """Singleflight: concurrent accounts share one chunk scan.

    Bounded by the caller's overall deadline: a waiter whose own
    deadline passes raises a timeout instead of waiting out the
    owner's scan, and the scan itself leaves a reserve for the
    final action POST.
    """
    if deadline is None:
        deadline = time.monotonic() + USAGE_DEADLINE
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
            raise _usage_timed_out()
        if "error" in box:
            raise box["error"]
        _check_deadline(deadline)
        return box.get("action_id")
    try:
        now = time.monotonic()
        remaining = deadline - now
        if remaining <= 0:
            raise _usage_timed_out()
        reserve = min(5, remaining / 5)
        scan_deadline = min(now + DISCOVERY_TIMEOUT, deadline - reserve)
        box["action_id"] = _discover_uncached(
            http, cookies, scan_deadline, hard_deadline=deadline)
        _check_deadline(deadline)
        return box["action_id"]
    except BaseException as e:
        box["error"] = e
        raise
    finally:
        with _discovery_lock:
            _inflight_discovery = None
        done.set()


def _read_usage(http, cookies, config_dir, deadline):
    candidates = []
    for action_id in (_current_action_id(config_dir), DEFAULT_ACTION_ID):
        if action_id not in candidates:
            candidates.append(action_id)
    last_status, last_ok = 0, False
    index = 0
    while index < len(candidates):
        action_id = candidates[index]
        index += 1
        timeout = _http_timeout(deadline)
        try:
            status, text = http("POST", USAGE_URL,
                                _headers(cookies, action_id),
                                ACTION_BODY, timeout)
        except Exception:
            _check_deadline(deadline)
            raise
        _check_deadline(deadline)
        if status in (401, 403):
            raise AuthError("Muse API unauthorized")
        payload = parse_action_result(text) if status == 200 else None
        if status == 200 and payload:
            if action_id != _current_action_id(config_dir):
                _remember_action_id(config_dir, action_id)
            return map_usage(payload)
        # A rotated hash answers 409, or a 200 we cannot read: both are drift.
        _forget_action_id(config_dir, action_id)
        last_status, last_ok = status, status == 200
        if index == len(candidates):
            discovered = _discover(http, cookies, deadline)
            if discovered and discovered not in candidates:
                candidates.append(discovered)
    if last_status and not last_ok:
        raise UsageUnavailable(f"Muse usage request failed ({last_status})")
    raise UsageUnavailable("Muse usage response was not readable")


def fetch_account_usage(account_id, cookies, config_dir, http=None,
                        cache=True, timeout=None):
    """Plan usage for one account; AuthError if the login was refused.

    Bounded by USAGE_DEADLINE seconds overall (candidate POSTs plus
    action-id discovery included): HTTP timeouts shrink to the time
    remaining and expiry raises UsageUnavailable("... timed out").
    `cookies` is the account's cookie header string. `http` is
    injectable for tests: http(method, url, headers, body, timeout)
    -> (status, text). A quota-unknown payload is never cached, so
    a retry really refetches instead of replaying "unknown".
    """
    key = (config_dir, account_id)
    if cache:
        hit = cached_usage(account_id, config_dir)
        if hit is not None:
            return hit
    deadline = time.monotonic() + (
        USAGE_DEADLINE if timeout is None else timeout)
    usage = _read_usage(http or _default_http, cookies, config_dir, deadline)
    _check_deadline(deadline)
    if cache and not (isinstance(usage, dict)
                      and usage.get("quota_known") is False):
        with _cache_lock:
            _cache[key] = (time.time(), usage)
    return usage
