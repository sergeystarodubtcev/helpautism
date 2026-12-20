"""
API сайта «Искра Надежды» (Yandex Cloud Functions, Python 3.12, без зависимостей).

Запросы: POST/GET https://functions.yandexcloud.net/<id>?a=<действие>

  a=login   {password}                    -> {token}
  a=get     ?file=content/posts/2026/x.json -> документ записи        (нужен токен)
  a=save    {doc, file?}                  -> {file, path}            (нужен токен)
  a=delete  {file}                        -> {ok}                    (нужен токен)
  a=upload  {name, data(base64)}          -> {url}                   (нужен токен)
  a=form    {form, title, fields, page}   -> {ok}   письмо с формы сайта на почту

Параметр &site=innermost — то же самое для второго сайта «Сокровенный человек»
(файлы в sites/innermost/…, картинки -> sites/innermost/media/uploads/…).

Сохранение = коммит в GitHub; после коммита GitHub Actions пересобирает сайт и выкладывает его.

Переменная окружения HA_SECRETS — base64(JSON) с ключами:
  ADMIN_PASSWORD, GH_TOKEN, GH_REPO ("owner/repo"), GH_BRANCH, SMTP_USER, SMTP_PASSWORD, FORMS_TO
"""
import urllib.parse
import base64, hashlib, hmac, html, json, os, re, smtplib, ssl, time, urllib.error, urllib.request
from email.message import EmailMessage
from email.utils import formataddr

_cfg = None


def cfg():
    global _cfg
    if _cfg is None:
        raw = os.environ.get("HA_SECRETS", "")
        _cfg = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode()) if raw else {}
        for k in ("ADMIN_PASSWORD", "GH_TOKEN", "GH_REPO", "GH_BRANCH", "SMTP_USER", "SMTP_PASSWORD", "FORMS_TO"):
            _cfg.setdefault(k, os.environ.get(k, ""))
    return _cfg


CORS = {"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "Content-Type, X-Admin-Token",
        "Access-Control-Allow-Methods": "GET, POST, OPTIONS", "Content-Type": "application/json; charset=utf-8"}


def resp(code, body):
    return {"statusCode": code, "headers": CORS, "body": json.dumps(body, ensure_ascii=False)}


