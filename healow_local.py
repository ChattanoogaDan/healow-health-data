#!/usr/bin/env python3
"""Local-only Healow OAuth companion for the Personal Health Data Viewer."""
import base64
import hashlib
import html
import json
import secrets
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from cryptography.fernet import Fernet
from sync_store import cache_status, detect_new_resources, merge_failed_types, read_cache, write_cache

HOST, PORT = "127.0.0.1", 8765
ALLOWED_HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
CLIENT_ID = "ur4XSJpgwi1CcZ0FqUp-BAMSmuM7iSpctwQtfPt3fzU"
REDIRECT_URI = "https://chattanoogadan.github.io/healow-health-data/callback.html"
AUTHORIZE_URL = "https://oauthserver.eclinicalworks.com/oauth/oauth2/authorize"
TOKEN_URL = "https://oauthserver.eclinicalworks.com/oauth/oauth2/token"
FHIR_BASE = "https://fhir4.healow.com/fhir/r4/HADFDD"
FHIR_HOST = urllib.parse.urlparse(FHIR_BASE).netloc
SCOPES = " ".join([
    "openid", "fhirUser", "patient/Patient.read", "patient/AllergyIntolerance.read",
    "patient/CarePlan.read", "patient/Condition.read", "patient/DiagnosticReport.read",
    "patient/DocumentReference.read", "patient/Encounter.read", "patient/Immunization.read",
    "patient/MedicationRequest.read", "patient/Observation.read", "patient/Procedure.read",
])
SEARCH_TYPES = (
    "AllergyIntolerance", "CarePlan", "Condition", "DiagnosticReport", "DocumentReference",
    "Encounter", "Immunization", "MedicationRequest", "Procedure",
)
CACHE_TYPES = ("Patient", "Observation") + SEARCH_TYPES
MAX_PAGES = 50
SESSION = {"state": None, "verifier": None, "access_token": None, "patient": None, "error": None, "sync_report": None}
CACHE_PATH = Path.home() / ".healow-health-data" / "sync-cache.enc"
KEYCHAIN_SERVICE = "healow-health-data-cache"
KEYCHAIN_ACCOUNT = "local-cache"
KEYCHAIN_ITEM_NOT_FOUND = 44  # exit status of `security find-generic-password` when no item exists


class CacheKeyError(RuntimeError):
    """The Keychain key could not be used safely; nothing was changed."""


def local_cache_key(run=subprocess.run, cache_path=None):
    """Return the cache key from the login Keychain.

    A new key is created only when the Keychain reports that no item exists and no
    encrypted cache is on disk. Any other failure (for example a locked Keychain)
    raises instead of replacing the key, so an existing cache is never orphaned.
    """
    cache_path = Path(CACHE_PATH if cache_path is None else cache_path)
    lookup = ["security", "find-generic-password", "-a", KEYCHAIN_ACCOUNT, "-s", KEYCHAIN_SERVICE, "-w"]
    existing = run(lookup, capture_output=True, text=True)
    if existing.returncode == 0:
        return existing.stdout.strip().encode()
    if existing.returncode != KEYCHAIN_ITEM_NOT_FOUND:
        raise CacheKeyError("The Keychain could not be read (it may be locked). The cache key was left unchanged; unlock the Keychain and try again.")
    if cache_path.exists():
        raise CacheKeyError("An encrypted cache exists but its Keychain key is missing. Nothing was overwritten or deleted.")
    key = Fernet.generate_key()
    # The key goes to `security` on stdin, not on the command line, so it never shows in the process list.
    run(["security", "-i"], input=f"add-generic-password -a {KEYCHAIN_ACCOUNT} -s {KEYCHAIN_SERVICE} -w {key.decode()}\n",
        capture_output=True, text=True)
    stored = run(lookup, capture_output=True, text=True)
    if stored.returncode != 0 or stored.stdout.strip().encode() != key:
        raise CacheKeyError("A new cache key could not be saved to the Keychain.")
    return key


def require_patient():
    if not SESSION["patient"]:
        raise PermissionError("Healow did not supply an authorized patient id, so no record queries were made.")
    return SESSION["patient"]


