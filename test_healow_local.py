import http.client
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

from cryptography.fernet import Fernet

import healow_local
from healow_local import (
    FHIR_BASE,
    KEYCHAIN_ITEM_NOT_FOUND,
    SESSION,
    CacheKeyError,
    Handler,
    build_authorize_url,
    build_laboratory_search_url,
    build_search_url,
    fetch_all,
    handle_callback,
    host_allowed,
    html_page,
    is_cross_site,
    local_cache_key,
    summarize_laboratory_bundle,
    sync_resources,
)
from sync_store import read_cache, write_cache


class SessionIsolation(unittest.TestCase):
    def setUp(self):
        self._saved = dict(SESSION)

    def tearDown(self):
        SESSION.clear()
        SESSION.update(self._saved)


class AuthorizeUrlTests(SessionIsolation):
    def test_builds_pkce_authorize_url_for_registered_callback(self):
        url = build_authorize_url("state-value", "challenge-value")
        parsed = urlparse(url)
        query = parse_qs(parsed.query)
        self.assertEqual(parsed.scheme, "https")
        self.assertEqual(parsed.netloc, "oauthserver.eclinicalworks.com")
        self.assertEqual(query["response_type"], ["code"])
        self.assertEqual(query["client_id"], ["ur4XSJpgwi1CcZ0FqUp-BAMSmuM7iSpctwQtfPt3fzU"])
        self.assertEqual(query["redirect_uri"], ["https://chattanoogadan.github.io/healow-health-data/callback.html"])
        self.assertEqual(query["state"], ["state-value"])
        self.assertEqual(query["code_challenge"], ["challenge-value"])
        self.assertEqual(query["code_challenge_method"], ["S256"])

    def test_requested_scopes_are_read_only(self):
        scopes = parse_qs(urlparse(build_authorize_url("s", "c")).query)["scope"][0].split()
        for scope in scopes:
            if scope.startswith("patient/"):
                self.assertTrue(scope.endswith(".read"), scope)

    def test_static_callback_forwards_authorization_to_local_connector(self):
        with open("callback.html", encoding="utf-8") as callback:
            page = callback.read()
        self.assertIn("http://127.0.0.1:8765/callback", page)

    def test_public_index_page_never_handles_tokens_or_records(self):
        page = Path("index.html").read_text(encoding="utf-8").lower()
        for forbidden in ("<script", "fetch(", "sessionstorage", "access_token", "bearer", "fhir4.healow.com"):
            self.assertNotIn(forbidden, page)

    def test_builds_laboratory_observation_search_url(self):
        url = build_search_url("Observation", {"category": "laboratory", "_count": "100"})
        parsed = urlparse(url)
        self.assertEqual(f"{parsed.scheme}://{parsed.netloc}{parsed.path}", f"{FHIR_BASE}/Observation")
        self.assertEqual(parse_qs(parsed.query), {"category": ["laboratory"], "_count": ["100"]})

    def test_laboratory_search_scopes_request_to_authorized_patient(self):
        parsed = urlparse(build_laboratory_search_url("patient-123"))
        self.assertEqual(parse_qs(parsed.query), {
            "patient": ["patient-123"], "category": ["laboratory"],
        })

    def test_summarizes_a_laboratory_quantity_with_range_and_flag(self):
        bundle = {"entry": [{"resource": {
            "resourceType": "Observation",
            "code": {"text": "Example analyte"},
            "effectiveDateTime": "2026-10-01T09:00:00Z",
            "valueQuantity": {"value": 7.2, "unit": "mg/dL"},
            "referenceRange": [{"low": {"value": 3.0}, "high": {"value": 7.0}, "text": "3.0–7.0"}],
            "interpretation": [{"text": "High"}],
        }}]}
        self.assertEqual(summarize_laboratory_bundle(bundle), [{
            "test": "Example analyte", "date": "2026-10-01T09:00:00Z", "value": "7.2 mg/dL",
            "reference_range": "3.0–7.0", "flag": "High",
        }])

    def test_connected_page_offers_manual_sync(self):
        SESSION["access_token"] = "test-token"
        self.assertIn("/sync", html_page())

    def test_page_escapes_error_text(self):
        SESSION["error"] = "<script>alert(1)</script>"
        page = html_page()
        self.assertNotIn("<script>alert(1)</script>", page)
        self.assertIn("&lt;script&gt;", page)