class HttpErr(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code, self.msg = code, msg


# ---------- авторизация (токен = подпись HMAC, живёт 12 часов) ----------
def _key():
    c = cfg()
    return hashlib.sha256(("ha|" + c["ADMIN_PASSWORD"] + "|" + c["GH_TOKEN"]).encode()).digest()


def make_token():
    exp = str(int(time.time()) + 12 * 3600)
    sig = hmac.new(_key(), exp.encode(), hashlib.sha256).hexdigest()
    return exp + "." + sig


def check_token(event):
    h = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    # свой заголовок: «Authorization» Яндекс Облако принимает за IAM-токен и отклоняет запрос
    tok = (h.get("x-admin-token") or "").strip()
    try:
        exp, sig = tok.split(".", 1)
        good = hmac.new(_key(), exp.encode(), hashlib.sha256).hexdigest()
        if hmac.compare_digest(sig, good) and int(exp) > time.time():
            return
    except Exception:
        pass
    raise HttpErr(401, "Нужно войти заново")


_fails = {}


def login(body, ip):
    c = cfg()
    now = time.time()
    n, t0 = _fails.get(ip, (0, now))
    if n >= 8 and now - t0 < 900:
        raise HttpErr(429, "Слишком много попыток, подождите 15 минут")
    if not c["ADMIN_PASSWORD"] or not hmac.compare_digest(str(body.get("password", "")).encode(), c["ADMIN_PASSWORD"].encode()):
        _fails[ip] = (n + 1, t0 if n else now)
        time.sleep(1)
        raise HttpErr(403, "Неверный пароль")
    _fails.pop(ip, None)
    return {"token": make_token()}


# ---------- GitHub ----------
def gh(method, path, data=None):
    c = cfg()
    req = urllib.request.Request("https://api.github.com/repos/" + c["GH_REPO"] + path, method=method,
                                 data=json.dumps(data).encode() if data is not None else None,
                                 headers={"Authorization": "Bearer " + c["GH_TOKEN"], "Accept": "application/vnd.github+json",
                                          "User-Agent": "helpautism-admin", "X-GitHub-Api-Version": "2022-11-28"})
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        if e.code == 404 and method == "GET":
            return None
        if e.code in (409, 422):
            raise HttpErr(409, "Конфликт версий или адресов. Скопируйте правки и откройте запись заново.")
        raise HttpErr(502, f"Не удалось обратиться к GitHub ({e.code}). Повторите позже.")


def gh_file(path):
    return gh("GET", "/contents/" + urllib.request.quote(path) + "?ref=" + urllib.request.quote(cfg()["GH_BRANCH"]))


def gh_put(path, content_bytes, message, sha=None):
    data = {"message": message, "content": base64.b64encode(content_bytes).decode(), "branch": cfg()["GH_BRANCH"],
            "committer": {"name": "Админка сайта", "email": "admin@helpautism.ru"}}
    if sha:
        data["sha"] = sha
    return gh("PUT", "/contents/" + urllib.request.quote(path), data)


def check_version(body, current):
    if "sha" in body and body["sha"] != (current or {}).get("sha"):
        raise HttpErr(409, "Этот материал изменён другим редактором. Скопируйте правки и откройте свежую версию.")


def gh_delete(path, message, body):
    f = gh_file(path)
    check_version(body, f)
    if not f:
        return
    gh("DELETE", "/contents/" + urllib.request.quote(path), {"message": message, "sha": f["sha"], "branch": cfg()["GH_BRANCH"],
                                                             "committer": {"name": "Админка сайта", "email": "admin@helpautism.ru"}})


# ---------- сайты (профили админки) ----------
SITES = {
    "main": {"prefix": "", "media": "media/wp-content/uploads", "url": "/wp-content/uploads"},
    "innermost": {"prefix": "sites/innermost/", "media": "sites/innermost/media/uploads", "url": "/uploads"},
}
SITE = SITES["main"]


def file_ok(f):
    return bool(re.match(r"^" + re.escape(SITE["prefix"]) + r"content/(posts/\d{4}|pages|projects)/[a-z0-9_`🌟\-%.]+\.json$", f or "", re.I))


# ---------- записи ----------
TR = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюя", ["a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "j", "k", "l", "m", "n", "o", "p", "r", "s", "t", "u", "f", "h", "c", "ch", "sh", "shh", "", "y", "", "e", "yu", "ya"]))


def slugify(s):
    s = "".join(TR.get(ch, ch) for ch in (s or "").lower())
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s[:70].strip("-") or "zapis"


def clean_html(h):
    h = re.sub(r"(?is)<(script|style|iframe(?![^>]*(youtube|vk\.com|vkvideo|rutube))|object|embed)[^>]*>.*?</\1>", "", h or "")
    h = re.sub(r"(?is)\son\w+\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s>]+)", "", h)
    h = re.sub(r"(?is)javascript:", "", h)
    return h.strip()


def excerpt(h, n=220):
    t = html.unescape(re.sub(r"<[^>]+>", " ", h))
    t = re.sub(r"\s+", " ", t).strip()
    return (t[:n].rsplit(" ", 1)[0] + "…") if len(t) > n else t


def get_doc(q):
    f = q.get("file", "")
    if not file_ok(f):
        raise HttpErr(400, "Неверный файл")
    r = gh_file(f)
    if not r:
        raise HttpErr(404, "Запись не найдена")
    return {"file": f, "sha": r["sha"], "doc": json.loads(base64.b64decode(r["content"]).decode())}


