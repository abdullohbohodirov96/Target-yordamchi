"""test_ads_management_disabled_offline.py — Replix reklamani BOSHQARMAYDI,
faqat lidlarni tortadi (2026-12, egasi qarori: "toliq target boshqarishga
ruhsatini toxtat ... faqat kelgan leadlarni tortib olsin, boshqaruvni olib
tashla"). META_ADS_MANAGEMENT o'rnatilmagan (standart) holat:

  1. Meta'ga reklamani o'zgartiruvchi HAR QANDAY yozuv (status, byudjet,
     auditoriya, kampaniya/adset/reklama/kreativ yaratish, forma, rasm/video
     yuklash, umumiy _update_object) TARMOQQA CHIQMASDAN bloklanadi.
  2. Reklamaga tegmaydigan yozuvlar ochiq: CAPI (/events), xabar (/messages),
     webhook obunasi (/subscribed_apps). O'qish (GET) ochiq.
  3. Fon vazifalari: soatlik AI audit/tuzatish va CPL avto-pauza ishlamaydi,
     scheduler ularni ro'yxatga qo'shmaydi; lid sync va byudjet ogohlantirish qoladi.
  4. Veb: Avtopilot, CPL sozlamalari, qayta yoqish, kreativdan target --
     yopiq (flash + dashboard, API -> 403); menyuda Avtopilot va CPL yo'q;
     lidlar sahifasi ishlaydi.
"""
import os
import sys
import tempfile
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(tempfile.mkdtemp(), 'amd.db')}"
os.environ.pop("META_ADS_MANAGEMENT", None)
for k, v in (("ANTHROPIC_API_KEY", "x"), ("META_ACCESS_TOKEN", "x"), ("META_AD_ACCOUNT_ID", "act_1"), ("FLASK_SECRET_KEY", "s")):
    os.environ.setdefault(k, v)

import requests  # noqa: E402

import meta_api  # noqa: E402

FAILED = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        FAILED.append(name)


check("standart holatda boshqaruv O'CHIQ", meta_api.ads_management_enabled() is False)

# 1. Boshqaruv yozuvlari bloklanadi -- tarmoqqa chiqmasdan
blocked_calls = [
    ("status (pause/yoqish)", lambda: meta_api._post("123456", {"status": "PAUSED"})),
    ("byudjet", lambda: meta_api._post("123456", {"daily_budget": 5000})),
    ("kampaniya yaratish", lambda: meta_api._post("act_1/campaigns", {"name": "x"})),
    ("adset yaratish", lambda: meta_api._post("act_1/adsets", {"name": "x"})),
    ("reklama yaratish", lambda: meta_api._post("act_1/ads", {"name": "x"})),
    ("kreativ yaratish", lambda: meta_api._post("act_1/adcreatives", {"name": "x"})),
    ("adset nusxasi", lambda: meta_api._post("123/copies", {})),
    ("lid forma yaratish", lambda: meta_api._post("page1/leadgen_forms", {})),
    ("rasm yuklash", lambda: meta_api._post_multipart("act_1/adimages", {}, {"filename": ("a.png", b"x", "image/png")})),
    ("video yuklash", lambda: meta_api._post_multipart("act_1/advideos", {}, {"source": ("a.mp4", b"x", "video/mp4")})),
    ("_update_object", lambda: meta_api._update_object("123", {"status": "ACTIVE"}, access_token="t", allowed={"status"})),
]
with mock.patch.object(requests, "post") as rp:
    for name, call in blocked_calls:
        try:
            call()
            check(f"bloklandi: {name}", False)
        except meta_api.AdsManagementDisabled as e:
            check(f"bloklandi: {name}", "boshqarmaydi" in meta_api.safe_error_message(e))
    check("bloklangan so'rovlar Meta'ga UMUMAN yuborilmadi", rp.call_count == 0)

