"""Read-only deployment check. Never log authentication headers or content."""
import json
import os
import urllib.request


def call(action, profile, token=None, body=None):
    url = os.environ["HA_API_URL"] + "?a=" + action + "&site=" + profile
    headers = {"Content-Type": "application/json"}
    if token:
        headers["X-Admin-Token"] = token
    request = urllib.request.Request(url, headers=headers, data=json.dumps(body).encode() if body else None)
    with urllib.request.urlopen(request, timeout=28) as response:
        return json.load(response)


def main():
    token = call("login", "main", body={"password": os.environ["ADMIN_PASSWORD"]})["token"]
    for profile, prefix in (("main", ""), ("innermost", "sites/innermost/")):
        for path in ("", prefix + "content/settings.json"):
            log = call("history&file=" + path, profile, token)
            version = log["rows"][0]
            preview = call("revision", profile, token, {
                "scope": path, "file": path, "ref": version["ref"], "ticket": version["ticket"]})
            if path:
                assert preview["same"] and preview["doc"]
            else:
                assert not preview["changes"] and preview["head"]
        print(profile, "history and settings preview OK")


if __name__ == "__main__":
    main()