def save_doc(body):
    d = body.get("doc") or {}
    title = str(d.get("title", "")).strip()
    typ = d.get("type") if d.get("type") in ("page", "project") else "post"
    if typ == "project" and SITE is not SITES["innermost"]:
        raise HttpErr(400, "Проекты есть только у сайта «Сокровенный человек»")
    date = str(d.get("date") or time.strftime("%Y-%m-%d"))
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
        raise HttpErr(400, "Неверная дата")
    slug = slugify(d.get("slug") or title)
    content = clean_html(d.get("content", ""))
    old = body.get("file") or ""
    if old and not file_ok(old):
        raise HttpErr(400, "Неверный файл")
    prev = {}
    if old:
        r = gh_file(old)
        check_version(body, r)
        if not r:
            raise HttpErr(404, "Материал удалён. Сохраните текст отдельно.")
        prev = json.loads(base64.b64decode(r["content"]).decode())
        if typ != prev["type"]:
            raise HttpErr(400, "Нельзя менять тип материала")
        slug = prev["slug"]
        if d.get("content") == prev["content"]:
            content = prev["content"]
        else:
            # Сохраняем только исходные встраивания из доверенной версии GitHub.
            raw = d.get("content", "")
            blocks = re.finditer(r"(?is)<(iframe|script|object|style)\b[^>]*>.*?</\1>", prev["content"])
            restore = {}
            for i, match in enumerate(blocks):
                marker = f"<!--ha-original-{i}-->"
                if marker not in raw and match[0] in raw:
                    raw = raw.replace(match[0], marker, 1)
                    restore[marker] = match[0]
            content = clean_html(raw)
            for marker, block in restore.items():
                content = content.replace(marker, block, 1)
    if not title and (not old or prev.get("title")):
        raise HttpErr(400, "Нужен заголовок")
    doc = dict(prev)
    doc.update({
        "id": prev.get("id") or int(time.time()), "type": typ, "slug": slug, "title": title, "date": date,
        "modified": time.strftime("%Y-%m-%d"),
        "categories": [re.sub(r"[^a-z0-9_-]", "", c) for c in d.get("categories", []) if c][:10],
        "thumbnail": str(d.get("thumbnail") or ""), "gallery": [str(x) for x in d.get("gallery", [])][:200],
        "excerpt": str(d.get("excerpt") or "").strip() or excerpt(content), "content": content,
    })
    if typ == "project":
        try:
            order = max(1, min(999, int(d.get("order") or prev.get("order") or 99)))
        except (TypeError, ValueError):
            order = 99
        doc.update({"subtitle": str(d.get("subtitle") or "").strip()[:160], "order": order, "categories": []})
        doc["path"] = f"/proekty/{slug}/"
        new = f"{SITE['prefix']}content/projects/{slug}.json"
    elif typ == "post":
        doc["path"] = f"/{date[:4]}/{date[5:7]}/{date[8:10]}/{slug}/"
        new = f"{SITE['prefix']}content/posts/{date[:4]}/{slug}.json"
    else:
        doc["path"] = prev.get("path") or f"/{slug}/"
        new = old or f"{SITE['prefix']}content/pages/{slug}.json"
    # У импортированных записей имя файла, slug и адрес могут различаться.
    if old:
        new = old
        doc["path"] = prev["path"]
        if d.get("excerpt", prev.get("excerpt")) == prev.get("excerpt") and content == prev["content"]:
            doc["excerpt"] = prev.get("excerpt", "")
    data = json.dumps(doc, ensure_ascii=False, indent=1).encode()
    existing = r if old else gh_file(new)
    if existing and new != old:
        raise HttpErr(409, "Запись с таким адресом уже есть — измените заголовок или адрес")
    saved = gh_put(new, data, f"Админка: {title[:60]}", existing["sha"] if existing else None)
    return {"file": new, "path": doc["path"], "slug": slug, "sha": saved["content"]["sha"]}


def delete_doc(body):
    f = body.get("file", "")
    if not file_ok(f):
        raise HttpErr(400, "Неверный файл")
    gh_delete(f, "Админка: удалена запись " + f.rsplit("/", 1)[-1], body)
    return {"ok": True}


