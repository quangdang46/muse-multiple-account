"""Usage/quota ported from muse-ai-connector's usage tests; no network."""
import argparse
import io
import json
import os
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from muse_cli import accounts as account_store, cli, usage
from muse_cli.gateway import AuthError

COOKIES = "hatch_sess=v; datr=d"

RSC_UNLIMITED = (
    '0:{"a":"$@1","q":"","i":false}\n'
    '1:{"success":true,"subscription":{"tier":{"tierId":"pro","name":"Muse Pro",'
    '"tierCode":"PRO","isPaid":true,"rank":2},"usage":{"state":"UNLIMITED",'
    '"percentUsed":null,"resetsAt":null,"quotaStatus":"UNLIMITED"},'
    '"statusSubtitle":"Unlimited plan","topupBalance":0,"topupTotal":0,'
    '"topupRowValueLabel":null}}\n')

RSC_METERED = (
    '0:{"a":"$@1","q":"","i":false}\n'
    '1:{"success":true,"subscription":{"tier":{"tierId":"hatch_free",'
    '"name":"Muse Free","tierCode":"HATCH_FREE","isPaid":false,"rank":0},'
    '"usage":{"state":"METERED","percentUsed":28,"resetsAt":1794082412,'
    '"quotaStatus":"SUFFICIENT"},"statusSubtitle":"Weekly limit resets on Nov 7",'
    '"topupBalance":40000000,"topupTotal":40000000,'
    '"topupRowValueLabel":"0% used (1B tokens left)"}}\n')

STALE = "40" + "a" * 40
NEW_ID = "40" + "b" * 40


def rsc_http(text, status=200):
    def http(method, url, headers, body, timeout):
        return status, text
    return http


class UsageTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        usage.clear_usage_cache()
        usage._remembered_action_id = None
        usage._remembered_deployment_id = None

    def tearDown(self):
        usage.clear_usage_cache()
        usage._remembered_action_id = None
        usage._remembered_deployment_id = None

    def seed_cache(self, action_id):
        path = os.path.join(self.dir, "cache", "usage-action.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            json.dump({"actionId": action_id}, fh)
        return path

    def cached_id(self, path):
        try:
            with open(path) as fh:
                return json.load(fh).get("actionId")
        except (OSError, ValueError):
            return None

    def drift_http(self, good_id, chunk_id=NEW_ID):
        calls = []

        def http(method, url, headers, body, timeout):
            action = headers.get("Next-Action")
            if action:
                calls.append(action)
                return (200, RSC_METERED) if action == good_id else (409, "Conflict")
            if ".js" in url:
                return 200, (f'(0,et.createServerReference)("{chunk_id}",et.callServer,'
                             'void 0,et.findSourceMapURL,"fetchSubscriptionAction")')
            return 200, '<script src="/_next/static/chunks/x1.js"></script>'

        return calls, http

    def fetch(self, http, account="a1", cache=False, **kw):
        return usage.fetch_account_usage(account, COOKIES, self.dir,
                                         http=http, cache=cache, **kw)

    def test_unlimited_parses_to_percent_none(self):
        u = self.fetch(rsc_http(RSC_UNLIMITED))
        self.assertEqual(u["state"], "UNLIMITED")
        self.assertIsNone(u["percent_used"])
        self.assertEqual(u["plan"], "Muse Pro")
        self.assertEqual(u["plan_code"], "PRO")
        self.assertTrue(u["is_paid"])
        self.assertEqual(u["period_label"], "Unlimited plan")
        self.assertTrue(u["checked_at"].endswith("Z"))
        self.assertTrue(u["quota_known"])
        # No usage object at all: unknown, not unlimited.
        empty = usage.map_usage({"subscription": {"tier": {"name": "X"}}})
        self.assertFalse(empty["quota_known"])
        self.assertIsNone(empty["percent_used"])

    def test_metered_parses_all_fields(self):
        u = self.fetch(rsc_http(RSC_METERED))
        self.assertEqual(u["percent_used"], 28)
        self.assertEqual(u["resets_at"], 1794082412)
        self.assertEqual(u["quota_status"], "SUFFICIENT")
        self.assertEqual(u["extra_tokens_total"], 40000000)
        self.assertEqual(u["extra_tokens_balance"], 40000000)
        self.assertEqual(u["extra_tokens_left_label"], "0% used (1B tokens left)")
        self.assertFalse(u["is_paid"])

    def test_post_shape_and_headers(self):
        seen = {}

        def http(method, url, headers, body, timeout):
            seen.update(method=method, url=url, headers=headers, body=body)
            return 200, RSC_METERED

        self.fetch(http)
        self.assertEqual(seen["method"], "POST")
        self.assertEqual(seen["url"], "https://muse.ai/")
        self.assertEqual(seen["body"], '[{"includeAgreement":true}]')
        self.assertEqual(seen["headers"]["Next-Action"], usage.DEFAULT_ACTION_ID)
        self.assertEqual(seen["headers"]["Cookie"], COOKIES)
        self.assertEqual(seen["headers"]["Accept"], "text/x-component")

    def test_cached_per_account_unless_cache_false(self):
        calls = []

        def http(method, url, headers, body, timeout):
            calls.append(url)
            return 200, RSC_METERED

        first = self.fetch(http, cache=True)
        second = self.fetch(http, cache=True)
        self.assertEqual(len(calls), 1)
        self.assertEqual(second["percent_used"], first["percent_used"])
        self.fetch(http, cache=False)
        self.assertEqual(len(calls), 2)
        # Another account is a different cache entry.
        self.fetch(http, account="a2", cache=True)
        self.assertEqual(len(calls), 3)
        usage.clear_usage_cache("a1")
        self.fetch(http, cache=True)
        self.assertEqual(len(calls), 4)

    def test_stale_cached_id_falls_back_to_builtin_and_leaves_cache(self):
        path = self.seed_cache(STALE)
        calls, http = self.drift_http(usage.DEFAULT_ACTION_ID)
        u = self.fetch(http)
        self.assertEqual(u["percent_used"], 28)
        self.assertEqual(calls, [STALE, usage.DEFAULT_ACTION_ID])
        self.assertNotEqual(self.cached_id(path), STALE)

    def test_discovered_id_is_used_and_cached(self):
        path = self.seed_cache(STALE)
        calls, http = self.drift_http(NEW_ID)
        u = self.fetch(http)
        self.assertEqual(u["percent_used"], 28)
        self.assertEqual(calls, [STALE, usage.DEFAULT_ACTION_ID, NEW_ID])
        self.assertEqual(self.cached_id(path), NEW_ID)

    def test_unreadable_200_is_drift_too(self):
        path = self.seed_cache(STALE)
        calls = []

        def http(method, url, headers, body, timeout):
            action = headers.get("Next-Action")
            if action:
                calls.append(action)
                return (200, RSC_METERED) if action == usage.DEFAULT_ACTION_ID \
                    else (200, '0:{"a":"$@1"}\n')
            return 200, "<html></html>"

        u = self.fetch(http)
        self.assertEqual(u["percent_used"], 28)
        self.assertEqual(calls, [STALE, usage.DEFAULT_ACTION_ID])
        self.assertNotEqual(self.cached_id(path), STALE)

    def test_all_candidates_fail_unavailable_with_last_status(self):
        path = self.seed_cache(STALE)
        calls, http = self.drift_http("40" + "c" * 40)
        with self.assertRaises(usage.UsageUnavailable) as ctx:
            self.fetch(http)
        self.assertIn("409", str(ctx.exception))
        # Root candidates, then the best two ids on the historical
        # /settings/usage and /settings endpoints before giving up.
        self.assertEqual(calls, [STALE, usage.DEFAULT_ACTION_ID, NEW_ID,
                                 NEW_ID, NEW_ID, STALE, STALE])
        paths = [a["path"] for a in ctx.exception.diagnostics["attempts"]
                 if a["source"] == "alt_path"]
        self.assertEqual(paths, ["/settings/usage", "/settings"] * 2)
        self.assertNotEqual(self.cached_id(path), STALE)

    def test_quota_unknown_is_not_cached(self):
        calls = []
        unknown = ('1:{"success":true,"subscription":{"tier":'
                   '{"name":"Muse Free","tierCode":"HATCH_FREE"}}}\n')

        def http(method, url, headers, body, timeout):
            calls.append((method, headers.get("Next-Action")))
            if method == "GET":
                return 200, "<html></html>"
            return 200, unknown

        for _ in range(2):
            with self.assertRaises(usage.UsageUnavailable) as ctx:
                self.fetch(http, cache=True)
            error = ctx.exception
            self.assertEqual(error.code, "quota_unknown")
            self.assertEqual(error.stage, "quota")
            self.assertEqual(error.status, 200)
            # The plan fallback rides on the error, not dropped.
            self.assertEqual(error.usage["plan"], "Muse Free")
            self.assertFalse(error.usage["quota_known"])
            self.assertIsNone(usage.cached_usage("a1", self.dir))
        # Retry really refetches (quota-unknown is never cached), and
        # each fetch tries the built-in id then discovery once.
        posts = [c for c in calls if c[0] == "POST"]
        self.assertEqual(len(posts), 2)
        self.assertTrue(error.diagnostics["discovery_attempted"])

    def test_overall_deadline_bounds_post_and_times_out(self):
        seen = []

        def http(method, url, headers, body, timeout):
            seen.append(timeout)
            time.sleep(timeout)   # a hung request honouring its timeout
            return 409, "Conflict"

        start = time.monotonic()
        with self.assertRaises(usage.UsageUnavailable) as ctx:
            usage.fetch_account_usage("a1", COOKIES, self.dir, http=http,
                                      cache=False, timeout=0.2)
        self.assertIn("timed out", str(ctx.exception))
        self.assertLess(time.monotonic() - start, 1)
        self.assertEqual(len(seen), 1)
        self.assertLessEqual(seen[0], 0.2)

    def test_discovery_timeouts_shrink_to_overall_deadline(self):
        seen = []

        def http(method, url, headers, body, timeout):
            seen.append((method, url, timeout))
            if headers.get("Next-Action"):
                return 409, "Conflict"
            if ".js" in url:
                time.sleep(timeout)
                return 200, "no action here"
            return 200, '<script src="/_next/static/chunks/x1.js"></script>'

        start = time.monotonic()
        with self.assertRaises(usage.UsageUnavailable):
            usage.fetch_account_usage("a1", COOKIES, self.dir, http=http,
                                      cache=False, timeout=0.3)
        self.assertLess(time.monotonic() - start, 1)
        # POST, page and chunk timeouts all fit inside the deadline,
        # and the chunk scan leaves a reserve instead of eating it.
        self.assertTrue(all(timeout <= 0.3 for _m, _u, timeout in seen))
        chunk_timeouts = [timeout for _m, url, timeout in seen
                          if ".js" in url]
        self.assertTrue(chunk_timeouts)
        self.assertLess(chunk_timeouts[0], 0.3)

    def test_401_403_raise_auth_error(self):
        for status in (401, 403):
            with self.assertRaises(AuthError):
                self.fetch(rsc_http("nope", status))

    def test_broken_payload_unavailable(self):
        with self.assertRaises(usage.UsageUnavailable):
            self.fetch(rsc_http('0:{"a":"$@1"}\n1:not json\n'))

    def test_discovery_follows_lazy_chunks_with_dpl(self):
        seen = []

        def http(method, url, headers, body, timeout):
            seen.append(url)
            action = headers.get("Next-Action")
            if action:
                return (200, RSC_METERED) if action == NEW_ID else (409, "Conflict")
            if "lazy_modal.js" in url:
                return 200, (f'(0,a.createServerReference)("{NEW_ID}",a.callServer,'
                             'void 0,a.findSourceMapURL,"fetchSubscriptionAction")')
            if "entry.js" in url:
                return 200, 's.v(t=>Promise.all(["static/chunks/lazy_modal.js"].map(t=>s.l(t))))'
            return 200, ('<html data-dpl-id="dpl_test123">'
                         '<script src="/_next/static/chunks/entry.js?dpl=dpl_test123"></script></html>')

        u = self.fetch(http)
        self.assertEqual(u["percent_used"], 28)
        self.assertIn("https://muse.ai/_next/static/chunks/lazy_modal.js?dpl=dpl_test123", seen)

    def test_discovery_follows_immutable_chunks_without_dpl(self):
        seen = []

        def http(method, url, headers, body, timeout):
            seen.append(url)
            action = headers.get("Next-Action")
            if action:
                return (200, RSC_METERED) if action == NEW_ID else (409, "Conflict")
            if "sub_action.js" in url:
                return 200, (f'(0,t.createServerReference)("{NEW_ID}",t.callServer,'
                             'void 0,t.findSourceMapURL,"fetchSubscriptionAction")')
            if "settings_modal.js" in url:
                return 200, 'e.v(t=>Promise.all(["static/immutable/chunks/sub_action.js"].map(t=>e.l(t))))'
            if "entry.js" in url:
                return 200, 'e.v(t=>Promise.all(["static/immutable/chunks/settings_modal.js"].map(t=>e.l(t))))'
            return 200, ('<html data-dpl-id="dpl_test123">'
                         '<script src="/_next/static/immutable/chunks/entry.js"></script></html>')

        u = self.fetch(http)
        self.assertEqual(u["percent_used"], 28)
        self.assertIn("https://muse.ai/_next/static/immutable/chunks/settings_modal.js", seen)
        self.assertIn("https://muse.ai/_next/static/immutable/chunks/sub_action.js", seen)

    def test_nested_payload_variants_map(self):
        payload = {"data": {"result": {"subscription": {
            "plan": {"displayName": "Muse Pro X", "code": "PRO_X",
                     "is_paid": True},
            "quota": {"limits": {"usage_percent": "42%",
                                 "reset_at": "2030-01-01T00:00:00Z",
                                 "status": "LOW"}},
            "period_label": "Weekly",
            "user": {"name": "Alejandro", "email": "a@example.com"}}}}}
        u = usage.map_usage(payload)
        self.assertEqual(u["plan"], "Muse Pro X")
        self.assertEqual(u["plan_code"], "PRO_X")
        self.assertTrue(u["is_paid"])
        self.assertEqual(u["percent_used"], 42)
        self.assertTrue(u["quota_known"])
        self.assertEqual(u["quota_status"], "LOW")
        self.assertIsNone(u["state"])
        self.assertEqual(u["resets_at"], 1893456000.0)
        self.assertEqual(u["identity_name"], "Alejandro")
        # percent_used / periodEnd / tier-as-string / ms resets.
        u = usage.map_usage({"result": {"subscription": {
            "tier": "Muse Team",
            "usage": {"percent_used": 7, "periodEnd": 1794082412000,
                      "state": "metered"}}}})
        self.assertEqual(u["plan"], "Muse Team")
        self.assertEqual(u["percent_used"], 7)
        self.assertEqual(u["resets_at"], 1794082412)
        self.assertEqual(u["state"], "METERED")
        self.assertIsNone(u["is_paid"])  # unknown, not fabricated free
        # percent / remaining / explicit unlimited flag variants.
        u = usage.map_usage({"subscription": {"usage": {"percent": 55}}})
        self.assertEqual(u["percent_used"], 55)
        u = usage.map_usage({"subscription": {
            "limits": {"percentRemaining": 25}}})
        self.assertEqual(u["percent_used"], 75)
        u = usage.map_usage({"subscription": {
            "quota": {"isUnlimited": True, "percentUsed": None}}})
        self.assertTrue(u["quota_known"])
        self.assertIsNone(u["percent_used"])
        self.assertEqual(u["state"], "UNLIMITED")

    def test_metered_percent_null_is_unknown_not_unlimited(self):
        for usage_obj in ({"state": "METERED", "percentUsed": None},
                          {"quotaStatus": "SUFFICIENT"},
                          {"percentUsed": None}):
            u = usage.map_usage({"subscription": {"usage": usage_obj}})
            self.assertFalse(u["quota_known"], usage_obj)
            self.assertIsNone(u["percent_used"])

    def test_nested_rsc_and_bare_json_parse(self):
        nested = ('0:{"a":"$@1"}\n'
                  '1:{"data":{"subscription":{"tier":{"name":"Muse Pro"},'
                  '"usage":{"percent_used":12,"quota_status":"SUFFICIENT"}}}}\n')
        self.assertEqual(self.fetch(rsc_http(nested))["percent_used"], 12)
        bare = json.dumps({"result": {"subscription": {
            "planName": "Muse Free",
            "limits": {"usagePercent": 3, "resetAt": 1794082412}}}})
        u = self.fetch(rsc_http(bare))
        self.assertEqual((u["plan"], u["percent_used"]), ("Muse Free", 3))

    def test_missing_hatch_sess_fails_before_fetch(self):
        calls = []

        def http(method, url, headers, body, timeout):
            calls.append(url)
            return 200, RSC_METERED

        with self.assertRaises(AuthError) as ctx:
            usage.fetch_account_usage(
                "a1", "datr=secret-value; other=x", self.dir, http=http)
        error = ctx.exception
        self.assertEqual(error.code, "missing_hatch_sess")
        self.assertEqual(error.stage, "cookies")
        self.assertIsNone(error.status)
        self.assertEqual(calls, [])
        diag = error.diagnostics
        self.assertEqual(diag["cookie_names"], ["datr", "other"])
        self.assertEqual(diag["cookie_count"], 2)
        self.assertFalse(diag["has_hatch_sess"])
        self.assertNotIn("secret-value", json.dumps(diag) + str(error))
        # Empty hatch_sess counts as missing too.
        with self.assertRaises(AuthError):
            usage.fetch_account_usage("a1", "hatch_sess=; datr=d",
                                      self.dir, http=http)

    def test_http_classes_and_discovery_policy(self):
        cases = [
            (401, "http_unauthorized", AuthError),
            (403, "http_forbidden", AuthError),
            (429, "http_rate_limited", usage.UsageUnavailable),
            (500, "http_server_error", usage.UsageUnavailable),
            (503, "http_server_error", usage.UsageUnavailable),
        ]
        for status, code, exc_type in cases:
            calls = []

            def http(method, url, headers, body, timeout, status=status):
                calls.append(method)
                return status, "nope"

            with self.assertRaises(exc_type) as ctx:
                self.fetch(http)
            error = ctx.exception
            self.assertEqual(error.code, code, status)
            self.assertEqual(error.stage, "http")
            self.assertEqual(error.status, status)
            # No useless discovery (and no second candidate) for
            # auth / rate-limit / server errors.
            self.assertEqual(calls, ["POST"], status)
            self.assertFalse(error.diagnostics["discovery_attempted"])

    def test_400_invalidates_and_discovers_once(self):
        path = self.seed_cache(STALE)
        calls = []

        def http(method, url, headers, body, timeout):
            action = headers.get("Next-Action")
            calls.append((method, action))
            if action:
                return (200, RSC_METERED) if action == NEW_ID \
                    else (400, "Bad Request")
            if ".js" in url:
                return 200, (f'(0,et.createServerReference)("{NEW_ID}",'
                             'et.callServer,void 0,et.findSourceMapURL,'
                             '"fetchSubscriptionAction")')
            return 200, '<script src="/_next/static/chunks/x1.js"></script>'

        u = self.fetch(http)
        self.assertEqual(u["percent_used"], 28)
        posts = [a for m, a in calls if m == "POST"]
        self.assertEqual(posts, [STALE, usage.DEFAULT_ACTION_ID, NEW_ID])
        self.assertEqual(self.cached_id(path), NEW_ID)

    def test_force_rediscover_skips_caches_and_discovers_first(self):
        path = self.seed_cache(STALE)
        # Prime the usage cache with a known value.
        self.fetch(rsc_http(RSC_METERED), cache=True)
        self.assertIsNotNone(usage.cached_usage("a1", self.dir))
        usage._remembered_action_id = STALE
        calls = []

        def http(method, url, headers, body, timeout):
            action = headers.get("Next-Action")
            calls.append((method, action))
            if action:
                return (200, RSC_METERED) if action == NEW_ID \
                    else (409, "Conflict")
            if ".js" in url:
                return 200, (f"createServerReference('{NEW_ID}', call,"
                             " void 0, find, 'fetchSubscriptionAction')")
            return 200, '<script src="static/chunks/x1.js"></script>'

        u = self.fetch(http, cache=True, force_rediscover=True)
        self.assertEqual(u["percent_used"], 28)
        self.assertEqual(u["diagnostics"]["action_source"], "discovery")
        self.assertTrue(u["diagnostics"]["discovery_attempted"])
        self.assertTrue(u["diagnostics"]["cache_invalidated"])
        self.assertTrue(u["diagnostics"]["force_rediscover"])
        # The cached copy stays plain; a cache hit reports its source.
        self.assertNotIn("diagnostics", usage.cached_usage("a1", self.dir))
        hit = self.fetch(http, cache=True)
        self.assertEqual(hit["diagnostics"]["action_source"],
                         "usage_cache")
        # Discovery (GETs) ran before any POST, and the stale cached
        # hash and the built-in id were never tried.
        self.assertEqual(calls[0][0], "GET")
        posts = [a for m, a in calls if m == "POST"]
        self.assertEqual(posts, [NEW_ID])
        self.assertEqual(self.cached_id(path), NEW_ID)

    def test_force_rediscover_falls_back_to_builtin_not_cache(self):
        path = self.seed_cache(STALE)
        calls, http = self.drift_http(usage.DEFAULT_ACTION_ID,
                                      chunk_id=STALE)
        # Discovery returns the same id the cache held: as a freshly
        # discovered id it is tried once (409), then builtin wins.
        # The cached copy was invalidated up front either way.
        u = self.fetch(http, force_rediscover=True)
        self.assertEqual(u["percent_used"], 28)
        self.assertEqual(calls[-1], usage.DEFAULT_ACTION_ID)
        self.assertEqual(self.cached_id(path), usage.DEFAULT_ACTION_ID)

    def test_parse_fail_invalidates_and_never_remembers(self):
        path = self.seed_cache(STALE)

        def http(method, url, headers, body, timeout):
            action = headers.get("Next-Action")
            if action:
                return 200, '0:{"a":"$@1"}\n1:not json\n'
            if ".js" in url:
                return 200, (f'(0,et.createServerReference)("{NEW_ID}",'
                             'et.callServer,void 0,et.findSourceMapURL,'
                             '"fetchSubscriptionAction")')
            return 200, '<script src="/_next/static/chunks/x1.js"></script>'

        with self.assertRaises(usage.UsageUnavailable) as ctx:
            self.fetch(http)
        error = ctx.exception
        self.assertEqual(error.code, "response_unreadable")
        self.assertEqual(error.stage, "parse")
        self.assertEqual(error.status, 200)
        diag = error.diagnostics
        self.assertTrue(diag["cache_invalidated"])
        self.assertTrue(diag["discovery_attempted"])
        self.assertGreaterEqual(diag["chunks_scanned"], 1)
        self.assertEqual([a["outcome"] for a in diag["attempts"]],
                         ["parse_failed"] * 3
                         + ["no_quota_in_payload"] * 2)
        # Neither the stale nor the discovered-but-unreadable hash
        # is remembered, and no full hash leaks into diagnostics.
        self.assertIsNone(self.cached_id(path))
        blob = json.dumps(diag) + str(error)
        self.assertNotIn(STALE, blob)
        self.assertNotIn(NEW_ID, blob)
        self.assertEqual(diag["action_id_prefix"], NEW_ID[:8])

    def test_quota_unknown_recovers_via_next_candidate(self):
        self.seed_cache(STALE)
        unknown = ('1:{"success":true,"subscription":{"tier":'
                   '{"name":"Muse Free"}}}\n')

        def http(method, url, headers, body, timeout):
            action = headers.get("Next-Action")
            if action == usage.DEFAULT_ACTION_ID:
                return 200, RSC_METERED
            return 200, unknown

        u = self.fetch(http)
        self.assertEqual(u["percent_used"], 28)

    def test_success_false_payloads_classified(self):
        auth = ('1:{"success":false,"error":{"code":"unauthorized",'
                '"message":"hatch_sess=secret-value expired"}}\n')
        calls = []

        def http(method, url, headers, body, timeout):
            calls.append(method)
            return 200, auth

        with self.assertRaises(AuthError) as ctx:
            self.fetch(http)
        self.assertEqual(ctx.exception.code, "payload_auth_refused")
        self.assertEqual(calls, ["POST"])  # no discovery for auth
        self.assertNotIn("secret-value", str(ctx.exception)
                         + ctx.exception.detail)

        generic = ('1:{"success":false,"error":{"code":"billing_down"}}\n')

        def http2(method, url, headers, body, timeout):
            if headers.get("Next-Action"):
                return 200, generic
            return 200, "<html></html>"

        with self.assertRaises(usage.UsageUnavailable) as ctx:
            self.fetch(http2)
        self.assertEqual(ctx.exception.code, "payload_error")
        self.assertEqual(ctx.exception.stage, "parse")
        self.assertIn("billing_down", ctx.exception.detail)
        self.assertTrue(ctx.exception.diagnostics["discovery_attempted"])

    def test_discovery_spelling_variants(self):
        h = "a" * 40
        variants = [
            f'(0,et.createServerReference)("{h}",et.callServer,void 0,'
            'et.findSourceMapURL,"fetchSubscriptionAction")',
            f"createServerReference( '{h}' , call , 'fetchSubscriptionAction' )",
            f"createServerReference(`{h}`, call, `fetchSubscriptionAction`)",
            f'createServerReference("fetchSubscriptionAction", "{h}")',
            f'x.createServerReference({{id:"{h}",name:"fetchSubscriptionAction"}})',
            f'createServerReference(\n  "{h}",\n  call,\n'
            '  "fetchSubscriptionAction")',
        ]
        for js in variants:
            self.assertEqual(usage._extract_action_id(js), h, js)
        self.assertIsNone(usage._extract_action_id(
            'createServerReference("bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",'
            'call,"otherAction")'))
        scripts = usage._script_urls(
            '<script src="//cdn.example.com/_next/static/chunks/a.js?x=1">'
            '</script><script src=static/chunks/b.js></script>'
            "<link rel=preload as=script href='./_next/static/chunks/c.js'>"
            '<script src="/_next/static/chunks/d.js?dpl=z"></script>')
        self.assertEqual(scripts, [
            "https://cdn.example.com/_next/static/chunks/a.js?x=1",
            "https://muse.ai/_next/static/chunks/b.js",
            "https://muse.ai/_next/static/chunks/c.js",
            "https://muse.ai/_next/static/chunks/d.js?dpl=z"])
        lazy = usage._lazy_chunk_urls(
            '"chunks/e.js" "./static/immutable/chunks/f.js?y=2" '
            '"/_next/static/chunks/g.js" "static/chunks/h.js"',
            "?dpl=z")
        self.assertEqual(lazy, [
            "https://muse.ai/_next/static/chunks/e.js?dpl=z",
            "https://muse.ai/_next/static/immutable/chunks/f.js?y=2",
            "https://muse.ai/_next/static/chunks/g.js?dpl=z",
            "https://muse.ai/_next/static/chunks/h.js?dpl=z"])

    def test_extract_candidates_new_spellings(self):
        h, other = "a" * 40, "b" * 40
        # Neighbouring actions: the hash bound in the same call wins,
        # the next action's hash is never borrowed for this name.
        js = (f'(0,x.createServerReference)("{h}",x.callServer,void 0,'
              f'x.findSourceMapURL,"fetchSubscriptionAction");'
              f'(0,x.createServerReference)("{other}",x.callServer,void 0,'
              f'x.findSourceMapURL,"cancelSubscriptionAction")')
        cands = usage._extract_candidates(js)
        self.assertEqual([(c["id"], c["name"]) for c in cands],
                         [(h, "fetchSubscriptionAction")])
        # Renamed action, name argument dropped, assignment names it.
        cands = usage._extract_candidates(
            f'fetchSubscriptionUsageAction=(0,x.createServerReference)'
            f'("{h}",x.callServer)')
        self.assertEqual(cands[0]["id"], h)
        self.assertEqual(cands[0]["name"], "fetchSubscriptionUsageAction")
        # registerServerReference + semantic rename.
        cands = usage._extract_candidates(
            f'registerServerReference(fn,"{h}","getSubscriptionUsageAction")')
        self.assertEqual(cands[0]["id"], h)
        # Manifest object and RSC $ACTION_ID marker near wording.
        self.assertEqual(usage._extract_action_id(
            '{"fetchSubscriptionAction":"' + h + '"}'), h)
        self.assertEqual(usage._extract_action_id(
            'subscription $ACTION_ID_' + h), h)
        self.assertIsNone(usage._extract_action_id('$ACTION_ID_' + h))
        # Mutation-shaped names are never candidates.
        for name in ("cancelSubscriptionAction", "openBillingPortalAction",
                     "updatePlanAction", "createCheckoutSessionAction"):
            self.assertEqual(usage._extract_candidates(
                f'x.createServerReference("{h}",c,"{name}")'), [], name)

    def test_409_on_first_candidate_recovers_via_next(self):
        # Discovery finds the exact name but that id 409s (skew/stale
        # chunk); the semantic candidate from the same chunk works.
        wrong, good = "40" + "d" * 40, "40" + "e" * 40
        chunk = (
            f'(0,x.createServerReference)("{wrong}",x.callServer,void 0,'
            f'x.findSourceMapURL,"fetchSubscriptionAction");'
            f'(0,x.createServerReference)("{good}",x.callServer,void 0,'
            f'x.findSourceMapURL,"getSubscriptionUsageAction");'
            f'(0,x.createServerReference)("{"f" * 40}",x.callServer,'
            f'void 0,x.findSourceMapURL,"cancelSubscriptionAction")')
        calls = []

        def http(method, url, headers, body, timeout):
            action = headers.get("Next-Action")
            if action:
                calls.append(action)
                return (200, RSC_METERED) if action == good else (409, "Conflict")
            if ".js" in url:
                return 200, chunk
            return 200, '<script src="/_next/static/chunks/x1.js"></script>'

        u = self.fetch(http, force_rediscover=True)
        self.assertEqual(u["percent_used"], 28)
        self.assertEqual(calls, [wrong, good])
        diag = u["diagnostics"]
        self.assertEqual(diag["candidates_found"], 2)
        self.assertEqual(diag["action_name"], "getSubscriptionUsageAction")
        self.assertEqual(diag["action_source"], "discovery")
        self.assertGreaterEqual(diag["chunks_scanned"], 1)
        self.assertNotIn(good, json.dumps(diag))  # never the full hash

    def test_discovery_pins_deployment_id_on_post(self):
        # The discovered id only exists on the page's deployment: an
        # unpinned POST lands elsewhere and 409s, the pinned one works.
        posts = []

        def http(method, url, headers, body, timeout):
            action = headers.get("Next-Action")
            if action:
                posts.append((action, headers.get("x-deployment-id")))
                if action == NEW_ID and \
                        headers.get("x-deployment-id") == "dpl_test98765":
                    return 200, RSC_METERED
                return 409, "Conflict"
            if ".js" in url:
                return 200, (f'(0,x.createServerReference)("{NEW_ID}",'
                             'x.callServer,void 0,x.findSourceMapURL,'
                             '"fetchSubscriptionAction")')
            return 200, ('<html data-deployment-id="dpl_test98765">'
                         '<script src="/_next/static/chunks/x1.js"></script>'
                         '</html>')

        u = self.fetch(http, force_rediscover=True)
        self.assertEqual(u["percent_used"], 28)
        # Unpinned first (connector parity), pinned as the second try.
        self.assertEqual(posts, [(NEW_ID, None),
                                 (NEW_ID, "dpl_test98765")])
        self.assertTrue(u["diagnostics"]["deployment_pinned"])
        # Remembered with the id, so the cached attempt pins too.
        saved = json.loads(open(os.path.join(
            self.dir, "cache", "usage-action.json")).read())
        self.assertEqual(saved, {"actionId": NEW_ID,
                                 "deploymentId": "dpl_test98765"})
        usage.clear_usage_cache()
        u = self.fetch(http)
        self.assertEqual(u["percent_used"], 28)
        self.assertEqual(posts[-2:], [(NEW_ID, None),
                                      (NEW_ID, "dpl_test98765")])
        self.assertEqual(u["diagnostics"]["action_source"], "cache")

    def test_wrong_deployment_pin_409_recovers_unpinned(self):
        # The suspected real-Mac failure: the discovered id is good,
        # but pinning it to the page's dpl value 409s. The unpinned
        # POST (the connector's shape) must be tried for the same id.
        posts = []

        def http(method, url, headers, body, timeout):
            action = headers.get("Next-Action")
            if action:
                posts.append((action, headers.get("x-deployment-id")))
                if action == NEW_ID and not headers.get("x-deployment-id"):
                    return 200, RSC_METERED
                return 409, "Conflict"
            if ".js" in url:
                return 200, (f'(0,x.createServerReference)("{NEW_ID}",'
                             'x.callServer,void 0,x.findSourceMapURL,'
                             '"fetchSubscriptionAction")')
            return 200, ('<html data-deployment-id="dpl_wrong123">'
                         '<script src="/_next/static/chunks/x1.js"></script>'
                         '</html>')

        u = self.fetch(http, force_rediscover=True)
        self.assertEqual(u["percent_used"], 28)
        self.assertEqual(posts, [(NEW_ID, None)])
        self.assertFalse(u["diagnostics"]["deployment_pinned"])

    def test_page_rsc_payload_needs_no_action_post(self):
        # Quota rendered into the flight payload: discovery's page
        # fetch alone answers, no candidate is ever POSTed.
        payload = json.dumps(RSC_METERED)
        page = (f'<script>self.__next_f.push([1,{payload}])</script>'
                '<script src="/_next/static/chunks/x1.js"></script>')
        posts = []

        def http(method, url, headers, body, timeout):
            if headers.get("Next-Action"):
                posts.append(headers["Next-Action"])
                return 409, "Conflict"
            if ".js" in url:
                return 200, (f'(0,x.createServerReference)("{NEW_ID}",'
                             'x.callServer,void 0,x.findSourceMapURL,'
                             '"fetchSubscriptionAction")')
            return 200, page

        u = self.fetch(http, force_rediscover=True)
        self.assertEqual(u["percent_used"], 28)
        self.assertEqual(posts, [])
        self.assertEqual(u["diagnostics"]["action_source"], "page_rsc")

    def test_settings_rsc_fallback_after_all_candidates_409(self):
        def http(method, url, headers, body, timeout):
            if headers.get("Next-Action"):
                return 409, "Conflict"
            if url.endswith("/settings/usage"):
                return 200, RSC_METERED
            if ".js" in url:
                return 200, (f'(0,x.createServerReference)("{NEW_ID}",'
                             'x.callServer,void 0,x.findSourceMapURL,'
                             '"fetchSubscriptionAction")')
            return 200, '<script src="/_next/static/chunks/x1.js"></script>'

        u = self.fetch(http, force_rediscover=True)
        self.assertEqual(u["percent_used"], 28)
        self.assertEqual(u["diagnostics"]["action_source"], "page_rsc")
        outcomes = [(a["source"], a["path"], a["outcome"])
                    for a in u["diagnostics"]["attempts"]]
        self.assertIn(("page_rsc", "/settings/usage", "ok"), outcomes)

    def test_alt_path_post_recovers(self):
        # The action moved back to /settings/usage: root 409s, the
        # historical endpoint answers for the discovered id.
        def http(method, url, headers, body, timeout):
            action = headers.get("Next-Action")
            if action:
                if action == NEW_ID and url.endswith("/settings/usage"):
                    return 200, RSC_METERED
                return 409, "Conflict"
            if ".js" in url:
                return 200, (f'(0,x.createServerReference)("{NEW_ID}",'
                             'x.callServer,void 0,x.findSourceMapURL,'
                             '"fetchSubscriptionAction")')
            return 200, '<script src="/_next/static/chunks/x1.js"></script>'

        u = self.fetch(http, force_rediscover=True)
        self.assertEqual(u["percent_used"], 28)
        self.assertEqual(u["diagnostics"]["action_source"], "alt_path")

    def test_last_good_served_stale_but_force_and_auth_raise(self):
        good = self.fetch(rsc_http(RSC_METERED), cache=True)
        self.assertEqual(good["percent_used"], 28)
        usage.clear_usage_cache()
        usage._remembered_action_id = None
        usage._remembered_deployment_id = None

        def drift(method, url, headers, body, timeout):
            if headers.get("Next-Action"):
                return 409, "Conflict"
            return 200, "<html></html>"

        stale = self.fetch(drift, cache=False)
        self.assertEqual(stale["percent_used"], 28)
        self.assertTrue(stale["stale"])
        self.assertEqual(stale["diagnostics"]["stale_error_status"], 409)
        # Forced rediscover surfaces the real error for diagnostics.
        with self.assertRaises(usage.UsageUnavailable):
            self.fetch(drift, cache=False, force_rediscover=True)
        # A refused login is never masked by stale quota.
        with self.assertRaises(AuthError):
            self.fetch(rsc_http("nope", 401), cache=False)

    def test_discovery_scans_settings_route_chunks_first(self):
        # Real diagnostics: home page listed 117 scripts, 240 chunks
        # scanned, 0 candidates. The action chunk belongs to the
        # settings route, which the home page never lists.
        def http(method, url, headers, body, timeout):
            action = headers.get("Next-Action")
            if action:
                return (200, RSC_METERED) if action == NEW_ID \
                    else (409, "Conflict")
            if url.endswith("/settings/usage"):
                return 200, ('<script src="/_next/static/chunks/'
                             'settings-billing.js"></script>')
            if url.endswith("settings-billing.js"):
                return 200, (f'(0,x.createServerReference)("{NEW_ID}",'
                             'x.callServer,void 0,x.findSourceMapURL,'
                             '"fetchSubscriptionAction")')
            if ".js" in url:
                return 200, "var unrelated = 1;"
            return 200, "".join(
                f'<script src="/_next/static/chunks/c{i}.js"></script>'
                for i in range(117))

        u = self.fetch(http, force_rediscover=True)
        self.assertEqual(u["percent_used"], 28)
        diag = u["diagnostics"]
        self.assertIn("/settings/usage", diag["pages_scanned"])
        self.assertGreaterEqual(diag["server_references_found"], 1)
        self.assertTrue(diag["exact_action_name_seen"])

    def test_zero_candidates_diagnostics_count_references(self):
        chunk = ('(0,x.createServerReference)("40' + "a" * 40 + '",'
                 'x.callServer,void 0,x.findSourceMapURL,'
                 '"cancelSubscriptionAction");'
                 '(0,x.createServerReference)("40' + "b" * 40 + '",'
                 'x.callServer,void 0,x.findSourceMapURL,'
                 '"sendMessageAction")')

        def http(method, url, headers, body, timeout):
            if headers.get("Next-Action"):
                return 409, "Conflict"
            if ".js" in url:
                return 200, chunk
            return 200, '<script src="/_next/static/chunks/x1.js"></script>'

        with self.assertRaises(usage.UsageUnavailable) as ctx:
            self.fetch(http, force_rediscover=True)
        diag = ctx.exception.diagnostics
        self.assertEqual(diag["candidates_found"], 0)
        self.assertGreaterEqual(diag["server_references_found"], 2)
        self.assertIn("cancelSubscriptionAction", diag["reference_names"])
        self.assertFalse(diag["exact_action_name_seen"])

    def test_unnamed_reference_next_to_include_agreement(self):
        chunk = (f'var a=(0,x.createServerReference)("{NEW_ID}",'
                 'x.callServer);a({includeAgreement:true})')

        def http(method, url, headers, body, timeout):
            action = headers.get("Next-Action")
            if action:
                return (200, RSC_METERED) if action == NEW_ID \
                    else (409, "Conflict")
            if ".js" in url:
                return 200, chunk
            return 200, '<script src="/_next/static/chunks/x1.js"></script>'

        u = self.fetch(http, force_rediscover=True)
        self.assertEqual(u["percent_used"], 28)

    def test_wide_and_concatenated_action_ids(self):
        wide = "Ab3-" + "x9" * 30
        chunk = (f'(0,x.createServerReference)("{wide}",x.callServer,'
                 'void 0,x.findSourceMapURL,"fetchSubscriptionAction")')
        cands = usage._extract_candidates(chunk)
        self.assertEqual(cands[0]["id"], wide)
        joined = "40" + "c" * 40
        chunk2 = ('(0,x.createServerReference)("40' + "c" * 20 + '"+"'
                  + "c" * 20 + '",x.callServer,void 0,'
                  'x.findSourceMapURL,"fetchSubscriptionAction")')
        cands2 = usage._extract_candidates(chunk2)
        self.assertEqual(cands2[0]["id"], joined)

    def test_discovery_new_chunk_formats(self):
        # RSC-escaped runtime script on the page; the runtime builds
        # lazy filenames from id/name/hash maps (no literal paths);
        # the action chunk uses registerServerReference + a rename.
        good = "40" + "9" * 40
        runtime = ('r.u=e=>"static/chunks/"+({123:"settings"}[e]||e)+"."'
                   '+{123:"abc123"}[e]+".js"')
        action_chunk = (f'registerServerReference(fn,"{good}",'
                        '"fetchSubscriptionUsageAction")')
        seen = []

        def http(method, url, headers, body, timeout):
            action = headers.get("Next-Action")
            if action:
                return (200, RSC_METERED) if action == good else (409, "Conflict")
            seen.append(url)
            if url.endswith("runtime.js"):
                return 200, runtime
            if url.endswith("settings.abc123.js"):
                return 200, action_chunk
            if ".js" in url:
                return 404, "nope"
            return 200, (r'<script>self.__next_f.push([1,"x '
                         r'\/_next\/static\/chunks\/runtime.js y"])'
                         r'</script>')

        self.seed_cache(STALE)
        u = self.fetch(http)
        self.assertEqual(u["percent_used"], 28)
        self.assertIn("https://muse.ai/_next/static/chunks/runtime.js",
                      seen)
        self.assertTrue(any(u2.endswith("settings.abc123.js") for u2 in seen))
        self.assertEqual(u["diagnostics"]["action_name"],
                         "fetchSubscriptionUsageAction")

    def test_discovery_failure_diagnostics_are_safe(self):
        def http(method, url, headers, body, timeout):
            if headers.get("Next-Action"):
                return 409, "Conflict"
            if ".js" in url:
                return 200, "var x = 1;"
            return 200, '<script src="/_next/static/chunks/x1.js"></script>'

        with self.assertRaises(usage.UsageUnavailable) as ctx:
            self.fetch(http, force_rediscover=True)
        diag = ctx.exception.diagnostics
        self.assertEqual(diag["candidates_found"], 0)
        self.assertGreaterEqual(diag["chunks_scanned"], 1)
        self.assertTrue(diag["discovery_attempted"])
        self.assertNotIn("v; datr", json.dumps(diag))
        self.assertNotIn(usage.DEFAULT_ACTION_ID, json.dumps(diag))


class CliUsageTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        usage.clear_usage_cache()
        usage._remembered_action_id = None
        account_store.add_account(self.dir, "Main")
        account_store.add_account(self.dir, "Ghost")
        for acct_id in ("main", "ghost"):
            acct, _ = account_store.get_account(self.dir, acct_id)
            path = account_store.account_paths(self.dir, acct)["cookies_file"]
            with open(path, "w") as fh:
                fh.write("hatch_sess=x\n")

    def tearDown(self):
        usage.clear_usage_cache()
        usage._remembered_action_id = None

    def run_cmd(self, account_id=None):
        buf = io.StringIO()
        with patch.object(cli, "CONFIG_DIR", self.dir), redirect_stdout(buf):
            try:
                cli.cmd_accounts_usage(argparse.Namespace(id=account_id))
                code = 0
            except SystemExit as e:
                code = e.code
        return code, json.loads(buf.getvalue())

    def test_rows_and_exit_1_on_error(self):
        good = {"plan": "Muse Free", "percent_used": 28}

        def fake_fetch(account_id, cookies, config_dir, **kw):
            if account_id == "ghost":
                raise AuthError("Muse API unauthorized")
            return good

        with patch.object(cli.usage_store, "fetch_account_usage", fake_fetch):
            code, rows = self.run_cmd()
        self.assertEqual(code, 1)
        by_id = {r["id"]: r for r in rows}
        self.assertEqual(by_id["main"]["usage"], good)
        self.assertEqual(by_id["main"]["status"], "signed_in")
        self.assertIsNone(by_id["main"]["error"])
        self.assertIsNone(by_id["ghost"]["usage"])
        self.assertEqual(by_id["ghost"]["status"], "signed_out")
        self.assertIn("unauthorized", by_id["ghost"]["error"])

    def test_single_account_ok_exit_0(self):
        with patch.object(cli.usage_store, "fetch_account_usage",
                          return_value={"percent_used": 28}):
            code, rows = self.run_cmd("main")
        self.assertEqual(code, 0)
        self.assertEqual([r["id"] for r in rows], ["main"])

    def test_quota_unknown_row_keeps_plan_and_diagnostics(self):
        # A real secret-shaped cookie value must never reach the row.
        acct, _ = account_store.get_account(self.dir, "main")
        path = account_store.account_paths(self.dir, acct)["cookies_file"]
        with open(path, "w") as fh:
            fh.write("hatch_sess=secret-value-123; datr=d\n")
        fallback = {"plan": "Muse Free", "percent_used": None,
                    "quota_known": False}
        error = usage.quota_unknown_error(
            fallback, cookies="hatch_sess=secret-value-123; datr=d")

        def fake_fetch(account_id, cookies, config_dir, **kw):
            raise error

        with patch.object(cli.usage_store, "fetch_account_usage",
                          fake_fetch):
            code, rows = self.run_cmd("main")
        self.assertEqual(code, 1)
        row = rows[0]
        self.assertEqual(row["usage"], fallback)
        self.assertEqual(row["status"], "signed_in")
        self.assertEqual(row["error_code"], "quota_unknown")
        self.assertEqual(row["error_stage"], "quota")
        self.assertEqual(row["error_status"], 200)
        self.assertTrue(row["error_reason"])
        self.assertEqual(row["diagnostics"]["cookie_names"],
                         ["hatch_sess", "datr"])
        self.assertTrue(row["diagnostics"]["has_hatch_sess"])
        self.assertNotIn("secret-value-123", json.dumps(rows))

    def test_force_rediscover_flag_reaches_fetch(self):
        seen = {}

        def fake_fetch(account_id, cookies, config_dir, **kw):
            seen.update(kw)
            return {"percent_used": 28, "quota_known": True}

        buf = io.StringIO()
        with patch.object(cli, "CONFIG_DIR", self.dir), \
                patch.object(cli.usage_store, "fetch_account_usage",
                             fake_fetch), redirect_stdout(buf):
            cli.cmd_accounts_usage(argparse.Namespace(
                id="main", force_rediscover=True))
        self.assertEqual(seen, {"force_rediscover": True})
        row = json.loads(buf.getvalue())[0]
        self.assertTrue(row["diagnostics"]["force_rediscover"])
        self.assertIsNone(row["error_code"])


class DoctorUsageTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        usage.clear_usage_cache()
        usage._remembered_action_id = None
        account_store.add_account(self.dir, "Work")
        for acct_id in ("default", "work"):
            acct, _ = account_store.get_account(self.dir, acct_id)
            path = account_store.account_paths(self.dir, acct)["cookies_file"]
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as fh:
                fh.write("hatch_sess=secret-value-123\n")

    def tearDown(self):
        usage.clear_usage_cache()
        usage._remembered_action_id = None

    def run_doctor(self, account="work", no_probe=False, fetch=None):
        class FakeGW:
            vm_id = "vm-work"

            def call_json(self, method, **kw):
                return {"name": "Work"} if method == "identity" else {}

            def close(self):
                pass

        buf = io.StringIO()
        patches = [
            patch.object(cli, "CONFIG_DIR", self.dir),
            patch.object(cli, "connect", return_value=FakeGW()),
            patch.object(cli, "selected_account_id", return_value=None),
            patch.object(cli.browsers, "dedicated_browser_info",
                         return_value={"available": True,
                                       "browser": "chrome",
                                       "kind": "chromium", "error": None}),
            patch("muse_cli.tui.find_bun", return_value="/bin/bun"),
            patch("muse_cli.tui.bun_version", return_value=(1, 3, 14)),
        ]
        if fetch is not None:
            patches.append(patch.object(
                cli.usage_store, "fetch_account_usage", fetch))
        for p in patches:
            p.start()
        try:
            with redirect_stdout(buf):
                try:
                    cli.cmd_doctor(argparse.Namespace(
                        doctor_account=account, no_probe=no_probe))
                    code = 0
                except SystemExit as e:
                    code = e.code
        finally:
            for p in reversed(patches):
                p.stop()
        return code, json.loads(buf.getvalue()), buf.getvalue()

    def test_selected_account_usage_diagnostic_warning(self):
        fallback = {"plan": "Muse Free", "percent_used": None,
                    "quota_known": False}

        def fetch(account_id, cookies, config_dir, **kw):
            raise usage.quota_unknown_error(fallback, cookies=cookies)

        code, report, raw = self.run_doctor(fetch=fetch)
        self.assertEqual(code, 0)  # warning only, doctor still ok
        self.assertTrue(report["ok"])
        row = report["accounts"][0]
        self.assertEqual(row["usage"], fallback)
        self.assertEqual(row["usage_error_code"], "quota_unknown")
        self.assertEqual(row["usage_error_stage"], "quota")
        self.assertEqual(row["usage_error_status"], 200)
        self.assertTrue(row["usage_diagnostic"]["checked"])
        self.assertFalse(row["usage_diagnostic"]["ok"])
        codes = {p["code"] for p in report["problems"]}
        self.assertIn("usage_unavailable", codes)
        self.assertNotIn("secret-value-123", raw)

    def test_no_probe_never_fetches_usage(self):
        calls = []

        def fetch(*args, **kw):
            calls.append(args)
            return {"percent_used": 1, "quota_known": True}

        code, report, _raw = self.run_doctor(no_probe=True, fetch=fetch)
        self.assertEqual(calls, [])
        row = report["accounts"][0]
        self.assertIsNone(row["usage"])
        self.assertFalse(row["usage_diagnostic"]["checked"])
        self.assertEqual(row["usage_diagnostic"]["reason"], "no_probe")

    def test_unselected_accounts_do_not_fetch_usage(self):
        calls = []

        def fetch(*args, **kw):
            calls.append(args)
            return {"percent_used": 1, "quota_known": True}

        code, report, _raw = self.run_doctor(account=None, fetch=fetch)
        self.assertEqual(calls, [])
        self.assertEqual(len(report["accounts"]), 2)
        for row in report["accounts"]:
            self.assertFalse(row["usage_diagnostic"]["checked"])
            self.assertEqual(row["usage_diagnostic"]["reason"],
                             "not_selected")


if __name__ == "__main__":
    unittest.main()