def fetch_fhir(target):
    if not same_fhir_server(target):
        raise ValueError("Refused to send the access token to a server other than the Healow FHIR endpoint.")
    request = urllib.request.Request(target, headers={"Authorization": f"Bearer {SESSION['access_token']}", "Accept": "application/fhir+json"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read())


def same_fhir_server(url):
    parsed = urllib.parse.urlparse(url)
    return parsed.scheme == "https" and parsed.netloc == FHIR_HOST


def fetch_all(target, fetch=None):
    """Fetch a search and every following page. Returns (resources, truncated)."""
    fetch = fetch or fetch_fhir
    resources, seen, url = [], set(), target
    while url:
        if not same_fhir_server(url):
            raise ValueError("Refused to follow a paging link to another server.")
        if url in seen or len(seen) >= MAX_PAGES:
            return resources, True
        seen.add(url)
        payload = fetch(url)
        if payload.get("resourceType") != "Bundle":
            return [payload], False
        resources.extend(
            entry["resource"] for entry in payload.get("entry", [])
            if entry.get("resource", {}).get("resourceType") not in (None, "OperationOutcome")
        )
        next_link = next((link.get("url") for link in payload.get("link", []) if link.get("relation") == "next"), None)
        url = urllib.parse.urljoin(url, next_link) if next_link else None
    return resources, False


def describe_error(exc):
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code}"
    return f"{type(exc).__name__}: {exc}"


def sync_resources(fetch=None, key_provider=None, cache_path=None):
    patient_id = require_patient()
    cache_path = CACHE_PATH if cache_path is None else cache_path
    targets = {"Patient": f"{FHIR_BASE}/Patient/{urllib.parse.quote(patient_id)}", "Observation": build_laboratory_search_url(patient_id)}
    for resource_type in SEARCH_TYPES:
        targets[resource_type] = build_search_url(resource_type, {"patient": patient_id})
    resources, errors, truncated = {}, {}, []
    for resource_type, target in targets.items():
        try:
            items, cut = fetch_all(target, fetch)
            resources[resource_type] = items
            if cut:
                truncated.append(resource_type)
        except Exception as exc:
            errors[resource_type] = describe_error(exc)
    key = (key_provider or local_cache_key)()
    previous = read_cache(cache_path, key)
    resources, stale = merge_failed_types(previous, resources, errors)
    current = {
        "synced_at": datetime.now(timezone.utc).isoformat(), "resources": resources,
        "errors": errors, "truncated": truncated, "stale_types": stale,
        "complete": not errors and not truncated,
    }
    changes = detect_new_resources(previous, current)
    write_cache(cache_path, key, current)
    return {
        "first_sync": changes["first_sync"], "new": changes["new"], "errors": errors,
        "truncated": truncated, "stale_types": stale, "complete": current["complete"],
        "counts": {kind: len(items) for kind, items in resources.items()},
    }


def read_cache_payload():
    if not CACHE_PATH.exists():
        return None
    return read_cache(CACHE_PATH, local_cache_key())