def upload(body):
    name = str(body.get("name", "image.jpg"))
    ext = (name.rsplit(".", 1)[-1] if "." in name else "jpg").lower()
    if ext not in ("jpg", "jpeg", "png", "webp", "gif", "pdf", "docx", "doc", "xlsx", "pptx"):
        raise HttpErr(400, "Такой тип файла нельзя загрузить")
    raw = base64.b64decode(body.get("data", ""))
    if len(raw) > 15 * 1024 * 1024:
        raise HttpErr(413, "Файл больше 15 МБ")
    base = slugify(name.rsplit(".", 1)[0])
    ym = time.strftime("%Y/%m")
    rel = f"{ym}/{base}-{time.time_ns()}.{ext}"
    gh_put(SITE["media"] + "/" + rel, raw, "Админка: файл " + rel.rsplit("/", 1)[-1])
    return {"url": SITE["url"] + "/" + rel}


# ---------- настройки сайта (content/settings.json) ----------
HEX = re.compile(r"^#[0-9a-fA-F]{6}$")


def settings_file():
    return SITE["prefix"] + "content/settings.json"


def get_settings():
    r = gh_file(settings_file())
    return {"sha": r["sha"] if r else None, "settings": json.loads(base64.b64decode(r["content"]).decode()) if r else {}}


def save_settings(body):
    new = body.get("settings") or {}
    r = gh_file(settings_file())
    check_version(body, r)
    cur = json.loads(base64.b64decode(r["content"]).decode()) if r else {}
    out = dict(cur)
    if "hero_image" in new:
        hi = str(new["hero_image"] or "")
        if hi and not img_ok(hi):
            raise HttpErr(400, "Неверная картинка")
        out["hero_image"] = hi
    if "colors" in new:
        c = {k: v for k, v in (new["colors"] or {}).items() if k in ("ink", "accent", "cta") and HEX.match(str(v))}
        out["colors"] = {**cur.get("colors", {}), **c}
    if "social" in new:
        soc = {}
        for k, v in (new["social"] or {}).items():
            v = str(v or "").strip()
            if k in ("vk", "max", "ok", "dzen", "telegram", "youtube") and (not v or re.match(r"^https://[^\s\"'<>]+$", v)):
                soc[k] = v
        out["social"] = {**cur.get("social", {}), **soc}
    if "programs" in new:
        progs = []
        for g in (new["programs"] or [])[:10]:
            items = [str(x).strip()[:150] for x in (g.get("items") or []) if str(x).strip()][:30]
            name = str(g.get("group", "")).strip()[:80]
            if name and items:
                progs.append({"group": name, "items": items})
        out["programs"] = progs
    if "donate" in new:
        d = new["donate"] or {}
        dd = dict(cur.get("donate", {}))
        for k in ("title", "text"):
            if k in d:
                dd[k] = str(d[k]).strip()[:500]
        if "url" in d:
            u = str(d["url"] or "").strip()
            if u and not re.match(r"^https://[^\s\"'<>]+$", u):
                raise HttpErr(400, "Ссылка на оплату должна начинаться с https://")
            dd["url"] = u
        out["donate"] = dd
    if SITE is SITES["innermost"]:
        inner_settings(new, cur, out)
    elif "homepage" in new:
        home = new["homepage"]
        if not re.fullmatch(r"[^@\s<>\"]+@[^@\s<>\"]+\.[^@\s<>\"]+", home["email"]):
            raise HttpErr(400, "Проверьте почту в подвале")
        for k in ("phone", "city"):
            if not re.fullmatch(r"[+()0-9 -]{6,30}", home[k]):
                raise HttpErr(400, "Проверьте телефоны в подвале")
        out["homepage"] = {k: _txt(home[k]) for k in ("lead", "email", "phone", "city")}
        out["menu"] = validate_menu(new.get("menu"))
    saved = gh_put(settings_file(), json.dumps(out, ensure_ascii=False, indent=1).encode(), "Админка: настройки сайта", r["sha"] if r else None)
    return {"ok": True, "sha": saved["content"]["sha"], "settings": out}


