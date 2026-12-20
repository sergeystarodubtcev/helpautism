"""Build a small publication status index without publishing draft content."""
import hashlib
import json
from pathlib import Path


def write_versions(destination, root, files):
    versions = {}
    for name in files:
        data = (Path(root) / name).read_bytes()
        # GitHub Contents API returns the Git blob ID for each saved file.
        versions[name] = hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()
    Path(destination).write_text(json.dumps(versions), encoding="utf-8")
