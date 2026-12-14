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

COOKIES = "sid=v"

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

    def tearDown(self):
        usage.clear_usage_cache()
        usage._remembered_action_id = None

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

    def fetch(self, http, account="a1", cache=False):
        return usage.fetch_account_usage(account, COOKIES, self.dir,
                                         http=http, cache=cache)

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
        self.assertEqual(calls, [STALE, usage.DEFAULT_ACTION_ID, NEW_ID])
        self.assertNotEqual(self.cached_id(path), STALE)

    def test_quota_unknown_is_not_cached(self):
        calls = []
        unknown = ('1:{"success":true,"subscription":{"tier":'
                   '{"name":"Muse Free","tierCode":"HATCH_FREE"}}}\n')

        def http(method, url, headers, body, timeout):
            calls.append(url)
            return 200, unknown

        first = self.fetch(http, cache=True)
        self.assertFalse(first["quota_known"])
        self.assertIsNone(usage.cached_usage("a1", self.dir))
        second = self.fetch(http, cache=True)
        self.assertFalse(second["quota_known"])
        self.assertEqual(len(calls), 2)   # retry really refetches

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


if __name__ == "__main__":
    unittest.main()