def b64url(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def build_authorize_url(state, challenge):
    query = urllib.parse.urlencode({
        "response_type": "code", "client_id": CLIENT_ID, "redirect_uri": REDIRECT_URI,
        "scope": SCOPES, "state": state, "aud": FHIR_BASE,
        "code_challenge": challenge, "code_challenge_method": "S256",
    })
    return f"{AUTHORIZE_URL}?{query}"


def build_search_url(resource_type, parameters):
    return f"{FHIR_BASE}/{resource_type}?{urllib.parse.urlencode(parameters)}"


def build_laboratory_search_url(patient_id):
    return build_search_url("Observation", {
        "patient": patient_id, "category": "laboratory",
    })


def summarize_laboratory_bundle(bundle):
    summary = []
    for entry in bundle.get("entry", []):
        observation = entry.get("resource", {})
        if observation.get("resourceType") != "Observation":
            continue
        coding = observation.get("code", {})
        test_name = coding.get("text") or next(
            (item.get("display") or item.get("code") for item in coding.get("coding", []) if item.get("display") or item.get("code")),
            "Unnamed test",
        )
        quantity = observation.get("valueQuantity")
        if quantity:
            value = " ".join(str(part) for part in (quantity.get("value"), quantity.get("unit")) if part is not None)
        else:
            value = observation.get("valueString", "")
        ranges = observation.get("referenceRange", [])
        reference_range = ranges[0].get("text", "") if ranges else ""
        flags = observation.get("interpretation", [])
        flag = flags[0].get("text") if flags else ""
        summary.append({
            "test": test_name, "date": observation.get("effectiveDateTime", ""), "value": value,
            "reference_range": reference_range, "flag": flag or "",
        })
    return summary


def host_allowed(host):
    return (host or "").strip().lower() in ALLOWED_HOSTS


def is_cross_site(headers):
    return headers.get("Sec-Fetch-Site", "").lower() == "cross-site"


def html_page():
    status = "Connected" if SESSION["access_token"] else "Not connected"
    error = f"<p class='error'>{html.escape(str(SESSION['error']))}</p>" if SESSION["error"] else ""
    report = SESSION.get("sync_report")
    sync_note = ""
    if report:
        sync_phrase = "Baseline created" if report["first_sync"] else f"{len(report['new'])} new record(s) found"
        completeness = "complete" if report.get("complete") else "incomplete (see cache status)"
        sync_note = f"<p><strong>Sync:</strong> {sync_phrase}. Retrieved {sum(report['counts'].values())} records; {len(report['errors'])} resource type(s) unavailable; sync {completeness}.</p>"
    patient_button = "<button onclick='loadData(\"/api/patient\")'>Load my patient summary</button>" if SESSION["access_token"] else ""
    labs_button = "<button onclick='loadData(\"/api/labs\")'>Load raw laboratory data</button>" if SESSION["access_token"] else ""
    summary_button = "<button onclick='loadData(\"/api/lab-summary\")'>Show laboratory summary</button>" if SESSION["access_token"] else ""
    sync_button = "<a href='/sync'><button>Sync now</button></a>" if SESSION["access_token"] else ""
    options = "".join(f"<option>{kind}</option>" for kind in CACHE_TYPES)
    cache_controls = ("<p><strong>Saved records (encrypted cache):</strong></p>"
                      "<button onclick='loadData(\"/api/cache-status\")'>Show cache status</button> "
                      f"<select id='cache-type'>{options}</select> "
                      "<button onclick='loadData(\"/api/cache?type=\"+encodeURIComponent(document.getElementById(\"cache-type\").value))'>Show saved records</button>")
    return f"""<!doctype html><html><head><meta charset='utf-8'><title>Personal Health Data Viewer</title>
<style>body{{max-width:760px;margin:3rem auto;padding:0 1rem;font:17px/1.5 system-ui;color:#172033}}.card{{border:1px solid #c5d9e7;border-radius:12px;padding:1.25rem;margin:1rem 0}}button{{background:#145d83;color:#fff;border:0;border-radius:8px;padding:.75rem 1rem;font:inherit;cursor:pointer;margin:.25rem}}pre{{white-space:pre-wrap;word-break:break-word;background:#f5f7f8;padding:1rem;border-radius:8px}}.error{{color:#a21d2e}}</style></head>
<body><h1>Personal Health Data Viewer</h1><div class='card'><strong>Status:</strong> {status}{error}{sync_note}<p>This local-only helper exchanges the authorization code server-side so no token request is made from GitHub Pages.</p><a href='/connect'><button>Connect Healow</button></a> {sync_button} {patient_button} {labs_button} {summary_button}</div><div class='card'>{cache_controls}</div><pre id='output'></pre>
<script>async function loadData(path){{let r=await fetch(path);let t=await r.text();document.getElementById('output').textContent=t;}}</script></body></html>"""


def exchange_code(code):
    body = urllib.parse.urlencode({
        "grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT_URI,
        "client_id": CLIENT_ID, "code_verifier": SESSION["verifier"],
    }).encode()
    request = urllib.request.Request(TOKEN_URL, data=body, method="POST", headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read())


def handle_callback(values, exchange=None, sync=None):
    """Validate a single-use state, exchange the code and run the first sync."""
    exchange = exchange or exchange_code
    sync = sync or sync_resources
    expected, received = SESSION["state"], values.get("state", [None])[0]
    SESSION["state"] = None  # single use, whatever the outcome
    if not expected or not received or not secrets.compare_digest(expected, received):
        SESSION["verifier"] = None
        SESSION["error"] = "OAuth state verification failed. Start the connection again."
        return
    if values.get("error"):
        SESSION["verifier"] = None
        SESSION["error"] = values.get("error_description", values["error"])[0]
        return
    try:
        payload = exchange(values.get("code", [""])[0])
    except Exception as exc:
        SESSION["error"] = f"Token exchange failed: {describe_error(exc)}"
        return
    finally:
        SESSION["verifier"] = None
    if not payload.get("patient"):
        SESSION.update({"access_token": None, "patient": None,
                        "error": "Healow did not return an authorized patient id, so the connection was discarded."})
        return
    SESSION.update({"access_token": payload["access_token"], "patient": payload["patient"], "error": None})
    try:
        SESSION["sync_report"] = sync()
    except Exception as exc:
        SESSION["error"] = f"Connected, but the sync failed: {describe_error(exc)}"


class Handler(BaseHTTPRequestHandler):
    def send_body(self, body, content_type, status=200):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; form-action 'none'")
        self.end_headers()
        self.wfile.write(data)

    def send_html(self, body, status=200):
        self.send_body(body, "text/html; charset=utf-8", status)

    def send_text(self, body, status=200):
        self.send_body(body, "text/plain; charset=utf-8", status)

    def send_json(self, payload, status=200):
        self.send_body(json.dumps(payload, indent=2), "application/json", status)

    def redirect(self, location):
        self.send_response(302); self.send_header("Location", location); self.send_header("Cache-Control", "no-store"); self.end_headers()

    def do_GET(self):
        if not host_allowed(self.headers.get("Host")):
            return self.send_text("This helper only answers requests addressed to 127.0.0.1 or localhost.", 421)
        parsed = urllib.parse.urlparse(self.path)
        if (parsed.path == "/sync" or parsed.path.startswith("/api/")) and is_cross_site(self.headers):
            return self.send_text("Cross-site requests are not allowed.", 403)
        if parsed.path == "/":
            return self.send_html(html_page())
        if parsed.path == "/connect":
            SESSION.update({"state": b64url(secrets.token_bytes(24)), "verifier": b64url(secrets.token_bytes(64)), "error": None})
            challenge = b64url(hashlib.sha256(SESSION["verifier"].encode()).digest())
            return self.redirect(build_authorize_url(SESSION["state"], challenge))
        if parsed.path == "/callback":
            handle_callback(urllib.parse.parse_qs(parsed.query))
            return self.redirect("/")
        if parsed.path == "/sync":
            if not SESSION["access_token"]:
                return self.send_text("Not connected", 401)
            try:
                SESSION["sync_report"] = sync_resources()
                SESSION["error"] = None
            except Exception as exc:
                SESSION["error"] = f"Sync failed: {describe_error(exc)}"
            return self.redirect("/")
        if parsed.path in ("/api/cache-status", "/api/cache"):
            try:
                payload = read_cache_payload()
            except Exception as exc:
                return self.send_text(f"Cache could not be read: {describe_error(exc)}", 500)
            if payload is None:
                return self.send_json({"synced_at": None, "message": "No sync has been saved yet."})
            if parsed.path == "/api/cache-status":
                return self.send_json(cache_status(payload))
            resource_type = urllib.parse.parse_qs(parsed.query).get("type", [""])[0]
            if resource_type not in CACHE_TYPES:
                return self.send_text("Unknown resource type", 400)
            return self.send_json({"synced_at": payload.get("synced_at"), "resource_type": resource_type,
                                   "stale": resource_type in payload.get("stale_types", []),
                                   "resources": payload.get("resources", {}).get(resource_type, [])})
        if parsed.path in ("/api/patient", "/api/labs", "/api/lab-summary"):
            if not SESSION["access_token"]:
                return self.send_text("Not connected", 401)
            try:
                patient_id = require_patient()
            except PermissionError as exc:
                return self.send_text(str(exc), 409)
            if parsed.path == "/api/patient":
                target = f"{FHIR_BASE}/Patient/{urllib.parse.quote(patient_id)}"
            else:
                target = build_laboratory_search_url(patient_id)
            try:
                body = fetch_fhir(target)
                if parsed.path == "/api/lab-summary":
                    body = summarize_laboratory_bundle(body)
                return self.send_json(body)
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")
                return self.send_text(f"FHIR request failed: HTTP {exc.code}: {detail}", 502)
            except Exception as exc:
                return self.send_text(f"FHIR request failed: {describe_error(exc)}", 502)
        self.send_text("Not found", 404)

    def log_message(self, *_):
        pass


if __name__ == "__main__":
    if sys.argv[1:] == ["--cache-status"]:
        payload = read_cache_payload()
        print(json.dumps(cache_status(payload) if payload else {"synced_at": None, "message": "No sync has been saved yet."}, indent=2))
        sys.exit(0)
    print(f"Open http://{HOST}:{PORT}")
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
