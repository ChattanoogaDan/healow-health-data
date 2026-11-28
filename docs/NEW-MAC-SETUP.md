# New Mac setup and project handoff

## Purpose

This project is the owner's personal, read-only Healow/eClinicalWorks FHIR viewer. It connects only after the owner approves access through Healow. It is not a clinical tool, does not write to Healow, and does not send health records to GitHub Pages.

## Current working architecture

- **Source repository:** https://github.com/ChattanoogaDan/healow-health-data
- **Repository visibility:** public. It contains code and non-PHI setup documentation only.
- **GitHub Pages callback:** https://chattanoogadan.github.io/healow-health-data/callback.html
- **Local application:** `healow_local.py`, bound only to `127.0.0.1:8765`, answering only `127.0.0.1:8765` and `localhost:8765` Host headers and refusing cross-site reads
- **OAuth mode:** public OAuth client, Authorization Code flow with PKCE (S256) and a single-use state value
- **FHIR endpoint:** the Healow R4 endpoint for the authorized practice
- **Access token:** process memory only; lost at restart by design. No refresh token is requested or kept.
- **Encrypted cache:** `~/.healow-health-data/sync-cache.enc` (Fernet), owner-only permissions, key in the login Keychain under service `healow-health-data-cache`. The key is never replaced if the Keychain is locked or unreadable.
- **Sync:** every patient-scoped search follows all result pages on the same FHIR server. The cache records per-type errors, truncated types, types kept from the previous sync, and whether the sync was complete.

The static GitHub Pages callback forwards the temporary authorization response to the loopback-only local helper. That is necessary because Healow's token endpoint does not permit a token exchange directly from the GitHub Pages browser origin.

## What does not move to the new Mac

Do **not** copy or commit:

- portal passwords, MFA codes, recovery answers, access tokens, authorization codes, refresh tokens, or session cookies
- FHIR JSON responses, laboratory data, browser downloads, screenshots, or local logs containing health data
- the encrypted cache or its Keychain key
- the current running process

`.gitignore` blocks the common file types for these, but check `git status` before every commit.

## New Mac steps

1. Install or confirm Apple Command Line Tools and Python 3:

   ```sh
   xcode-select --install
   python3 --version
   git --version
   ```

2. Clone the project and install its one dependency:

   ```sh
   git clone https://github.com/ChattanoogaDan/healow-health-data.git
   cd healow-health-data
   python3 -m pip install -r requirements.txt
   ```

3. Run the tests:

   ```sh
   python3 -m unittest test_healow_local.py test_sync_store.py -v
   ```

4. Run the local-only connector:

   ```sh
   python3 healow_local.py
   ```

5. On that Mac, open http://127.0.0.1:8765/.

6. Choose **Connect Healow**, sign in, and approve the read-only request. Do not paste any token into chat. Allow the Keychain prompt if one appears.

7. The first sync runs automatically. Use **Show cache status** to confirm the sync date and whether it was complete, then **Show laboratory summary** or **Show saved records**.

No Healow app re-registration is expected: the registered GitHub Pages callback remains unchanged and the same public-client configuration is in the source project.

## Routine operation

```sh
cd ~/healow-health-data
python3 healow_local.py
```

Then use the local browser URL. Authorize after a restart or when Healow access expires, and press **Sync now** to refresh the cache. `python3 healow_local.py --cache-status` prints the sync date, counts and gaps without any record content.

## For a future assistant session

Read, in order:

1. `README.md`
2. this file
3. `healow_local.py` and `sync_store.py`
4. `test_healow_local.py` and `test_sync_store.py`

Run the test suite before and after editing:

```sh
python3 -m unittest test_healow_local.py test_sync_store.py -v
```

Use strict test-first changes. Keep API scopes read-only and use the official Healow OAuth/FHIR flow. A working local viewer does not itself give any chat assistant access to the medical data; a separate explicit, least-privilege bridge is required.