def validate_menu(rows, depth=0):
    if not isinstance(rows, list) or (depth == 0 and not rows):
        raise HttpErr(400, "Добавьте раздел в меню")
    result = []
    for row in rows:
        title, url = row["title"].strip(), row["url"].strip()
        if not title or not link_ok(url) or url.startswith("//") or (depth >= 2 and row.get("children")):
            raise HttpErr(400, "Проверьте названия и адреса меню. Адрес начинается с / или https://")
        result.append({"title": title, "url": url, "children": validate_menu(row.get("children", []), depth + 1)})
    return result


def img_ok(u):
    return bool(re.match(r"^" + re.escape(SITE["url"]) + r"/[\w./%-]+$", str(u or "")))


def link_ok(u):
    return bool(re.match(r"^(https://[^\s\"'<>]+|/[\w./%#-]*|#[\w-]*)$", u))


def _txt(v, n=600):
    return str(v or "").strip()[:n]


def inner_settings(new, cur, out):
    """Тексты главной «Сокровенного человека»: каждое поле проверяется и обрезается."""
    def section(name, keys):
        if name in new and isinstance(new[name], dict):
            sec = dict(cur.get(name, {}))
            for k, n in keys.items():
                if k in new[name]:
                    sec[k] = _txt(new[name][k], n)
            out[name] = sec
    section("hero", {"title": 120, "subtitle": 160, "text": 600})
    section("about", {"title": 80, "text": 3000, "button": 80})
    section("contacts", {"caption": 200, "person": 120, "phone": 60, "email": 120, "org": 200, "inn": 20})
    if "help" in new and isinstance(new["help"], dict):
        h = new["help"]
        out["help"] = {"title": _txt(h.get("title"), 120), "text": _txt(h.get("text"), 1000),
                       "items": [_txt(x, 150) for x in (h.get("items") or []) if _txt(x)][:20]}
    if "footer" in new:
        out["footer"] = _txt(new["footer"], 600)
    if "donate" in new:
        d = new["donate"] or {}
        if "requisites" in d:
            out["donate"]["requisites"] = _txt(d["requisites"], 2000)
        if "qr" in d:
            q = _txt(d["qr"], 300)
            if q and not img_ok(q):
                raise HttpErr(400, "Неверная картинка QR-кода")
            out["donate"]["qr"] = q
    if "projects" in new:
        pr = []
        for p in (new["projects"] or [])[:12]:
            img = _txt(p.get("image"), 300)
            if img and not img_ok(img):
                raise HttpErr(400, "Неверная картинка проекта")
            if _txt(p.get("title")):
                pr.append({"title": _txt(p.get("title"), 80), "subtitle": _txt(p.get("subtitle"), 160), "image": img, "text": _txt(p.get("text"), 1500)})
        out["projects"] = pr
    if "contacts" in new and isinstance(new["contacts"].get("docs"), list):
        docs = []
        for x in new["contacts"]["docs"]:
            u = _txt(x.get("url"), 500)
            if _txt(x.get("title")) and u:
                if not link_ok(u) or not u.startswith(("https://", "/uploads/")):
                    raise HttpErr(400, "Ссылка на документ должна начинаться с https://")
                docs.append({"title": _txt(x.get("title"), 80), "url": u})
        out["contacts"]["docs"] = docs