# Yuqori darajadagi funksiyalar ham (agar mavjud bo'lsa)
for fname, args, kw in (("set_status", ("123", "PAUSED"), {}), ("update_adset_budget", ("123", 5000), {})):
    fn = getattr(meta_api, fname, None)
    if fn is None:
        continue
    with mock.patch.object(requests, "post") as rp:
        try:
            fn(*args, **kw); ok = False
        except meta_api.MetaAPIError:
            ok = rp.call_count == 0
        check(f"{fname}() bloklandi, tarmoqqa chiqmadi", ok)

# 2. Reklamaga tegmaydigan yozuvlar ochiq
resp = mock.Mock(); resp.json.return_value = {"ok": True}; resp.status_code = 200
for path in ("pixel1/events", "page1/messages", "page1/subscribed_apps"):
    with mock.patch.object(requests, "post", return_value=resp) as rp:
        r = meta_api._post(path, {"x": 1})
        check(f"ochiq: {path}", r == {"ok": True} and rp.call_count == 1)
with mock.patch.object(requests, "get", return_value=mock.Mock(status_code=200, json=lambda: {"data": []})) as rg:
    check("o'qish (GET) ochiq", meta_api._get("act_1/campaigns") == {"data": []} and rg.call_count == 1)

# 3. Fon vazifalari
import scheduler  # noqa: E402

check("job_watch_cycle ishlamaydi", "skipped" in scheduler.job_watch_cycle())
check("job_cpl_hard_kill ishlamaydi", "skipped" in scheduler.job_cpl_hard_kill())
added = []


class _FakeSched:
    def __init__(self, *a, **k): pass
    def add_job(self, fn, trigger, id=None, **k): added.append(id)
    def start(self): pass


with mock.patch.object(scheduler, "BackgroundScheduler", _FakeSched):
    scheduler._scheduler_started = False
    scheduler.start_scheduler(None)
check("scheduler: 'watch' va 'cpl-hard-kill' yo'q", "watch" not in added and "cpl-hard-kill" not in added)
check("scheduler: 'lead-sync' va 'budget' bor", "lead-sync" in added and "budget" in added)

# 4. Veb
import app as A  # noqa: E402
import db  # noqa: E402

A.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
db.init_db()
s = db.get_session()
with db.unscoped():
    c = db.Company(name="RO", is_active=True, plan="unlimited"); s.add(c); s.commit()
    m = db.Manager(username="ro_admin", full_name="A", role="admin", company_id=c.id, is_active=True)
    m.set_password("parol12345"); s.add(m); s.commit()
s.close()
cl = A.app.test_client()
cl.post("/login", data={"username": "ro_admin", "password": "parol12345"})
for url, method in (("/avtopilot", "get"), ("/avtopilot/yangi", "get"), ("/avtopilot/1/publish", "post"),
                    ("/avtopilot/1/activate", "post"), ("/sozlamalar/cpl", "get"), ("/reklama/123/qayta-yoqish", "post"),
                    ("/kreativ/1/target-yarat", "post")):
    r = getattr(cl, method)(url)
    check(f"yopiq: {method.upper()} {url}", r.status_code == 302 and "avtopilot" not in (r.location or "") and "cpl" not in (r.location or ""))
r = cl.get("/avtopilot/api/search-geo?q=tash")
check("Avtopilot API -> 403 JSON", r.status_code == 403 and r.get_json()["error_code"] == "ads_management_disabled")
page = cl.get("/leads").get_data(as_text=True)
check("lidlar sahifasi ishlaydi, menyuda Avtopilot yo'q", "/avtopilot" not in page and 'href="/sozlamalar/cpl"' not in page)
flash_page = cl.get("/avtopilot", follow_redirects=True).get_data(as_text=True)
check("tushunarli xabar", "faqat kelgan lidlarni tortib oladi" in flash_page)

print()
if FAILED:
    print(f"{len(FAILED)} ta test YIQILDI: {FAILED}")
    sys.exit(1)
print("Hammasi o'tdi.")
