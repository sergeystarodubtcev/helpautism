"""Exercise the authenticated journal against an isolated in-memory GitHub fixture."""
import base64
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "functions/api"))
import index as api

FIRST, HEAD, RESTORED = "a"*40, "b"*40, "c"*40
DOC = b'{"type":"page","title":"Before","path":"/old/","slug":"old","content":"<table></table>"}'


class Journal(unittest.TestCase):
    def setUp(self):
        self.writes = []
        self.head = HEAD
        self.files = {FIRST: {"settings.json": "old", "pages/old.json": "archived"},
                      HEAD: {"settings.json": "new", "pages/new.json": "created"}}
        self.enterContext(patch.object(api, "_cfg", {"GH_BRANCH":"test", "GH_TOKEN":"fake", "ADMIN_PASSWORD":"fixture"}))
        self.enterContext(patch.object(api, "gh", side_effect=self.github))
        self.token = api.make_token()

    def github(self, method, path, data=None):
        root = api.SITE["prefix"] + "content/"
        if method != "GET":
            self.writes.append((method,path,data))
            return {"sha":RESTORED,"content":{"sha":"archived"}}
        if path.startswith("/commits?"):
            return [{"sha":HEAD, "parents":[{"sha":FIRST}],
                     "commit":{"message":"Edit","committer":{"date":"2026-01-01","name":"Admin"}}}]
        if path == "/git/ref/heads/test":
            return {"object":{"sha":self.head}}
        if path == "/git/commits/" + HEAD:
            return {"tree":{"sha":"base"}}
        if path.startswith("/git/trees/"):
            ref = path.split("/")[3].split(":")[0]
            files = dict(self.files[ref], **{"forms.json":ref,"site.json":ref})
            return {"tree":[{"type":"blob","mode":"100644","path":f,"sha":v} for f,v in files.items()]}
        if path.startswith("/contents/" + root):
            name, ref = unquote(path[len("/contents/" + root):]).split("?ref=")
            sha = self.files[HEAD if ref=="test" else ref].get(name)
            return {"sha":sha,"content":base64.b64encode(DOC).decode()} if sha else None
        self.fail(path)

    def call(self, action, body=None, site="main", expected=200):
        response = api.handler({"httpMethod":"POST" if body else "GET",
            "queryStringParameters":{"a":action,"site":site}, "headers":{"X-Admin-Token":self.token},
            "body":json.dumps(body) if body else ""}, None)
        self.assertEqual(response["statusCode"],expected,response["body"])
        return json.loads(response["body"])

    def before(self, site="main"):
        return self.call("history",site=site)["rows"][0]["before"]

    def test_site(self):
        data = self.before("innermost")
        result = self.call("revision",data,"innermost")
        self.assertEqual(sorted(x["kind"] for x in result["changes"]), ["add","edit","remove"])
        self.assertFalse(self.writes)
        data.update(head=result["head"],confirm="site")
        self.call("restore",data,"innermost")
        tree,commit,update = self.writes
        self.assertEqual(tree[2]["base_tree"],"base")
        self.assertEqual({v["path"]:v["sha"] for v in tree[2]["tree"]},
            {"sites/innermost/content/settings.json":"old","sites/innermost/content/pages/new.json":None,
             "sites/innermost/content/pages/old.json":"archived"})
        self.assertEqual(commit[2]["parents"],[HEAD])
        self.assertEqual(update,("PATCH","/git/refs/heads/test",{"sha":RESTORED,"force":False}))

    def test_restore_deleted(self):
        data = dict(self.before(),file="content/pages/old.json")
        self.assertIsNone(self.call("revision",data)["sha"])
        self.call("restore",dict(data,sha=None,confirm="file"))
        method,path,body = self.writes[0]
        self.assertEqual((method,path),("PUT","/contents/content/pages/old.json"))
        self.assertNotIn("sha",body)
        self.assertEqual(base64.b64decode(body["content"]),DOC)

    def test_conflicts(self):
        data = self.before()
        self.call("restore",dict(data,head=FIRST,confirm="site"),expected=409)
        self.call("restore",dict(data,file="content/settings.json",sha="outdated",confirm="file"),expected=409)
        self.call("restore",dict(data,file="content/pages/old.json",confirm="file"),expected=400)
        self.assertFalse(self.writes)

    def test_scope(self):
        data = self.before()
        self.call("revision",data,"innermost",403)
        self.call("revision",dict(data,ref=HEAD),expected=403)
        for path in ("content/forms.json","../admin/index.html","sites/innermost/content/settings.json"):
            self.call("revision",dict(data,file=path),expected=400)
        self.token=""
        self.call("history",expected=401)
        self.assertFalse(self.writes)


if __name__ == "__main__":
    unittest.main()
