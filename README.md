# Personal Health Data Viewer

A personal, read-only Healow FHIR connector. It runs only on the Mac where it is started and listens only on `127.0.0.1`.

## Run locally

```sh
cd healow-health-data
python3 -m pip install -r requirements.txt
python3 healow_local.py
```

Open http://127.0.0.1:8765/, select **Connect Healow** and complete the Healow approval. The first sync runs by itself and saves an encrypted copy of the records on this Mac. Then use **Show laboratory summary**, **Show cache status** or **Show saved records**.

To check the saved cache without showing any record content (sync date, counts per record type, gaps):

```sh
python3 healow_local.py --cache-status
```

## Moving to a new Mac

Follow the [new-Mac setup and handoff guide](docs/NEW-MAC-SETUP.md). OAuth access tokens are held only in the running local process and are never saved, so no active session transfers. The encrypted cache and its Keychain key stay on the Mac that created them.

## Privacy

The GitHub Pages site is only the registered OAuth callback page. It does not retrieve, store, or display health records. The local helper performs the token exchange and FHIR queries on the Mac where it runs, answers only requests addressed to `127.0.0.1:8765` or `localhost:8765`, and refuses cross-site reads.
