"""Encrypted, local-only storage and change detection for Healow syncs."""
import json
import os
from pathlib import Path

from cryptography.fernet import Fernet


def read_cache(path, key):
    path = Path(path)
    if not path.exists():
        return {"resources": {}}
    return json.loads(Fernet(key).decrypt(path.read_bytes()))


def write_cache(path, key, payload):
    """Encrypt and replace the cache atomically; the file is created 0600 from the start."""
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    token = Fernet(key).encrypt(json.dumps(payload, separators=(",", ":")).encode())
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(token)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except BaseException:
        if temporary.exists():
            temporary.unlink()
        raise


def merge_failed_types(previous, resources, errors):
    """Keep the last good copy of any resource type whose fetch failed this time."""
    merged = dict(resources)
    stale = []
    for resource_type in errors:
        if resource_type in previous.get("resources", {}):
            merged[resource_type] = previous["resources"][resource_type]
            stale.append(resource_type)
    return merged, sorted(stale)


def cache_status(payload):
    """Describe the cache with no record content: sync date, counts and gaps only."""
    resources = payload.get("resources", {})
    return {
        "synced_at": payload.get("synced_at"),
        "complete": payload.get("complete", False),
        "counts": {kind: len(items) for kind, items in sorted(resources.items())},
        "errors": payload.get("errors", {}),
        "truncated": payload.get("truncated", []),
        "stale_types": payload.get("stale_types", []),
    }


def detect_new_resources(previous, current):
    if not previous.get("synced_at"):
        return {"first_sync": True, "new": []}
    known = {
        (resource_type, resource.get("id"))
        for resource_type, resources in previous.get("resources", {}).items()
        for resource in resources
    }
    return {
        "first_sync": False,
        "new": [
            {"resource_type": resource_type, "id": resource.get("id")}
            for resource_type, resources in current.get("resources", {}).items()
            for resource in resources
            if (resource_type, resource.get("id")) not in known
        ],
    }