# ---------- формы сайта -> почта ----------
def send_form(body):
    c = cfg()
    if body.get("website"):  # поле-ловушка для ботов
        return {"ok": True}
    fields = body.get("fields") or {}
    if not isinstance(fields, dict) or not fields or len(json.dumps(fields)) > 20000:
        raise HttpErr(400, "Пустая форма")
    title = str(body.get("title", "Форма с сайта"))[:120]
    lines = [f"{k}: {v}" for k, v in fields.items()]
    lines += ["", "Страница: " + str(body.get("page", ""))[:300]]
    msg = EmailMessage()
    msg["Subject"] = "Сайт: " + title
    msg["From"] = formataddr(("Сайт helpautism.ru", c["SMTP_USER"]))
    msg["To"] = c["FORMS_TO"] or c["SMTP_USER"]
    reply = next((v for k, v in fields.items() if re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", str(v))), None)
    if reply:
        msg["Reply-To"] = str(reply)
    msg.set_content("\n".join(lines))
    with smtplib.SMTP_SSL("smtp.yandex.ru", 465, context=ssl.create_default_context(), timeout=20) as s:
        s.login(c["SMTP_USER"], c["SMTP_PASSWORD"])
        s.send_message(msg)
    return {"ok": True}


# Журнал строится по ветке публикации. Подписанный указатель выдаётся только
# для коммитов из её истории и только для выбранного профиля и файла.
def history_path(path):
    if path and not (file_ok(path) or path == settings_file()):
        raise HttpErr(400, "Материал не принадлежит этому сайту")
    return path or SITE["prefix"] + "content"


def history_ticket(ref, path):
    scope = json.dumps([cfg()["GH_BRANCH"], history_path(path), ref]).encode()
    return hmac.new(_key(), b"history:" + scope, hashlib.sha256).hexdigest()


def journal(q):
    path = q.get("file", "")
    page = q.get("page", "1")
    if not re.fullmatch(r"[1-9]\d{0,7}", page):
        raise HttpErr(400, "Неверная страница")
    params = urllib.parse.urlencode(dict(path=history_path(path), sha=cfg()["GH_BRANCH"], page=page, per_page=20))
    commits = gh("GET", "/commits?" + params)
    if commits is None:
        raise HttpErr(502, "Не удалось получить журнал")
    rows = []
    for item in commits:
        commit = item["commit"]
        ref = item["sha"]
        row = {"ref": ref, "ticket": history_ticket(ref, path),
               "date": commit["committer"]["date"], "author": commit["committer"]["name"],
               "message": commit["message"].split("\n")[0][:220]}
        if item["parents"] and not path:
            parent = item["parents"][0]["sha"]
            row["before"] = {"ref": parent, "ticket": history_ticket(parent, path)}
        rows.append(row)
    return {"rows": rows, "more": len(rows) == 20}


def snapshot(ref):
    root = history_path("")
    result = gh("GET", f"/git/trees/{ref}:{root}?recursive=1")
    if result is None or result.get("truncated"):
        raise HttpErr(409, "Для этого момента нет полного архива сайта. Выберите другую дату.")
    files = {}
    for item in result["tree"]:
        path = root + "/" + item["path"]
        if item["type"] == "blob" and (file_ok(path) or path == settings_file()):
            if item["mode"] != "100644":
                raise HttpErr(409, "Формат архива несовместим")
            files[path] = item["sha"]
    if not files:
        raise HttpErr(409, "В этом архиве нет материалов сайта")
    return files


def restore_site(ref, body, write):
    branch = urllib.parse.quote(cfg()["GH_BRANCH"], safe="/")
    head = gh("GET", "/git/ref/heads/" + branch)["object"]["sha"]
    if write and body.get("head") != head:
        raise HttpErr(409, "После предпросмотра появились новые правки. Повторите сравнение.")
    old, current = snapshot(ref), snapshot(head)
    changes = [{"file": f, "kind": "add" if f not in current else "remove" if f not in old else "edit"}
               for f in sorted(old.keys() | current.keys()) if current.get(f) != old.get(f)]
    if not write:
        return {"changes": changes, "head": head}
    if not changes or body.get("confirm") != "site":
        raise HttpErr(400, "Подтвердите восстановление после просмотра изменений")
    # Пишем только редактируемые JSON одним коммитом. Ветка обновляется
    # только fast-forward, в том числе при конкурентной записи после проверки.
    tree = [{"path": c["file"], "mode": "100644", "type": "blob", "sha": old.get(c["file"])} for c in changes]
    base = gh("GET", "/git/commits/" + head)["tree"]["sha"]
    new_tree = gh("POST", "/git/trees", {"base_tree": base, "tree": tree})
    commit = gh("POST", "/git/commits", {
        "message": "Админка: восстановление контента " + history_path("") + " от " + ref[:10],
        "parents": [head], "tree": new_tree["sha"],
        "committer": {"name": "Админка сайта", "email": "admin@helpautism.ru"}})
    gh("PATCH", "/git/refs/heads/" + branch, {"sha": commit["sha"], "force": False})
    return {"ok": True, "commit": commit["sha"]}


def revision(body, write=False):
    ref, scope = body.get("ref", ""), body.get("scope", "")
    if not re.fullmatch("[0-9a-f]{40}", ref) or not hmac.compare_digest(history_ticket(ref, scope), body.get("ticket", "")):
        raise HttpErr(403, "Заново откройте журнал этого сайта")
    path = body.get("file", "")
    if scope and path != scope:
        raise HttpErr(400, "Выбран другой материал")
    if not path:
        return restore_site(ref, body, write)
    history_path(path)
    old = gh("GET", "/contents/" + urllib.parse.quote(path) + "?ref=" + ref)
    if not old:
        raise HttpErr(404, "В этот момент материал отсутствовал. Выберите более раннюю версию.")
    raw = base64.b64decode(old["content"])
    doc = json.loads(raw)
    if path != settings_file() and not all(k in doc for k in ("title", "content", "slug", "type")):
        raise HttpErr(409, "Этот формат документа устарел")
    current = gh_file(path)
    if not write:
        return {"doc": doc, "sha": current["sha"] if current else None,
                "same": bool(current and current["sha"] == old["sha"])}
    if "sha" not in body or body.get("confirm") != "file":
        raise HttpErr(400, "Сначала просмотрите версию")
    check_version(body, current)
    if current and old["sha"] == current["sha"]:
        raise HttpErr(409, "Эта версия уже используется")
    title = doc.get("title") or ("Настройки" if path == settings_file() else doc["slug"])
    saved = gh_put(path, raw, "Админка: восстановление «" + title[:65] + "» от " + ref[:10], body["sha"])
    return {"ok": True, "sha": saved["content"]["sha"]}


def handler(event, context):
    method = event.get("httpMethod", "GET")
    if method == "OPTIONS":
        return {"statusCode": 204, "headers": CORS, "body": ""}
    q = event.get("queryStringParameters") or {}
    a = q.get("a", "")
    try:
        body = {}
        if event.get("body"):
            raw = event["body"]
            if event.get("isBase64Encoded"):
                raw = base64.b64decode(raw).decode()
            body = json.loads(raw)
        ip = ((event.get("requestContext") or {}).get("identity") or {}).get("sourceIp", "?")
        global SITE
        SITE = SITES.get(q.get("site") or "main")
        if SITE is None:
            raise HttpErr(400, "Неизвестный сайт")
        if a == "login":
            return resp(200, login(body, ip))
        if a == "form":
            return resp(200, send_form(body))
        check_token(event)
        if a == "history":
            return resp(200, journal(q))
        if a in ("revision", "restore") and method == "POST":
            return resp(200, revision(body, a == "restore"))
        if a == "get":
            return resp(200, get_doc(q))
        if a == "save":
            return resp(200, save_doc(body))
        if a == "delete":
            return resp(200, delete_doc(body))
        if a == "upload":
            return resp(200, upload(body))
        if a == "settings":
            return resp(200, save_settings(body) if body else get_settings())
        if a == "ping":
            return resp(200, {"ok": True})
        raise HttpErr(404, "Неизвестное действие")
    except HttpErr as e:
        return resp(e.code, {"error": e.msg})
    except Exception as e:  # не показываем подробности наружу
        print("ERROR", repr(e))
        return resp(500, {"error": "Ошибка сервера"})
