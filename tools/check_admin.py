"""Offline check of generated indexes and API round trips. Run after both builds."""
import base64
import json
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "functions/api"))
import index as api


def check(profile, filename):
    api.SITE = api.SITES[profile]
    root = Path(api.SITE["prefix"]) / "content"
    data = json.loads(Path(filename).read_text())
    if profile == "main":
        menu = json.loads((root / "settings.json").read_text()).get("menu")
        if menu is None:
            menu = json.loads((root / "site.json").read_text())["menu"]
        assert api.validate_menu(data["menu"]) == menu
    for kind in ("posts", "pages", "projects"):
        rows = data.get(kind, [])
        files = sorted(str(p) for p in (root / kind).rglob("*.json"))
        assert sorted(r["file"] for r in rows) == files
        for name in files:
            original = Path(name).read_bytes()
            current = {"content": base64.b64encode(original), "sha": "original"}
            with patch.object(api, "gh_file", return_value=current), patch.object(api, "gh_put", return_value={"content": {"sha": "saved"}}) as put:
                request = api.get_doc({"file": name})
                request["doc"]["title"] = "Проверка"
                api.save_doc(request)
                path, raw, _, sha = put.call_args.args
                assert path == name and sha == "original"
                actual = json.loads(raw)
                for key, value in json.loads(original).items():
                    if key not in ("title", "modified"):
                        assert actual[key] == value, (name, key)
                current.update(content=base64.b64encode(raw), sha="saved")
                assert api.get_doc({"file": name})["doc"] == actual
                for operation in (api.save_doc, api.delete_doc):
                    try:
                        operation(request)
                    except api.HttpErr as error:
                        assert error.code == 409
                    else:
                        raise AssertionError("Stale change accepted")
        print(profile, kind, len(files))


if __name__ == "__main__":
    with patch.object(api, "gh", side_effect=AssertionError("Network disabled")):
        check("main", "site/data/admin.json")
        check("innermost", "site/data/sites/innermost.json")