class LocalOnlyTests(SessionIsolation):
    def test_only_loopback_host_headers_are_accepted(self):
        self.assertTrue(host_allowed("127.0.0.1:8765"))
        self.assertTrue(host_allowed("localhost:8765"))
        for host in ("evil.example:8765", "evil.example", "127.0.0.1", "", None):
            self.assertFalse(host_allowed(host), host)

    def test_cross_site_fetch_metadata_is_detected(self):
        self.assertTrue(is_cross_site({"Sec-Fetch-Site": "cross-site"}))
        self.assertFalse(is_cross_site({"Sec-Fetch-Site": "same-origin"}))
        self.assertFalse(is_cross_site({}))

    def test_server_refuses_rebound_host_and_cross_site_reads(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            def get(path, headers):
                connection = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
                connection.request("GET", path, headers=headers)
                response = connection.getresponse()
                response.read()
                connection.close()
                return response.status
            self.assertEqual(get("/api/labs", {"Host": "attacker.example:8765"}), 421)
            self.assertEqual(get("/api/cache-status", {"Host": "127.0.0.1:8765", "Sec-Fetch-Site": "cross-site"}), 403)
            self.assertEqual(get("/sync", {"Host": "127.0.0.1:8765", "Sec-Fetch-Site": "cross-site"}), 403)
            self.assertEqual(get("/", {"Host": "127.0.0.1:8765"}), 200)
        finally:
            server.shutdown()
            server.server_close()

    def test_server_binds_to_loopback_only(self):
        self.assertEqual(healow_local.HOST, "127.0.0.1")


class CallbackTests(SessionIsolation):
    def test_callback_without_pending_state_is_rejected(self):
        SESSION.update({"state": None, "access_token": None})
        calls = []
        handle_callback({"code": ["x"]}, exchange=lambda code: calls.append(code))
        self.assertEqual(calls, [])
        self.assertIn("state verification failed", SESSION["error"])

    def test_state_is_single_use(self):
        SESSION.update({"state": "abc", "verifier": "v"})
        handle_callback({"state": ["wrong"], "code": ["x"]}, exchange=lambda code: self.fail("exchanged"))
        self.assertIsNone(SESSION["state"])
        handle_callback({"state": ["abc"], "code": ["x"]}, exchange=lambda code: self.fail("exchanged"))

    def test_token_without_patient_id_is_discarded(self):
        SESSION.update({"state": "abc", "verifier": "v", "access_token": None})
        handle_callback({"state": ["abc"], "code": ["x"]},
                        exchange=lambda code: {"access_token": "t"}, sync=lambda: self.fail("synced"))
        self.assertIsNone(SESSION["access_token"])
        self.assertIsNone(SESSION["verifier"])

    def test_successful_callback_keeps_token_in_memory_and_syncs(self):
        SESSION.update({"state": "abc", "verifier": "v"})
        handle_callback({"state": ["abc"], "code": ["x"]},
                        exchange=lambda code: {"access_token": "t", "patient": "p1"}, sync=lambda: {"ok": True})
        self.assertEqual((SESSION["access_token"], SESSION["patient"], SESSION["sync_report"]), ("t", "p1", {"ok": True}))


class KeychainTests(unittest.TestCase):
    def runner(self, results):
        calls = []

        def run(args, **kwargs):
            calls.append((args, kwargs))
            return results.pop(0)
        return run, calls

    def test_existing_key_is_returned(self):
        run, calls = self.runner([SimpleNamespace(returncode=0, stdout="abc\n")])
        self.assertEqual(local_cache_key(run, cache_path="/nonexistent"), b"abc")
        self.assertEqual(len(calls), 1)

    def test_locked_keychain_never_replaces_the_key(self):
        run, calls = self.runner([SimpleNamespace(returncode=51, stdout="")])
        with self.assertRaises(CacheKeyError):
            local_cache_key(run, cache_path="/nonexistent")
        self.assertEqual(len(calls), 1)

    def test_missing_key_with_existing_cache_is_not_replaced(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory) / "sync-cache.enc"
            cache.write_bytes(b"encrypted")
            run, calls = self.runner([SimpleNamespace(returncode=KEYCHAIN_ITEM_NOT_FOUND, stdout="")])
            with self.assertRaises(CacheKeyError):
                local_cache_key(run, cache_path=cache)
            self.assertEqual(len(calls), 1)

    def test_new_key_is_sent_on_stdin_not_command_line(self):
        created = {}

        def run(args, **kwargs):
            if args[:2] == ["security", "find-generic-password"]:
                if "key" in created:
                    return SimpleNamespace(returncode=0, stdout=created["key"] + "\n")
                return SimpleNamespace(returncode=KEYCHAIN_ITEM_NOT_FOUND, stdout="")
            self.assertEqual(args, ["security", "-i"])
            created["key"] = kwargs["input"].split(" -w ")[1].strip()
            return SimpleNamespace(returncode=0, stdout="")
        key = local_cache_key(run, cache_path="/nonexistent")
        self.assertEqual(key.decode(), created["key"])


class SyncTests(SessionIsolation):
    def bundle(self, resources, next_url=None):
        payload = {"resourceType": "Bundle", "entry": [{"resource": r} for r in resources]}
        if next_url:
            payload["link"] = [{"relation": "next", "url": next_url}]
        return payload

    def test_follows_next_links_on_the_same_server(self):
        pages = {
            f"{FHIR_BASE}/Condition?patient=p": self.bundle([{"resourceType": "Condition", "id": "1"}], f"{FHIR_BASE}/Condition?page=2"),
            f"{FHIR_BASE}/Condition?page=2": self.bundle([{"resourceType": "Condition", "id": "2"}]),
        }
        resources, truncated = fetch_all(f"{FHIR_BASE}/Condition?patient=p", pages.__getitem__)
        self.assertEqual([r["id"] for r in resources], ["1", "2"])
        self.assertFalse(truncated)

    def test_refuses_paging_link_to_another_server(self):
        page = self.bundle([{"resourceType": "Condition", "id": "1"}], "https://attacker.example/next")
        with self.assertRaises(ValueError):
            fetch_all(f"{FHIR_BASE}/Condition?patient=p", lambda url: page)

    def test_paging_loop_is_reported_as_truncated(self):
        url = f"{FHIR_BASE}/Condition?patient=p"
        resources, truncated = fetch_all(url, lambda _: self.bundle([{"resourceType": "Condition", "id": "1"}], url))
        self.assertTrue(truncated)

    def test_sync_requires_authorized_patient(self):
        SESSION["patient"] = None
        with self.assertRaises(PermissionError):
            sync_resources(fetch=lambda url: self.fail("queried"))

    def test_sync_records_gaps_and_keeps_last_good_copy(self):
        SESSION["patient"] = "p"
        key = Fernet.generate_key()
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory) / "sync-cache.enc"
            write_cache(cache, key, {"synced_at": "2026-11-01T00:00:00Z", "resources": {"Condition": [{"id": "old"}]}})

            def fetch(url):
                if "/Condition?" in url:
                    raise RuntimeError("unavailable")
                if "/Patient/" in url:
                    return {"resourceType": "Patient", "id": "p"}
                return self.bundle([])
            report = sync_resources(fetch=fetch, key_provider=lambda: key, cache_path=cache)
            saved = read_cache(cache, key)
        self.assertFalse(report["complete"])
        self.assertIn("Condition", report["errors"])
        self.assertEqual(saved["stale_types"], ["Condition"])
        self.assertEqual(saved["resources"]["Condition"], [{"id": "old"}])
        self.assertFalse(saved["complete"])

    def test_every_sync_query_is_patient_scoped(self):
        SESSION["patient"] = "p"
        seen = []

        def fetch(url):
            seen.append(url)
            return {"resourceType": "Patient", "id": "p"} if "/Patient/" in url else self.bundle([])
        with tempfile.TemporaryDirectory() as directory:
            sync_resources(fetch=fetch, key_provider=Fernet.generate_key, cache_path=Path(directory) / "c.enc")
        self.assertEqual(len(seen), 11)
        for url in seen:
            parsed = urlparse(url)
            self.assertTrue(parsed.path.endswith("/Patient/p") or parse_qs(parsed.query).get("patient") == ["p"], url)


if __name__ == "__main__":
    unittest.main()
